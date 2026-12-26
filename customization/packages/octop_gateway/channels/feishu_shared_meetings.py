"""Meeting-only handling for a company Feishu application."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import aiohttp

from octop_gateway.media import MediaBackend

from .feishu_minutes_card import build_meeting_minutes_card, resolve_minute_people
from .feishu_transcripts import MeetingTranscriptArchive, meeting_topic

if TYPE_CHECKING:
    from .feishu import FeishuChannel

logger = logging.getLogger(__name__)
_OPEN_ID = re.compile(r"ou_[0-9a-f]{32}\Z")
_COMMAND = re.compile(r"(?:会议纪要|整理会议纪要|/minutes)(?:\s+(.{1,180}))?\Z")
_MEETING_ID = re.compile(r"[0-9]{1,40}\Z")
MEETING_MINUTES_ACTION = "get_shared_meeting_minutes"


@dataclass(frozen=True)
class SharedMeetingOptions:
    tenant_key: str
    archive_backend: MediaBackend
    summarize: Callable[[dict[str, Any]], Awaitable[str]]
    message: Callable[[str], str]
    time_zone: str = "Asia/Shanghai"


async def _contact_names(channel: FeishuChannel, ids: set[str]) -> dict[str, str]:
    """Resolve app-local IDs in bounded batches. An unavailable directory is optional."""
    requested = sorted(actor for actor in ids if _OPEN_ID.fullmatch(actor))
    if not requested:
        return {}
    names: dict[str, str] = {}
    try:
        async with asyncio.timeout(8):
            http = await channel._ensure_http()
            headers = await channel._get_auth_headers()
            for offset in range(0, len(requested), 50):
                batch = requested[offset : offset + 50]
                params = [("user_id_type", "open_id"), *(("user_ids", actor) for actor in batch)]
                async with http.get(
                    "https://open.feishu.cn/open-apis/contact/v3/users/batch",
                    params=params,
                    headers=headers,
                    allow_redirects=False,
                ) as response:
                    body = await response.json()
                    if response.status != 200 or body.get("code") != 0:
                        logger.info("Meeting contact lookup unavailable: code=%s", body.get("code"))
                        return {}
                for item in (body.get("data") or {}).get("items") or []:
                    actor, name = item.get("open_id"), item.get("name")
                    if actor in batch and isinstance(name, str) and name.strip() and not item.get("is_agent"):
                        names[actor] = name.strip()
    except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError, AttributeError, TypeError):
        logger.warning("Meeting contact lookup failed")
        return {}
    return names


def _configured_people(channel: FeishuChannel, record: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for row in channel._config.minutes_people
        if isinstance(row, dict)
        and row.get("meeting_id") == record["meeting_id"]
        and row.get("app_id") == channel._config.app_id
    ]


async def verified_meeting_people(
    channel: FeishuChannel,
    record: dict[str, Any],
    roster: set[str],
    *,
    directory_ids: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Resolve owners by attendance first, then by explicitly evidenced directory names."""
    app_id = channel._config.app_id
    if record.get("app_id") != app_id or not record.get("meeting_id"):
        return {}
    directory = _configured_people(channel, record)
    contacts = await _contact_names(channel, roster | (directory_ids or set()))
    participants: list[dict[str, Any]] = []
    lines = record["lines"]
    # Feishu's transcript includes speaker names even if the app can only read IDs from contacts.
    pairs = {
        (line["sender_id"], line.get("sender_name"))
        for line in lines
        if line.get("sender_id") in roster and isinstance(line.get("sender_name"), str)
    }
    pairs.update((actor, name) for actor, name in contacts.items() if actor in roster)
    for actor, name in pairs:
        if name and name != actor:
            participants.append({"name": name, "open_id": actor, "verified": True, "app_id": app_id})
    for actor, name in contacts.items():
        if actor not in roster and any(name in line.get("text", "") for line in lines):
            directory.append({"name": name, "open_id": actor, "verified": True, "app_id": app_id})
    return resolve_minute_people(participants, directory, app_id=app_id)


class SharedMeetings:
    def __init__(self, channel: FeishuChannel, options: SharedMeetingOptions) -> None:
        self.channel = channel
        self.options = options
        self.archive = MeetingTranscriptArchive(channel._config.app_id)
        self._generation_lock = asyncio.Lock()
        self._timezone = ZoneInfo(options.time_zone)

    async def member_allowed(self, sender: str, tenant: str) -> bool:
        if not tenant or tenant != self.options.tenant_key or not _OPEN_ID.fullmatch(sender):
            return False
        try:
            async with asyncio.timeout(10):
                http = await self.channel._ensure_http()
                headers = await self.channel._get_auth_headers()
                async with http.post(
                    "https://open.feishu.cn/open-apis/application/v6/applications/"
                    f"{self.archive.app_id}/visibility/check_white_black_list",
                    params={"user_id_type": "open_id"},
                    json={"user_ids": [sender]},
                    headers=headers,
                ) as response:
                    body = await response.json()
                    if response.status != 200 or body.get("code") != 0:
                        logger.info("Shared Feishu meeting member check rejected: code=%s", body.get("code"))
                        return False
            users = (body.get("data") or {}).get("user_visibility_list")
            if not isinstance(users, list) or len(users) != 1:
                return False
            user = users[0]
            return (
                user.get("user_id") == sender
                and user.get("in_black_list") is False
                and (user.get("in_white_list") is True or user.get("in_paid_list") is True)
            )
        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError, AttributeError):
            logger.warning("Shared Feishu meeting member check unavailable")
            return False

    async def _labelled_meetings(self, sender: str, *, limit: int) -> list[dict[str, Any]]:
        backend = self.options.archive_backend
        rows = await self.archive.recent(backend, sender, limit=limit)
        available = [row for row in rows if row.get("status") == "ended" and row.get("sentence_count")]
        for row in available:
            topic = meeting_topic(row.get("topic"))
            if not topic:
                try:
                    minutes = await backend.read(self.archive.key(sender, row["meeting_id"], "minutes.md"))
                except FileNotFoundError:
                    pass
                else:
                    match = re.search(r"^#[ \t]+(.+)$", minutes.decode(errors="replace"), re.M)
                    if match:
                        topic = meeting_topic(match[1])
            row["topic"] = topic
        return available

    def _labels(self, rows: list[dict[str, Any]]) -> str:
        lines = []
        for row in rows:
            date = self._date_text(row)
            title = row["topic"] or self.options.message("untitled")
            lines.append(
                f"• {title}\n  {date} · ID {row['meeting_id']}" if date else f"• {title}\n  ID {row['meeting_id']}"
            )
        return "\n".join(lines)

    def _date_text(self, row: dict[str, Any]) -> str:
        timestamp = row.get("meeting_started_at") or row.get("joined_at")
        return datetime.fromtimestamp(timestamp, self._timezone).strftime("%m-%d %H:%M") if timestamp else ""

    async def _send_list(self, sender: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            await self._notice(sender, "empty")
            return
        if self.channel._config.shared_list_buttons is True:
            elements = []
            for index, row in enumerate(rows):
                mid = row["meeting_id"]
                date = self._date_text(row)
                subtitle = f"{date} · ID {mid}" if date else f"ID {mid}"
                topic = row["topic"] or self.options.message("untitled")
                elements.append(
                    {
                        "tag": "column_set",
                        "flex_mode": "none",
                        "columns": [
                            {
                                "tag": "column",
                                "width": "weighted",
                                "weight": 1,
                                "elements": [
                                    {"tag": "div", "text": {"tag": "plain_text", "content": topic}},
                                    {"tag": "div", "text": {"tag": "plain_text", "content": subtitle}},
                                ],
                            },
                            {
                                "tag": "column",
                                "width": "auto",
                                "vertical_align": "center",
                                "elements": [
                                    {
                                        "tag": "button",
                                        "text": {"tag": "plain_text", "content": self.options.message("get_minutes")},
                                        "type": "primary_filled" if index == 0 else "default",
                                        "behaviors": [
                                            {
                                                "type": "callback",
                                                "value": {"action": MEETING_MINUTES_ACTION, "meeting_id": mid},
                                            }
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                )
            card = {
                "schema": "2.0",
                "header": {
                    "template": "blue",
                    "title": {"tag": "plain_text", "content": self.options.message("list_title")},
                },
                "body": {"padding": "12px", "vertical_spacing": "12px", "elements": elements},
            }
            try:
                result = await self.channel._send_message(
                    receive_id=sender,
                    receive_id_type="open_id",
                    msg_type="interactive",
                    content=json.dumps(card, ensure_ascii=False),
                )
                if result.get("code") == 0:
                    return
                logger.warning("Shared Feishu meeting list card rejected")
            except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError):
                logger.warning("Could not send shared Feishu meeting list card")
        await self._notice(sender, "list", self._labels(rows))

    def minute_people(self, record: dict[str, Any]) -> dict[str, dict[str, str]]:
        """Resolve the archived speaker identities for offline card rendering."""
        if record.get("app_id") != self.archive.app_id:
            return {}
        return resolve_minute_people(
            self.archive.summary(record)["participants"],
            _configured_people(self.channel, record),
            app_id=self.archive.app_id,
        )

    async def _verified_people(self, record: dict[str, Any]) -> dict[str, dict[str, str]]:
        try:
            roster = await self.channel.finished_meeting_attendees(record["meeting_id"])
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError):
            logger.warning("Meeting roster lookup unavailable for manual minutes")
            roster = None
        if roster is None:
            return self.minute_people(record)
        return await verified_meeting_people(self.channel, record, roster)

    async def handle(self, sender: str, tenant: str, text: str) -> bool:
        if not await self.member_allowed(sender, tenant):
            return False
        backend = self.options.archive_backend
        if text.strip() in {"会议列表", "/meetings"}:
            rows = await self._labelled_meetings(sender, limit=10)
            await self._send_list(sender, rows)
            return True
        command = _COMMAND.fullmatch(text.strip())
        if command is None:
            await self._notice(sender, "help")
            return True
        meeting_id = command[1]
        if meeting_id is None:
            rows = await self.archive.recent(backend, sender)
            meeting_id = next(
                (str(row["meeting_id"]) for row in rows if row.get("status") == "ended" and row.get("sentence_count")),
                None,
            )
        elif not _MEETING_ID.fullmatch(meeting_id):
            topic = meeting_topic(meeting_id).casefold()
            rows = await self._labelled_meetings(sender, limit=32)
            matches = [row for row in rows if row["topic"] and row["topic"].casefold() == topic]
            if len(matches) > 1:
                await self._notice(sender, "ambiguous_topic", self._labels(matches))
                return True
            meeting_id = matches[0]["meeting_id"] if matches else None
        record = await self.archive.load(backend, sender, meeting_id) if meeting_id else None
        if not record or record.get("status") != "ended" or not record.get("admitted") or not record.get("lines"):
            await self._notice(sender, "empty")
            return True
        assert meeting_id is not None
        try:
            key = self.archive.key(sender, meeting_id, "minutes.md")
            async with self._generation_lock:
                if await backend.exists(key):
                    summary = (await backend.read(key)).decode()
                else:
                    summary = await self.options.summarize(record)
                    if build_meeting_minutes_card(summary) is None:
                        raise ValueError("Invalid shared meeting minutes")
                    await backend.save(summary.encode(), key)
            card = build_meeting_minutes_card(summary, people=await self._verified_people(record))
            if card is None:
                raise ValueError("Invalid shared meeting card")
            # Check eligibility again if generation waited on a busy model.
            if not await self.member_allowed(sender, tenant):
                return False
            result = await self.channel._send_message(
                receive_id=sender,
                receive_id_type="open_id",
                msg_type="interactive",
                content=json.dumps(card, ensure_ascii=False),
            )
            if result.get("code") != 0:
                await self._notice(sender, "error")
        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError):
            logger.warning("Shared Feishu meeting minutes unavailable")
            await self._notice(sender, "error")
        return True

    async def _notice(self, sender: str, key: str, details: str = "") -> None:
        await self.channel._send_message(
            receive_id=sender,
            receive_id_type="open_id",
            msg_type="text",
            content=json.dumps(
                {"text": self.options.message(key) + ("\n" + details if details else "")}, ensure_ascii=False
            ),
        )
