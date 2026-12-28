"""Gateway — global AI interaction entry point."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from octop_gateway.channel import ChannelCredentialsError
from octop_gateway.channels import ChannelKind
from octop_gateway.manager import ChannelManager
from octop_gateway.models import ChannelSubject, InboundMessage

from octop.i18n import channel_probe_incomplete, channel_runtime_reason, tr
from octop.infra.connectors.crypto import decrypt_credentials
from octop.infra.db.lease import LEASE_SECONDS, RECONCILE_SECONDS
from octop.infra.db.repos.channels import ChannelRow
from octop.infra.db.repos.sessions import SessionRow
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.gateway.cli import CLI_CHANNEL_ID, CliChannel, CliHub
from octop.infra.gateway.feishu_delivery import (
    FeishuCardPush,
    is_feishu_personal_dm,
    send_feishu_card,
)
from octop.infra.gateway.history_backfill import HistoryBackfillQueue
from octop.infra.gateway.process import media_backend_for_agent
from octop.infra.gateway.process.processor import GlobalProcessor, ImActorResolver
from octop.infra.gateway.process.response_mode import (
    ChannelResponseMode,
    normalize_channel_response_mode,
    processor_for_response_mode,
    qq_channel_response_mode,
    wrap_weixin_stream_processor,
)
from octop.infra.gateway.slash.dispatcher import SlashDispatcher, build_default_dispatcher
from octop.infra.gateway.steer import SteerCoordinator
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.gateway.ws import (
    WS_CHANNEL_ID,
    WebSocketChannel,
    WebSocketHub,
)
from octop.infra.utils.feishu_colleague import (
    FEISHU_COLLEAGUE_DEFAULT_GROUP_CONTEXT,
    feishu_group_colleague_enabled,
)
from octop.infra.utils.locale import DEFAULT_LOCALE, Locale

if TYPE_CHECKING:
    from octop.config import SharedFeishuMeetingsConfig
    from octop.infra.agents.manager import AgentManager
    from octop.infra.db.services import RepoBundle

logger = logging.getLogger(__name__)

# Re-export for api/cli importers
__all__ = [
    "ChannelCreateSpec",
    "ChannelKind",
    "ChannelRuntimeStatus",
    "Gateway",
    "SlashRuntimeMeta",
]


@dataclass(frozen=True)
class SlashRuntimeMeta:
    version: str
    started_at: int


@dataclass(frozen=True)
class ChannelRuntimeStatus:
    """Live connection state for a channel.

    ``reason`` is a locale-neutral code (``disabled`` / ``unregistered`` /
    ``error``) localized at serialization time; ``detail`` carries free-form
    diagnostics (e.g. an exception message) shown alongside the reason.
    """

    connected: bool
    reason: str | None = None
    detail: str | None = None
    updated_at: int = 0
    lease_owner: str | None = None
    lease_until: int | None = None


@dataclass
class ChannelCreateSpec:
    channel_id: str
    agent_id: str
    user_id: int
    kind: ChannelKind | str
    name: str
    config: dict[str, Any] = field(default_factory=dict)


async def _probe_processor(_msg: Any) -> Any:
    """Stub processor for ephemeral channel probe instances."""
    if False:  # pragma: no cover - makes this an async generator
        yield None


@dataclass
class _ChannelLease:
    token: str
    generation: int


class Gateway:
    """Global AI interaction entry point.

    Owns the octop-gateway ChannelManager. Routes IM messages
    by ``InboundMessage.tenant_id`` (== agent ULID) via GlobalProcessor.
    """

    _shared_feishu_meetings: SharedFeishuMeetingsConfig | None = None

    def __init__(
        self,
        *,
        agent_manager: AgentManager,
        repos: RepoBundle,
        trajectory_service: Any | None = None,
        history_archive: Any | None = None,
        instance_id: str | None = None,
        im_actor_resolver: ImActorResolver | None = None,
        shared_feishu_meetings: SharedFeishuMeetingsConfig | None = None,
    ) -> None:
        from octop.infra.gateway.channels.host_channels import register_host_channels

        register_host_channels()
        self._agent_manager = agent_manager
        self._im_actor_resolver = im_actor_resolver
        self._shared_feishu_meetings = shared_feishu_meetings
        self._repos = repos
        self._instance_id = instance_id or uuid.uuid4().hex
        self._trajectory_service = trajectory_service
        self._history_archive = history_archive
        self._thread_registry = ThreadRegistry(
            session_repo=repos.session_repo,
            thread_repo=repos.thread_repo,
        )
        self._channel_manager: ChannelManager | None = None
        self._processor: GlobalProcessor | None = None
        self._dispatcher = build_default_dispatcher()
        self._slash_meta: SlashRuntimeMeta | None = None
        self._ws_hub = WebSocketHub()
        self._cli_hub = CliHub()
        self._steer = SteerCoordinator()
        self._ws_channel: WebSocketChannel | None = None
        self._cli_channel: CliChannel | None = None
        self._runtime_status: dict[str, ChannelRuntimeStatus] = {}
        self._held_channels: dict[str, _ChannelLease] = {}
        self._claim_channels = True
        self._reconcile_task: asyncio.Task[None] | None = None
        self._history_backfill = HistoryBackfillQueue()
        self._brief_card_handler: Any = None
        self._proactive_card_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def replace_repos(self, repos: RepoBundle) -> None:
        """Point channel/thread persistence at a rebound control-plane pool."""
        self._repos = repos
        self._thread_registry.replace_repos(
            session_repo=repos.session_repo,
            thread_repo=repos.thread_repo,
        )
        if self._processor is not None:
            self._processor.replace_thread_message_repo(repos.thread_message_repo)
            self._processor.hitl_coordinator.session_policies.replace_repo(repos.thread_repo)

    def bind_brief_card_handler(self, handler: Any) -> None:
        """Attach the daily-brief Feishu card callback to current and future channels."""
        self._brief_card_handler = handler
        manager = self._channel_manager
        if manager is None:
            return
        for channel_id in list(getattr(manager, "channel_ids", []) or []):
            channel = manager.get_channel(channel_id)
            if channel is not None and getattr(channel, "channel_type", "") == "feishu":
                self._bind_feishu_brief_card_handler(channel)

    def _bind_feishu_brief_card_handler(self, channel: Any) -> None:
        setter = getattr(channel, "set_card_action_handler", None)
        if callable(setter) and self._brief_card_handler is not None:
            setter(self._brief_card_handler)

    def bind_proactive_card_handler(
        self, handler: Callable[[dict[str, Any]], dict[str, Any]] | None
    ) -> None:
        self._proactive_card_handler = handler
        manager = self._channel_manager
        if manager is not None:
            for channel_id in manager.channel_ids:
                self._bind_feishu_proactive_card_handler(manager.get_channel(channel_id))

    def _bind_feishu_proactive_card_handler(self, channel: Any) -> None:
        if getattr(channel, "channel_type", "") == "feishu":
            setter = getattr(channel, "bind_proactive_card_handler", None)
            if callable(setter):
                setter(self._proactive_card_handler)

    @property
    def ws_hub(self) -> WebSocketHub:
        return self._ws_hub

    @property
    def steer(self) -> SteerCoordinator:
        return self._steer

    @property
    def cli_hub(self) -> CliHub:
        return self._cli_hub

    def set_dashboard_task_admission(
        self, admission: Callable[[InboundMessage], Awaitable[bool]]
    ) -> None:
        if self._ws_channel is None:
            raise RuntimeError("gateway not booted")
        self._ws_channel.set_task_admission(admission)

    @property
    def cli_channel_id(self) -> str:
        return CLI_CHANNEL_ID

    @property
    def channel_manager(self) -> ChannelManager | None:
        return self._channel_manager

    @property
    def dashboard_channel_id(self) -> str:
        return WS_CHANNEL_ID

    @property
    def slash_dispatcher(self) -> SlashDispatcher:
        return self._dispatcher

    @property
    def processor(self) -> GlobalProcessor:
        if self._processor is None:
            raise RuntimeError("gateway not booted")
        return self._processor

    @property
    def history_backfill(self) -> HistoryBackfillQueue:
        return self._history_backfill

    @property
    def slash_meta(self) -> SlashRuntimeMeta | None:
        return self._slash_meta

    def set_slash_meta(self, *, version: str, started_at: int) -> None:
        self._slash_meta = SlashRuntimeMeta(version=version, started_at=started_at)

    @property
    def thread_registry(self) -> ThreadRegistry:
        return self._thread_registry

    def get_runtime_status(self, channel_id: str) -> ChannelRuntimeStatus | None:
        status = self._runtime_status.get(channel_id)
        if status is None or status.reason in ("disabled", "unregistered", "other_instance"):
            return status
        channel = self._channel_manager.get_channel(channel_id) if self._channel_manager else None
        connected = getattr(channel, "is_connected", None)
        if self._repos.proactive_onboarding_repo.by_channel(channel_id) is not None:
            connected = getattr(channel, "onboarding_connected", False)
        if isinstance(connected, bool):
            detail = getattr(channel, "runtime_error", None)
            detail = detail if isinstance(detail, str) else None
            if connected != status.connected or detail != status.detail:
                self._set_runtime_status(
                    channel_id,
                    connected=connected,
                    reason=None if connected else "error",
                    detail=detail,
                )
        return self._runtime_status.get(channel_id)

    def runtime_status_to_dict(
        self, channel_id: str, *, locale: Locale = DEFAULT_LOCALE
    ) -> dict[str, Any] | None:
        status = self.get_runtime_status(channel_id)
        if status is None:
            return None
        error: str | None = None
        if status.reason is not None:
            error = channel_runtime_reason(status.reason, locale)
            if status.detail:
                detail = self._format_probe_error(RuntimeError(status.detail), locale)
                error = f"{error}: {detail}"
        out: dict[str, Any] = {
            "connected": status.connected,
            "error": error,
            "updated_at": status.updated_at,
        }
        if status.lease_owner:
            out["lease_owner"] = status.lease_owner
        if status.lease_until is not None:
            out["lease_until"] = status.lease_until
        return out

    async def boot(self, *, serve_background: bool = True) -> None:
        from octop.infra.gateway.process.channel_thinking import (
            install_channel_thinking_clean,
        )

        install_channel_thinking_clean()
        self._processor = GlobalProcessor(
            agent_manager=self._agent_manager,
            thread_registry=self._thread_registry,
            audit_repo=self._repos.audit_repo,
            agent_repo=self._repos.agent_repo,
            user_repo=self._repos.user_repo,
            connector_repo=self._repos.connector_repo,
            knowledge_repo=self._repos.knowledge_repo,
            settings_repo=self._repos.settings_repo,
            provider_repo=self._repos.provider_repo,
            dispatcher=self._dispatcher,
            usage_repo=self._repos.usage_repo,
            thread_message_repo=self._repos.thread_message_repo,
            gateway=self,
            trajectory_service=self._trajectory_service,
            history_archive=self._history_archive,
            im_actor_resolver=self._im_actor_resolver,
        )

        self._channel_manager = ChannelManager(channels={})
        self._channel_manager.set_pre_lock_handler(self._preempt_cancel_on_stop)
        await self._channel_manager.start()

        self._ws_channel = WebSocketChannel(
            self._processor,
            hub=self._ws_hub,
            steer=self._steer,
            channel_id=WS_CHANNEL_ID,
        )
        await self._channel_manager.add_channel(self._ws_channel)

        self._cli_channel = CliChannel(
            self._processor,
            hub=self._cli_hub,
            channel_id=CLI_CHANNEL_ID,
        )
        await self._channel_manager.add_channel(self._cli_channel)

        self._claim_channels = serve_background
        if serve_background:
            await self.reconcile_channels()
            self._reconcile_task = asyncio.create_task(
                self._reconcile_loop(),
                name="channel-reconcile",
            )

        logger.info("Gateway booted; instance %s", self._instance_id)

    async def resume_background(self) -> None:
        """Claim IM channels only after a candidate desktop update is accepted."""
        if self._claim_channels:
            return
        self._claim_channels = True
        await self.reconcile_channels()
        self._reconcile_task = asyncio.create_task(self._reconcile_loop(), name="channel-reconcile")

    async def refresh_media_backends(self) -> None:
        """Re-set media backends on all registered channels.

        Called after agents finish booting (gateway boots before agents) to
        resolve the startup ordering gap.
        """
        if not self._channel_manager:
            return
        rows = self._repos.channel_repo.list_all(include_disabled=False)
        for row in rows:
            if (
                self._shared_feishu_meetings
                and row.channel_id == self._shared_feishu_meetings.channel_id
            ):
                continue
            channel = self._channel_manager.get_channel(row.channel_id)
            if channel is None:
                continue
            backend = media_backend_for_agent(self._agent_manager, row.agent_id)
            if backend is not None:
                channel.set_media_backend(backend)

    async def reload_plugin_channels(self, apply: Callable[[], None], *, kinds: set[str]) -> None:
        """Stop plugin channels before replacing factories; preserve DB rows."""
        rows = [
            row
            for row in self._repos.channel_repo.list_all(include_disabled=False)
            if row.kind in kinds
        ]
        if self._channel_manager is not None:
            for row in rows:
                await self._unregister(row.channel_id)
        apply()
        if self._channel_manager is not None:
            for row in rows:
                await self._safe_register_channel(row)

    async def reload_channels_from_db(self) -> None:
        """Drop and re-register enabled IM channels from the DB.

        Used after backup restore so Gateway matches the replaced ``channels``
        table without a process restart. Built-in dashboard/cli channels stay
        registered. Call after agents have been rehydrated so media backends
        can resolve.
        """
        if not self._channel_manager or not self._processor:
            return

        builtin = {WS_CHANNEL_ID, CLI_CHANNEL_ID}
        live_ids = [cid for cid in self._channel_manager.channel_ids if cid not in builtin]
        for channel_id in live_ids:
            await self._unregister(channel_id)

        for channel_id in list(self._runtime_status):
            if channel_id not in builtin:
                self._runtime_status.pop(channel_id, None)

        await self.reconcile_channels()
        await self.refresh_media_backends()
        enabled = self._repos.channel_repo.list_all(include_disabled=False)
        logger.info("Gateway channels reloaded from DB (%d enabled)", len(enabled))

    async def shutdown(self) -> None:
        await self._history_backfill.close()
        task = self._reconcile_task
        self._reconcile_task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        held = list(self._held_channels.items())
        if self._channel_manager:
            await self._channel_manager.stop()
        for channel_id, lease in held:
            self._repos.channel_repo.release_runtime_lease(channel_id, token=lease.token)
        self._held_channels.clear()
        self._channel_manager = None
        self._processor = None
        self._ws_channel = None
        self._cli_channel = None
        self._runtime_status.clear()

    def list_channels(self, agent_id: str) -> list[ChannelRow]:
        return self._repos.channel_repo.list_by_agent(agent_id)

    def get_channel(self, channel_id: str) -> ChannelRow | None:
        return self._repos.channel_repo.get(channel_id)

    async def create_channel(self, spec: ChannelCreateSpec) -> ChannelRow:
        config_json = json.dumps(spec.config)
        existing = self._repos.channel_repo.get_by_agent_and_name(spec.agent_id, spec.name)
        if existing is not None:
            if existing.kind != str(spec.kind):
                raise OctopError(
                    ErrorCode.CHANNEL_NAME_TAKEN,
                    f"channel name {spec.name!r} already in use by kind {existing.kind!r}",
                )
            row = await self.update_channel(
                existing.channel_id,
                kind=str(spec.kind),
                name=spec.name,
                config_json=config_json,
                enabled=1,
            )
            assert row is not None
            return row

        self._assert_unique_bot(str(spec.kind), config_json, spec.channel_id)
        self._repos.channel_repo.create(
            channel_id=spec.channel_id,
            agent_id=spec.agent_id,
            user_id=spec.user_id,
            kind=str(spec.kind),
            name=spec.name,
            config_json=config_json,
        )
        row = self._repos.channel_repo.get(spec.channel_id)
        assert row is not None
        if row.enabled:
            await self._safe_register_channel(row)
        else:
            self._set_runtime_status(row.channel_id, connected=False, reason="disabled")
        return row

    async def update_channel(
        self,
        channel_id: str,
        *,
        kind: str | None = None,
        name: str | None = None,
        config_json: str | None = None,
        enabled: int | None = None,
    ) -> ChannelRow | None:
        previous = self._repos.channel_repo.get(channel_id)
        if previous is not None and (previous.enabled if enabled is None else enabled):
            self._assert_unique_bot(
                kind if kind is not None else previous.kind,
                config_json if config_json is not None else previous.config_json,
                channel_id,
            )
        self._repos.channel_repo.update(
            channel_id,
            kind=kind,
            name=name,
            config_json=config_json,
            enabled=bool(enabled) if enabled is not None else None,
        )
        row = self._repos.channel_repo.get(channel_id)
        await self._unregister(channel_id)
        if row and row.enabled:
            await self._safe_register_channel(row)
        elif row is not None:
            self._set_runtime_status(channel_id, connected=False, reason="disabled")
        return row

    def _assert_unique_bot(self, kind: str, config_json: str, channel_id: str) -> None:
        """One Feishu app must not consume messages for two local identities."""
        if kind != "feishu":
            return
        try:
            config = json.loads(config_json or "{}")
        except json.JSONDecodeError:
            return  # The normal registration path reports malformed credentials.
        if not isinstance(config, dict):
            return
        app_id = str(config.get("app_id") or "").strip()
        if not app_id:
            return
        reserved = self._repos.proactive_onboarding_repo.by_app(app_id)
        if reserved and reserved["channel_id"] != channel_id:
            raise OctopError.localized(ErrorCode.CHANNEL_BOT_ALREADY_BOUND)
        for row in self._repos.channel_repo.list_all(include_disabled=False):
            if row.channel_id == channel_id or row.kind != "feishu":
                continue
            try:
                other = json.loads(row.config_json or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(other, dict):
                continue
            if app_id == str(other.get("app_id") or "").strip():
                raise OctopError.localized(ErrorCode.CHANNEL_BOT_ALREADY_BOUND)

    async def delete_channel(self, channel_id: str) -> None:
        self._repos.channel_repo.delete(channel_id)
        await self._unregister(channel_id)
        self._runtime_status.pop(channel_id, None)

    def require_session(self, agent_id: str, session_key: str) -> SessionRow:
        """Return a session after validating its owning agent."""
        session = self._thread_registry.get_session(session_key)
        if session is None:
            raise ValueError(f"session {session_key!r} not found")
        if session.agent_id != agent_id:
            raise ValueError(f"session {session_key!r} does not belong to agent {agent_id!r}")
        return session

    def _bump_virtual_session(self, session: SessionRow, text: str) -> None:
        self._thread_registry.touch_last_active(session.thread_id)
        if text:
            self._thread_registry.set_title_if_null(session.thread_id, text)
        self._thread_registry.increment_unread(session.session_key)

    async def run_in_session(
        self,
        agent_id: str,
        session_key: str,
        operation: Callable[[], Awaitable[None]],
    ) -> None:
        """Serialize a proactive operation with inbound turns for its session."""
        session = self.require_session(agent_id, session_key)
        manager = self._require_channel_manager()
        channel_id = self._channel_id_for_session(session)
        await manager.run_in_session(channel_id, session_key, operation)

    async def push_text_from_session(
        self,
        agent_id: str,
        session_key: str,
        text: str,
        *,
        feishu_card: FeishuCardPush | None = None,
        pre_send_check: Callable[[], bool] | None = None,
        send_started: list[bool] | None = None,
    ) -> dict[str, Any] | None:
        """Push a complete proactive message without running the agent."""

        receipt: dict[str, Any] | None = None

        async def _locked() -> None:
            nonlocal receipt
            session = self.require_session(agent_id, session_key)
            if feishu_card is not None:
                if not is_feishu_personal_dm(session):
                    raise ValueError("Feishu card requires a private Feishu session")
                receipt = await send_feishu_card(
                    self._channel_manager,
                    self._channel_id_for_session(session),
                    feishu_card,
                    pre_send_check=pre_send_check,
                    send_started=send_started,
                )
                return
            if pre_send_check is not None and not pre_send_check():
                raise RuntimeError("session push no longer authorized")
            await self.push_session_text(session, text, title_source=text)
            if session.channel_type == ThreadRegistry.CHANNEL_DASHBOARD:
                await self.notify_dashboard_push(session, agent_id, text)

        await self.run_in_session(agent_id, session_key, _locked)
        return receipt

    async def push_session_text(
        self,
        session: SessionRow,
        text: str,
        *,
        title_source: str | None = None,
    ) -> None:
        """Deliver one complete proactive message to a resolved session."""
        channel_id = self._channel_id_for_session(session)
        try:
            await self.push_text(
                session.channel_type,
                channel_id,
                self._resolve_push_subject(session),
                text,
            )
        finally:
            # Title the conversation even when the channel push fails. Otherwise
            # the thread stays "New Chat" until the user sends a follow-up.
            if ThreadRegistry.is_virtual_channel(session.channel_type):
                self._bump_virtual_session(session, title_source or text)

    @staticmethod
    def _channel_id_for_session(session: SessionRow) -> str:
        if session.channel_type == ThreadRegistry.CHANNEL_DASHBOARD:
            return WS_CHANNEL_ID
        if session.channel_type == ThreadRegistry.CHANNEL_CLI:
            return CLI_CHANNEL_ID
        if not session.channel_id:
            raise ValueError(
                f"session is IM ({session.channel_type!r}) but has no channel_id bound"
            )
        return session.channel_id

    def _resolve_push_subject(self, session: SessionRow) -> ChannelSubject:
        """Build ChannelSubject from session; IM routing enrichment is in octop-gateway."""
        subject = session.to_channel_subject()
        if not ThreadRegistry.is_virtual_channel(session.channel_type):
            return subject
        metadata = dict(subject.metadata or {})
        metadata["thread_id"] = session.thread_id
        return ChannelSubject(
            subject_id=subject.subject_id,
            first_seen=subject.first_seen,
            last_seen=subject.last_seen,
            display_name=subject.display_name,
            chat_type=subject.chat_type,
            metadata=metadata,
        )

    async def notify_dashboard_push(
        self,
        session: SessionRow,
        agent_id: str,
        text: str,
        *,
        notify: bool | None = None,
        toast: bool = True,
    ) -> None:
        """Fan out a toast payload to the owner's dashboard notification sockets."""
        if not text.strip():
            return
        row = self._agent_manager.get_row(agent_id)
        name = getattr(row, "name", None) if row is not None else None
        agent_name = str(name).strip() if isinstance(name, str) and name.strip() else agent_id
        await self._ws_hub.push_to_user(
            session.user_id,
            {
                "type": "dashboard_push",
                "agent_id": agent_id,
                "thread_id": session.thread_id,
                "text": text,
                "agent_name": agent_name,
                **({"notify": notify} if notify is not None else {}),
                **({"toast": False} if not toast else {}),
            },
        )

    def _require_channel_manager(self) -> ChannelManager:
        if self._channel_manager is None:
            raise RuntimeError("gateway not booted")
        return self._channel_manager

    async def _preempt_cancel_on_stop(self, _channel_id: str, message: Any) -> None:
        """Signal harness cancel for ``/stop`` / ``/cancel`` before the session lock.

        Same-session IM turns are serialized by ChannelManager. Without this hook,
        ``/stop`` waits behind the in-flight turn and never interrupts it.
        """
        if self._shared_feishu_meetings and _channel_id == self._shared_feishu_meetings.channel_id:
            return
        from octop.infra.gateway.process.message_keys import session_key_from_message
        from octop.infra.gateway.slash.parser import parse_slash

        text = getattr(message, "text", None)
        cmd = parse_slash(text if isinstance(text, str) else None)
        if cmd is None or cmd.name not in ("stop", "cancel"):
            return

        agent_id = getattr(message, "tenant_id", None) or ""
        if not isinstance(agent_id, str) or not agent_id.strip():
            return

        if message.channel_type == "feishu" and self._im_actor_resolver is not None:
            owner = self._repos.agent_repo.get(agent_id)
            try:
                await self._im_actor_resolver(message, owner.user_id if owner is not None else None)
            except OctopError:
                return

        session_key = session_key_from_message(message, agent_id=agent_id.strip())
        thread_id = self._thread_registry.get_bound_thread_id(session_key)
        if not thread_id:
            return

        self._agent_manager.cancel_stream(agent_id.strip(), thread_id)
        logger.info(
            "preempt cancel: agent=%s thread=%s cmd=/%s",
            agent_id,
            thread_id,
            cmd.name,
        )

    async def push_text(
        self,
        channel_type: str,
        channel_id: str,
        subject: ChannelSubject,
        text: str,
    ) -> None:
        """Proactively push text to an IM user via ChannelManager.

        Applies the target channel's ``show_thinking`` flag so embedded
        ``<think>`` / ``<thinking>`` tags never leak past the display switch
        (team wrap-up and other push paths bypass the inbound event loop).
        """
        from octop.infra.utils.llm_text import prepare_channel_text

        manager = self._require_channel_manager()
        channel = manager.get_channel(channel_id)
        # Match ChannelConstraints defaults when the live channel is missing.
        show_thinking = False
        thinking_template = "💭 Thinking: {content}"
        if channel is not None:
            constraints = channel.constraints
            show_thinking = bool(constraints.show_thinking)
            thinking_template = str(
                getattr(constraints, "thinking_template", thinking_template) or thinking_template
            )
        cleaned = prepare_channel_text(
            text,
            show_thinking=show_thinking,
            thinking_template=thinking_template,
        )
        if not cleaned:
            return
        await manager.push_text(channel_id, subject, cleaned)

    async def probe_channel(
        self, channel_id: str, *, locale: Locale = DEFAULT_LOCALE
    ) -> dict[str, Any]:
        """Verify credentials with a short-lived connection.

        Probe does not take the runtime lease, so it can briefly overlap the
        instance that owns the saved channel.
        """
        row = self.get_channel(channel_id)
        if row is None:
            raise OctopError(ErrorCode.NOT_FOUND, "channel not found")
        return await self._probe_row(row, locale=locale)

    async def probe_config(
        self,
        *,
        agent_id: str,
        kind: str,
        config: dict[str, Any],
        locale: Locale = DEFAULT_LOCALE,
    ) -> dict[str, Any]:
        """Probe credentials without persisting a channel row."""
        ts = int(time.time())
        row = ChannelRow(
            id=0,
            channel_id="__probe__",
            agent_id=agent_id,
            user_id=0,
            kind=kind,
            name="probe",
            config_json=json.dumps(config),
            enabled=1,
            created_at=ts,
            updated_at=ts,
        )
        return await self._probe_row(row, locale=locale)

    async def _probe_row(
        self, row: ChannelRow, *, locale: Locale = DEFAULT_LOCALE
    ) -> dict[str, Any]:
        try:
            raw_cfg = json.loads(row.config_json or "{}")
        except json.JSONDecodeError:
            return {"ok": False, "error": tr("errors.CHANNEL_INVALID_CREDENTIALS", locale)}
        if not isinstance(raw_cfg, dict):
            return {"ok": False, "error": tr("errors.CHANNEL_INVALID_CREDENTIALS", locale)}
        shared = self._shared_feishu_meetings
        if "shared_meeting_only" in raw_cfg or (
            shared
            and (
                row.channel_id == shared.channel_id
                or (row.kind == "feishu" and raw_cfg.get("app_id") == shared.app_id)
            )
        ):
            return {"ok": False, "error": tr("knowledge.meetings.shared.probe", locale)}

        manager = self._channel_manager
        if manager is None:
            raise RuntimeError("gateway not booted")

        try:
            await manager.probe_channel(
                row.kind,
                raw_cfg,
                tenant_id=row.agent_id,
                channel_id=row.channel_id,
                processor=_probe_processor,
            )
            return {"ok": True}
        except ChannelCredentialsError as exc:
            return {"ok": False, "error": channel_probe_incomplete(exc.missing, locale)}
        except OctopError as exc:
            return {"ok": False, "error": exc.localized_message(locale)}
        except Exception as exc:
            logger.exception("Channel probe failed for %s", row.channel_id)
            return {"ok": False, "error": self._format_probe_error(exc, locale)}

    @staticmethod
    def _format_probe_error(exc: Exception, locale: Locale) -> str:
        msg = str(exc)
        if msg in {
            "slack_invalid_token",
            "slack_missing_scope",
            "slack_api_failed",
            "slack_connection_failed",
            "slack_disconnected",
            "slack_invalid_allowlist",
            "slack_file_too_large",
            "discord_invalid_token",
            "discord_intents_required",
            "discord_connect_timeout",
            "discord_connection_failed",
            "discord_disconnected",
            "discord_proxy_auth_invalid",
        }:
            return tr(f"channel.probe.{msg}", locale)
        lower = msg.lower()
        if "invalid appid or secret" in lower or "100016" in msg:
            return tr("channel.probe.invalid_credentials", locale)
        if "feishu token refresh failed" in lower:
            return tr(
                "channel.probe.feishu_token_failed", locale, detail=msg.split(":", 1)[-1].strip()
            )
        return msg

    def _set_runtime_status(
        self,
        channel_id: str,
        *,
        connected: bool,
        reason: str | None = None,
        detail: str | None = None,
        lease_owner: str | None = None,
        lease_until: int | None = None,
    ) -> None:
        self._runtime_status[channel_id] = ChannelRuntimeStatus(
            connected=connected,
            reason=reason,
            detail=detail,
            updated_at=int(time.time()),
            lease_owner=lease_owner,
            lease_until=lease_until,
        )

    async def reconcile_channels(self) -> None:
        """Claim free channels and drop ones whose lease or generation no longer matches."""
        if not self._claim_channels or self._channel_manager is None:
            return
        rows = self._repos.channel_repo.list_all(include_disabled=False)
        live = {row.channel_id: row for row in rows}
        for channel_id, held in list(self._held_channels.items()):
            row = live.get(channel_id)
            if row is None or row.runtime_generation != held.generation:
                await self._unregister(channel_id)
                continue
            renewed = self._repos.channel_repo.renew_runtime_lease(
                channel_id,
                token=held.token,
                generation=held.generation,
                lease_seconds=LEASE_SECONDS,
            )
            if not renewed:
                await self._unregister(channel_id)
        for row in rows:
            if row.channel_id not in self._held_channels:
                await self._safe_register_channel(row)

    async def _reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(RECONCILE_SECONDS + random.uniform(0, 5))
            try:
                await self.reconcile_channels()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("channel reconcile failed")

    async def _safe_register_channel(self, row: ChannelRow) -> None:
        if not self._claim_channels:
            return
        if row.channel_id in self._held_channels:
            return
        try:
            self._assert_unique_bot(row.kind, row.config_json, row.channel_id)
        except OctopError:
            self._set_runtime_status(row.channel_id, connected=False, reason="duplicate_bot")
            return
        claimed = self._repos.channel_repo.claim_runtime_lease(
            row.channel_id,
            owner=self._instance_id,
            lease_seconds=LEASE_SECONDS,
        )
        if claimed is None:
            current = self._repos.channel_repo.get(row.channel_id)
            owner = current.runtime_lease_owner if current is not None else None
            until = current.runtime_lease_until if current is not None else None
            reason = "other_instance" if current is not None and current.enabled else "unregistered"
            self._set_runtime_status(
                row.channel_id,
                connected=False,
                reason=reason,
                lease_owner=owner,
                lease_until=until,
            )
            return
        self._held_channels[row.channel_id] = _ChannelLease(
            token=str(claimed.runtime_lease_token or ""),
            generation=claimed.runtime_generation,
        )
        try:
            await self._register_channel(claimed)
        except Exception as exc:
            managed = self._repos.proactive_onboarding_repo.by_channel(row.channel_id) is not None
            if managed:
                logger.warning("Failed to register private onboarding channel %s", row.channel_id)
            else:
                logger.exception("Failed to register channel %s (%s)", row.channel_id, row.kind)
            await self._unregister(row.channel_id)
            self._set_runtime_status(
                row.channel_id,
                connected=False,
                reason="error",
                detail=None if managed else str(exc),
            )

    async def _register_channel(self, row: ChannelRow) -> None:
        if not self._channel_manager or not self._processor:
            return
        config = self._config_from_row(row)
        shared = self._shared_feishu_meetings
        channel_options: dict[str, Any] = {}
        if "credential_ref" in config:
            config = self._onboarding_credentials(row, config)
            channel_options = {
                "onboarding_dm_guard": lambda open_id, union_id, tenant: self._onboarding_dm(
                    row.channel_id, open_id, union_id, tenant
                ),
                "onboarding_ws_ready": lambda: self._repos.proactive_onboarding_repo.mark_connected(
                    row.channel_id, int(time.time())
                ),
            }
        if "shared_meeting_only" in config or (
            shared
            and (
                row.channel_id == shared.channel_id
                or (row.kind == "feishu" and config.get("app_id") == shared.app_id)
            )
        ):
            if (
                shared is None
                or config.get("shared_meeting_only") is not True
                or row.channel_id != shared.channel_id
                or row.kind != "feishu"
                or config.get("app_id") != shared.app_id
            ):
                raise OctopError.localized(ErrorCode.CHANNEL_INVALID_CREDENTIALS)
            from octop.infra.knowledge.shared_feishu_meetings import shared_meeting_options

            time_zone = (
                self._agent_manager.octop_config.default_timezone
                if self._agent_manager is not None
                else "Asia/Shanghai"
            )
            channel_options["shared_meeting_options"] = shared_meeting_options(
                self._repos, shared, time_zone=time_zone
            )
        if (
            row.kind == "feishu"
            and feishu_group_colleague_enabled(row)
            and "group_context" not in config
        ):
            config = {
                **config,
                "group_context": dict(FEISHU_COLLEAGUE_DEFAULT_GROUP_CONTEXT),
            }
        from octop.infra.agents.teams.service import is_team_agent  # noqa: PLC0415

        team_host = False
        if self._agent_manager is not None:
            try:
                team_host = is_team_agent(self._agent_manager.get_row(row.agent_id))
            except Exception:
                team_host = False
        if team_host:
            # Team IM UX needs the host dispatch narration before ask_agent;
            # invoke-mode collapse would drop it. Force stream for team hosts.
            response_mode: ChannelResponseMode = "stream"
        elif row.kind == "qq":
            response_mode = qq_channel_response_mode(config)
        else:
            response_mode = normalize_channel_response_mode(config.get("response_mode"))
        processor = processor_for_response_mode(self._processor, response_mode)
        if row.kind == "weixin" and response_mode == "stream":
            processor = wrap_weixin_stream_processor(processor)
        manager = self._require_channel_manager()
        await manager.add_channel(
            row.kind,
            config,
            tenant_id=row.agent_id,
            channel_id=row.channel_id,
            processor=processor,
            **channel_options,
        )
        registered = manager.get_channel(row.channel_id)
        if registered is not None and not channel_options:
            backend = media_backend_for_agent(self._agent_manager, row.agent_id)
            if backend is not None:
                registered.set_media_backend(backend)
        if registered is not None and row.kind == "feishu":
            self._bind_feishu_brief_card_handler(registered)
            self._bind_feishu_proactive_card_handler(registered)
        self._set_runtime_status(row.channel_id, connected=True)
        if row.kind == "weixin" and registered is not None:
            self._listen_for_weixin_context_token(registered, row)

    def _listen_for_weixin_context_token(self, channel: Any, row: ChannelRow) -> None:
        """Persist a refreshed iLink send token onto the matching WeChat session."""
        listener = getattr(channel, "set_context_token_listener", None)
        if listener is None:
            return

        def _persist(_account_id: str, user_id: str, token: str, token_ms: int) -> None:
            self._repos.session_repo.remember_weixin_context_token(
                agent_id=str(channel.tenant_id or row.agent_id),
                subject_id=user_id,
                token=token,
                token_ms=token_ms,
            )

        listener(_persist)

    def _onboarding_credentials(self, row: ChannelRow, config: dict[str, Any]) -> dict[str, Any]:
        ref = str(config["credential_ref"])
        binding = self._repos.proactive_onboarding_repo.by_channel(row.channel_id)
        connector = self._repos.connector_repo.get(ref)
        if not (
            row.kind == "feishu"
            and binding
            and binding["credential_ref"] == ref
            and binding["user_id"] == row.user_id
            and binding["hub_agent_id"] == row.agent_id
            and connector
            and connector.user_id == row.user_id
            and not connector.shared
            and connector.kind == "feishu-cli"
            and connector.credential_blob
        ):
            raise OctopError.localized(ErrorCode.CHANNEL_INVALID_CREDENTIALS)
        credentials = decrypt_credentials(self._repos.secret_repo, connector.credential_blob)
        if credentials.get("app_id") != binding["app_id"] or not credentials.get("app_secret"):
            raise OctopError.localized(ErrorCode.CHANNEL_INVALID_CREDENTIALS)
        return {"app_id": binding["app_id"], "app_secret": credentials["app_secret"]}

    def _onboarding_dm(self, channel_id: str, open_id: str, union_id: str, tenant: str) -> bool:
        from octop.infra.proactive.onboarding import LOCAL_AUTHORITY, onboarding_slot

        binding = self._repos.proactive_onboarding_repo.by_channel(channel_id)
        if not binding or not self._agent_manager:
            return False
        config = self._agent_manager.octop_config
        user = self._repos.user_repo.get(binding["user_id"])
        # A local account has no pre-verified enterprise Feishu identity. Pin
        # the first direct sender and match the OAuth grant to this same user.
        first_local_dm = (
            binding["authority"] == LOCAL_AUTHORITY
            and binding["status"] == "channel_bound"
            and not binding["union_id"]
            and not binding["tenant_key"]
        )
        if not (
            onboarding_slot(config, binding["authority"], binding["subject"])
            and union_id.startswith("on_")
            and union_id[3:].isalnum()
            and len(union_id) <= 131
            and tenant
            and len(tenant) <= 128
            and (
                first_local_dm
                or (union_id == binding["union_id"] and tenant == binding["tenant_key"])
            )
            and open_id.startswith("ou_")
            and open_id[3:].isalnum()
            and len(open_id) <= 131
            and user
            and not user.disabled
        ):
            return False
        if binding["status"] == "channel_bound":
            self._repos.proactive_onboarding_repo.mark_dm(
                channel_id, open_id, int(time.time()), tenant_key=tenant, union_id=union_id
            )
        return bool(
            binding["status"] == "ready" and binding["enabled"] and binding["open_id"] == open_id
        )

    def _onboarding_channel(self, channel_id: str) -> Any:
        return (
            self._channel_manager.get_channel(channel_id)
            if self._channel_manager and channel_id in self._held_channels
            else None
        )

    def onboarding_connected(self, channel_id: str) -> bool:
        return getattr(self._onboarding_channel(channel_id), "onboarding_connected", False) is True

    def onboarding_connecting(self, channel_id: str) -> bool:
        return getattr(self._onboarding_channel(channel_id), "onboarding_connecting", False) is True

    async def send_onboarding_card(
        self,
        channel_id: str,
        recipient: str,
        card: dict[str, Any],
        delivery_key: str,
    ) -> str:
        channel = self._onboarding_channel(channel_id)
        if channel is None or not self.onboarding_connected(channel_id):
            return ""
        return str(await channel.send_onboarding_card(recipient, card, delivery_key=delivery_key))

    def _config_from_row(self, row: ChannelRow) -> dict[str, Any]:
        """Parse the stored JSON config; alias/normalize happens in ``Config.from_dict``."""
        try:
            raw = json.loads(row.config_json or "{}")
        except json.JSONDecodeError as exc:
            raise OctopError(
                ErrorCode.CHANNEL_INVALID_CREDENTIALS,
                f"channel {row.channel_id} config is not valid JSON",
            ) from exc
        if not isinstance(raw, dict):
            raise OctopError(
                ErrorCode.CHANNEL_INVALID_CREDENTIALS,
                f"channel {row.channel_id} config must be a JSON object",
            )
        return raw

    async def _unregister(self, channel_id: str) -> None:
        """Disconnect locally, then release only the lease this process holds."""
        if self._channel_manager is not None:
            try:
                await self._channel_manager.remove_channel(channel_id)
            except Exception:
                logger.exception("Failed to unregister channel %s", channel_id)
        held = self._held_channels.pop(channel_id, None)
        if held is not None and held.token:
            self._repos.channel_repo.release_runtime_lease(channel_id, token=held.token)
        self._set_runtime_status(channel_id, connected=False, reason="unregistered")
