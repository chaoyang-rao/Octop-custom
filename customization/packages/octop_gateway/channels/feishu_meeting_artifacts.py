"""Read native post-meeting materials through the meeting bot's own Feishu application."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp

if TYPE_CHECKING:
    from .feishu import FeishuChannel

logger = logging.getLogger(__name__)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_BASE = "https://open.feishu.cn/open-apis"


@dataclass(frozen=True)
class MeetingArtifacts:
    """Only materials linked by Feishu to a single confirmed, finished meeting."""

    meeting_id: str
    started_at: int
    ended_at: int
    materials: dict[str, str]


def _recording_token(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not (host == "feishu.cn" or host.endswith(".feishu.cn")):
        return ""
    match = re.fullmatch(r"/minutes/([a-zA-Z0-9_-]{1,128})/?", parsed.path)
    return match[1] if match else ""


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


async def fetch_meeting_artifacts(bot: FeishuChannel, meeting_id: str) -> MeetingArtifacts | None:
    """Read accessible notes, minutes and transcripts without following links from their text."""
    if not re.fullmatch(r"[0-9]{1,40}", meeting_id):
        raise ValueError("Invalid Feishu meeting ID")
    http = await bot._ensure_http()
    headers = await bot._get_auth_headers()

    async def read(path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        try:
            async with (
                asyncio.timeout(12),
                http.get(f"{_BASE}/{path}", headers=headers, params=params, allow_redirects=False) as response,
            ):
                body = await response.json()
                data = body.get("data")
                if response.status == 200 and body.get("code") == 0 and isinstance(data, dict):
                    return data
                logger.info(
                    "Feishu meeting material unavailable: resource=%s code=%s", path.split("/")[2], body.get("code")
                )
        except (aiohttp.ClientError, TimeoutError, ValueError, AttributeError):
            logger.warning("Feishu meeting material read failed: resource=%s", path.split("/")[2])
        return {}

    path = f"vc/v1/meetings/{meeting_id}"
    meeting = (await read(path)).get("meeting") or {}
    if str(meeting.get("id")) != meeting_id or str(meeting.get("status")) != "3":
        return None
    start = int(meeting.get("start_time") or 0)
    end = int(meeting.get("end_time") or 0)
    if not 0 < start < end:
        return None

    async def read_notes() -> dict[str, str]:
        note_id = str(meeting.get("note_id") or "")
        tokens: dict[str, str] = {}
        if re.fullmatch(r"[0-9]{1,40}", note_id):
            note = (await read(f"vc/v1/notes/{note_id}")).get("note") or {}
            source = note.get("note_source") or {}
            if source and (source.get("source_type") != "meeting" or str(source.get("source_entity_id")) != meeting_id):
                logger.warning("Discarded mismatched Feishu note for meeting %s", meeting_id)
                return {}
            for item in note.get("artifacts") or []:
                kind = {"1": "note", "2": "verbatim"}.get(str(item.get("artifact_type")))
                if kind:
                    tokens[kind] = _text(item.get("doc_token"))
        if not tokens.get("note") or not tokens.get("verbatim"):
            linked = (await read(path, {"query_mode": "1"})).get("related_artifacts") or {}
            for kind in ("note", "verbatim"):
                if not tokens.get(kind):
                    tokens[kind] = _text(linked.get(kind + "_doc_token"))
        notes = {}
        for kind, token in tokens.items():
            if _TOKEN.fullmatch(token):
                document = await read(f"docx/v1/documents/{token}/raw_content")
                notes[kind] = _text(document.get("content"))
        return notes

    async def read_minutes() -> dict[str, str]:
        recording = (await read(path + "/recording")).get("recording") or {}
        token = _recording_token(_text(recording.get("url")))
        if not token:
            return {}
        data = await read(f"minutes/v1/minutes/{token}/artifacts")
        chapters = [
            " ".join((_text(row.get("title")), _text(row.get("summary_content")))).strip()
            for row in data.get("minute_chapters") or []
        ]
        todos = [
            ("[x] " if row.get("is_done") is True else "[ ] ") + _text(row.get("content"))
            for row in data.get("minute_todos") or []
            if _text(row.get("content"))
        ]
        return {
            "summary": _text(data.get("summary")),
            "chapters": "\n".join(chapters),
            "todos": "\n".join(todos),
            "transcript": _text(data.get("transcript")),
        }

    notes, minutes = await asyncio.gather(read_notes(), read_minutes())
    materials: dict[str, str] = {}
    seen = set()
    for kind, content in {**notes, **minutes}.items():
        normalized = " ".join(content.split())
        if normalized and normalized not in seen:
            materials[kind] = content
            seen.add(normalized)
    return MeetingArtifacts(meeting_id, start, end, materials)
