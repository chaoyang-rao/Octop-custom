"""Private member handoffs grouped by the originating user turn."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage
from octop_harness.messages import (
    CHECKPOINT_TS_KEY,
    extract_call_response,
    message_content,
    message_role,
)

from octop.i18n import tr
from octop.infra.gateway.media.backend_files import workspace_download_url
from octop.infra.gateway.media.tool_media import (
    enrich_media_block_preview,
    extract_message_content,
    iter_media_blocks,
    note_live_tool_call,
    select_turn_tool_results,
    tool_message_name,
    tool_name_base,
)
from octop.infra.utils.ulid import new_ulid

ROUND_KEY = "octop_team_round_id"
QUESTION_KEY = "octop_team_original_prompt"
DEFERRED_KEY = "octop_team_followup_deferred"
_PENDING = frozenset({"queued", "running", "replying"})
_FILE_SEND_TOOLS = frozenset({"send_file", "send_file_to_user"})
_PRIVATE_HOST: ContextVar[bool] = ContextVar("octop_private_host_execution", default=False)


def member_summary(text: str, limit: int = 120) -> str:
    """Use the expert's publishable conclusion, never its evidence/assignment packet."""
    raw = text.strip()
    if raw.startswith("```json") and raw.endswith("```"):
        raw = raw[7:-3].strip()
    try:
        packet = json.loads(raw)
    except (ValueError, RecursionError):
        packet = None
    public_fields = list(re.finditer(r'(?<!\\)"public_summary"\s*:\s*', raw))
    explicit = bool(public_fields)
    if public_fields:
        try:
            value, _ = json.JSONDecoder().raw_decode(raw[public_fields[-1].end() :])
        except (ValueError, RecursionError):
            return ""
        raw = value.strip() if isinstance(value, str) else ""
    elif isinstance(packet, dict):
        value = (
            packet.get("public_summary") if "public_summary" in packet else packet.get("summary")
        )
        raw = value.strip() if isinstance(value, str) else ""
    elif raw.startswith(("{", "[", "```")):
        return ""
    raw = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw)
    lines = [
        re.sub(r"^\s*(?:[#>*-]+\s*|\d+(?:\.\s+|、\s*))", "", line).strip()
        for line in raw.splitlines()
    ]
    lines = [line for line in lines if line and not line.startswith(("```", "|", "<!--"))]
    raw = " ".join(lines)
    sentences = re.split(r"(?<=[。！？!?])\s*", raw)
    sentence = "".join(sentences[:3]).strip() if explicit else sentences[0].strip()
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…"


@contextmanager
def private_host_execution() -> Iterator[None]:
    token = _PRIVATE_HOST.set(True)
    try:
        yield
    finally:
        _PRIVATE_HOST.reset(token)


def is_private_host_execution() -> bool:
    return _PRIVATE_HOST.get()


def round_key(message: Any) -> tuple[str, str, str, str]:
    metadata = getattr(message, "metadata", None) or {}
    return (
        str(message.user_id),
        str(message.source_agent_id),
        str(message.source_thread_id or ""),
        str(metadata.get(ROUND_KEY) or ""),
    )


def pending_members(inbox: Any, current: Any) -> list[Any]:
    """Only unfinished siblings of this user/room/turn can delay its wrap-up."""
    return [
        item
        for item in inbox.list(source=current.source_agent_id)
        if item.id != current.id
        and round_key(item) == round_key(current)
        and item.status in _PENDING
    ]


def pending_for_request(inbox: Any, room: Any, config: dict[str, Any]) -> list[Any]:
    if inbox is None:
        return []
    current = SimpleNamespace(
        id=config.get("octop_team_followup_job_id", ""),
        user_id=room.user_id,
        source_agent_id=room.team_id,
        source_thread_id=room.thread_id,
        metadata={ROUND_KEY: config.get(ROUND_KEY, "")},
    )
    if config.get(ROUND_KEY):
        return pending_members(inbox, current)
    return [
        item
        for item in inbox.list(source=room.team_id)
        if item.id != current.id
        and str(item.user_id) == str(room.user_id)
        and item.source_thread_id == room.thread_id
        and item.status in _PENDING
    ]


def _sent_files(chunk: dict[str, Any], agent_id: str) -> Iterator[dict[str, Any]]:
    for message in chunk.get("messages", []):
        name = tool_message_name(message, chunk_name=chunk.get("name"))
        status = (
            message.get("status") if isinstance(message, dict) else getattr(message, "status", None)
        )
        if status == "error" or tool_name_base(name or "") not in _FILE_SEND_TOOLS:
            continue
        for block in iter_media_blocks(extract_message_content(message)):
            if block["type"] != "file":
                continue
            file = enrich_media_block_preview(block, agent_id=agent_id)
            path = file.get("path")
            if not isinstance(path, str) or not path.strip():
                continue
            yield {
                "type": "file",
                "workspace_path": path,
                "filename": file["filename"],
                "url": workspace_download_url(agent_id, path),
                **({"media_type": file["media_type"]} if file.get("media_type") else {}),
            }


async def public_host_frames(
    chunks: AsyncIterator[Any],
    *,
    room: Any,
    inbox: Any,
    config: dict[str, Any],
    locale: str,
    discussion_pending: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[Any]:
    """Project only conversation; never publish a host's working transcript."""
    text: list[str] = []
    messages: list[Any] = []
    live_tool_ids: set[str] = set()
    emitted_file_ids: set[str] = set()
    files: dict[str, dict[str, Any]] = {}
    interrupted = False
    try:
        async for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            kind = str(chunk.get("type") or "")
            if kind == "tool_call_chunk":
                note_live_tool_call(chunk, live_tool_ids)
            elif kind == "tool_result":
                selected = select_turn_tool_results(chunk, live_tool_ids, emitted_file_ids)
                if selected is not None:
                    for file in _sent_files(selected, room.primary_id):
                        files.setdefault(file["url"], file)
            if kind == "token":
                text.append(str(chunk.get("content") or ""))
            elif kind in {"state_update", "state_snapshot", "done", "tool_result"}:
                raw_data = chunk.get("data")
                data = raw_data if isinstance(raw_data, dict) else chunk
                if isinstance(data.get("messages"), list):
                    updates = data["messages"]
                    if kind == "state_snapshot":
                        messages = updates
                    else:
                        for message in updates:
                            value = (
                                message.get("data", message)
                                if isinstance(message, dict)
                                else message
                            )
                            identity = (
                                value.get("id")
                                if isinstance(value, dict)
                                else getattr(value, "id", None)
                            )
                            positions = {
                                str(item.get("data", item).get("id"))
                                if isinstance(item, dict)
                                else str(getattr(item, "id", "")): index
                                for index, item in enumerate(messages)
                            }
                            if identity and str(identity) in positions:
                                messages[positions[str(identity)]] = message
                            else:
                                messages.append(message)
            elif kind in {"hitl_required", "error"}:
                interrupted = True
                yield chunk
            elif kind in {"usage", "attachment"}:
                yield chunk
    finally:
        close = getattr(chunks, "aclose", None)
        if close is not None:
            await close()
    if interrupted:
        return
    public = public_host_message(
        messages,
        room=room,
        inbox=inbox,
        config=config,
        locale=locale,
        fallback="".join(text).strip(),
        discussion_pending=await discussion_pending() if discussion_pending is not None else False,
        attachments=list(files.values()),
    )
    if public is None:
        return
    from octop.infra.tasks.scope import current_coordinator_scope

    # A background review is a new host bubble, not a continuation of the
    # foreground acknowledgement that originally dispatched its members.
    stamp = {"team_wrapup": True} if current_coordinator_scope() is not None else {}
    if stamp:
        public.additional_kwargs.update(stamp)
    body = message_content(public)
    if body:
        yield {
            "type": "token",
            "content": body,
            "node": "agent",
            "team_final": public.additional_kwargs["team_final"],
            **stamp,
        }
    for file in files.values():
        yield {
            "type": "attachment",
            "kind": "file",
            "url": file["url"],
            "path": file["workspace_path"],
            "filename": file["filename"],
            "mime_type": file.get("media_type", ""),
            **stamp,
        }
    yield {"type": "state_update", "node": "agent", "data": {"messages": [public]}, **stamp}
    yield {"type": "done", "messages": [public], **stamp}


def public_host_message(
    messages: list[Any],
    *,
    room: Any,
    inbox: Any,
    config: dict[str, Any],
    locale: str,
    fallback: str = "",
    discussion_pending: bool = False,
    attachments: list[dict[str, Any]] | None = None,
) -> AIMessage | None:
    current: list[Any] = []
    for message in messages:
        if message_role(message) in {"human", "user", "system"}:
            current = []
        else:
            current.append(message)
    created, summary = _task_decisions(current)
    if pending_for_request(inbox, room, config) or created:
        body = tr("teams.public_host_dispatch", locale)
        final = False
    elif summary is not None:
        body = summary["summary"] or _answer_text(current)
        final = True
    elif discussion_pending:
        body = _answer_text(current) or fallback
        final = False
    else:
        body = _answer_text(current)
        body = body or (fallback if not messages else "")
        final = True
    if not body and not attachments:
        return None
    return AIMessage(
        content=([{"type": "text", "text": body}] if body else []) + attachments
        if attachments
        else body,
        id=(
            scope_summary_id(summary["scope_id"], summary["signature"], body)
            if final and summary
            else f"team-public:{new_ulid()}"
        ),
        additional_kwargs={
            "speaker_agent_id": room.primary_id,
            "team_dialogue_kind": "host",
            "team_final": final,
            CHECKPOINT_TS_KEY: int(time.time() * 1000),
        },
    )


def scope_summary_id(scope_id: str, signature: str, summary: str) -> str:
    token = signature or hashlib.sha256(summary.encode()).hexdigest()
    return f"task-summary:{scope_id}:{token}"


def _answer_text(messages: list[Any]) -> str:
    answers = []
    for message in messages:
        data = message.get("data", message) if isinstance(message, dict) else message
        calls = (
            data.get("tool_calls") if isinstance(data, dict) else getattr(data, "tool_calls", None)
        )
        if not calls:
            answers.append(message)
    return extract_call_response({"messages": answers})


def _task_decisions(messages: list[Any]) -> tuple[bool, dict[str, str] | None]:
    calls: dict[str, dict[str, Any]] = {}
    overviews: set[str] = set()
    created = False
    summary = None
    for message in messages:
        data = message.get("data", message) if isinstance(message, dict) else message
        field = (
            data.get
            if isinstance(data, dict)
            else lambda key, default=None, data=data: getattr(data, key, default)
        )
        for call in field("tool_calls", []) or []:
            if call.get("name") == "expert_tasks":
                calls[str(call.get("id") or "")] = call.get("args") or {}
            elif call.get("name") == "team_overview":
                overviews.add(str(call.get("id") or ""))
        call_id = str(field("tool_call_id") or "")
        arguments = calls.get(call_id)
        if not arguments and call_id not in overviews:
            continue
        try:
            result = json.loads(message_content(data))
        except (ValueError, TypeError):
            continue
        if not isinstance(result, dict):
            continue
        if call_id in overviews:
            if (
                result.get("mode") == "interactive_team_overview"
                and result.get("status") == "pending"
                and result.get("scope_id")
                and result.get("tasks")
            ):
                created = True
                summary = None
            continue
        assert arguments is not None
        if (
            arguments.get("action") in {"create", "retry"}
            and result.get("state") in _PENDING
            and not result.get("discussion_question_deferred")
        ):
            created = True
            summary = None
        if arguments.get("action") == "decide" and result.get("recorded") is True:
            summary = None
            if result.get("decision") == "ready" and result.get("scope_id"):
                created = False
                summary = {
                    "scope_id": str(result["scope_id"]),
                    "signature": str(result.get("review_signature") or ""),
                    "summary": str(result.get("summary", arguments.get("summary")) or ""),
                }
    return created, summary


class TeamReports:
    """Keep full evidence out of the public room until the host synthesizes it."""

    def __init__(self) -> None:
        self._rounds: dict[tuple[str, str, str, str], dict[str, dict[str, Any]]] = {}

    def collect(self, message: Any, result: str | None, error: str | None) -> None:
        reports = self._rounds.setdefault(round_key(message), {})
        reports[message.id] = {
            "job_id": message.id,
            "agent_id": message.target_agent_id,
            "task": message.message,
            "result": result,
            "error": error,
            "execution_thread_id": (message.metadata or {}).get("octop_peer_thread_id"),
        }

    def read(self, message: Any) -> list[dict[str, Any]]:
        return list(self._rounds.get(round_key(message), {}).values())

    def finish(self, message: Any) -> None:
        self._rounds.pop(round_key(message), None)
