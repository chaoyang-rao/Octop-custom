"""Personal meeting-todo follow-up stored in settings, scoped by member and meeting."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from octop.infra.auth.enterprise import client_for
from octop.infra.enterprise_resources.models import canonical
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.knowledge.meeting_vault import MeetingVault, read_company_meeting_library
from octop.infra.knowledge.meetings import meetings_for
from octop.infra.users.identity import User

STORE_PREFIX = "knowledge.meetings.todos.u"
UPCOMING_DAYS = 3
MAX_ITEMS_PER_MEETING = 100
MAX_TEXT = 20000
MAX_TITLE = 200
MAX_OWNER = 80
MAX_EXCERPT = 400
PASTE_MEETING_ID = "paste"
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_DATE = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?")
_MD_DATE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})日")
_HEADING = re.compile(
    r"^(?:#{1,6}\s*)?(?:[一二三四五六七八九0-9]+[、.．]\s*)?(?:会议待办|行动项|待办事项|待办|下一步|action items?|todos?|next steps)\s*[:：]?\s*$",
    re.I,
)
_CHECKBOX = re.compile(r"^\s*[-*]\s*\[ \]\s*(.+)$")
_BULLET = re.compile(r"^\s*(?:[-*]|\d+[、.．])\s+(.+)$")
_OWNER_HINT = re.compile(
    r"(?:负责人|责任人|owner|assignee)\s*[:：]\s*([^\s,，;；)）]+)",
    re.I,
)
_DUE_HINT = re.compile(
    r"(?:截止(?:时间|日期)?|到期(?:日)?|due|deadline)\s*[:：]?\s*([0-9]{4}[-/.年][0-9]{1,2}[-/.月][0-9]{1,2}日?|[0-9]{1,2}月[0-9]{1,2}日)",
    re.I,
)
_TITLE_HEADERS = {"事项", "行动项", "待办", "任务", "item", "action", "task", "title"}
_OWNER_HEADERS = {"负责人", "责任人", "owner", "assignee"}
_DUE_HEADERS = {"截止", "截止时间", "截止日期", "到期", "到期日", "due", "deadline", "due date"}
_SUMMARY_MARKERS = ("会议纪要", "meeting minutes")
_TRANSCRIPT_MARKERS = ("原始转录", "transcript")
_PENDING_OWNERS = {"", "待确认", "tbd", "n/a", "-", "—"}

AccessFn = Callable[[User], Awaitable[dict[str, Any]]]
LibraryFn = Callable[[User], Awaitable[dict[str, Any]]]
DocumentFn = Callable[[User, str], Awaitable[str]]
NowFn = Callable[[], datetime]


def store_meeting_key(user_id: str, meeting_id: str) -> str:
    return f"{STORE_PREFIX}{user_id}.m{_safe_meeting_id(meeting_id)}"


def _safe_meeting_id(meeting_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "", meeting_id.strip())[:80]
    return cleaned or PASTE_MEETING_ID


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def server_today(timezone_name: str, now: datetime | None = None) -> date:
    current = now or datetime.now(_zone(timezone_name))
    if current.tzinfo is None:
        current = current.replace(tzinfo=_zone(timezone_name))
    return current.astimezone(_zone(timezone_name)).date()


def is_summary_document(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].casefold()
    if any(marker in name for marker in _TRANSCRIPT_MARKERS) and not any(
        marker in name for marker in _SUMMARY_MARKERS
    ):
        return False
    return any(marker in name for marker in _SUMMARY_MARKERS)


def meeting_id_from_path(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    match = re.match(r"^([0-9]{1,40})-", name)
    if match:
        return match.group(1)
    tagged = re.search(r'octop_meeting:\s*"([^"]+)"', path)
    return tagged.group(1) if tagged else PASTE_MEETING_ID


def meeting_id_from_text(text: str, fallback: str) -> str:
    tagged = re.search(r'octop_meeting:\s*"([^"]+)"', text)
    return tagged.group(1) if tagged else fallback


def parse_due_date(raw: str, *, today: str) -> str:
    value = (raw or "").strip()
    if not value or value in _PENDING_OWNERS:
        return ""
    iso = _ISO_DATE.search(value)
    if iso:
        return _valid_date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    month_day = _MD_DATE.search(value)
    if month_day:
        year = int(today[:4]) if _DATE.match(today) else date.today().year
        parsed = _valid_date(year, int(month_day.group(1)), int(month_day.group(2)))
        if parsed and parsed < today:
            parsed = _valid_date(year + 1, int(month_day.group(1)), int(month_day.group(2)))
        return parsed
    return ""


def _valid_date(year: int, month: int, day: int) -> str:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def _normalize_title(title: str) -> str:
    return re.sub(r"\s+", "", title).casefold()


def _clean_owner(raw: str, default_owner: str) -> str:
    owner = (raw or "").strip()
    if owner.casefold() in _PENDING_OWNERS:
        return default_owner
    return owner[:MAX_OWNER]


def _strip_hints(text: str) -> str:
    cleaned = _OWNER_HINT.sub("", text)
    cleaned = _DUE_HINT.sub("", cleaned)
    cleaned = re.sub(r"[（(][^）)]*[）)]", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" -|:：;；,，")


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if not stripped.startswith("|"):
        return []
    return [cell.strip() for cell in stripped.strip("|").split("|")]


def _header_map(cells: list[str]) -> dict[str, int] | None:
    mapping: dict[str, int] = {}
    for index, cell in enumerate(cells):
        key = cell.strip().casefold()
        if key in _TITLE_HEADERS:
            mapping["title"] = index
        elif key in _OWNER_HEADERS:
            mapping["owner"] = index
        elif key in _DUE_HEADERS:
            mapping["due"] = index
    return mapping if "title" in mapping else None


def extract_candidates(text: str, *, default_owner: str, today: str) -> list[dict[str, str]]:
    """Pull editable todo candidates from minutes without calling external services."""
    source = (text or "")[:MAX_TEXT]
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    in_action_section = False
    table_map: dict[str, int] | None = None

    def add(title: str, owner: str = "", due: str = "", excerpt: str = "") -> None:
        cleaned = _strip_hints(title)[:MAX_TITLE]
        if not cleaned:
            return
        key = _normalize_title(cleaned)
        if key in seen:
            return
        seen.add(key)
        found.append(
            {
                "title": cleaned,
                "owner": _clean_owner(owner, default_owner),
                "due_date": parse_due_date(due, today=today),
                "excerpt": (excerpt or title).strip()[:MAX_EXCERPT],
            }
        )

    for raw_line in source.splitlines():
        line = raw_line.strip()
        if not line:
            table_map = None
            continue
        if re.match(r"^[-*]\s*\[[xX]\]", line):
            continue
        if _HEADING.match(line.replace("**", "")):
            in_action_section = True
            table_map = None
            continue
        if line.startswith("#"):
            in_action_section = False
            table_map = None
            continue
        cells = _split_table_row(raw_line)
        if cells:
            if all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "") or "-") for cell in cells):
                continue
            headers = _header_map(cells)
            if headers:
                table_map = headers
                in_action_section = True
                continue
            if table_map:
                title = cells[table_map["title"]] if table_map["title"] < len(cells) else ""
                owner = (
                    cells[table_map["owner"]]
                    if "owner" in table_map and table_map["owner"] < len(cells)
                    else ""
                )
                due = (
                    cells[table_map["due"]]
                    if "due" in table_map and table_map["due"] < len(cells)
                    else ""
                )
                add(title, owner, due, raw_line)
            continue
        table_map = None
        checkbox = _CHECKBOX.match(raw_line)
        bullet = _BULLET.match(raw_line) if in_action_section else None
        body = checkbox.group(1) if checkbox else (bullet.group(1) if bullet else "")
        if not body:
            labeled = re.match(r"^(?:待办|行动项|todo|action)\s*[:：]\s*(.+)$", line, re.I)
            body = labeled.group(1) if labeled else ""
        if not body:
            continue
        owner_match = _OWNER_HINT.search(body)
        due_match = _DUE_HINT.search(body)
        add(
            body,
            owner_match.group(1) if owner_match else "",
            due_match.group(1) if due_match else "",
            body,
        )
    return found


def reminder_kind(due_date: str, today: str) -> str | None:
    if not _DATE.match(due_date) or not _DATE.match(today):
        return None
    due = date.fromisoformat(due_date)
    current = date.fromisoformat(today)
    if due < current:
        return "overdue"
    if due == current:
        return "due"
    if due <= current + timedelta(days=UPCOMING_DAYS):
        return "upcoming"
    return None


class MeetingTodos:
    def __init__(
        self,
        *,
        settings: Any,
        timezone: str,
        access: AccessFn,
        library: LibraryFn,
        document: DocumentFn,
        now: NowFn | None = None,
    ) -> None:
        self.settings = settings
        self.timezone = timezone or "UTC"
        self._access = access
        self._library = library
        self._document = document
        self._now = now or (lambda: datetime.now(_zone(self.timezone)))

    def today(self) -> str:
        return server_today(self.timezone, self._now()).isoformat()

    async def _require_access(self, user: User) -> dict[str, Any]:
        access = await self._access(user)
        if not access.get("enabled"):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        return access

    async def _scope(self, user: User, *, optional: bool = False) -> str:
        try:
            kb = (await self._require_access(user)).get("kb_id")
            if not kb:
                raise OctopError.localized(ErrorCode.FORBIDDEN)
        except OctopError:
            if optional:
                return ""
            raise
        key = canonical([user.username, kb]).encode()
        return f"{user.id}.{hashlib.sha256(key).hexdigest()}"

    def _load_index(self, user_id: str) -> list[str]:
        prefix = f"{STORE_PREFIX}{user_id}.m"
        return [key[len(prefix) :] for key in self.settings.keys_with_prefix(prefix)]

    def _load_meeting(
        self, user_id: str, meeting_id: str
    ) -> tuple[str | None, list[dict[str, Any]]]:
        raw = self.settings.get(store_meeting_key(user_id, meeting_id))
        try:
            value = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return raw, []
        if not isinstance(value, list):
            return raw, []
        return raw, [item for item in value if isinstance(item, dict)]

    def _save_meeting(
        self, user_id: str, meeting_id: str, raw: str | None, items: list[dict[str, Any]]
    ) -> None:
        payload = canonical(items)
        key = store_meeting_key(user_id, meeting_id)
        if not self.settings.compare_and_set(key, raw, payload):
            raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_CONFLICT)

    def _all_items(self, user_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for meeting_id in self._load_index(user_id):
            _, rows = self._load_meeting(user_id, meeting_id)
            items.extend(rows)
        items.sort(
            key=lambda row: (str(row.get("due_date") or "9999-99-99"), str(row.get("title")))
        )
        return items

    def _public_item(self, item: dict[str, Any]) -> dict[str, Any]:
        today = self.today()
        due = str(item.get("due_date") or "")
        return {
            "id": item.get("id"),
            "title": item.get("title"),
            "owner": item.get("owner"),
            "due_date": due,
            "status": item.get("status") or "open",
            "meeting_id": item.get("meeting_id") or PASTE_MEETING_ID,
            "source_doc_id": item.get("source_doc_id") or "",
            "source_kind": item.get("source_kind") or "paste",
            "excerpt": item.get("excerpt") or "",
            "kind": reminder_kind(due, today) if item.get("status") != "done" else None,
            "created_on": item.get("created_on") or "",
        }

    async def list_summaries(self, user: User) -> dict[str, Any]:
        await self._require_access(user)
        library = await self._library(user)
        files = [
            {"id": row["id"], "path": row["path"], "meeting_id": meeting_id_from_path(row["path"])}
            for row in library.get("files", [])
            if is_summary_document(str(row.get("path") or ""))
        ]
        return {"name": library.get("name") or "", "files": files}

    async def extract(
        self, user: User, *, document_id: str | None = None, text: str | None = None
    ) -> dict[str, Any]:
        scope = await self._scope(user)
        today = self.today()
        default_owner = user.label
        meeting_id = PASTE_MEETING_ID
        source_kind = "paste"
        source_doc_id = ""
        body = (text or "").strip()
        if document_id:
            library = await self._library(user)
            match = next(
                (row for row in library.get("files", []) if str(row.get("id")) == document_id),
                None,
            )
            if match is None:
                raise OctopError.localized(ErrorCode.KNOWLEDGE_NOT_FOUND)
            path = str(match.get("path") or "")
            if not is_summary_document(path):
                raise OctopError.localized(ErrorCode.KNOWLEDGE_FORBIDDEN)
            body = await self._document(user, document_id)
            meeting_id = meeting_id_from_text(body, meeting_id_from_path(path))
            source_kind = "summary"
            source_doc_id = document_id
        if not body:
            raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
        candidates = extract_candidates(body, default_owner=default_owner, today=today)
        existing = {
            (
                str(item.get("meeting_id") or PASTE_MEETING_ID),
                _normalize_title(str(item.get("title") or "")),
                str(item.get("due_date") or ""),
            )
            for item in await asyncio.to_thread(self._all_items, scope)
            if item.get("status") != "done" and item.get("created_on") == today
        }
        visible = []
        for candidate in candidates:
            key = (meeting_id, _normalize_title(candidate["title"]), candidate["due_date"])
            visible.append({**candidate, "duplicate": key in existing, "meeting_id": meeting_id})
        return {
            "today": today,
            "timezone": self.timezone,
            "meeting_id": meeting_id,
            "source_kind": source_kind,
            "source_doc_id": source_doc_id,
            "candidates": visible,
        }

    async def confirm(self, user: User, items: list[dict[str, Any]]) -> dict[str, Any]:
        scope = await self._scope(user)
        today = self.today()
        created: list[dict[str, Any]] = []
        skipped = 0
        for raw in items:
            title = str(raw.get("title") or "").strip()[:MAX_TITLE]
            owner = _clean_owner(str(raw.get("owner") or ""), user.label)
            due = parse_due_date(str(raw.get("due_date") or ""), today=today)
            meeting_id = _safe_meeting_id(str(raw.get("meeting_id") or PASTE_MEETING_ID))
            if not title or not due:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
            stored_raw, stored = await asyncio.to_thread(self._load_meeting, scope, meeting_id)
            if len(stored) >= MAX_ITEMS_PER_MEETING:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
            duplicate = any(
                item.get("status") != "done"
                and item.get("created_on") == today
                and _normalize_title(str(item.get("title") or "")) == _normalize_title(title)
                and str(item.get("due_date") or "") == due
                for item in stored
            )
            if duplicate:
                skipped += 1
                continue
            record = {
                "id": uuid.uuid4().hex,
                "title": title,
                "owner": owner,
                "due_date": due,
                "status": "open",
                "meeting_id": meeting_id,
                "source_doc_id": str(raw.get("source_doc_id") or "")[:80],
                "source_kind": "summary" if raw.get("source_doc_id") else "paste",
                "excerpt": str(raw.get("excerpt") or "")[:MAX_EXCERPT],
                "created_on": today,
                "reminded_on": "",
            }
            stored.append(record)
            await asyncio.to_thread(self._save_meeting, scope, meeting_id, stored_raw, stored)
            created.append(self._public_item(record))
        return {"items": created, "skipped": skipped, "today": today, "timezone": self.timezone}

    async def list_items(self, user: User) -> dict[str, Any]:
        payload = {"access": False, "today": self.today(), "timezone": self.timezone, "items": []}
        scope = await self._scope(user, optional=True)
        if not scope:
            return payload
        payload["access"] = True
        payload["items"] = [
            self._public_item(item) for item in await asyncio.to_thread(self._all_items, scope)
        ]
        return payload

    def _find(
        self, user_id: str, todo_id: str
    ) -> tuple[str, str | None, list[dict[str, Any]], int]:
        for meeting_id in self._load_index(user_id):
            raw, items = self._load_meeting(user_id, meeting_id)
            for index, item in enumerate(items):
                if item.get("id") == todo_id:
                    return meeting_id, raw, items, index
        raise OctopError.localized(ErrorCode.NOT_FOUND)

    async def update(
        self,
        user: User,
        todo_id: str,
        *,
        title: str | None = None,
        owner: str | None = None,
        due_date: str | None = None,
        status: str | None = None,
        postpone_days: int | None = None,
    ) -> dict[str, Any]:
        scope = await self._scope(user)
        meeting_id, raw, items, index = await asyncio.to_thread(self._find, scope, todo_id)
        item = dict(items[index])
        today = self.today()
        if title is not None:
            cleaned = title.strip()[:MAX_TITLE]
            if not cleaned:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
            item["title"] = cleaned
        if owner is not None:
            item["owner"] = _clean_owner(owner, user.label)
        if due_date is not None:
            parsed = parse_due_date(due_date, today=today)
            if not parsed:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
            item["due_date"] = parsed
            item["reminded_on"] = ""
        if postpone_days is not None:
            if postpone_days < 1 or postpone_days > 365 or item.get("status") == "done":
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
            base = parse_due_date(str(item.get("due_date") or today), today=today) or today
            item["due_date"] = (
                max(date.fromisoformat(base), date.fromisoformat(today))
                + timedelta(days=postpone_days)
            ).isoformat()
            item["reminded_on"] = ""
        if status is not None:
            if status not in {"open", "done"}:
                raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
            item["status"] = status
        items[index] = item
        await asyncio.to_thread(self._save_meeting, scope, meeting_id, raw, items)
        return self._public_item(item)

    async def reminders(self, user: User) -> dict[str, Any]:
        payload = {"access": False, "today": self.today(), "timezone": self.timezone, "items": []}
        scope = await self._scope(user, optional=True)
        if not scope:
            return payload
        today = self.today()
        items = []
        for item in await asyncio.to_thread(self._all_items, scope):
            if item.get("status") == "done" or item.get("reminded_on") == today:
                continue
            kind = reminder_kind(str(item.get("due_date") or ""), today)
            if kind:
                public = self._public_item(item)
                public["kind"] = kind
                items.append(public)
        payload["access"] = True
        payload["items"] = items
        return payload

    async def ack_reminders(self, user: User, todo_ids: list[str]) -> dict[str, Any]:
        scope = await self._scope(user, optional=True)
        if not scope:
            return {"acked": 0}
        today = self.today()
        wanted = set(todo_ids)
        acked = 0
        for meeting_id in await asyncio.to_thread(self._load_index, scope):
            raw, items = await asyncio.to_thread(self._load_meeting, scope, meeting_id)
            changed = False
            for item in items:
                if item.get("id") in wanted:
                    item["reminded_on"] = today
                    changed = True
                    acked += 1
            if changed:
                await asyncio.to_thread(self._save_meeting, scope, meeting_id, raw, items)
        return {"acked": acked}


async def _live_access(server: Any, user: User) -> dict[str, Any]:
    client = client_for(server)
    if client is not None:
        return await client.meeting_vault_request(user, "access")
    config = await asyncio.to_thread(meetings_for(server).allowed, user)
    return {"enabled": config.enabled, "kb_id": config.kb_id, "name": config.name}


async def _live_library(server: Any, user: User) -> dict[str, Any]:
    client = client_for(server)
    if client is not None:
        return await read_company_meeting_library(client, user)
    return await asyncio.to_thread(MeetingVault(server).manifest, user)


async def _live_document(server: Any, user: User, document_id: str) -> str:
    client = client_for(server)
    if client is not None:
        payload = await read_company_meeting_library(client, user, document_id)
        return str(payload.get("text") or "")
    return await asyncio.to_thread(MeetingVault(server).document, user, document_id)


def meeting_todos_for(server: Any) -> MeetingTodos:
    service = getattr(server, "_meeting_todos", None)
    timezone = getattr(getattr(server, "services", None), "config", None)
    timezone_name = getattr(timezone, "default_timezone", None) or "Asia/Shanghai"
    if service is None or service.timezone != timezone_name:
        service = MeetingTodos(
            settings=server.services.settings_repo,
            timezone=timezone_name,
            access=lambda user: _live_access(server, user),
            library=lambda user: _live_library(server, user),
            document=lambda user, document_id: _live_document(server, user, document_id),
        )
        server._meeting_todos = service
    return service
