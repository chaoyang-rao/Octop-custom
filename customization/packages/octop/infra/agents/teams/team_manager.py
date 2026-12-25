"""Team room: dispatch members, relay live chunks, project history.

A team host is a wrapped expert. Members stay regular experts and are
reached with ``ask_agent``. This class owns the room side of that call:

- member tokens stay off the room wall while the host turn is still streaming
- a member tool approval pauses that job until the user answers; it is not
  a finished member turn
- history for the team page is a ``thread_messages`` row (not the host checkpoint)
- the member page uses the member's own thread / checkpoint
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import fields
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, messages_from_dict
from octop_harness.messages import extract_call_response
from octop_harness.teams.inbox import InboxMessage
from octop_harness.teams.processor import ReplyEvent
from octop_harness.teams.util import (
    PeerCall,
    PeerSession,
    build_one_shot_request,
    derive_peer_thread_id,
)

from octop.i18n import tr
from octop.i18n.domains.stream import format_stream_error
from octop.infra.agents.teams.dialogue import (
    DEFERRED_KEY,
    QUESTION_KEY,
    ROUND_KEY,
    TeamReports,
    member_summary,
    pending_members,
    private_host_execution,
    public_host_message,
)
from octop.infra.agents.teams.primary import request_user_id
from octop.infra.agents.teams.service import _user_may_use_member, is_team_agent
from octop.infra.agents.threads.artifact import artifact_path_allowed, extract_artifact_paths
from octop.infra.db.repos.agents import AgentRow
from octop.infra.errors import OctopError
from octop.infra.gateway.media.tool_media import tool_name_base
from octop.infra.history.external import append_external_messages
from octop.infra.history.projection import (
    message_inputs,
)
from octop.infra.history.service import HistoryArchive
from octop.infra.tasks.handoff import brief, dumps, excerpt, report
from octop.infra.utils.locale import DEFAULT_LOCALE, resolve_user_locale
from octop.infra.utils.turn_failure import log_failed_tool_results
from octop.infra.utils.ulid import new_ulid

# Matches dashboard FILE_TOOL_NAMES — drives the "edited N files" history card.
_EDIT_CARD_TOOL_BASES = frozenset(
    {
        "write_file",
        "edit_file",
        "send_file",
        "send_file_to_user",
    }
)

# Bound tool-result bodies on execution-page projections.
_HISTORY_TOOL_RESULT_MAX_CHARS = 4000
_HISTORY_TOOL_RESULT_SUFFIX = "…"
# Member answer excerpt injected into the host wrap-up wake-up prompt.
_FOLLOWUP_RESULT_MAX_CHARS = 2400

if TYPE_CHECKING:
    from octop.infra.agents.manager import AgentManager
    from octop.infra.db.repos.sessions import SessionRow
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.gateway.threads import ThreadRegistry

logger = logging.getLogger(__name__)

_ROOM_HISTORY_LIMIT = 40
_HOST_IDLE_POLL_SEC = 0.05
_HOST_IDLE_WAIT_SEC = 45.0
_MEMBER_HITL_WAIT_SEC = 30 * 60
_RELAY_CHUNK_TYPES = frozenset(
    {"token", "reasoning", "tool_call_chunk", "tool_result", "error", "attachment"}
)


def _is_decision_custom(chunk: dict[str, Any]) -> bool:
    data = chunk.get("data")
    return isinstance(data, dict) and data.get("kind") == "decision"


_STREAM_SPEAKER_TYPES = frozenset(
    {
        "token",
        "reasoning",
        "tool_call_chunk",
        "tool_result",
        "error",
        "attachment",
        "slash_action",
        "hitl_required",
        "done",
        "custom",
    }
)


def host_system_prompt(row: Any, user_repo: Any) -> str:
    """Runtime host briefing, appended to any custom ``system_prompt``."""
    uid = getattr(row, "user_id", None)
    locale = (
        resolve_user_locale(user_repo=user_repo, user_id=uid)
        if isinstance(uid, int) and uid > 0
        else DEFAULT_LOCALE
    )
    briefing = (
        tr("teams.host_briefing", locale) + "\n\n" + tr("teams.discussion_host_briefing", locale)
    )
    custom = str(getattr(row, "system_prompt", None) or "").strip()
    return f"{custom}\n\n{briefing}".strip() if custom else briefing


async def subscribe_with_member_catchup(
    gateway: Any,
    room_thread_id: str,
    *,
    subscribe: Callable[[], None],
    send: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    """Attach a room subscriber and replay an in-progress member answer."""
    processor = getattr(gateway, "_processor", None)
    teams = getattr(processor, "teams", None)
    deliver = getattr(teams, "deliver_live_member_catchup", None)
    if not callable(deliver):
        subscribe()
        return
    await deliver(room_thread_id, subscribe=subscribe, send=send)


class TeamManager:
    """Octop-side team room. Harness still owns ``ask_agent`` / inbox."""

    def __init__(
        self,
        *,
        agent_manager: AgentManager,
        thread_registry: ThreadRegistry,
        user_repo: UserRepo,
        thread_message_repo: Any | None = None,
        usage_repo: Any | None = None,
        gateway: Any | None = None,
        hitl_coordinator: Any | None = None,
    ) -> None:
        self._agent_manager = agent_manager
        self._thread_registry = thread_registry
        self._user_repo = user_repo
        self._thread_message_repo = thread_message_repo
        self._gateway = gateway
        self._hitl = hitl_coordinator
        self._hitl_waiters: dict[str, asyncio.Future[list[dict[str, Any]]]] = {}
        self._peer_prompts: dict[tuple[str, str], tuple[str, str]] = {}
        self._peer_calls: dict[tuple[str, str, str | None], PeerCall] = {}
        self._reports = TeamReports()
        self._usage_repo = usage_repo
        self._live_host_replies: set[str] = set()
        # Room text a member has already pushed and not yet persisted.
        # A refresh mid-answer has no history row; the new subscriber gets this.
        self._live_member_text: dict[str, dict[str, str]] = {}
        self._member_wall_lock = asyncio.Lock()
        self._live_member_speakers: dict[str, dict[str, str]] = {}

    def replace_thread_message_repo(self, repo: Any) -> None:
        self._thread_message_repo = repo

    async def relay_task_chunk(
        self, chunk: dict[str, Any], *, room_thread_id: str, speaker_id: str
    ) -> None:
        """Use the same member wall for an owned durable Task execution."""
        group = self._agent_manager.get_row(self._room_agent_id(room_thread_id))
        if is_team_agent(group) and chunk.get("type") not in {"hitl_required", "attachment"}:
            return
        await self._push_room_frame(chunk, room_thread_id, speaker_id)

    async def finish_task_wall(self, room_thread_id: str, speaker_id: str) -> None:
        await self._clear_live_member(room_thread_id, speaker_id)

    # -- ask_agent session (member page) -------------------------------------

    @staticmethod
    def _saved_peer_source_key(call: PeerCall, source: Any) -> str | None:
        """Recover only the original caller's own thread, never its latest binding."""
        uid = _octop_user_id(call.user_id)
        if (
            uid is None
            or source is None
            or source.agent_id != call.from_agent_id
            or source.user_id != uid
        ):
            return None
        return str(source.session_key or "").strip() or None

    async def prepare_peer_session(self, call: PeerCall) -> PeerSession | None:
        """Open the member thread and stash the host's rewritten assignment."""
        source_id = call.source_thread_id
        uid = _octop_user_id(call.user_id)
        source = (
            await asyncio.to_thread(self._thread_registry.get_thread, source_id)
            if source_id
            else None
        )
        line_for = getattr(self._agent_manager, "task_peer_line", None)
        line = await asyncio.to_thread(line_for, call) if callable(line_for) else ""
        if not isinstance(line, str):
            line = ""
        latest_user = getattr(self._thread_message_repo, "latest_user_message_id", None)
        if not line and source_id and callable(latest_user):
            latest = await asyncio.to_thread(latest_user, source_id)
            if isinstance(latest, str) and latest:
                line = "turn:" + latest
        legacy_project = ""
        if source_id and source is not None and not source.project_path and not line:
            legacy = await asyncio.to_thread(
                self._thread_registry.get_thread, derive_peer_thread_id(source_id, call.to_agent_id)
            )
            if legacy is not None:
                legacy_project = legacy.project_path or ""
        if (
            source_id
            and source is not None
            and source.user_id == uid
            and (source.project_path or line or legacy_project)
        ):
            scope = dumps([source.project_path or "", line])
            source_id += "~ctx-" + hashlib.sha256(scope.encode()).hexdigest()[:16]
        thread_id = derive_peer_thread_id(source_id, call.to_agent_id) if source_id else None
        session_key = None
        group = self._is_group_dispatch(call)
        extra = self._member_runtime(call)
        if not group:
            runtime = _peer_runtime_config()
            root_id = str(
                runtime.get("octop_team_thread_id") or runtime.get("tool_concurrency_group") or ""
            )
            root = (
                await asyncio.to_thread(self._thread_registry.get_thread, root_id)
                if root_id
                else None
            )
            host = self._agent_manager.get_row(root.agent_id) if root is not None else None
            if root is not None and root.user_id == uid and is_team_agent(host):
                members = await asyncio.to_thread(
                    self._agent_manager.teams.visible_member_ids, root.agent_id
                )
                if call.from_agent_id in members and call.to_agent_id in members:
                    extra = {
                        **(extra or {}),
                        "background_recovery": True,
                        "tool_concurrency_group": str(
                            runtime.get("tool_concurrency_group") or root_id
                        ),
                    }
                    sentence = tr(
                        "teams.public_member_ask",
                        self._locale_for(uid),
                        name=self._display_name(call.to_agent_id),
                    )
                    await self._persist_room_assistant(root_id, call.from_agent_id, sentence)
                    await self._push_room_to_channels(root_id, call.from_agent_id, sentence)
                    await self._push_room_snapshot(root_id, call.from_agent_id, sentence)
        question = ""
        dispatch_message = None
        if group:
            question = await self._assignment_text(call)
            question = brief(
                question, source={"agent_id": call.to_agent_id, "thread_id": thread_id}
            )
            dispatch_message = await self._dispatch_message(call, uid)
            if thread_id:
                self._peer_calls[(call.to_agent_id, thread_id, call.job_id)] = call
            if thread_id and (question or dispatch_message):
                self.stash_peer_prompt(
                    call.to_agent_id,
                    thread_id,
                    question=question or str(dispatch_message or ""),
                    dispatch=dispatch_message or question,
                )
        # Expert-to-expert sync ask_agent also uses peer:{room} so it does not
        # reuse the callee's 1:1 DM. Existing DM peer history will not follow.
        source_key = (call.source_session_key or "").strip() or self._saved_peer_source_key(
            call, source
        )
        if source_key:
            if call.source_thread_id:
                session_key = self._thread_registry.peer_room_session_key(
                    source_key,
                    call.to_agent_id,
                    room_thread_id=source_id or call.source_thread_id,
                    group=group,
                )
            else:
                session_key = self._thread_registry.peer_session_key(source_key, call.to_agent_id)
        self._track_job(call, begin=True)
        if thread_id and session_key and uid is not None:
            previous_thread = await asyncio.to_thread(self._thread_registry.get_thread, thread_id)
            parts = session_key.split(":", 3)
            channel_type = parts[1] if len(parts) >= 2 else "dashboard"
            self._thread_registry.ensure_thread(
                thread_id=thread_id,
                agent_id=call.to_agent_id,
                user_id=uid,
                channel_type=channel_type,
                session_key=session_key,
            )
            if previous_thread is None and call.source_thread_id:
                await asyncio.to_thread(
                    self._thread_registry.inherit_project_from,
                    source_id=call.source_thread_id,
                    target_id=thread_id,
                    user_id=uid,
                    agent_id=call.to_agent_id,
                )
            self._title_member_thread(call, thread_id, uid)
            if group:
                self._seed_member_user_question(
                    thread_id,
                    str(call.message or "") or question,
                    turn_id=getattr(call, "job_id", None),
                )
            record_task_peer = getattr(self._agent_manager, "record_task_peer", None)
            if callable(record_task_peer):
                try:
                    recording_result = record_task_peer(call, thread_id)
                    if inspect.isawaitable(recording_result):
                        await recording_result
                except (OctopError, PermissionError, ValueError, RuntimeError, OSError):
                    logger.warning("Task peer history registration deferred", exc_info=True)
        if call.job_id:
            harness = getattr(self._agent_manager, "harness_manager", None)
            inbox = getattr(getattr(harness, "team", None), "inbox", None)
            job = inbox.get(call.job_id) if inbox is not None else None
            if job is not None:
                job.metadata["octop_peer_thread_id"] = thread_id
                if isinstance(getattr(job, "metadata", None), dict):
                    await self._save_report(job, None, "pending")
        extra = await self._peer_runtime_defaults(call, thread_id, extra)
        if extra is not None and line.startswith("scope:"):
            extra["tool_concurrency_group"] = line
        return _make_peer_session(
            thread_id=thread_id,
            session_key=session_key,
            configurable=extra,
            message=question or dispatch_message,
        )

    async def _save_report(self, msg: Any, result: str | None, state: str) -> None:
        ledger = getattr(getattr(self._agent_manager, "_repos", None), "activity_repo", None)
        run = (getattr(msg, "metadata", None) or {}).get(ROUND_KEY)
        if not ledger or not run or not str(msg.user_id).isdigit():
            return
        try:
            await asyncio.to_thread(
                ledger.report,
                run,
                int(msg.user_id),
                msg.source_thread_id,
                msg.id,
                msg.target_agent_id,
                msg.message or "",
                result or "",
                state,
                str(msg.metadata.get("octop_peer_thread_id") or ""),
            )
        except Exception:
            logger.warning("Unable to retain team handoff")

    async def _peer_runtime_defaults(
        self, call: PeerCall, thread_id: str | None, extra: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Keep the callee's tools and reasoning, never the caller's selections."""
        uid = _octop_user_id(call.user_id)
        if uid is None:
            return extra
        cfg = dict(extra or {})
        await self._prepare_member_mcp(call.to_agent_id, uid, cfg)
        try:
            overrides = await asyncio.to_thread(
                self._agent_manager.reasoning_for_invocation,
                call.to_agent_id,
                thread_id or "",
                uid,
            )
        except (OctopError, PermissionError):
            cfg["octop_peer_connector_error"] = {"code": "denied"}
        else:
            if overrides:
                cfg["octop_reasoning_overrides"] = overrides
        return cfg or None

    async def _prepare_member_mcp(self, agent_id: str, uid: int, cfg: dict[str, Any]) -> None:
        cfg.pop("mcp_use_default", None)
        names = await asyncio.to_thread(self._agent_manager.default_mcp_servers, agent_id)
        if names:
            try:
                names = await asyncio.to_thread(
                    self._agent_manager.validate_mcp_servers, uid, names
                )
                failed = await self._agent_manager.prepare_chat_mcp(
                    agent_id, names, connector_user_id=uid
                )
            except (OctopError, PermissionError, ValueError):
                cfg["mcp_servers"] = []
                cfg["octop_peer_connector_error"] = {"code": "denied"}
            else:
                cfg["mcp_servers"] = list(names)
                if failed:
                    cfg["octop_peer_connector_error"] = {
                        "code": "load",
                        "servers": ", ".join(failed),
                    }
            cfg["octop_peer_resources"] = True

    async def _prepare_member_request(self, agent_id: str, request: Any) -> None:
        """Cover direct sync calls and reuse the already prepared PeerSession."""
        payload = _chat_request_payload(request, agent_id)
        cfg = dict(payload.get("configurable") or {})
        uid = _octop_user_id(payload.get("user") or "")
        if uid is None:
            return
        if not cfg.get("octop_peer_resources") or "mcp_servers" not in cfg:
            cfg["mcp_servers"] = []
            await self._prepare_member_mcp(agent_id, uid, cfg)
            cfg["octop_peer_resources"] = True
        if isinstance(request, dict):
            request.update(configurable=cfg, mcp_servers=cfg["mcp_servers"], mcp_use_default=False)
        else:
            request.configurable = cfg
            request.mcp_servers = cfg["mcp_servers"]
            request.mcp_use_default = False

    async def record_peer_turn(
        self,
        call: PeerCall,
        thread_id: str,
        result: dict[str, Any],
    ) -> None:
        """Write the callee page, then copy the final answer onto the room if async."""
        # The harness reports its delivered (compacted) message to the hook.
        # Restore the original call for archive data and job identity matching.
        call = self._peer_calls.pop((call.to_agent_id, thread_id, call.job_id), call)
        try:
            if not thread_id:
                return
            self._touch_thread(thread_id, call.message)
            if self._thread_message_repo is None:
                return
            messages = result.get("messages")
            msg_list = messages if isinstance(messages, list) else []
            if (
                self._usage_repo is not None
                and not call.job_id
                and not result.get("team_live_streamed")
            ):
                from octop.infra.gateway.process.usage_record import (
                    record_turn_usage,
                    turn_usage_from_messages,
                )

                uid = _octop_user_id(call.user_id)
                usage = turn_usage_from_messages(msg_list)
                if uid and usage:
                    await asyncio.to_thread(
                        record_turn_usage,
                        self._usage_repo,
                        agent_id=call.to_agent_id,
                        user_id=uid,
                        thread_id=call.source_thread_id or thread_id,
                        usage=usage,
                        source="team",
                    )
            edited = _edited_files_from_messages(msg_list)
            visible = _peer_turn_messages(msg_list)
            visible = [msg for msg in visible if _message_role(msg) not in {"human", "user"}]
            visible, _ = _apply_edited_files_stamp(visible, edited)
            prompt = await self._assignment_text(call)
            if prompt:
                visible = [
                    HumanMessage(
                        content=prompt,
                        id=_peer_user_message_id(thread_id, getattr(call, "job_id", None)),
                        additional_kwargs={"octop_peer_question": str(call.message or "")},
                    ),
                    *visible,
                ]
            if not visible:
                return
            try:
                self._ensure_projection(thread_id)
                self._thread_message_repo.append_if_ready(
                    thread_id,
                    message_inputs(
                        _history_projection_messages(visible),
                        dedupe_missing_ids=True,
                    ),
                )
            except Exception:
                logger.warning(
                    "failed to append peer history projection for thread=%s",
                    thread_id,
                    exc_info=True,
                )
                if not call.source_thread_id:
                    return
                source = await asyncio.to_thread(
                    self._thread_registry.get_thread, call.source_thread_id
                )
                if not self._saved_peer_source_key(call, source):
                    return
            await self.fan_in_peer_turn(
                call,
                messages if isinstance(messages, list) else [],
                live_streamed=bool(result.get("team_live_streamed")),
                execution_thread_id=thread_id,
            )
        finally:
            self._track_job(call, begin=False)
            finish_task_peer = getattr(self._agent_manager, "finish_task_peer", None)
            if callable(finish_task_peer):
                result = finish_task_peer(call)
                if inspect.isawaitable(result):
                    await result

    def compose_followup(
        self,
        msg: InboxMessage,
        *,
        result_text: str | None,
        error_text: str | None,
    ) -> str:
        child_name = self._display_name(msg.target_agent_id)
        locale = self._locale_for(_octop_user_id(msg.user_id))
        reports = msg.metadata.get("octop_team_private_reports")
        if isinstance(reports, list):
            allowance = min(2400, max(320, 18000 // max(1, len(reports))))
            packet = [
                {
                    **item,
                    "task": excerpt(str(item.get("task") or ""), 1200),
                    "result": report(str(item.get("result") or ""), limit=allowance),
                    "error": excerpt(str(item["error"]), 512) if item.get("error") else None,
                }
                for item in reports
            ]
            return tr(
                "teams.followup_batch",
                locale,
                reports=dumps(
                    {
                        "question": getattr(msg, "original_user_prompt", None) or "",
                        "members": packet,
                    }
                ),
            )
        if error_text:
            return tr(
                "teams.followup_failed",
                locale,
                name=child_name,
                task=excerpt(msg.message, 1200),
                error=excerpt(error_text, 1200),
            )
        # Member answers live on the room wall / peer checkpoint, not the host
        # graph — inject a truncated excerpt so wrap-up can follow their advice.
        result = dumps(
            {
                "report": report(result_text or "", limit=_FOLLOWUP_RESULT_MAX_CHARS),
                "source": {
                    "agent_id": msg.target_agent_id,
                    "thread_id": msg.metadata.get("octop_peer_thread_id"),
                    "job_id": msg.id,
                },
            }
        )
        notice = tr(
            "teams.followup_done",
            locale,
            name=child_name,
            task=excerpt(msg.message, 1200),
            result=result,
        )
        harness = getattr(self._agent_manager, "harness_manager", None)
        inbox = getattr(getattr(harness, "team", None), "inbox", None)
        if inbox is not None:
            pending = [
                self._display_name(job.target_agent_id)
                for job in inbox.list(source=msg.source_agent_id)
                if str(job.user_id) == str(msg.user_id)
                and job.source_thread_id == msg.source_thread_id
                and job.id != msg.id
                and job.status in {"pending", "queued", "running"}
            ]
            if pending:
                notice += "\n\n" + tr(
                    "teams.pending_discussion",
                    locale,
                    members=", ".join(name[:80] for name in pending[:20]),
                    count=len(pending),
                )
        return notice

    async def on_reply(self, event: ReplyEvent) -> None:
        for key in [key for key in self._peer_calls if key[2] == event.inbox_id]:
            self._peer_calls.pop(key, None)
        self._end_job_from_reply(event)
        if event.metadata.get(DEFERRED_KEY) or getattr(event, "status", "") == "cancelled":
            return
        room = str(event.source_thread_id or "").strip()
        if event.metadata.get("octop_team_host_published"):
            if room and event.reply_text:
                await self._push_room_to_channels(
                    room, event.source_agent_id, event.reply_text, wrapup=True
                )
                self._take_live_host_reply(room)
                self._thread_registry.touch_last_active(room)
            return
        speaker = event.source_agent_id
        text = (
            event.error_text or "Background task did not complete."
            if event.status != "done"
            else (event.reply_text or "(empty)")
        )
        failed = event.status == "failed"
        if event.metadata.get("octop_team_host_failed"):
            text = tr(
                "teams.public_summary_failed", self._locale_for(_octop_user_id(event.user_id))
            )
        elif failed:
            text = format_stream_error(text, self._locale_for(_octop_user_id(event.user_id)))
        if room:
            await self._push_room_to_channels(room, speaker, text, wrapup=True)
        live_ws = self._take_live_host_reply(room) and event.status == "done"
        if live_ws:
            if room:
                self._thread_registry.touch_last_active(room)
            return
        session_key = event.metadata.get("session_key")
        session = (
            self._thread_registry.get_session(session_key.strip())
            if isinstance(session_key, str) and session_key.strip()
            else None
        )
        if session is not None and not self._thread_registry.is_im_session(session):
            await self._deliver_text(
                session,
                str(session.session_key),
                text,
                speaker_id=speaker,
                **({"error": True} if failed else {}),
            )
            return
        if session is not None:
            return
        if room:
            await self._publish_room_text(
                room, speaker, text, **({"error": True} if failed else {})
            )
            self._thread_registry.touch_last_active(room)
            return
        logger.warning("team reply %s: no room to publish", event.inbox_id)

    # -- live room + member page ---------------------------------------------

    async def stream_peer_to_room(
        self,
        request: Any,
        *,
        room_thread_id: str,
        speaker_id: str,
        extra_stamp: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one peer turn and fan tokens to the member page and, once the host is idle, the room.

        The host draft is a single token accumulator. Starting the member model
        while that turn is still streaming splices the two speakers together, so
        a member waits until the host turn is idle. If the wait expires, member
        frames still reach the member thread immediately and stay off the room
        wall until the host goes idle.

        A ``hitl_required`` pause does not finish the job. The room shows the
        approval card and this call blocks until the user answers, then resumes
        the member graph. Inbox fan-in and the host wrap-up run only after the
        member turn actually ends.
        """
        payload = _chat_request_payload(request, speaker_id)
        member_tid = str(payload.get("thread_id") or "").strip()
        from octop.infra.gateway.process.usage_record import UsageTracker, record_turn_usage

        tracker = UsageTracker()
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        relayed_visible = False
        saw_tool_call = False
        decision_payload: dict[str, Any] | None = None
        emitted_tool_error_ids: set[str] = set()
        hold_room = self._defer_member_wall(speaker_id, member_tid, room_thread_id)
        group_room = is_team_agent(self._agent_manager.get_row(self._room_agent_id(room_thread_id)))
        private_execution = (hold_room and group_room) or bool(
            extra_stamp and extra_stamp.get("team_wrapup")
        )
        host_id = self._room_agent_id(room_thread_id) if hold_room else ""
        room_open = True
        if hold_room and self._host_turn_busy(host_id, room_thread_id):
            room_open = await self._wait_host_dispatch_idle(host_id, room_thread_id)
        if hold_room and group_room:
            locale = self._locale_for(request_user_id(payload))
            greeting = tr("teams.public_member_started", locale)
            await self._persist_room_assistant(room_thread_id, speaker_id, greeting)
            await self._push_room_to_channels(room_thread_id, speaker_id, greeting)
            await self._push_room_snapshot(room_thread_id, speaker_id, greeting)
        buffered: list[dict[str, Any]] = []
        resume_pending: str | None = None

        def note_visible(chunk: dict[str, Any]) -> None:
            nonlocal relayed_visible
            kind = str(chunk.get("type") or "")
            if kind in {"token", "reasoning", "attachment"} and self._thread_is_watched(
                room_thread_id
            ):
                relayed_visible = True

        async def release_held_room() -> None:
            nonlocal room_open
            if hold_room and not room_open and self._host_turn_busy(host_id, room_thread_id):
                opened = await self._wait_host_dispatch_idle(host_id, room_thread_id)
                if not opened and self._host_turn_busy(host_id, room_thread_id):
                    logger.warning(
                        "member wall released while host still streaming host=%s room=%s",
                        host_id,
                        room_thread_id,
                    )
            if buffered:
                frames = list(buffered)
                buffered.clear()
                for frame in frames:
                    await self._push_room_frame(frame, room_thread_id, speaker_id)
                    note_visible(frame)
                    if str(frame.get("type") or "") == "hitl_required":
                        await self._announce_member_hitl(frame, room_thread_id, speaker_id)
            room_open = True

        async def emit(chunk: dict[str, Any]) -> None:
            if private_execution:
                # Full execution remains on the member's own page. Only real
                # approvals need to interrupt the public room immediately.
                await self._relay_chunk(
                    chunk,
                    room_thread_id=room_thread_id,
                    member_thread_id=member_tid,
                    speaker_id=speaker_id,
                    include_room=False,
                )
                if str(chunk.get("type") or "") == "attachment":
                    await self._push_room_frame(chunk, room_thread_id, speaker_id)
                if str(chunk.get("type") or "") == "hitl_required":
                    await self._push_room_frame(chunk, room_thread_id, speaker_id)
                    await self._announce_member_hitl(chunk, room_thread_id, speaker_id)
                return
            if hold_room and not room_open and self._host_turn_busy(host_id, room_thread_id):
                await self._relay_chunk(
                    chunk,
                    room_thread_id=room_thread_id,
                    member_thread_id=member_tid,
                    speaker_id=speaker_id,
                    include_room=False,
                )
                buffered.append(chunk)
                return
            await release_held_room()
            await self._relay_chunk(
                chunk,
                room_thread_id=room_thread_id,
                member_thread_id=member_tid,
                speaker_id=speaker_id,
            )
            note_visible(chunk)
            if str(chunk.get("type") or "") == "hitl_required":
                await self._announce_member_hitl(chunk, room_thread_id, speaker_id)

        try:
            agen = self._agent_manager.stream(speaker_id, payload)
            while True:
                pause: dict[str, Any] | None = None
                async for chunk in agen:
                    if not isinstance(chunk, dict):
                        continue
                    tracker.observe(chunk)
                    kind = str(chunk.get("type") or "")
                    if kind == "tool_call_chunk":
                        saw_tool_call = True
                    elif kind == "tool_result":
                        log_failed_tool_results(
                            chunk,
                            agent_id=speaker_id,
                            thread_id=member_tid or room_thread_id,
                            seen=emitted_tool_error_ids,
                            live=saw_tool_call,
                        )
                    if kind == "token":
                        piece = str(chunk.get("content") or "")
                        if piece:
                            text_parts.append(piece)
                    elif kind == "reasoning":
                        piece = str(chunk.get("content") or "")
                        if piece:
                            reasoning_parts.append(piece)
                    if kind == "hitl_required":
                        pause = chunk
                        resume_pending = None
                        break
                    # Host wrap-up runs the decision model. Member streams stay
                    # off the room wall, including their custom events.
                    decision_custom = (
                        kind == "custom" and _is_decision_custom(chunk) and not hold_room
                    )
                    if decision_custom:
                        data = chunk.get("data")
                        if isinstance(data, dict):
                            decision_payload = dict(data)
                    if kind in _RELAY_CHUNK_TYPES or decision_custom:
                        relay = chunk
                        if extra_stamp and (kind in {"token", "reasoning"} or decision_custom):
                            relay = {**chunk, **extra_stamp}
                        await emit(relay)
                if pause is None:
                    resume_pending = None
                    break
                relay, pending_id = await self._open_member_hitl(
                    pause,
                    speaker_id=speaker_id,
                    member_thread_id=member_tid,
                    room_thread_id=room_thread_id,
                    payload=payload,
                )
                decisions: list[dict[str, Any]] = []
                answered = False
                try:
                    await emit(relay)
                    await release_held_room()
                    decisions = await self._wait_member_hitl(pending_id)
                    answered = True
                finally:
                    if not answered:
                        fut = self._hitl_waiters.pop(pending_id, None)
                        if fut is not None and not fut.done():
                            fut.cancel()
                        self._expire_hitl(pending_id)
                resume_pending = pending_id
                agen = self._agent_manager.resume_hitl(speaker_id, member_tid, decisions)
        except Exception:
            if resume_pending:
                self._expire_hitl(resume_pending)
            logger.warning(
                "team peer stream failed speaker=%s room=%s",
                speaker_id,
                room_thread_id,
                exc_info=True,
            )
            raise
        finally:
            try:
                await release_held_room()
                done: dict[str, Any] = {"type": "done"}
                if extra_stamp:
                    done = {**done, **extra_stamp}
                await self._relay_chunk(
                    done,
                    room_thread_id=room_thread_id,
                    member_thread_id=member_tid,
                    speaker_id=speaker_id,
                    include_room=not private_execution,
                )
            finally:
                await self._clear_live_member(room_thread_id, speaker_id)
                uid = request_user_id(payload)
                if self._usage_repo is not None and tracker.usage and uid:
                    await asyncio.to_thread(
                        record_turn_usage,
                        self._usage_repo,
                        agent_id=speaker_id,
                        user_id=uid,
                        thread_id=room_thread_id or member_tid,
                        usage=tracker.usage,
                        source="team_summary" if extra_stamp else "team",
                    )
        stream_text = "".join(text_parts).strip()
        return {
            "messages": await self._peer_result_messages(
                speaker_id,
                member_tid,
                text_parts,
                reasoning_parts,
            ),
            "team_live_streamed": relayed_visible,
            "stream_text": stream_text,
            "decision": decision_payload,
        }

    def _defer_member_wall(self, speaker_id: str, member_tid: str, room_thread_id: str) -> bool:
        """Member speech waits for the host. The host wrap-up is already the room voice."""
        if not room_thread_id or not speaker_id:
            return False
        if member_tid and member_tid == room_thread_id:
            return False
        return not is_team_agent(self._agent_manager.get_row(speaker_id))

    def _room_agent_id(self, room_thread_id: str) -> str:
        getter = getattr(self._thread_registry, "get_thread", None)
        if not callable(getter) or not room_thread_id:
            return ""
        row = getter(room_thread_id)
        return str(getattr(row, "agent_id", "") or "")

    def _host_turn_busy(self, host_id: str, room_thread_id: str) -> bool:
        hub = getattr(self._gateway, "ws_hub", None) if self._gateway is not None else None
        check_turn = getattr(hub, "is_turn_active", None)
        check_host = getattr(self._agent_manager, "is_agent_active", None)
        turn_active = check_turn(room_thread_id) is True if callable(check_turn) else False
        host_busy = bool(host_id) and check_host(host_id) is True if callable(check_host) else False
        return turn_active or host_busy

    async def _wait_host_dispatch_idle(self, host_id: str, room_thread_id: str) -> bool:
        """Wait until the host turn is idle.

        Returns False when the wait expires and the host is still streaming.
        """
        deadline = asyncio.get_running_loop().time() + _HOST_IDLE_WAIT_SEC
        while True:
            if not self._host_turn_busy(host_id, room_thread_id):
                return True
            if asyncio.get_running_loop().time() >= deadline:
                logger.warning(
                    "team room waited %.0fs for host idle host=%s room=%s",
                    _HOST_IDLE_WAIT_SEC,
                    host_id,
                    room_thread_id,
                )
                return False
            await asyncio.sleep(_HOST_IDLE_POLL_SEC)

    async def stream_host_followup_to_room(
        self,
        request: Any,
        *,
        room_thread_id: str,
        speaker_id: str,
    ) -> dict[str, Any]:
        """Stream the host wrap-up onto the team page (inbox wakeup)."""
        await self._wait_host_dispatch_idle(speaker_id, room_thread_id)
        payload = _chat_request_payload(request, speaker_id)
        payload["thread_id"] = room_thread_id
        with private_host_execution():
            result = await self.stream_peer_to_room(
                payload,
                room_thread_id=room_thread_id,
                speaker_id=speaker_id,
                extra_stamp={"team_wrapup": True},
            )
        text = str(result.get("stream_text") or "").strip()
        if not text:
            for msg in reversed(result.get("messages") or []):
                text = _assistant_text(msg)
                if text:
                    break
        configurable = dict(payload.get("configurable") or {})
        harness = getattr(self._agent_manager, "harness_manager", None)
        inbox = getattr(getattr(harness, "team", None), "inbox", None)
        room = SimpleNamespace(
            team_id=speaker_id,
            thread_id=room_thread_id,
            user_id=request_user_id(payload),
        )
        room.primary_id = self._primary_speaker_id(speaker_id)
        public = public_host_message(
            list(result.get("messages") or []),
            room=room,
            inbox=inbox,
            config=configurable,
            locale=self._locale_for(room.user_id),
            fallback=text,
        )
        text = str(public.content) if public else ""
        if public is not None:
            public.additional_kwargs["team_wrapup"] = True
            await self._persist_room_messages(room_thread_id, [public])
        live = bool(result.get("team_live_streamed"))
        # Some models finish wrap-up in checkpoint/values only — no token
        # frames. Push the final text so the open room still sees it.
        if text and not live:
            await self._push_room_snapshot(
                room_thread_id,
                speaker_id,
                text,
                wrapup=True,
            )
            live = self._thread_is_watched(room_thread_id)
        # ``on_reply`` fires after this method even when nobody watches the
        # room. Mark the reply handled once it has been persisted, otherwise
        # the fallback path appends the same wrap-up a second time.
        if room_thread_id and text:
            self._live_host_replies.add(room_thread_id)
        return {
            **result,
            "messages": [AIMessage(content=text)] if text else [],
            "stream_text": text,
            "team_live_streamed": live,
        }

    async def fan_in_peer_turn(
        self,
        call: PeerCall,
        visible: list[Any],
        *,
        live_streamed: bool = False,
        execution_thread_id: str = "",
    ) -> None:
        """Publish a member answer to the room; execution details belong to the member page."""
        if not self._is_group_dispatch(call):
            return
        speaker = call.to_agent_id
        stamped = [_with_speaker(msg, speaker) for msg in _room_peer_messages(visible)]
        if not stamped:
            return
        edited = _edited_files_from_messages(stamped)
        stamped, final = _apply_edited_files_stamp(stamped, edited)
        text = _assistant_text(final) if final is not None else ""
        if is_team_agent(self._agent_manager.get_row(call.from_agent_id)):
            locale = self._locale_for(request_user_id({"user": call.user_id}))
            if not text and not edited:
                return
            text = tr(
                "teams.public_member_done",
                locale,
                primary=self._display_name(self._primary_speaker_id(call.from_agent_id)),
            )
            summary = member_summary(_assistant_text(final)) if final is not None else ""
            if summary:
                text = summary + " " + text
            stamped = [
                AIMessage(
                    id=final.get("id") if isinstance(final, dict) else getattr(final, "id", None),
                    content=text or tr("teams.history_detail_omitted", locale),
                    additional_kwargs={
                        "speaker_agent_id": speaker,
                        "octop_task_room": True,
                        "team_dialogue_kind": "member_done",
                    },
                )
            ]
        if self._thread_message_repo is not None:
            try:
                await self._persist_room_messages(call.source_thread_id or "", stamped)
            except Exception:
                logger.warning(
                    "failed to fan-in team peer history thread=%s speaker=%s",
                    call.source_thread_id,
                    speaker,
                    exc_info=True,
                )
        room = str(call.source_thread_id or "").strip()
        if not room or not text:
            return
        await self._push_room_to_channels(room, speaker, text)
        if not live_streamed:
            await self._push_room_snapshot(room, speaker, text)

    def stamp_host_runtime(self, request: dict[str, Any], agent_id: str) -> None:
        """Force the host turn onto async ``ask_agent`` (inbox), not sync."""
        row = self._agent_manager.get_row(agent_id)
        if not is_team_agent(row):
            return
        if self._primary_speaker_id(agent_id) != agent_id:
            # The real expert keeps its own tools/connectors, including explicit
            # per-turn selections. Only legacy virtual hosts need stripping.
            return
        cfg = dict(request.get("configurable") or {})
        cfg["peer_invoke_mode"] = "async"
        cfg.pop("mcp_use_default", None)
        request["configurable"] = cfg
        request.pop("mcp_servers", None)
        request.pop("mcp_use_default", None)
        strip = getattr(self._agent_manager, "strip_team_host_runtime_tools", None)
        if callable(strip):
            strip(agent_id)

    def stash_peer_prompt(
        self,
        agent_id: str,
        thread_id: str | None,
        *,
        question: str,
        dispatch: str,
    ) -> None:
        if not thread_id:
            return
        question = question.strip()
        dispatch = dispatch.strip()
        if not question and not dispatch:
            return
        self._peer_prompts[(agent_id, thread_id)] = (question, dispatch)

    def take_peer_prompt(self, agent_id: str, thread_id: str | None) -> tuple[str, str] | None:
        if not thread_id:
            return None
        return self._peer_prompts.pop((agent_id, thread_id), None)

    take_team_peer_prompt = take_peer_prompt
    stream_team_peer_to_room = stream_peer_to_room

    def peek_peer_prompt(self, agent_id: str, thread_id: str | None) -> tuple[str, str] | None:
        if not thread_id:
            return None
        return self._peer_prompts.get((agent_id, thread_id))

    def install_host_dispatch(self, harness_team: Any) -> None:
        """Force team hosts onto inbox dispatch and room streaming."""
        wire_host_dispatch(
            harness_team,
            is_team=lambda agent_id: is_team_agent(self._agent_manager.get_row(agent_id)),
            stream_peer=self.stream_peer_to_room,
            stream_host=self.stream_host_followup_to_room,
            take_prompt=self.take_peer_prompt,
            prepare_member=self._prepare_member_request,
        )

    # -- jobs / runtime -------------------------------------------------------

    def _jobs(self) -> Any:
        return getattr(self._agent_manager, "_team_jobs", None)

    def _track_job(self, call: PeerCall, *, begin: bool) -> None:
        host = self._agent_manager.get_row(call.from_agent_id)
        if not is_team_agent(host):
            return
        jobs = self._jobs()
        if jobs is None:
            return
        job_id = getattr(call, "job_id", None)
        if begin:
            jobs.begin(call.from_agent_id, call.to_agent_id, job_id=job_id)
        else:
            jobs.end(call.from_agent_id, call.to_agent_id, job_id=job_id)

    def _end_job_from_reply(self, event: ReplyEvent) -> None:
        jobs = self._jobs()
        if jobs is None:
            return
        source = str(event.source_agent_id or "")
        target = str(event.target_agent_id or "")
        if source and target:
            jobs.end(source, target, job_id=event.inbox_id)

    def _is_group_dispatch(self, call: PeerCall) -> bool:
        """Async ``ask_agent`` is a group room; sync is a 1:1 tool return.

        Inbox jobs always have ``job_id``. A team host without a job id is
        still treated as a room (hosts cannot sync-dispatch).
        """
        if not str(getattr(call, "source_thread_id", None) or "").strip():
            return False
        if getattr(call, "job_id", None):
            return True
        return is_team_agent(self._agent_manager.get_row(call.from_agent_id))

    def _member_runtime(self, call: PeerCall) -> dict[str, Any] | None:
        if not self._is_group_dispatch(call):
            return None
        extra: dict[str, Any] = {
            "peer_invoke_mode": "sync",
            "background_recovery": True,
            "tool_concurrency_group": str(call.source_thread_id or ""),
        }
        host = self._agent_manager.get_row(call.from_agent_id)
        if is_team_agent(host):
            primary_id = self._primary_speaker_id(call.from_agent_id)
            if primary_id != call.from_agent_id:
                extra.update(
                    octop_team_id=call.from_agent_id,
                    octop_team_thread_id=str(call.source_thread_id or ""),
                    octop_team_primary_id=primary_id,
                )
            extra["team_peers"] = [
                member_id
                for member_id in self._agent_manager.teams.member_ids(call.from_agent_id)
                if member_id != call.to_agent_id
            ]
        return extra

    def _ensure_projection(self, thread_id: str) -> None:
        """Mark a brand-new empty peer thread ready so we can append.

        Do not flip an existing pending thread to ready — that skips checkpoint
        backfill for legacy / 1:1 history.
        """
        repo = self._thread_message_repo
        if repo is None:
            return
        try:
            status = repo.projection_status(thread_id)
        except Exception:
            return
        if status != "pending":
            return
        try:
            page = repo.page(thread_id, limit=1, offset=0)
            rows = page[0] if isinstance(page, tuple) else page
        except Exception:
            return
        if rows:
            return
        repo.mark_projection(thread_id, "ready")

    def _seed_member_user_question(
        self,
        thread_id: str | None,
        prompt: str,
        *,
        turn_id: str | None = None,
    ) -> None:
        text = (prompt or "").strip()
        if not thread_id or not text or self._thread_message_repo is None:
            return
        try:
            self._ensure_projection(thread_id)
            self._thread_message_repo.append_if_ready(
                thread_id,
                message_inputs(
                    [HumanMessage(content=text, id=_peer_user_message_id(thread_id, turn_id))],
                    dedupe_missing_ids=True,
                ),
            )
        except Exception:
            logger.warning(
                "failed to seed peer user question thread=%s",
                thread_id,
                exc_info=True,
            )

    async def _assignment_text(self, call: PeerCall) -> str:
        """Host-rewritten task; fall back to the last room user line if empty."""
        text = str(call.message or "").strip()
        if text:
            return text
        if self._is_group_dispatch(call):
            return await self._visible_user_prompt(call)
        return ""

    def _locale_for(self, user_id: int | None) -> str:
        if user_id is None:
            return DEFAULT_LOCALE
        return resolve_user_locale(user_repo=self._user_repo, user_id=user_id)

    async def _dispatch_message(self, call: PeerCall, user_id: int | None) -> str:
        locale = self._locale_for(user_id)
        # Send the assignment alone. The member can read authorized history on demand.
        return tr("teams.member_briefing", locale) + "\n\n" + tr("tasks.handoff_briefing", locale)

    async def _visible_user_prompt(self, call: PeerCall) -> str:
        last = await self._last_room_user_text(call.source_thread_id, call.from_agent_id)
        if last:
            return last
        last = self._last_projected_user_text(call.source_thread_id)
        return last or str(call.message or "").strip()

    def _last_projected_user_text(self, thread_id: str | None) -> str:
        repo = self._thread_message_repo
        if not thread_id or repo is None:
            return ""
        try:
            if repo.projection_status(thread_id) != "ready":
                return ""
            rows, _ = repo.page(thread_id, limit=_ROOM_HISTORY_LIMIT, offset=0)
        except Exception:
            return ""
        for row in reversed(rows or []):
            if str(getattr(row, "role", "")).lower() not in {"human", "user"}:
                continue
            text = _projected_row_text(row)
            if text and not _is_team_system_prompt(text):
                return text
        return ""

    async def _last_room_user_text(self, thread_id: str | None, host_id: str) -> str:
        messages = await self._history(host_id, thread_id)
        for msg in reversed(messages or []):
            if _message_role(msg) not in {"human", "user"}:
                continue
            if _message_tool_calls(msg):
                continue
            text = _assistant_text(msg)
            if text and not _is_team_system_prompt(text):
                return text
        return ""

    async def _room_transcript(
        self,
        thread_id: str | None,
        host_id: str,
        locale: str,
    ) -> str:
        projected = self._projected_transcript(thread_id, host_id, locale)
        if projected:
            return projected
        messages = await self._history(host_id, thread_id)
        lines: list[str] = []
        for msg in messages or []:
            line = self._transcript_line(msg, host_id, locale)
            if line:
                lines.append(line)
        return "\n".join(lines)

    def _projected_transcript(
        self,
        thread_id: str | None,
        host_id: str,
        locale: str,
    ) -> str:
        repo = self._thread_message_repo
        if not thread_id or repo is None:
            return ""
        try:
            if repo.projection_status(thread_id) != "ready":
                return ""
            rows, _ = repo.page(thread_id, limit=_ROOM_HISTORY_LIMIT, offset=0)
        except Exception:
            return ""
        lines: list[str] = []
        for row in rows or []:
            line = self._projected_transcript_line(row, host_id, locale)
            if line:
                lines.append(line)
        return "\n".join(lines)

    def _projected_transcript_line(self, row: Any, host_id: str, locale: str) -> str | None:
        role = str(getattr(row, "role", "")).lower()
        text = _projected_row_text(row)
        if not text or _is_team_system_prompt(text):
            return None
        if role in {"human", "user"}:
            return self._channel_line(locale, tr("teams.speaker_user", locale), text)
        if role not in {"ai", "assistant"}:
            return None
        speaker = _projected_speaker(row) or host_id
        return self._channel_line(locale, self._display_name(speaker), text)

    async def _history(self, agent_id: str, thread_id: str | None) -> list[Any]:
        if not thread_id:
            return []
        getter = getattr(self._agent_manager, "get_agent", None)
        if getter is None:
            return []
        try:
            actual = await asyncio.to_thread(self._primary_speaker_id, agent_id)
            harness = getter(actual)
            hist = getattr(harness, "aget_history", None)
            if hist is None:
                return []
            return list(await hist(thread_id, limit=_ROOM_HISTORY_LIMIT) or [])
        except Exception:
            logger.warning(
                "failed to read team history thread=%s agent=%s",
                thread_id,
                agent_id,
                exc_info=True,
            )
            return []

    def _transcript_line(self, msg: Any, host_id: str, locale: str) -> str | None:
        role = _message_role(msg)
        if role in {"tool", "system"}:
            return None
        if _message_tool_calls(msg):
            return None
        text = _assistant_text(msg)
        if not text:
            return None
        if role in {"human", "user"}:
            return self._channel_line(locale, tr("teams.speaker_user", locale), text)
        if role not in {"ai", "assistant"}:
            return None
        kwargs = (
            msg.get("additional_kwargs")
            if isinstance(msg, dict)
            else getattr(msg, "additional_kwargs", None)
        ) or {}
        speaker = str(kwargs.get("speaker_agent_id") or host_id)
        return self._channel_line(locale, self._display_name(speaker), text)

    def _channel_line(self, locale: str, name: str, text: str) -> str:
        return tr("teams.channel_line", locale, name=name, text=text)

    def _title_member_thread(self, call: PeerCall, thread_id: str, user_id: int) -> None:
        host = self._agent_manager.get_row(call.from_agent_id)
        if not is_team_agent(host):
            return
        locale = self._locale_for(user_id)
        title = tr(
            "teams.peer_thread_title", locale, name=host.name if host else call.from_agent_id
        )
        self._thread_registry.set_title_if_null(thread_id, title)

    def _append_live_member(self, room_thread_id: str, speaker_id: str, piece: str) -> None:
        room = room_thread_id.strip()
        speaker = speaker_id.strip()
        if not room or not speaker or not piece:
            return
        bucket = self._live_member_text.setdefault(room, {})
        bucket[speaker] = bucket.get(speaker, "") + piece

    async def _clear_live_member(self, room_thread_id: str, speaker_id: str) -> None:
        room = room_thread_id.strip()
        speaker = speaker_id.strip()
        if not room or not speaker:
            return
        async with self._member_wall_lock:
            bucket = self._live_member_text.get(room)
            if not bucket:
                return
            bucket.pop(speaker, None)
            identities = getattr(self, "_live_member_speakers", {}).get(room, {})
            identities.pop(speaker, None)
            if not identities:
                getattr(self, "_live_member_speakers", {}).pop(room, None)
            if not bucket:
                self._live_member_text.pop(room, None)

    def _live_member_frames(self, room_thread_id: str) -> list[dict[str, Any]]:
        room = room_thread_id.strip()
        bucket = self._live_member_text.get(room) or {}
        frames: list[dict[str, Any]] = []
        for speaker, text in bucket.items():
            if not speaker or not text:
                continue
            actual = getattr(self, "_live_member_speakers", {}).get(room, {}).get(speaker, speaker)
            identity = (
                {"speaker_agent_id": actual, "turn_owner_agent_id": speaker}
                if actual != speaker
                else {}
            )
            frames.append(
                {
                    "type": "token",
                    "content": text,
                    "agent_id": speaker,
                    "agent": speaker,
                    **identity,
                    "team_snapshot": True,
                    "team_live": True,
                    "thread_id": room,
                }
            )
        return frames

    async def deliver_live_member_catchup(
        self,
        room_thread_id: str,
        *,
        subscribe: Callable[[], None],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Subscribe, then replay member text that is on the wall but not in history.

        The lock covers subscribe and the replay so a token cannot land twice:
        once inside the snapshot and again as a live delta.
        """
        async with self._member_wall_lock:
            subscribe()
            for frame in self._live_member_frames(room_thread_id):
                await send(frame)

    async def _relay_chunk(
        self,
        chunk: dict[str, Any],
        *,
        room_thread_id: str,
        member_thread_id: str,
        speaker_id: str,
        include_room: bool = True,
    ) -> None:
        hub = getattr(self._gateway, "ws_hub", None) if self._gateway is not None else None
        if hub is None:
            return
        stamped = stamp_stream_speaker(chunk, speaker_id, include_done=True)
        piece = str(chunk.get("content") or "") if str(chunk.get("type") or "") == "token" else ""
        try:
            if include_room and room_thread_id:
                async with self._member_wall_lock:
                    await hub.push_to_thread(room_thread_id, stamped)
                    if piece:
                        self._append_live_member(room_thread_id, speaker_id, piece)
            if member_thread_id and member_thread_id != room_thread_id:
                await hub.push_to_thread(member_thread_id, chunk)
        except Exception:
            logger.warning(
                "failed to relay team peer chunk speaker=%s room=%s",
                speaker_id,
                room_thread_id,
                exc_info=True,
            )

    async def _push_room_frame(
        self,
        chunk: dict[str, Any],
        room_thread_id: str,
        speaker_id: str,
    ) -> None:
        """Push one already-delivered member frame onto the room wall."""
        hub = getattr(self._gateway, "ws_hub", None) if self._gateway is not None else None
        if hub is None or not room_thread_id:
            return
        stamped = stamp_stream_speaker(chunk, speaker_id, include_done=True)
        piece = str(chunk.get("content") or "") if str(chunk.get("type") or "") == "token" else ""
        try:
            async with self._member_wall_lock:
                await hub.push_to_thread(room_thread_id, stamped)
                actual = chunk.get("speaker_agent_id")
                if isinstance(actual, str) and actual:
                    if not hasattr(self, "_live_member_speakers"):
                        self._live_member_speakers = {}
                    self._live_member_speakers.setdefault(room_thread_id, {})[speaker_id] = actual
                if piece:
                    self._append_live_member(room_thread_id, speaker_id, piece)
        except Exception:
            logger.warning(
                "failed to flush team room frame speaker=%s room=%s",
                speaker_id,
                room_thread_id,
                exc_info=True,
            )

    def deliver_member_hitl(self, pending_id: str, decisions: list[dict[str, Any]]) -> bool:
        """Hand an approval to the member job that is paused on this card.

        The waiting job resumes the member graph. Callers must not also resume
        the host room thread.
        """
        fut = self._hitl_waiters.get(str(pending_id))
        if fut is None or fut.done():
            return False
        fut.set_result([dict(item) for item in decisions if isinstance(item, dict)])
        return True

    def cancel_member_hitl(self, thread_id: str) -> None:
        """Fail member pauses bound to a thread when that turn is replaced."""
        room = thread_id.strip()
        if not room:
            return
        store = getattr(self._hitl, "store", None)
        records = getattr(store, "_records", None)
        if not isinstance(records, dict):
            return
        for record in list(records.values()):
            bound = str(getattr(record, "thread_id", "") or "")
            resume_thread = str(getattr(record, "resume_thread_id", "") or "")
            if bound != room and resume_thread != room:
                continue
            pending_id = str(getattr(record, "pending_id", "") or "")
            fut = self._hitl_waiters.get(pending_id)
            if fut is None or fut.done():
                continue
            fut.set_exception(TimeoutError("team member approval was cancelled"))

    def _expire_hitl(self, pending_id: str) -> None:
        store = getattr(self._hitl, "store", None)
        mark = getattr(store, "mark_resolved", None)
        if callable(mark):
            mark(pending_id, "expired")

    def _room_hitl_view(
        self, room_thread_id: str, payload: dict[str, Any]
    ) -> tuple[str, int, str, str]:
        getter = getattr(self._thread_registry, "get_thread", None)
        row = getter(room_thread_id) if callable(getter) and room_thread_id else None
        host_id = str(getattr(row, "agent_id", "") or "")
        user_id = int(getattr(row, "user_id", 0) or 0)
        session_key = str(getattr(row, "session_key", "") or "")
        channel = str(getattr(row, "channel_type", "") or "") or "dashboard"
        if user_id <= 0:
            raw_user = payload.get("user")
            if isinstance(raw_user, (int, str)):
                user_id = _octop_user_id(raw_user) or 0
        if not session_key and host_id and user_id > 0:
            session_key = f"{host_id}:{channel}:{user_id}:dm"
        return host_id, user_id, session_key, channel

    async def _open_member_hitl(
        self,
        chunk: dict[str, Any],
        *,
        speaker_id: str,
        member_thread_id: str,
        room_thread_id: str,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        """Register the room card and arm the waiter before the card is shown."""
        from octop.infra.gateway.hitl.coordinator import HitlStreamContext  # noqa: PLC0415
        from octop.infra.gateway.hitl.format import normalize_hitl_request  # noqa: PLC0415

        coordinator = self._hitl
        if coordinator is None or not hasattr(coordinator, "register_from_request"):
            raise RuntimeError("team member approval has no HITL coordinator")
        host_id, user_id, session_key, channel = self._room_hitl_view(room_thread_id, payload)
        if not host_id or user_id <= 0 or not room_thread_id:
            raise RuntimeError("team member approval is missing its room")
        request = normalize_hitl_request(chunk.get("request"))
        record = coordinator.register_from_request(
            request,
            ctx=HitlStreamContext(
                thread_id=room_thread_id,
                agent_id=host_id,
                user_id=user_id,
                session_key=session_key,
                channel_type=channel,
            ),
            resume_agent_id=speaker_id,
        )
        if not record.action_requests:
            self._expire_hitl(record.pending_id)
            raise RuntimeError("team member paused without an approval request")
        record.resume_agent_id = speaker_id
        record.resume_thread_id = member_thread_id
        loop = asyncio.get_running_loop()
        self._hitl_waiters[record.pending_id] = loop.create_future()
        request = dict(request)
        request["pending_id"] = record.pending_id
        return (
            {**chunk, "request": request, "pending_id": record.pending_id},
            record.pending_id,
        )

    async def _wait_member_hitl(self, pending_id: str) -> list[dict[str, Any]]:
        fut = self._hitl_waiters.get(pending_id)
        if fut is None:
            raise TimeoutError("team member approval is not waiting")
        try:
            return await asyncio.wait_for(fut, _MEMBER_HITL_WAIT_SEC)
        except TimeoutError:
            logger.warning("team member approval timed out pending=%s", pending_id)
            self._expire_hitl(pending_id)
            raise
        finally:
            current = self._hitl_waiters.get(pending_id)
            if current is fut:
                self._hitl_waiters.pop(pending_id, None)

    async def _announce_member_hitl(
        self,
        chunk: dict[str, Any],
        room_thread_id: str,
        speaker_id: str,
    ) -> None:
        request = chunk.get("request")
        if not isinstance(request, dict):
            return
        pending_id = str(chunk.get("pending_id") or request.get("pending_id") or "")
        actions = request.get("action_requests")
        if not pending_id or not isinstance(actions, list) or not actions:
            return
        from octop.infra.gateway.hitl.format import format_hitl_card  # noqa: PLC0415

        _host_id, user_id, _session_key, _channel = self._room_hitl_view(room_thread_id, {})
        card = format_hitl_card(
            actions,
            pending_id=pending_id,
            locale=self._locale_for(user_id or None),
        )
        await self._push_room_to_channels(room_thread_id, speaker_id, card)

    async def _peer_result_messages(
        self,
        speaker_id: str,
        member_tid: str,
        text_parts: list[str],
        reasoning_parts: list[str] | None = None,
    ) -> list[Any]:
        reasoning = "".join(reasoning_parts or []).strip()
        actual_speaker = await asyncio.to_thread(self._primary_speaker_id, speaker_id)
        messages = await self._history(speaker_id, member_tid)
        if messages:
            room = _room_peer_messages(messages)
            if room:
                stamped = [_with_speaker(msg, actual_speaker) for msg in room]
                if reasoning:
                    for msg in reversed(stamped):
                        if _message_is_assistant(msg):
                            _ensure_reasoning(msg, reasoning)
                            break
                return stamped
        text = "".join(text_parts).strip()
        if not text and not reasoning:
            return []
        extra: dict[str, Any] = {"speaker_agent_id": actual_speaker}
        if reasoning:
            extra["reasoning_content"] = reasoning
        return [
            AIMessage(
                content=text,
                id=f"team-peer:{new_ulid()}:assistant",
                additional_kwargs=extra,
            )
        ]

    def _take_live_host_reply(self, thread_id: str | None) -> bool:
        tid = str(thread_id or "").strip()
        if not tid or tid not in self._live_host_replies:
            return False
        self._live_host_replies.discard(tid)
        return True

    def _primary_speaker_id(self, speaker_id: str) -> str:
        teams = getattr(self._agent_manager, "teams", None)
        resolve = getattr(teams, "primary_for_team", None)
        primary = resolve(speaker_id) if callable(resolve) else None
        actual = getattr(primary, "agent_id", None)
        return actual if isinstance(actual, str) and actual else speaker_id

    async def _persist_room_assistant(
        self,
        thread_id: str,
        speaker_id: str,
        text: str,
        *,
        wrapup: bool = False,
        error: bool = False,
        decision: dict[str, Any] | None = None,
    ) -> None:
        body = (text or "").strip()
        if not thread_id or not body or self._thread_message_repo is None:
            return
        self._ensure_projection(thread_id)
        extra: dict[str, Any] = {"speaker_agent_id": self._primary_speaker_id(speaker_id)}
        if wrapup:
            extra["team_wrapup"] = True
        if error:
            extra["octop_stream_error"] = {"code": "stream_error", "source": "team_task"}
        if decision:
            extra["octop_decision"] = dict(decision)
        msg = AIMessage(
            content=body,
            id=f"team-room:{new_ulid()}:assistant",
            additional_kwargs=extra,
        )
        await self._persist_room_messages(thread_id, [msg])

    async def _persist_room_messages(self, thread_id: str, messages: list[Any]) -> None:
        """Keep public bubbles in the authoritative archive, outside private graph state."""
        repo = self._thread_message_repo
        if repo is None:
            return
        self._ensure_projection(thread_id)
        inputs = message_inputs(messages, dedupe_missing_ids=True)
        messages = messages_from_dict([json.loads(item.message_json) for item in inputs])
        archive = getattr(self._agent_manager, "history_archive", None)
        agent_id = self._room_agent_id(thread_id)
        if not isinstance(archive, HistoryArchive) or not agent_id:
            repo.append_if_ready(thread_id, inputs)
            return
        gateway = self._gateway
        channels = getattr(gateway, "channel_manager", None)
        if gateway is None or channels is None:
            raise RuntimeError("Group history requires session serialization")

        async def operation() -> None:
            async def authorize() -> None:
                if self._room_agent_id(thread_id) != agent_id:
                    raise PermissionError("Group history principal changed")

            await append_external_messages(
                archive=archive,
                harness=self._agent_manager.get_agent(agent_id),
                agent_id=agent_id,
                thread_id=thread_id,
                messages=messages,
                projection=repo,
                before_write=authorize,
                append_to_checkpoint=False,
            )

        await channels.run_in_session(
            gateway.dashboard_channel_id, f"thread:{thread_id}", operation
        )

    async def _push_session_channel(self, session: SessionRow, text: str) -> None:
        if self._gateway is None:
            return
        await self._gateway.push_text(
            session.channel_type,
            session.channel_id,
            session.to_channel_subject(),
            text,
        )

    async def _push_room_to_channels(
        self,
        thread_id: str,
        speaker_id: str,
        text: str,
        *,
        prefix_speaker: bool = True,
        wrapup: bool = False,
    ) -> None:
        """Push a finished room bubble to IM sessions bound to this thread.

        Dashboard / CLI already receive the room WebSocket stream. Channels only
        see the host's inbound turn unless we deliver member (and wrap-up) text
        here as a complete outbound message.
        """
        body = (text or "").strip()
        if not thread_id or not body or self._gateway is None:
            return
        for session in self._thread_registry.im_sessions_for_thread(thread_id):
            locale = self._locale_for(int(session.user_id))
            if wrapup:
                outbound = tr("teams.channel_wrapup", locale, text=body)
            elif prefix_speaker:
                outbound = self._channel_line(
                    locale,
                    self._display_name(speaker_id),
                    body,
                )
            else:
                outbound = body
            try:
                await self._push_session_channel(session, outbound)
            except Exception:
                logger.warning(
                    "failed to push team speech to channel thread=%s speaker=%s",
                    thread_id,
                    speaker_id,
                    exc_info=True,
                )

    async def _notify_channel_dispatched(
        self,
        thread_id: str,
        member_id: str,
        user_id: int | None,
    ) -> None:
        """Tell IM users a member was assigned — fills the silence before results."""
        body_thread = (thread_id or "").strip()
        if not body_thread or self._gateway is None:
            return
        name = self._display_name(member_id)
        for session in self._thread_registry.im_sessions_for_thread(body_thread):
            locale = self._locale_for(int(session.user_id))
            text = tr("teams.channel_dispatched", locale, name=name)
            try:
                await self._push_session_channel(session, text)
            except Exception:
                logger.warning(
                    "failed to push team dispatch notice thread=%s member=%s",
                    body_thread,
                    member_id,
                    exc_info=True,
                )

    async def _publish_room_text(
        self, thread_id: str, speaker_id: str, text: str, *, error: bool = False
    ) -> None:
        body = (text or "").strip()
        if not thread_id or not body:
            return
        await self._persist_room_assistant(thread_id, speaker_id, body, wrapup=True, error=error)
        await self._push_room_snapshot(
            thread_id,
            speaker_id,
            body,
            wrapup=True,
            error=error,
        )

    async def _push_room_snapshot(
        self,
        thread_id: str,
        speaker_id: str,
        text: str,
        *,
        wrapup: bool = False,
        error: bool = False,
    ) -> None:
        body = (text or "").strip()
        if not thread_id or not body:
            return
        hub = getattr(self._gateway, "ws_hub", None) if self._gateway is not None else None
        if hub is None:
            return
        extra = {"team_wrapup": True} if wrapup else {"team_snapshot": True}
        actual = await asyncio.to_thread(self._primary_speaker_id, speaker_id)
        identity: dict[str, Any] = (
            {"speaker_agent_id": actual, "turn_owner_agent_id": speaker_id}
            if actual != speaker_id
            else {}
        )
        try:
            await hub.push_to_thread(
                thread_id,
                stamp_stream_speaker(
                    (
                        {"type": "error", "message": body, **extra, **identity}
                        if error
                        else {"type": "token", "content": body, **extra, **identity}
                    ),
                    speaker_id,
                ),
            )
            await hub.push_to_thread(
                thread_id,
                stamp_stream_speaker(
                    {"type": "done", **extra, **identity},
                    speaker_id,
                    include_done=True,
                ),
            )
        except Exception:
            logger.warning(
                "failed to push team room stream thread=%s speaker=%s",
                thread_id,
                speaker_id,
                exc_info=True,
            )

    def _thread_is_watched(self, thread_id: str) -> bool:
        hub = getattr(self._gateway, "ws_hub", None) if self._gateway is not None else None
        checker = getattr(hub, "has_subscribers", None)
        return bool(callable(checker) and checker(thread_id))

    async def _deliver_text(
        self,
        session: SessionRow,
        session_key: str,
        text: str,
        *,
        speaker_id: str | None = None,
        error: bool = False,
    ) -> None:
        if self._thread_registry.is_im_session(session):
            await self._push_session_channel(session, text)
            return
        await self._publish_room_text(
            session.thread_id,
            speaker_id or session.agent_id,
            text,
            error=error,
        )
        if not self._thread_is_watched(session.thread_id):
            self._thread_registry.increment_unread(session_key)
        self._thread_registry.touch_last_active(session.thread_id)

    def _display_name(self, agent_id: str) -> str:
        row = self._agent_manager.get_row(agent_id)
        return row.name if row is not None else agent_id[-6:]

    def _touch_thread(self, thread_id: str, title_source: str | None) -> None:
        self._thread_registry.touch_last_active(thread_id)
        if title_source:
            self._thread_registry.set_title_if_null(thread_id, title_source)


def _chunk_speaker_id(chunk: dict[str, Any]) -> str:
    """Read a live-frame speaker. Ignore LangGraph's ``agent`` node name."""
    for key in ("agent_id", "agent", "speaker_agent_id"):
        raw = chunk.get(key)
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if not value:
            continue
        if key == "agent" and value == "agent":
            continue
        return value
    return ""


def stamp_stream_speaker(
    chunk: dict[str, Any],
    speaker_id: str,
    *,
    include_done: bool = False,
) -> dict[str, Any]:
    """Copy a stream frame and set ``agent`` / ``agent_id`` to the speaker."""
    if not isinstance(chunk, dict) or not speaker_id:
        return chunk
    kind = str(chunk.get("type") or "")
    if kind == "done" and not include_done:
        return chunk
    if kind not in _STREAM_SPEAKER_TYPES:
        return chunk
    if chunk.get("agent_id") == speaker_id and chunk.get("agent") == speaker_id:
        return chunk
    out = dict(chunk)
    out["agent_id"] = speaker_id
    out["agent"] = speaker_id
    return out


def stamp_team_host_chunk(
    chunk: dict[str, Any],
    agent_id: str,
    team_host: bool,
) -> dict[str, Any]:
    if not team_host:
        return chunk
    existing = _chunk_speaker_id(chunk)
    if existing and existing != agent_id:
        return chunk
    return stamp_stream_speaker(chunk, agent_id, include_done=True)


def _peer_user_message_id(thread_id: str, turn_id: str | None = None) -> str:
    suffix = (turn_id or "").strip() or new_ulid()
    return f"team-peer:{thread_id}:{suffix}:human"


def _is_team_system_prompt(text: str) -> bool:
    head = text.lstrip()
    return head.startswith(
        (
            "[团队成员",
            "[系统唤醒",
            "[团队派工",
            "[主持人调度",
            "[team member",
            "[system wake-up",
            "[background task",
            "[Team assignment",
            "[Host dispatch",
            "以下是当前群聊记录",
            "Here is the current group-chat transcript",
        )
    )


def _projected_row_text(row: Any) -> str:
    raw = getattr(row, "message_json", "") or ""
    try:
        wire = json.loads(raw)
    except json.JSONDecodeError:
        return str(raw).strip()
    data = wire.get("data") if isinstance(wire, dict) else None
    content = data.get("content") if isinstance(data, dict) else None
    if content is None and isinstance(wire, dict):
        content = wire.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text") or ""))
        return "".join(parts).strip()
    return str(content or "").strip()


def _projected_kwargs(row: Any) -> dict[str, Any]:
    raw = getattr(row, "message_json", "") or ""
    try:
        wire = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(wire, dict):
        return {}
    data = wire.get("data")
    kwargs = data.get("additional_kwargs") if isinstance(data, dict) else None
    if not isinstance(kwargs, dict):
        kwargs = wire.get("additional_kwargs")
    return kwargs if isinstance(kwargs, dict) else {}


def _projected_speaker(row: Any) -> str:
    speaker = _projected_kwargs(row).get("speaker_agent_id")
    return str(speaker).strip() if speaker else ""


def _make_peer_session(**kwargs: Any) -> PeerSession:
    allowed = {item.name for item in fields(PeerSession)}
    return PeerSession(**{key: value for key, value in kwargs.items() if key in allowed})


def _chat_request_payload(request: Any, speaker_id: str) -> dict[str, Any]:
    if isinstance(request, dict):
        payload = dict(request)
    else:
        payload = {
            "messages": getattr(request, "messages", ""),
            "thread_id": getattr(request, "thread_id", None),
            "user": getattr(request, "user", None),
            "source": getattr(request, "source", None),
            "agent_id": getattr(request, "agent_id", None),
            "model": getattr(request, "model", None),
            "configurable": getattr(request, "configurable", None),
            "mcp_servers": getattr(request, "mcp_servers", None),
            "mcp_use_default": bool(getattr(request, "mcp_use_default", False)),
        }
        payload = {
            key: value for key, value in payload.items() if value is not None and value is not False
        }
        if getattr(request, "mcp_use_default", False):
            payload["mcp_use_default"] = True
        if "messages" not in payload:
            payload["messages"] = ""
    if not payload.get("agent_id"):
        payload["agent_id"] = speaker_id
    return payload


def _octop_user_id(user_id: str | int) -> int | None:
    if isinstance(user_id, int):
        return user_id if user_id > 0 else None
    if isinstance(user_id, str) and user_id.isdigit():
        uid = int(user_id)
        return uid if uid > 0 else None
    return None


def _message_role(msg: Any) -> str:
    if isinstance(msg, dict):
        return str(msg.get("role") or msg.get("type") or "").lower()
    return str(getattr(msg, "type", None) or getattr(msg, "role", "") or "").lower()


def _message_is_assistant(msg: Any) -> bool:
    return _message_role(msg) in {"ai", "assistant"}


def _decision_from_messages(messages: Sequence[Any]) -> dict[str, Any] | None:
    for msg in reversed(messages):
        if not _message_is_assistant(msg):
            continue
        kwargs = (
            msg.get("additional_kwargs")
            if isinstance(msg, dict)
            else getattr(msg, "additional_kwargs", None)
        )
        if not isinstance(kwargs, dict):
            continue
        decision = kwargs.get("octop_decision")
        if isinstance(decision, dict):
            return dict(decision)
    return None


def _message_tool_calls(msg: Any) -> Any:
    if isinstance(msg, dict):
        return msg.get("tool_calls")
    return getattr(msg, "tool_calls", None)


def _final_room_assistant(messages: list[Any]) -> Any | None:
    for msg in reversed(messages):
        if not _message_is_assistant(msg) or _message_tool_calls(msg):
            continue
        if _assistant_text(msg):
            return msg
    return None


def _apply_edited_files_stamp(
    messages: list[Any],
    edited: list[str],
) -> tuple[list[Any], Any | None]:
    """Stamp ``edited_files`` on the final text bubble, or last AI if tools-only."""
    final = _final_room_assistant(messages)
    if not edited:
        return messages, final
    target = final
    if target is None:
        for msg in reversed(messages):
            if _message_is_assistant(msg):
                target = msg
                break
    if target is None:
        return messages, final
    stamped_target = _with_edited_files(target, edited)
    out = [stamped_target if msg is target else msg for msg in messages]
    if final is None:
        return out, None
    return out, stamped_target if final is target else final


def _truncate_tool_result_text(
    text: str,
    *,
    max_chars: int = _HISTORY_TOOL_RESULT_MAX_CHARS,
) -> str:
    if len(text) <= max_chars:
        return text
    keep = max(max_chars - len(_HISTORY_TOOL_RESULT_SUFFIX), 0)
    return text[:keep] + _HISTORY_TOOL_RESULT_SUFFIX


def _truncate_tool_content(content: Any) -> Any:
    if isinstance(content, str):
        return _truncate_tool_result_text(content)
    if isinstance(content, list):
        out: list[Any] = []
        changed = False
        for block in content:
            if isinstance(block, str):
                new_block = _truncate_tool_result_text(block)
                out.append(new_block)
                changed = changed or new_block != block
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                text = str(block["text"])
                new_text = _truncate_tool_result_text(text)
                if new_text != text:
                    out.append({**block, "text": new_text})
                    changed = True
                else:
                    out.append(block)
            else:
                out.append(block)
        return out if changed else content
    return content


def _replace_message_content(msg: Any, content: Any) -> Any:
    if isinstance(msg, dict):
        out = dict(msg)
        out["content"] = content
        return out
    copy = getattr(msg, "model_copy", None)
    if callable(copy):
        try:
            return copy(update={"content": content})
        except Exception:
            pass
    try:
        object.__setattr__(msg, "content", content)
    except Exception:
        msg.content = content
    return msg


def _history_projection_messages(messages: list[Any]) -> list[Any]:
    """Truncate bulky ToolMessage bodies before writing team projections."""
    out: list[Any] = []
    for msg in messages:
        if _message_role(msg) != "tool":
            out.append(msg)
            continue
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
        truncated = _truncate_tool_content(content)
        if truncated is content:
            out.append(msg)
            continue
        out.append(_replace_message_content(msg, truncated))
    return out


def _edited_files_from_messages(messages: list[Any]) -> list[str]:
    """Workspace paths from write/edit/send tool_calls in a peer turn."""
    out: list[str] = []
    seen: set[str] = set()
    for msg in messages:
        tool_calls = _message_tool_calls(msg)
        if not isinstance(tool_calls, list):
            continue
        for call in tool_calls:
            if isinstance(call, dict):
                name = str(call.get("name") or "")
                args = call.get("args")
            else:
                name = str(getattr(call, "name", "") or "")
                args = getattr(call, "args", None)
            base = tool_name_base(name).lower()
            if base not in _EDIT_CARD_TOOL_BASES:
                continue
            for path in extract_artifact_paths(tool_name=name, args=args):
                key = path.replace("\\", "/").strip()
                if not key or not artifact_path_allowed(key) or key in seen:
                    continue
                seen.add(key)
                out.append(key)
    return out


def _patch_additional_kwargs(msg: Any, updates: dict[str, Any]) -> Any:
    if not updates:
        return msg
    if isinstance(msg, dict):
        kwargs = dict(msg.get("additional_kwargs") or {})
        kwargs.update(updates)
        out = dict(msg)
        out["additional_kwargs"] = kwargs
        return out
    kwargs = dict(getattr(msg, "additional_kwargs", None) or {})
    kwargs.update(updates)
    copy = getattr(msg, "model_copy", None)
    if callable(copy):
        try:
            return copy(update={"additional_kwargs": kwargs})
        except Exception:
            pass
    try:
        object.__setattr__(msg, "additional_kwargs", kwargs)
    except Exception:
        msg.additional_kwargs = kwargs
    return msg


def _with_speaker(msg: Any, agent_id: str) -> Any:
    if isinstance(msg, dict):
        kwargs = dict(msg.get("additional_kwargs") or {})
        if kwargs.get("speaker_agent_id") == agent_id:
            return msg
    else:
        kwargs = dict(getattr(msg, "additional_kwargs", None) or {})
        if kwargs.get("speaker_agent_id") == agent_id:
            return msg
    return _patch_additional_kwargs(msg, {"speaker_agent_id": agent_id})


def _with_edited_files(msg: Any, paths: list[str]) -> Any:
    if not paths:
        return msg
    return _patch_additional_kwargs(msg, {"edited_files": list(paths)})


def _ensure_reasoning(msg: Any, reasoning: str) -> None:
    if not reasoning:
        return
    if isinstance(msg, dict):
        kwargs = dict(msg.get("additional_kwargs") or {})
        if not str(kwargs.get("reasoning_content") or "").strip():
            kwargs["reasoning_content"] = reasoning
            msg["additional_kwargs"] = kwargs
        return
    kwargs = dict(getattr(msg, "additional_kwargs", None) or {})
    if str(kwargs.get("reasoning_content") or "").strip():
        return
    kwargs["reasoning_content"] = reasoning
    try:
        object.__setattr__(msg, "additional_kwargs", kwargs)
    except Exception:
        msg.additional_kwargs = kwargs


def _room_peer_messages(messages: list[Any]) -> list[Any]:
    last_user = -1
    for index, msg in enumerate(messages):
        if _message_role(msg) in {"human", "user"}:
            last_user = index
    tail = messages[last_user + 1 :] if last_user >= 0 else list(messages)
    skip = {"system", "human", "user"}
    return [msg for msg in tail if _message_role(msg) not in skip]


def _assistant_text(msg: Any) -> str:
    content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(p for p in parts if p).strip()
    return str(content or "").strip()


def _peer_turn_messages(messages: list[Any]) -> list[Any]:
    """Last user turn and execution trail for the dedicated member page."""
    last_user = -1
    for index, msg in enumerate(messages):
        if _message_role(msg) in {"human", "user"}:
            last_user = index
    if last_user >= 0:
        trigger = messages[last_user]
        tail = messages[last_user + 1 :]
    else:
        trigger = None
        tail = list(messages)
    skip = {"system", "human", "user"}
    trail = [msg for msg in tail if _message_role(msg) not in skip]
    out: list[Any] = []
    if trigger is not None:
        out.append(trigger)
    out.extend(trail)
    return out


def _is_async_room_invoke(
    *,
    source: str | None,
    job_id: str | None,
    source_thread_id: str | None,
) -> bool:
    """Live-stream a peer when this is an inbox/async room dispatch."""
    if not str(source_thread_id or "").strip():
        return False
    return str(source or "") == "inbox" or bool(job_id)


def _supported_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(item.kind is inspect.Parameter.VAR_KEYWORD for item in params.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in params}


def _patch_inbox_wrapup(
    inbox: Any,
    *,
    stream_followup: Callable[..., Any] | None,
    is_team: Callable[[str], bool] | None = None,
) -> None:
    """Run async host wrap-up through the room stream, not a blocking ``call()``."""
    if inbox is None or stream_followup is None:
        return
    original = getattr(inbox, "_synthesize_reply", None)
    if original is None:
        return
    processor = getattr(inbox, "_processor", None)
    room_processor = getattr(processor, "teams", processor)
    reports = getattr(inbox, "_octop_team_reports", None)
    if not isinstance(reports, TeamReports):
        reports = getattr(room_processor, "_reports", None)
    if not isinstance(reports, TeamReports):
        reports = TeamReports()
    inbox._octop_team_reports = reports
    original_cancel = getattr(inbox, "cancel", None)
    if callable(original_cancel) and not getattr(inbox, "_octop_cancel_bound", False):

        def cancel(identity: str) -> bool:
            message = inbox.get(identity)
            changed = bool(original_cancel(identity))
            if (
                changed
                and message is not None
                and (not callable(is_team) or is_team(message.source_agent_id))
            ):
                reports.collect(message, None, "cancelled")
                if not pending_members(inbox, message):
                    reports.finish(message)
            return changed

        inbox.cancel = cancel
        inbox._octop_cancel_bound = True

    async def _fallback(msg: Any, result_text: str | None, error_text: str | None) -> str | None:
        reply = await original(msg, result_text, error_text)
        if reply is None or isinstance(reply, str):
            return reply
        return str(reply)

    async def synthesize(
        msg: Any,
        result_text: str | None,
        error_text: str | None,
    ) -> str | None:
        cancelled = getattr(inbox, "_is_cancelled", None)
        if callable(cancelled) and cancelled(msg):
            return None
        room = str(getattr(msg, "source_thread_id", None) or "").strip()
        host_id = str(getattr(msg, "source_agent_id", None) or "")
        if not host_id or not room:
            return await _fallback(msg, result_text, error_text)
        if callable(is_team) and not is_team(host_id):
            return await _fallback(msg, result_text, error_text)
        reports.collect(msg, result_text, error_text)
        ledger = None
        run = (getattr(msg, "metadata", None) or {}).get(ROUND_KEY)
        if isinstance(room_processor, TeamManager) and run:
            await room_processor._save_report(
                msg, result_text, "failed" if error_text or not result_text else "done"
            )
            ledger = getattr(
                getattr(room_processor._agent_manager, "_repos", None), "activity_repo", None
            )

        async def phase(value: str) -> None:
            if ledger:
                try:
                    await asyncio.to_thread(ledger.phase, run, value)
                except Exception:
                    logger.warning("Unable to retain team phase")

        if pending_members(inbox, msg):
            msg.metadata[DEFERRED_KEY] = True
            return ""
        msg.metadata.pop(DEFERRED_KEY, None)
        msg.metadata["octop_team_private_reports"] = reports.read(msg)
        processor = getattr(inbox, "_processor", None)
        compose = getattr(processor, "compose_followup", None)
        if compose is None:
            return await _fallback(msg, result_text, error_text)
        prompt = compose(msg, result_text=result_text, error_text=error_text)
        session_key = msg.metadata.get("session_key")
        req = build_one_shot_request(
            session_key=session_key.strip() if isinstance(session_key, str) else None,
            user_id=msg.user_id,
            agent_id=host_id,
            text=prompt,
            source="inbox",
            configurable={
                "octop_memory_capture_exclude": True,
                "octop_decision_followup": True,
                "peer_invoke_mode": "async",
                "octop_decision_finished_member": str(getattr(msg, "target_agent_id", "") or ""),
                "octop_decision_task": str(getattr(msg, "message", "") or ""),
                "octop_team_followup_job_id": str(msg.id),
                ROUND_KEY: str(msg.metadata.get(ROUND_KEY) or ""),
                QUESTION_KEY: str(getattr(msg, "original_user_prompt", None) or ""),
            },
        )
        handoff_messages: list[BaseMessage] = [
            HumanMessage(content=prompt, additional_kwargs={"octop_internal_handoff": True})
        ]
        req.messages = handoff_messages
        await phase("summarizing")
        try:
            reply = await stream_followup(
                req,
                room_thread_id=room,
                speaker_id=host_id,
            )
        except Exception:
            await phase("summary_failed")
            logger.exception("team host wrap-up stream failed host=%s room=%s", host_id, room)
            # Re-running the original handoff could repeat completed tool work.
            msg.metadata["octop_team_host_failed"] = True
            if not pending_members(inbox, msg):
                reports.finish(msg)
            return None
        if isinstance(reply, dict):
            text = extract_call_response(reply)
            pending = pending_members(inbox, msg)
            if not text:
                if pending:
                    msg.metadata[DEFERRED_KEY] = True
                    return ""
                msg.metadata["octop_team_host_failed"] = True
                await phase("summary_failed")
                return None
            msg.metadata["octop_team_host_published"] = True
            if not pending:
                failed = any(
                    entry.get("error") or not entry.get("result") for entry in reports.read(msg)
                )
                await phase("partial" if failed else "done")
                reports.finish(msg)
            else:
                await phase("members")
            return text
        await phase("summary_failed")
        return ""

    inbox._synthesize_reply = synthesize


def _clean_peer_names(raw: Sequence[str] | None) -> tuple[str, ...] | None:
    if raw is None:
        return None
    return tuple(str(item).strip().lstrip("@") for item in raw if str(item).strip())


def _peer_runtime_config() -> dict[str, Any]:
    from langgraph.config import get_config

    try:
        return dict(get_config().get("configurable") or {})
    except RuntimeError:
        return {}


def _request_peer_allowlist() -> tuple[str, ...] | None:
    from octop_harness.teams.team_manager import _request_team_peers  # noqa: PLC0415

    return _clean_peer_names(_request_team_peers())


def _shared_member_allowlist(
    harness_team: Any,
    *,
    exclude_agent_id: str | None,
    team_peers: Sequence[str] | None,
) -> tuple[str, ...] | None:
    """Ids a caller may pull in from outside their own account.

    ``None`` means there is no allowlist (ordinary expert). An empty tuple
    means the allowlist is present and names nobody.
    """
    config_allow = _clean_peer_names(harness_team._peer_allowlist(exclude_agent_id))
    override = _clean_peer_names(team_peers)
    if override is None:
        override = _request_peer_allowlist()
    if config_allow is None and override is None:
        return None
    if config_allow is None:
        return override
    if override is None:
        return config_allow
    allowed = set(config_allow)
    return tuple(name for name in override if name in allowed)


def _peer_viewer(user_id: str | int, load_user: Callable[[int], Any]) -> Any:
    if isinstance(user_id, int):
        uid: int | None = user_id
    elif str(user_id).isdigit():
        uid = int(user_id)
    else:
        uid = None
    row = load_user(uid) if uid is not None else None
    is_admin = (
        bool(getattr(row, "is_admin", False)) or str(getattr(row, "role", "") or "") == "admin"
    )
    viewer_id = getattr(row, "id", None) if row is not None else uid
    return SimpleNamespace(id=viewer_id, is_admin=is_admin)


def _usable_shared_entry(
    harness_team: Any,
    agent_id: str,
    *,
    exclude_agent_id: str | None,
    viewer: Any,
    load_agent: Callable[[str], AgentRow | None],
) -> Any | None:
    if not agent_id or agent_id == exclude_agent_id:
        return None
    try:
        entry = harness_team._registry.get(agent_id)
    except KeyError:
        return None
    if entry.agent_id == exclude_agent_id:
        return None
    row = load_agent(entry.agent_id)
    if row is None or is_team_agent(row) or not _user_may_use_member(row, viewer):
        return None
    return entry


def wire_shared_member_peers(
    harness_team: Any,
    *,
    load_agent: Callable[[str], AgentRow | None],
    load_user: Callable[[int], Any],
) -> None:
    """Let a team allowlist see shared experts owned by other accounts.

    Harness ``list_peers`` and ``_resolve_peer_entry`` keep same-user peers
    only, so a host whose members were shared by someone else gets an empty
    ``agent_list`` and ``ask_agent`` rejects the dispatch. Ids on the host
    ``team_peers`` config, or on a member's request-scoped allowlist, are
    added back when ``_user_may_use_member`` accepts them for the chatting user.
    """
    if harness_team is None or getattr(harness_team, "_octop_shared_member_peers", False):
        return
    original_list = getattr(harness_team, "list_peers", None)
    original_resolve = getattr(harness_team, "_resolve_peer_entry", None)
    if original_list is None or original_resolve is None:
        return

    def list_peers(
        user_id: str | int,
        *,
        exclude_agent_id: str | None = None,
        team_peers: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> list[Any]:
        peers = list(
            original_list(
                user_id,
                exclude_agent_id=exclude_agent_id,
                team_peers=team_peers,
                **kwargs,
            )
        )
        allow = _shared_member_allowlist(
            harness_team,
            exclude_agent_id=exclude_agent_id,
            team_peers=team_peers,
        )
        if not allow:
            return peers
        seen = {str(getattr(entry, "agent_id", "")) for entry in peers}
        viewer = _peer_viewer(user_id, load_user)
        added: list[Any] = []
        for member_id in allow:
            if member_id in seen:
                continue
            entry = _usable_shared_entry(
                harness_team,
                member_id,
                exclude_agent_id=exclude_agent_id,
                viewer=viewer,
                load_agent=load_agent,
            )
            if entry is None or entry.agent_id in seen:
                continue
            added.append(entry)
            seen.add(entry.agent_id)
        if added:
            enrich = getattr(harness_team, "_apply_peer_enrich", None)
            if callable(enrich):
                enrich(added)
        peers.extend(added)
        return peers

    def resolve_peer_entry(from_agent_id: str, to_agent_id: str, user_id: str | int) -> Any:
        try:
            return original_resolve(from_agent_id, to_agent_id, user_id)
        except ValueError as exc:
            if "not owned by user" not in str(exc):
                raise
        allow = _shared_member_allowlist(
            harness_team,
            exclude_agent_id=from_agent_id,
            team_peers=None,
        )
        if not allow or to_agent_id not in allow:
            raise ValueError(f"agent {to_agent_id!r} not owned by user")
        entry = _usable_shared_entry(
            harness_team,
            to_agent_id,
            exclude_agent_id=from_agent_id,
            viewer=_peer_viewer(user_id, load_user),
            load_agent=load_agent,
        )
        if entry is None:
            raise ValueError(f"agent {to_agent_id!r} not owned by user")
        return entry

    harness_team.list_peers = list_peers
    harness_team._resolve_peer_entry = resolve_peer_entry
    harness_team._octop_shared_member_peers = True


def wire_host_dispatch(
    harness_team: Any,
    *,
    is_team: Callable[[str], bool],
    stream_peer: Callable[..., Any] | None = None,
    stream_host: Callable[..., Any] | None = None,
    take_prompt: Callable[[str, str | None], tuple[str, str] | None] | None = None,
    prepare_member: Callable[[str, Any], Awaitable[None]] | None = None,
) -> None:
    """Patch harness TeamManager so async ``ask_agent`` uses inbox + room stream."""
    if harness_team is None:
        return
    original_call = getattr(harness_team, "call_peer", None)

    async def call_peer(
        *,
        from_agent_id: str,
        to_agent_id: str,
        message: str,
        user_id: str | int,
        source: str = "ask_agent",
        source_thread_id: str | None = None,
        session_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        from octop.infra.agents.teams.primary import current_primary_room

        room = current_primary_room()
        if (
            room is not None
            and from_agent_id == room.primary_id
            and source_thread_id == room.thread_id
        ):
            from_agent_id = room.team_id
        if getattr(harness_team, "enabled", False) and is_team(from_agent_id):
            runtime = _peer_runtime_config()
            metadata = {"session_key": session_key} if session_key else {}
            if runtime.get(ROUND_KEY):
                metadata[ROUND_KEY] = str(runtime[ROUND_KEY])
            return harness_team.submit_peer(
                from_agent_id=from_agent_id,
                to_agent_id=to_agent_id,
                message=message,
                user_id=user_id,
                source_thread_id=source_thread_id,
                metadata=metadata or None,
                original_user_prompt=str(runtime.get(QUESTION_KEY) or "") or None,
            )
        if original_call is None:
            raise TypeError("harness team has no call_peer")
        return await original_call(
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            message=message,
            user_id=user_id,
            source=source,
            source_thread_id=source_thread_id,
            session_key=session_key,
            **kwargs,
        )

    harness_team.call_peer = call_peer

    stream_followup = stream_host or stream_peer
    original_call_agent = getattr(harness_team, "_call_agent", None)
    if original_call_agent is not None and (
        stream_followup is not None or prepare_member is not None
    ):

        async def call_agent(agent_id: str, request: Any) -> Any:
            source = getattr(request, "source", None)
            if isinstance(request, dict):
                source = request.get("source")
            thread_id = getattr(request, "thread_id", None)
            if isinstance(request, dict):
                thread_id = request.get("thread_id")
            room = str(thread_id or "").strip()
            if stream_followup is not None and source == "inbox" and room and is_team(agent_id):
                return await stream_followup(
                    request,
                    room_thread_id=room,
                    speaker_id=agent_id,
                )
            # Prepare member resources (including on-demand MCP reload) BEFORE
            # harness _call_agent fetches entry = self._registry.get(agent_id)
            # so a reloaded agent entry is used immediately on sync ask_agent.
            if (
                prepare_member is not None
                and not isinstance(request, str)
                and not is_team(agent_id)
            ):
                await prepare_member(agent_id, request)
            return await original_call_agent(agent_id, request)

        harness_team._call_agent = call_agent
        inbox = getattr(harness_team, "inbox", None)
        if inbox is not None:
            inbox._call_agent = call_agent

    _patch_inbox_wrapup(
        getattr(harness_team, "inbox", None),
        stream_followup=stream_followup,
        is_team=is_team,
    )

    original_invoke = getattr(harness_team, "_invoke_peer", None)
    if original_invoke is not None and stream_peer is not None:

        async def invoke_peer(
            *,
            from_agent_id: str,
            to_agent_id: str,
            message: str,
            user_id: str | int,
            source: str,
            source_thread_id: str | None,
            source_session_key: str | None,
            job_id: str | None = None,
        ) -> Any:
            peer_kwargs = {
                "from_agent_id": from_agent_id,
                "to_agent_id": to_agent_id,
                "message": message,
                "user_id": user_id,
                "source": source,
                "source_thread_id": source_thread_id,
                "source_session_key": source_session_key,
                "job_id": job_id,
            }
            if not _is_async_room_invoke(
                source=source,
                job_id=job_id,
                source_thread_id=source_thread_id,
            ):
                return await original_invoke(**_supported_kwargs(original_invoke, peer_kwargs))
            request = await harness_team._build_peer_request(
                **_supported_kwargs(harness_team._build_peer_request, peer_kwargs)
            )
            enrich = getattr(harness_team, "_enrich_request", None)
            if enrich is not None:
                request = await enrich(to_agent_id, request)
            result = await stream_peer(
                request,
                room_thread_id=source_thread_id,
                speaker_id=to_agent_id,
            )
            payload = result if isinstance(result, dict) else {}
            after = getattr(harness_team, "_after_peer", None)
            if after is not None:
                call = PeerCall(**_supported_kwargs(PeerCall, peer_kwargs))
                try:
                    await after(call, str(getattr(request, "thread_id", None) or ""), payload)
                except Exception:
                    logger.warning(
                        "peer after-call hook failed for %s -> %s",
                        from_agent_id,
                        to_agent_id,
                        exc_info=True,
                    )
            return request, payload

        harness_team._invoke_peer = invoke_peer

    if take_prompt is None and prepare_member is None:
        return
    original_enrich = getattr(harness_team, "_enrich_request", None)

    async def enrich(agent_id: str, req: Any) -> Any:
        if original_enrich is not None:
            req = await original_enrich(agent_id, req)
        pair = (
            take_prompt(agent_id, getattr(req, "thread_id", None))
            if take_prompt is not None
            else None
        )
        if prepare_member is not None and not is_team(agent_id):
            await prepare_member(agent_id, req)
        if not pair:
            return req
        from langchain_core.messages import HumanMessage

        question, dispatch = pair
        messages: list[Any] = []
        if dispatch and dispatch != question:
            cfg = dict(getattr(req, "configurable", None) or {})
            cfg["octop_team_assignment"] = True
            req.configurable = cfg
        if question:
            messages.append(
                HumanMessage(
                    content=question,
                    id=f"team-peer:{getattr(req, 'thread_id', None)}:{new_ulid()}:human",
                )
            )
        if messages:
            req.messages = messages
        return req

    harness_team._enrich_request = enrich


__all__ = [
    "TeamManager",
    "host_system_prompt",
    "stamp_stream_speaker",
    "stamp_team_host_chunk",
    "wire_host_dispatch",
    "wire_shared_member_peers",
]
