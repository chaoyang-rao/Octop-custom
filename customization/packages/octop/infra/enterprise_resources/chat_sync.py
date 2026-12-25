"""Account-scoped cross-device chat history sync (messages only; never local files)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, Field

from octop.infra.auth.enterprise import CENTER_PATH, client_for
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.thread_messages import ThreadMessageInput
from octop.infra.enterprise_resources.models import StrictModel
from octop.infra.errors import OctopError
from octop.infra.users.identity import User


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


logger = logging.getLogger(__name__)

CHAT_SYNC_PUSH_PATH = CENTER_PATH + "/chat-sync/push"
CHAT_SYNC_PULL_PATH = CENTER_PATH + "/chat-sync/pull"
_MAX_PUSH_BYTES = 2_000_000
_MAX_MESSAGES = 2000
_MAX_MESSAGE_JSON_BYTES = 64 * 1024
_MAX_TEXT_CHARS = 24_000
_SYNC_INTERVAL_SECONDS = 45.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS synced_threads (
    subject TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    title TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    last_active INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (subject, thread_id)
);
CREATE INDEX IF NOT EXISTS idx_synced_threads_subject_updated
    ON synced_threads(subject, updated_at);
CREATE TABLE IF NOT EXISTS synced_messages (
    subject TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    message_id TEXT,
    role TEXT NOT NULL,
    message_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (subject, thread_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_synced_messages_subject_thread
    ON synced_messages(subject, thread_id, seq);
"""


class SyncedMessage(StrictModel):
    seq: int = Field(ge=1)
    message_id: str | None = Field(default=None, max_length=256)
    role: str = Field(min_length=1, max_length=32)
    message_json: str = Field(min_length=2, max_length=_MAX_MESSAGE_JSON_BYTES)
    created_at: int = Field(ge=0)


class SyncedThread(StrictModel):
    thread_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, max_length=200)
    pinned: bool = False
    archived: bool = False
    created_at: int = Field(ge=0)
    last_active: int = Field(ge=0)
    updated_at: int = Field(ge=0)
    messages: list[SyncedMessage] = Field(default_factory=list, max_length=_MAX_MESSAGES)


class ChatSyncPushRequest(StrictModel):
    threads: list[SyncedThread] = Field(default_factory=list, max_length=100)


class ChatSyncPushResponse(BaseModel):
    accepted_threads: int
    accepted_messages: int
    server_ts: int


class ChatSyncPullResponse(BaseModel):
    more_messages: dict[str, int] = Field(default_factory=dict)
    threads: list[SyncedThread]
    server_ts: int


def _clip_str(value: str, limit: int = _MAX_TEXT_CHARS) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "…"


def _sanitize_content(content: Any) -> Any:
    """Keep text/reasoning; drop local file blobs and data URIs."""
    if isinstance(content, str):
        return _clip_str(content)
    if isinstance(content, list):
        cleaned: list[Any] = []
        for item in content:
            if isinstance(item, str):
                cleaned.append(_clip_str(item))
            elif isinstance(item, dict):
                kind = str(item.get("type") or "")
                if kind in {"text", "reasoning", "thinking"}:
                    copy = dict(item)
                    if isinstance(copy.get("text"), str):
                        copy["text"] = _clip_str(copy["text"])
                    if isinstance(copy.get("thinking"), str):
                        copy["thinking"] = _clip_str(copy["thinking"])
                    cleaned.append(copy)
                elif kind in {"image", "image_url", "file", "audio", "video"}:
                    # Exclude local file binaries/paths; keep a lightweight text note.
                    cleaned.append({"type": "text", "text": f"[{kind} omitted from cloud sync]"})
        return cleaned
    return ""


def sanitize_message_wire(raw_json: str) -> str | None:
    """Strip local paths, attachments, and oversized binary blobs before cloud sync."""
    try:
        wire = json.loads(raw_json)
    except ValueError:
        return None
    if not isinstance(wire, dict):
        return None
    msg_type = str(wire.get("type") or "").strip().lower()
    data = wire.get("data")
    if not msg_type or not isinstance(data, dict):
        return None
    clean_data: dict[str, Any] = {
        "content": _sanitize_content(data.get("content", "")),
    }
    for key in ("id", "name", "tool_call_id", "status"):
        if key in data and isinstance(data[key], str):
            clean_data[key] = data[key][:256]
    if isinstance(data.get("tool_calls"), list):
        calls = []
        for call in data["tool_calls"][:20]:
            if isinstance(call, dict):
                calls.append(
                    {
                        "id": str(call.get("id") or "")[:128],
                        "name": str(call.get("name") or "")[:128],
                        "args": {},
                    }
                )
        if calls:
            clean_data["tool_calls"] = calls
    extra = data.get("additional_kwargs")
    if isinstance(extra, dict):
        kept_extra: dict[str, Any] = {}
        for key in ("checkpoint_ts", "speaker_agent_id", "reasoning_content"):
            val = extra.get(key)
            if isinstance(val, (int, float)):
                kept_extra[key] = val
            elif isinstance(val, str):
                kept_extra[key] = _clip_str(val, 8000)
        if kept_extra:
            clean_data["additional_kwargs"] = kept_extra
    payload = json.dumps(
        {"type": msg_type, "data": clean_data},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(payload.encode("utf-8")) > _MAX_MESSAGE_JSON_BYTES:
        fallback_text = _clip_str(_extract_text(clean_data.get("content", "")), 4000)
        payload = json.dumps(
            {"type": msg_type, "data": {"content": fallback_text, "id": clean_data.get("id")}},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return payload


class EnterpriseChatSyncStore:
    """Enterprise-center SQLite store for member-isolated chat sync."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = SqlitePool(path)
        with self.db.connect() as conn:
            conn.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

    def push(self, subject: str, body: ChatSyncPushRequest) -> ChatSyncPushResponse:
        now = int(time.time())
        accepted_threads = 0
        accepted_messages = 0
        with self.db.transaction() as conn:
            for thread in body.threads:
                existing = conn.execute(
                    "SELECT title, last_active, created_at FROM synced_threads "
                    "WHERE subject = ? AND thread_id = ?",
                    (subject, thread.thread_id),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO synced_threads("
                        "subject, thread_id, agent_id, title, pinned, archived, "
                        "created_at, last_active, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            subject,
                            thread.thread_id,
                            thread.agent_id,
                            thread.title,
                            int(thread.pinned),
                            int(thread.archived),
                            thread.created_at,
                            thread.last_active,
                            now,
                        ),
                    )
                else:
                    merged_last = max(int(existing["last_active"]), thread.last_active)
                    merged_title = thread.title if thread.title else existing["title"]
                    conn.execute(
                        "UPDATE synced_threads SET agent_id = ?, title = ?, pinned = ?, "
                        "archived = ?, last_active = ?, updated_at = ? "
                        "WHERE subject = ? AND thread_id = ?",
                        (
                            thread.agent_id,
                            merged_title,
                            int(thread.pinned),
                            int(thread.archived),
                            merged_last,
                            now,
                            subject,
                            thread.thread_id,
                        ),
                    )
                accepted_threads += 1
                for msg in thread.messages:
                    sanitized = sanitize_message_wire(msg.message_json)
                    if sanitized is None:
                        continue
                    conn.execute(
                        "INSERT INTO synced_messages("
                        "subject, thread_id, seq, message_id, role, message_json, "
                        "created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(subject, thread_id, seq) DO UPDATE SET "
                        "message_id = excluded.message_id, role = excluded.role, "
                        "message_json = excluded.message_json, updated_at = excluded.updated_at",
                        (
                            subject,
                            thread.thread_id,
                            msg.seq,
                            msg.message_id,
                            msg.role,
                            sanitized,
                            msg.created_at,
                            now,
                        ),
                    )
                    accepted_messages += 1
        return ChatSyncPushResponse(
            accepted_threads=accepted_threads,
            accepted_messages=accepted_messages,
            server_ts=now,
        )

    def pull(
        self,
        subject: str,
        *,
        since: int = 0,
        limit: int = 100,
        thread_id: str | None = None,
        after_seq: int = 0,
    ) -> ChatSyncPullResponse:
        now = int(time.time())
        capped = max(1, min(limit, 200))
        more: dict[str, int] = {}
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT thread_id, agent_id, title, pinned, archived, "
                "created_at, last_active, updated_at "
                "FROM synced_threads WHERE subject = ? AND updated_at > ? "
                + ("AND thread_id=? " if thread_id else "")
                + "ORDER BY last_active DESC LIMIT ?",
                (subject, since, thread_id, capped) if thread_id else (subject, since, capped),
            ).fetchall()
            threads: list[SyncedThread] = []
            for row in rows:
                msg_rows = conn.execute(
                    "SELECT seq, message_id, role, message_json, created_at "
                    "FROM synced_messages WHERE subject = ? AND thread_id = ? "
                    "AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (subject, row["thread_id"], after_seq if thread_id else 0, _MAX_MESSAGES + 1),
                ).fetchall()
                if len(msg_rows) > _MAX_MESSAGES:
                    msg_rows = msg_rows[:_MAX_MESSAGES]
                    more[str(row["thread_id"])] = int(msg_rows[-1]["seq"])
                threads.append(
                    SyncedThread(
                        thread_id=str(row["thread_id"]),
                        agent_id=str(row["agent_id"]),
                        title=row["title"],
                        pinned=bool(row["pinned"]),
                        archived=bool(row["archived"]),
                        created_at=int(row["created_at"]),
                        last_active=int(row["last_active"]),
                        updated_at=int(row["updated_at"]),
                        messages=[
                            SyncedMessage(
                                seq=int(m["seq"]),
                                message_id=m["message_id"],
                                role=str(m["role"]),
                                message_json=str(m["message_json"]),
                                created_at=int(m["created_at"]),
                            )
                            for m in msg_rows
                        ],
                    )
                )
        return ChatSyncPullResponse(threads=threads, server_ts=now, more_messages=more)


def chat_sync_store_for(server: Any) -> EnterpriseChatSyncStore:
    store = getattr(server, "_enterprise_chat_sync_store", None)
    if store is None:
        store = EnterpriseChatSyncStore(Path(server.paths.root) / "enterprise-chat-sync.db")
        server._enterprise_chat_sync_store = store
    return store


def restore_synced_checkpoint_messages(
    thread_message_repo: Any,
    thread_id: str,
    *,
    max_messages: int = 40,
) -> list[HumanMessage | AIMessage]:
    """Build lightweight LangChain messages from synced history when a new machine lacks a checkpoint."""
    if thread_message_repo is None:
        return []
    if thread_message_repo.projection_status(thread_id) != "ready":
        return []
    head = int(thread_message_repo.head(thread_id))
    if head <= 0:
        return []
    start = max(0, head - max_messages)
    rows = thread_message_repo.range_rows(thread_id, start, head)
    restored: list[HumanMessage | AIMessage] = []
    for row in rows:
        try:
            wire = json.loads(row.message_json)
        except ValueError:
            continue
        if not isinstance(wire, dict):
            continue
        data = wire.get("data")
        if not isinstance(data, dict):
            continue
        text = _extract_text(data.get("content", "")).strip()
        if not text:
            continue
        msg_id = row.message_id or f"sync:{thread_id}:{row.seq}"
        if row.role in {"user", "human"}:
            restored.append(HumanMessage(content=text, id=msg_id))
        elif row.role in {"assistant", "ai"}:
            restored.append(AIMessage(content=text, id=msg_id))
    return restored


class EnterpriseChatSyncNode:
    """Client-side incremental pull/push worker bound to each member's Feishu identity."""

    def __init__(self, server: Any) -> None:
        self.server = server
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._dirty_users: set[int] = set()
        self._user_locks: dict[int, asyncio.Lock] = {}

    def _lock_for(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    def notify_dirty(self, user_id: int | None = None) -> None:
        if user_id is not None:
            self._dirty_users.add(user_id)
        self._wake.set()

    def _cursor_key(self, user_id: int) -> str:
        return f"enterprise.chat_sync.cursor.{user_id}"

    def _load_cursor(self, user_id: int, subject: str) -> dict[str, Any]:
        raw = self.server.services.settings_repo.get(self._cursor_key(user_id))
        if raw:
            with contextlib.suppress(ValueError, TypeError):
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("subject") == subject:
                    return parsed
        return {"subject": subject, "last_pull_ts": 0, "pushed_seq": {}}

    def _save_cursor(self, user_id: int, state: dict[str, Any]) -> None:
        self.server.services.settings_repo.set(
            self._cursor_key(user_id),
            json.dumps(state, separators=(",", ":")),
        )

    def _default_agent_id(self, user_id: int) -> str | None:
        agents = self.server.services.agent_repo.list_by_user(user_id, include_disabled=False)
        if not agents:
            agents = self.server.services.agent_repo.list_by_user(user_id, include_disabled=True)
        if not agents:
            return None
        return str(agents[0].agent_id)

    def _apply_pulled_threads(self, user_id: int, pulled: ChatSyncPullResponse) -> int:
        if not pulled.threads:
            return 0
        services = self.server.services
        owned_agents = {
            row.agent_id for row in services.agent_repo.list_by_user(user_id, include_disabled=True)
        }
        fallback_agent = self._default_agent_id(user_id)
        if not fallback_agent:
            return 0
        applied = 0
        for remote in pulled.threads:
            target_agent = remote.agent_id if remote.agent_id in owned_agents else fallback_agent
            existing = services.thread_repo.get(remote.thread_id)
            if existing is None:
                services.thread_repo.insert(
                    thread_id=remote.thread_id,
                    agent_id=target_agent,
                    user_id=user_id,
                    channel_type="dashboard",
                    session_key=f"sync:{remote.thread_id}",
                    title=remote.title,
                    last_active=remote.last_active,
                )
                with services.db.transaction() as conn:
                    conn.execute(
                        "UPDATE threads SET created_at = ?, pinned = ?, archived = ? "
                        "WHERE thread_id = ?",
                        (
                            remote.created_at,
                            int(remote.pinned),
                            int(remote.archived),
                            remote.thread_id,
                        ),
                    )
            elif existing.user_id != user_id:
                continue
            else:
                if remote.last_active > existing.last_active or (
                    remote.title and not existing.title
                ):
                    with services.db.transaction() as conn:
                        conn.execute(
                            "UPDATE threads SET title = COALESCE(?, title), "
                            "last_active = MAX(last_active, ?), pinned = ?, archived = ? "
                            "WHERE thread_id = ?",
                            (
                                remote.title,
                                remote.last_active,
                                int(remote.pinned),
                                int(remote.archived),
                                remote.thread_id,
                            ),
                        )
            if remote.messages:
                local_head = int(services.thread_message_repo.head(remote.thread_id))
                new_inputs = [
                    ThreadMessageInput(
                        message_id=msg.message_id or f"sync:{remote.thread_id}:{msg.seq}",
                        role=msg.role,
                        message_json=msg.message_json,
                        created_at=msg.created_at,
                    )
                    for msg in remote.messages
                    if msg.seq > local_head
                ]
                if new_inputs:
                    services.thread_message_repo.append_legacy_interval(
                        remote.thread_id, new_inputs
                    )
                services.thread_message_repo.mark_projection(remote.thread_id, "ready")
            applied += 1
        return applied

    def _collect_local_changes(
        self, user_id: int, pushed_seq: dict[str, int]
    ) -> list[ChatSyncPushRequest]:
        services = self.server.services
        archive = getattr(getattr(self.server, "app_runtime", None), "history_archive", None)
        pairs = services.thread_repo.list_for_user(user_id)
        batches: list[ChatSyncPushRequest] = []
        batch = ChatSyncPushRequest()
        empty_size = len(batch.model_dump_json().encode())
        size = empty_size
        for _agent_id, thread_id in pairs:
            row = services.thread_repo.get(thread_id)
            if row is None or row.user_id != user_id:
                continue
            raw_messages: list[tuple[int, str | None, str, str, int]] = []
            if archive is not None:
                segments = archive.store.segments(thread_id)
                if segments:
                    docs = archive.store.documents(thread_id, "message")
                    for idx, doc in enumerate(docs, start=1):
                        wire = doc.get("value")
                        if not isinstance(wire, dict):
                            continue
                        msg_type = str(wire.get("type") or "")
                        role = (
                            "user"
                            if msg_type == "human"
                            else "assistant"
                            if msg_type == "ai"
                            else msg_type or "assistant"
                        )
                        raw_data = wire.get("data")
                        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                        msg_id = data.get("id") if isinstance(data.get("id"), str) else None
                        raw_messages.append(
                            (
                                idx,
                                msg_id,
                                role,
                                json.dumps(wire, ensure_ascii=False, separators=(",", ":")),
                                row.last_active,
                            )
                        )
            if not raw_messages:
                head = int(services.thread_message_repo.head(thread_id))
                if head > 0:
                    prev_seq = int(pushed_seq.get(thread_id, 0))
                    if head <= prev_seq:
                        continue
                    rows = services.thread_message_repo.range_rows(thread_id, prev_seq, head)
                    for item in rows:
                        raw_messages.append(
                            (
                                item.seq,
                                item.message_id,
                                item.role,
                                item.message_json,
                                item.created_at,
                            )
                        )
            if not raw_messages:
                continue
            prev_seq = int(pushed_seq.get(thread_id, 0))
            template = SyncedThread(
                thread_id=row.thread_id,
                agent_id=row.agent_id,
                title=row.title[:200] if row.title else None,
                pinned=row.pinned,
                archived=row.archived,
                created_at=max(0, int(row.created_at)),
                last_active=max(0, int(row.last_active)),
                updated_at=max(0, int(row.last_active)),
            )
            header_size = len(template.model_dump_json().encode())
            part: SyncedThread | None = None
            for seq, msg_id, role, raw_json, created_at in raw_messages:
                if seq <= prev_seq:
                    continue
                sanitized = sanitize_message_wire(raw_json)
                if sanitized is None:
                    continue
                message = SyncedMessage(
                    seq=seq,
                    message_id=msg_id,
                    role=role[:32],
                    message_json=sanitized,
                    created_at=max(0, int(created_at)),
                )
                # httpx encodes compact UTF-8 JSON. Include envelope, escapes and commas.
                message_size = len(message.model_dump_json().encode())
                overhead = 1 if part else header_size + int(bool(batch.threads))
                if (
                    size + overhead + message_size > _MAX_PUSH_BYTES
                    or (part is not None and len(part.messages) >= _MAX_MESSAGES)
                    or (part is None and len(batch.threads) >= 50)
                ):
                    batches.append(batch)
                    batch = ChatSyncPushRequest()
                    size = empty_size
                    part = None
                if part is None:
                    part = template.model_copy(update={"messages": []})
                    size += header_size + int(bool(batch.threads))
                    batch.threads.append(part)
                size += message_size + int(bool(part.messages))
                part.messages.append(message)
        if batch.threads:
            batches.append(batch)
        return batches

    async def sync_user(self, user: User) -> dict[str, int]:
        client = client_for(self.server)
        if client is None:
            return {"pulled": 0, "pushed": 0}
        async with self._lock_for(user.id):
            state = await asyncio.to_thread(client._state, user.id)
            subject = str(state["subject"])
            token = str(state["token"])
            cursor = await asyncio.to_thread(self._load_cursor, user.id, subject)
            last_pull = int(cursor.get("last_pull_ts", 0))
            pulled_count = 0
            pushed_count = 0

            # 1. Pull remote threads/messages updated since last_pull.
            pull_raw = await client._remote(
                "GET",
                f"{CHAT_SYNC_PULL_PATH}?{urlencode({'since': last_pull, 'limit': 100})}",
                token=token,
            )
            pulled = ChatSyncPullResponse.model_validate(pull_raw)
            pushed_seq = dict(cursor.get("pushed_seq") or {})

            async def apply_page(page: ChatSyncPullResponse) -> int:
                applied = await asyncio.to_thread(self._apply_pulled_threads, user.id, page)
                for remote in page.threads:
                    if remote.messages:
                        pushed_seq[remote.thread_id] = max(
                            int(pushed_seq.get(remote.thread_id, 0)),
                            max(m.seq for m in remote.messages),
                        )
                return applied

            pulled_count = await apply_page(pulled)
            for thread_id, after in pulled.more_messages.items():
                while after:
                    query = urlencode({"thread_id": thread_id, "after_seq": after, "limit": 1})
                    page = ChatSyncPullResponse.model_validate(
                        await client._remote("GET", f"{CHAT_SYNC_PULL_PATH}?{query}", token=token)
                    )
                    following = page.more_messages.get(thread_id, 0)
                    if (following and following <= after) or any(
                        t.thread_id != thread_id for t in page.threads
                    ):
                        raise ValueError("Invalid chat sync continuation")
                    await apply_page(page)
                    after = following
            cursor["last_pull_ts"] = max(last_pull, pulled.server_ts)
            cursor["pushed_seq"] = pushed_seq

            # 2. Push local message deltas to enterprise center.
            batches = await asyncio.to_thread(self._collect_local_changes, user.id, pushed_seq)
            for batch in batches:
                push_resp = await client._remote(
                    "POST",
                    CHAT_SYNC_PUSH_PATH,
                    token=token,
                    body=batch.model_dump(mode="json"),
                )
                validated = ChatSyncPushResponse.model_validate(push_resp)
                if validated.accepted_threads != len(
                    batch.threads
                ) or validated.accepted_messages != sum(
                    len(thread.messages) for thread in batch.threads
                ):
                    raise ValueError("Incomplete chat sync acknowledgement")
                for thread in batch.threads:
                    pushed_seq[thread.thread_id] = thread.messages[-1].seq
                pushed_count += validated.accepted_threads
                await asyncio.to_thread(self._save_cursor, user.id, cursor)
            if not batches:
                await asyncio.to_thread(self._save_cursor, user.id, cursor)
            return {"pulled": pulled_count, "pushed": pushed_count}

    async def sync_user_best_effort(self, user: User) -> None:
        try:
            await self.sync_user(user)
        except (OctopError, ValueError, OSError):
            logger.debug("enterprise chat sync skipped for user=%s", user.id, exc_info=True)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="enterprise-chat-sync")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                rows = await asyncio.to_thread(self.server.services.user_repo.list)
                dirty = set(self._dirty_users)
                self._dirty_users.clear()
                target_ids = dirty or {row.id for row in rows}
                for uid in target_ids:
                    user = await asyncio.to_thread(self.server.user_manager.get_by_id, uid)
                    if user is not None:
                        await self.sync_user_best_effort(user)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("enterprise chat sync cycle failed", exc_info=True)
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=_SYNC_INTERVAL_SECONDS)


def chat_sync_for(server: Any) -> EnterpriseChatSyncNode:
    worker = getattr(server, "_enterprise_chat_sync", None)
    if worker is None:
        worker = EnterpriseChatSyncNode(server)
        server._enterprise_chat_sync = worker
    return worker
