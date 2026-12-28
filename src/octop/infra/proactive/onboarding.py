"""The company pilot's personal Feishu binding and verified activation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from octop.i18n import tr
from octop.infra.agents.manager import AgentCreateSpec
from octop.infra.briefs.personal_feishu import PERSONAL_FEISHU_SOURCES, PersonalFeishuCollector
from octop.infra.briefs.proactive_card import render_onboarding_card
from octop.infra.connectors.gateway.feishu_user_auth import (
    PERSONAL_FEISHU_MIN_SCOPES,
    verify_personal_user_grant,
)
from octop.infra.connectors.service import ConnectorService
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.gateway.gateway import ChannelCreateSpec
from octop.infra.users.identity import User
from octop.infra.utils.ulid import new_ulid

if TYPE_CHECKING:
    from octop.config import OctopConfig
    from octop.infra.db.repos._base import DbRow
    from octop.infra.db.services import RepoBundle, SharedServices
    from octop.infra.server import AppRuntime, OctopServer

FEISHU_CONSOLE = "https://open.feishu.cn/app"
PUBLIC_MEETING_APP = "cli_a971a06844b81cb0"
EXISTING_PRIVATE_APP = "cli_ab9bb766ef389bfa"
LOCAL_AUTHORITY = "local"
PILOT_STATUS_OFF = {"eligible": False, "auto_prompt": False}
ONBOARDING_VERSION = 1
_APP_ID = re.compile(r"cli_[a-f0-9]{16}")
_OPEN_ID = re.compile(r"ou_[a-zA-Z0-9]{1,128}")


@dataclass(frozen=True)
class PilotIdentity:
    authority: str
    subject: str
    tenant_key: str = field(repr=False)
    union_id: str = field(repr=False)

    @classmethod
    def local(cls, user_id: int) -> PilotIdentity:
        return cls(LOCAL_AUTHORITY, str(user_id), "", "")


def pilot_slot(config: OctopConfig, authority: str, subject: str) -> str | None:
    if (
        not config.proactive_onboarding_enabled
        or not authority
        or authority != config.proactive_authority
    ):
        return None
    return config.proactive_allowlist.get(subject)


def local_onboarding_enabled(config: OctopConfig) -> bool:
    return (
        config.local_proactive_onboarding_enabled
        and not config.enterprise_center_enabled
        and not config.proactive_pilot_mode
        and not config.proactive_allowlist
        and config.database.is_sqlite
        and config.bind_host in {"127.0.0.1", "::1", "localhost"}
    )


def onboarding_slot(config: OctopConfig, authority: str, subject: str) -> str | None:
    if config.proactive_pilot_mode:
        return pilot_slot(config, authority, subject)
    if authority == LOCAL_AUTHORITY and local_onboarding_enabled(config):
        return "08:30"
    return None


def existing_private_hub(
    repos: RepoBundle,
    user_id: int,
    *,
    only_app_id: str | None = None,
    include_disabled: bool = False,
) -> str | None:
    from octop.infra.briefs.runner import authorized_proactive_hubs

    for hub in authorized_proactive_hubs(repos, user_id):
        connector_id = hub.preferences.get("personal_feishu_connector_id")
        connector = repos.connector_repo.get(connector_id) if connector_id else None
        if not (
            connector
            and connector.user_id == user_id
            and connector.kind == "feishu-cli"
            and connector.status == "active"
            and not connector.shared
            and connector.credential_blob
        ):
            continue
        for channel in repos.channel_repo.list_by_agent(
            hub.agent_id, include_disabled=include_disabled
        ):
            if channel.kind != "feishu" or channel.user_id != user_id:
                continue
            channel_config = json.loads(channel.config_json or "{}")
            app_id = channel_config.get("app_id") if isinstance(channel_config, dict) else None
            if (
                isinstance(app_id, str)
                and _APP_ID.fullmatch(app_id)
                and app_id != PUBLIC_MEETING_APP
                and (only_app_id is None or app_id == only_app_id)
            ):
                return hub.agent_id
    return None


def pilot_delivery_allowed(
    config: OctopConfig, repos: RepoBundle, user_id: int, agent_id: str | None = None
) -> bool:
    local = local_onboarding_enabled(config)
    row = repos.proactive_onboarding_repo.by_user(user_id)
    if not config.proactive_pilot_mode and not local:
        # Managed local briefs must stay under the onboarding gate when the
        # same SQLite database is later opened with the desktop feature off.
        return not (
            row
            and row["authority"] == LOCAL_AUTHORITY
            and (row["app_id"] or row["status"] == "paused")
        )
    if local and (row is None or not row["app_id"]):
        if row and row["status"] == "paused":
            return False
        hub_id = existing_private_hub(repos, user_id)
        return hub_id is not None and (agent_id is None or hub_id == agent_id)
    user = repos.user_repo.get(user_id)
    return bool(
        user
        and not user.disabled
        and row
        and row["status"] == "ready"
        and row["enabled"]
        and onboarding_slot(config, row["authority"], row["subject"])
        and (not local or agent_id is None or row["hub_agent_id"] == agent_id)
    )


def permission_manifest() -> dict[str, dict[str, list[str]]]:
    return {
        "scopes": {
            "tenant": ["im:message:send_as_bot", "im:message.p2p_msg:readonly"],
            "user": list(PERSONAL_FEISHU_MIN_SCOPES),
        }
    }


def console_links(app_id: str | None = None) -> dict[str, str]:
    result = {"create": FEISHU_CONSOLE}
    if app_id is not None:
        if not _APP_ID.fullmatch(app_id):
            raise ValueError("invalid Feishu app ID")
        result["permissions"] = f"{FEISHU_CONSOLE}/{app_id}/auth"
        result["events"] = f"{FEISHU_CONSOLE}/{app_id}/event"
    return result


def _authorization_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in {"open.feishu.cn", "accounts.feishu.cn"}
        or not parsed.path.startswith("/")
    ):
        raise ValueError("invalid Feishu authorization URL")
    return value


def _forbidden() -> OctopError:
    return OctopError.localized(ErrorCode.FORBIDDEN)


def _conflict() -> OctopError:
    return OctopError.localized(ErrorCode.CHANNEL_BOT_ALREADY_BOUND)


@dataclass
class _Attempt:
    actor: PilotIdentity
    id: str
    expires_at: int
    url: str = field(repr=False)
    code: str | None = field(repr=False)
    state: str = "pending"
    sources: dict[str, bool] = field(default_factory=dict)
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def response(self) -> dict[str, Any]:
        return {
            "attempt_id": self.id,
            "status": self.state,
            "expires_at": self.expires_at,
            "verification_url": self.url if self.state == "pending" else None,
            "user_code": self.code if self.state == "pending" else None,
            "sources": self.sources,
        }


class ProactiveOnboarding:
    def __init__(self, server: OctopServer) -> None:
        self.server = server
        self._locks: dict[str, asyncio.Lock] = {}
        self._binding_lock = asyncio.Lock()
        self._attempts: dict[str, _Attempt] = {}

    @property
    def repos(self) -> RepoBundle:
        return onboarding_services(self.server).repos

    @property
    def runtime(self) -> AppRuntime:
        runtime = self.server.app_runtime
        if runtime is None:
            raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
        return runtime

    @property
    def config(self) -> OctopConfig:
        return onboarding_services(self.server).config

    def _slot(self, actor: PilotIdentity) -> str | None:
        return onboarding_slot(self.config, actor.authority, actor.subject)

    def _require_slot(self, actor: PilotIdentity) -> str:
        slot = self._slot(actor)
        if not slot:
            raise _forbidden()
        return slot

    def _registered(self, actor: PilotIdentity) -> DbRow | None:
        row = self.repos.proactive_onboarding_repo.get(actor.authority, actor.subject)
        if (
            row
            and actor.authority != LOCAL_AUTHORITY
            and row["union_id"]
            and (row["union_id"] != actor.union_id or row["tenant_key"] != actor.tenant_key)
        ):
            raise _forbidden()
        return row

    def _provision(self, actor: PilotIdentity) -> DbRow:
        slot = self._require_slot(actor)
        repo = self.repos.proactive_onboarding_repo
        row = self._registered(actor)
        if row is None:
            if actor.authority == LOCAL_AUTHORITY:
                uid = int(actor.subject)
            else:
                username = (
                    "proactive_"
                    + hashlib.sha256(f"{actor.authority}:{actor.subject}".encode()).hexdigest()[:40]
                )
                existing = self.repos.user_repo.get_by_username(username)
                uid = (
                    existing.id
                    if existing is not None
                    else self.repos.user_repo.create(username=username, role="user")
                )
            repo.create(actor.authority, actor.subject, uid, slot)
            row = self._registered(actor)
        if row is None:
            raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
        user = self.repos.user_repo.get(row["user_id"])
        manager = self.server.user_manager
        if user is None or user.disabled or manager is None:
            raise _forbidden()
        if manager.get_by_id(user.id) is None:
            manager.register_cached_user(
                User(
                    id=user.id,
                    username=user.username,
                    role=user.role,
                    display_name=user.display_name,
                    locale=user.locale,
                    permissions=list(user.permissions),
                )
            )
        return row

    def status(self, actor: PilotIdentity) -> dict[str, Any]:
        slot = self._slot(actor)
        if not slot:
            return dict(PILOT_STATUS_OFF)
        row = self._registered(actor) or {}
        status = row.get("status", "not_started")
        local = actor.authority == LOCAL_AUTHORITY
        if (
            local
            and not row.get("app_id")
            and status == "not_started"
            and existing_private_hub(self.repos, int(actor.subject))
        ):
            status = "already_onboarded_local"
        now = int(time.time())
        channel_id = row.get("channel_id")
        connected = bool(channel_id and self.runtime.gateway.onboarding_connected(channel_id))
        return {
            "eligible": True,
            "mode": "local" if local else "cloud",
            "auto_prompt": (
                status not in {"ready", "already_onboarded_local", "paused"}
                and not row.get("dismissed")
                and (row.get("snoozed_until") or 0) <= now
            ),
            "status": status,
            "push_time": slot,
            "permissions": permission_manifest(),
            "links": console_links(row.get("app_id")),
            "ws_connected": connected,
            "dm_verified": bool(row.get("dm_verified_at")),
            "card_verified": bool(row.get("card_verified_at")),
            "welcome_sent": bool(row.get("welcome_message_id")),
            "welcome_uncertain": bool(
                row.get("welcome_claimed_at") and not row.get("welcome_message_id")
            ),
        }

    async def reminder(self, actor: PilotIdentity, mode: str) -> dict[str, Any]:
        self._require_slot(actor)
        async with self._binding_lock:
            row = self._provision(actor)
            if mode in {"pause", "resume"}:
                self.repos.proactive_onboarding_repo.set_paused(
                    row["user_id"],
                    pause=mode == "pause",
                    legacy=(
                        actor.authority == LOCAL_AUTHORITY
                        and not row["app_id"]
                        and (
                            mode == "resume"
                            or existing_private_hub(self.repos, row["user_id"]) is not None
                        )
                    ),
                )
            self.repos.proactive_onboarding_repo.set_reminder(
                row["user_id"],
                until=int(time.time()) + 86400 if mode == "snooze" else None,
                dismissed=mode == "dismiss",
            )
        return self.status(actor)

    async def _probe_credentials(self, app_id: str, app_secret: str) -> None:
        # Mint a token to validate credentials before reserving the app. This
        # check cannot prove what the developer console has published.
        try:
            async with httpx.AsyncClient(
                timeout=8, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.post(
                    "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": app_id, "app_secret": app_secret},
                )
                response.raise_for_status()
                result = response.json()
                if result.get("code") == 0 and result.get("tenant_access_token"):
                    return
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        raise OctopError.localized(ErrorCode.CHANNEL_INVALID_CREDENTIALS)

    async def bind(self, actor: PilotIdentity, app_id: str, app_secret: str) -> dict[str, Any]:
        slot = self._require_slot(actor)
        shared = self.config.shared_feishu_meetings
        if (
            not _APP_ID.fullmatch(app_id)
            or app_id == PUBLIC_MEETING_APP
            or (app_id == EXISTING_PRIVATE_APP and slot != "08:30")
            or (shared and shared.app_id == app_id)
        ):
            raise _forbidden()
        async with self._binding_lock:
            row = self._provision(actor)
            repo = self.repos.proactive_onboarding_repo
            assigned = repo.by_app(app_id)
            if (row["app_id"] not in (None, app_id)) or (
                assigned and assigned["user_id"] != row["user_id"]
            ):
                raise _conflict()
            for channel in self.repos.channel_repo.list_all():
                if (
                    channel.kind == "feishu"
                    and channel.channel_id != row["channel_id"]
                    and isinstance(channel_config := json.loads(channel.config_json or "{}"), dict)
                    and channel_config.get("app_id") == app_id
                ):
                    raise _conflict()
            await self._probe_credentials(app_id, app_secret)
            uid = row["user_id"]
            if not row["app_id"]:
                repo.reserve_binding(
                    uid,
                    app_id=app_id,
                    hub_id=new_ulid(),
                    channel_id=new_ulid(),
                    connector_id=new_ulid(),
                    tenant_key=actor.tenant_key,
                    union_id=actor.union_id,
                )
                row = self._provision(actor)
            await self._ensure_resources(row, app_secret)
        return self.status(actor)

    def _connectors(self) -> ConnectorService:
        return ConnectorService(
            repo=self.repos.connector_repo,
            secret_repo=self.repos.secret_repo,
            settings_repo=self.repos.settings_repo,
            config=self.config,
        )

    async def _ensure_resources(self, row: DbRow, app_secret: str) -> None:
        uid, hub_id, channel_id, connector_id = (
            row["user_id"],
            row["hub_agent_id"],
            row["channel_id"],
            row["connector_id"],
        )
        runtime = self.runtime
        connectors = self._connectors()
        existing = self.repos.connector_repo.get(connector_id)
        if existing is None:
            self.repos.connector_repo.create(
                instance_id=connector_id,
                user_id=uid,
                kind="feishu-cli",
                display_name=tr("proactiveOnboarding.connectorName", "zh"),
                mcp_server_name=f"personal_feishu_{connector_id.lower()}",
            )
        old = connectors.decrypt(connector_id)
        if not old:
            connectors.encrypt_and_store(
                instance_id=connector_id,
                payload={
                    "app_id": row["app_id"],
                    "app_secret": app_secret,
                    "default_as": "bot",
                    "user_auth_scopes": list(PERSONAL_FEISHU_MIN_SCOPES),
                    "user_auth_domains": [],
                },
            )
        elif old.get("app_secret") != app_secret:
            # Never replace credentials mid-flow or silently detach a live grant.
            raise _conflict()
        if self.repos.agent_repo.get(hub_id) is None:
            await runtime.agent_registry.create(
                AgentCreateSpec(
                    agent_id=hub_id,
                    user_id=uid,
                    name=tr("proactiveOnboarding.hubName", "zh"),
                )
            )
        self.repos.proactive_onboarding_repo.channel_bound(uid)
        channel = self.repos.channel_repo.get(channel_id)
        if channel is None or not runtime.gateway.onboarding_connected(channel_id):
            if channel is not None and runtime.gateway.onboarding_connecting(channel_id):
                return
            await runtime.gateway.create_channel(
                ChannelCreateSpec(
                    channel_id=channel_id,
                    agent_id=hub_id,
                    user_id=uid,
                    kind="feishu",
                    name="personal-feishu",
                    config={
                        "app_id": row["app_id"],
                        "credential_ref": connector_id,
                    },
                )
            )

    async def oauth_start(self, actor: PilotIdentity) -> dict[str, Any]:
        self._require_slot(actor)
        async with self._locks.setdefault(actor.subject, asyncio.Lock()):
            row = self._registered(actor)
            now = int(time.time())
            active = self._attempts.get(actor.subject)
            if (
                active
                and active.actor == actor
                and active.task is not None
                and not active.task.done()
            ):
                return active.response()
            if row is None or row["status"] != "events_verified":
                raise OctopError.localized(ErrorCode.FORBIDDEN, status=409)
            connectors = self._connectors()
            try:
                device = await connectors.start_feishu_user_auth_for_instance(
                    row["connector_id"],
                    row["user_id"],
                    domains=[],
                    scopes=list(PERSONAL_FEISHU_MIN_SCOPES),
                )
                url = _authorization_url(device["verification_url"])
                expires = now + min(900, max(1, int(device.get("expires_in") or 600)))
            except (KeyError, ValueError, TypeError, OctopError):
                raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE) from None
            attempt = _Attempt(actor, new_ulid(), expires, url, device.get("user_code"))
            self._attempts[actor.subject] = attempt
            attempt.task = asyncio.create_task(
                self._complete(attempt, row, connectors, device["device_code"]),
                name="proactive-feishu-authorization",
            )
            return attempt.response()

    def oauth_status(self, actor: PilotIdentity, attempt_id: str) -> dict[str, Any]:
        self._require_slot(actor)
        attempt = self._attempts.get(actor.subject)
        if attempt is None or attempt.actor != actor or attempt.id != attempt_id:
            raise OctopError.localized(ErrorCode.NOT_FOUND)
        data = attempt.response()
        row = self._registered(actor)
        if row and row["status"] == "ready":
            data["status"] = "ready"
        return data

    async def _complete(
        self,
        attempt: _Attempt,
        row: DbRow,
        connectors: ConnectorService,
        device_code: str,
    ) -> None:
        connector_id, uid = row["connector_id"], row["user_id"]
        try:
            creds = connectors.decrypt(connector_id)
            await connectors.complete_feishu_user_auth_for_instance(
                connector_id,
                uid,
                device_code=device_code,
                check_search_docs=False,
                timeout_s=max(1, attempt.expires_at - int(time.time())),
            )
            self._require_slot(attempt.actor)
            identity = await asyncio.to_thread(
                verify_personal_user_grant,
                config_dir=connectors.feishu_cli_config_dir(creds["cli_config_key"]),
                app_id=row["app_id"],
                app_secret=creds["app_secret"],
            )
            if (
                identity.get("union_id") != row["union_id"]
                or identity.get("open_id") != row["open_id"]
                or (identity.get("tenant_key") and identity["tenant_key"] != row["tenant_key"])
            ):
                if attempt.actor.authority == LOCAL_AUTHORITY:
                    self.repos.proactive_onboarding_repo.reset_local_dm(row["channel_id"])
                attempt.state = "identity_mismatch"
                return
            digest = await PersonalFeishuCollector(repos=self.repos).collect(
                user_id=uid,
                connector_instance_id=connector_id,
                timezone_name=self.config.default_timezone,
            )
            attempt.sources = {status.source: status.ok for status in digest.source_statuses}
            if not digest.auth_ok or not all(
                attempt.sources.get(s) for s in PERSONAL_FEISHU_SOURCES
            ):
                attempt.state = "sources_unavailable"
                return
            self._require_slot(attempt.actor)
            self._enable_sources(row)
            self.repos.proactive_onboarding_repo.mark_oauth_ready(
                uid,
                str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        (
                            f"{row['authority']}:{row['subject']}:feishu-onboarding:{ONBOARDING_VERSION}"
                        ),
                    )
                ),
                secrets.token_urlsafe(24),
            )
            current = self._registered(attempt.actor)
            if current is not None:
                await self._send_welcome(current)
            attempt.state = "awaiting_confirmation"
        except Exception:
            # CLI stderr and the provider response can contain an authorization code.
            attempt.state = "expired" if int(time.time()) >= attempt.expires_at else "failed"

    def _enable_sources(self, row: DbRow) -> None:
        self.repos.user_brief_repo.upsert_preference(
            user_id=row["user_id"],
            agent_id=row["hub_agent_id"],
            preferences={
                "brief_hub_mode": True,
                "personal_feishu_sources": list(PERSONAL_FEISHU_SOURCES),
                "personal_feishu_connector_id": row["connector_id"],
            },
            daily_brief_enabled=True,
            weekdays_only=True,
            delivery_channel="feishu",
            push_time=row["push_time"],
        )

    async def resume_welcome(self, actor: PilotIdentity) -> dict[str, Any]:
        self._require_slot(actor)
        row = self._registered(actor)
        if row and row["status"] == "oauth_ready":
            try:
                await self._send_welcome(row)
            except Exception:
                raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE) from None
        return self.status(actor)

    async def _send_welcome(self, row: DbRow) -> None:
        if not onboarding_slot(self.config, row["authority"], row["subject"]):
            return
        uid = row["user_id"]
        repo = self.repos.proactive_onboarding_repo
        if not self.runtime.gateway.onboarding_connected(row["channel_id"]):
            return
        user = self.repos.user_repo.get(uid)
        if user is None or user.disabled:
            return
        card = render_onboarding_card(
            locale=user.locale,
            delivery_key=row["welcome_delivery_key"],
            action_id=row["welcome_action"],
        )
        if not repo.claim_welcome(uid, int(time.time())):
            return
        message_id = await self.runtime.gateway.send_onboarding_card(
            row["channel_id"],
            row["open_id"],
            card,
            row["welcome_delivery_key"],
        )
        if message_id:
            repo.mark_welcome_sent(uid, message_id)
        # An uncertain send keeps the durable claim. No second card is sent.

    async def shutdown(self) -> None:
        tasks = [
            a.task for a in self._attempts.values() if a.task is not None and not a.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._attempts.clear()


def confirm_onboarding(
    config: OctopConfig,
    repos: RepoBundle,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Validate a callback that has already passed the Feishu channel dispatcher."""
    invalid = {"status": "rejected"}
    channel_id = str(payload.get("channel_id") or "")
    row = repos.proactive_onboarding_repo.by_channel(channel_id)
    if (
        row is None
        or not onboarding_slot(config, row["authority"], row["subject"])
        or not row["welcome_message_id"]
        or payload.get("open_message_id") != row["welcome_message_id"]
        or payload.get("finding_id") != row["welcome_delivery_key"]
        or payload.get("card_version") != ONBOARDING_VERSION
        or not secrets.compare_digest(str(payload.get("action_id") or ""), row["welcome_action"])
        or payload.get("operator_open_id") != row["open_id"]
        or (payload.get("operator_union_id") and payload["operator_union_id"] != row["union_id"])
        or (
            payload.get("operator_tenant_key")
            and payload["operator_tenant_key"] != row["tenant_key"]
        )
    ):
        return invalid
    user = repos.user_repo.get(row["user_id"])
    if user is None or user.disabled:
        return invalid
    if (
        not repos.proactive_onboarding_repo.confirm_welcome(
            channel_id,
            row["welcome_action"],
            row["welcome_message_id"],
            int(time.time()),
        )
        and row["status"] != "ready"
    ):
        return invalid
    return {
        "status": "accepted",
        "card": {
            "type": "raw",
            "data": render_onboarding_card(locale=user.locale, ready=True),
        },
    }


def onboarding_services(server: OctopServer) -> SharedServices:
    services = server.services
    if services is None:
        raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
    return services


def onboarding_for(server: OctopServer) -> ProactiveOnboarding:
    service = getattr(server, "_proactive_onboarding", None)
    if not isinstance(service, ProactiveOnboarding):
        service = ProactiveOnboarding(server)
        server._proactive_onboarding = service
    return service


def internal_token(config: OctopConfig) -> str:
    if not config.proactive_internal_token_file:
        return ""
    try:
        token = Path(config.proactive_internal_token_file).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""
    return token if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) else ""
