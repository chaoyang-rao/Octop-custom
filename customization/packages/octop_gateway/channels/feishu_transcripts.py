"""Requester-scoped meeting artifacts through the host's workspace media backend."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from octop_gateway.media import MediaBackend


def meeting_topic(value: object) -> str:
    """Normalize meeting titles for one-line, non-interactive Feishu text."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).replace("<", "[").replace(">", "]")[:180]


class MeetingTranscriptArchive:
    def __init__(self, app_id: str) -> None:
        self.app_id = app_id
        self._prefix = "feishu-meetings/" + hashlib.sha256(app_id.encode()).hexdigest()[:24]

    def _directory(self, inviter: str) -> str:
        return self._prefix + "/" + hashlib.sha256(inviter.encode()).hexdigest()[:24]

    def key(self, inviter: str, meeting_id: str, filename: str) -> str:
        if not meeting_id.isascii() or not meeting_id.isdigit():
            raise ValueError("Invalid meeting identifier")
        return f"{self._directory(inviter)}/{meeting_id}/{filename}"

    @staticmethod
    async def _read(backend: MediaBackend, key: str) -> dict[str, Any] | None:
        try:
            raw = json.loads(await backend.read(key))
        except FileNotFoundError:
            return None
        return raw if isinstance(raw, dict) else None

    async def load(self, backend: MediaBackend, inviter: str, meeting_id: str) -> dict[str, Any] | None:
        record = await self._read(backend, self.key(inviter, meeting_id, "record.json"))
        if record and record.get("app_id") == self.app_id and record.get("inviter_id") == inviter:
            return record if record.get("meeting_id") == meeting_id else None
        return None

    def summary(self, record: dict[str, Any]) -> dict[str, Any]:
        fields = [
            "meeting_id",
            "topic",
            "joined_at",
            "meeting_started_at",
            "stopped_at",
            "status",
            "admitted",
            "transcript_updates",
            "saved_at",
            "end_reason",
        ]
        result = {name: record.get(name) for name in fields}
        result["sentence_count"] = len(record["lines"])
        people = {}
        for line in record.get("lines", []) if record.get("app_id") == self.app_id else []:
            name, identifier = str(line.get("sender_name") or "").strip(), str(line.get("sender_id") or "")
            if name and re.fullmatch(r"ou_[0-9a-f]{32}", identifier):
                people[(name, identifier)] = {
                    "name": name,
                    "open_id": identifier,
                    "app_id": self.app_id,
                    "verified": True,
                }
        result["participants"] = list(people.values())
        result["participant_source"] = "captured_speakers"
        result["transcript_key"] = self.key(record["inviter_id"], record["meeting_id"], "transcript.txt")
        return result

    @staticmethod
    def _text(record: dict[str, Any]) -> bytes:
        rows = [
            "会议实时转写记录",
            "会议 ID：" + record["meeting_id"],  # noqa: RUF001
            "仅包含机器人实际收到的平台文字，不代表覆盖会议全部发言。",  # noqa: RUF001
            "",
        ]
        for line in record["lines"]:
            elapsed = max(0, int(line["timestamp"] - record["meeting_started_at"]))
            hours, remainder = divmod(elapsed, 3600)
            minutes, seconds = divmod(remainder, 60)
            name = " ".join(line["sender_name"].split())
            rows.append(f"[{hours:02}:{minutes:02}:{seconds:02}] {name}\n{line['text']}\n")
        return "\n".join(rows).encode()

    async def save(self, backend: MediaBackend, record: dict[str, Any]) -> None:
        inviter, meeting_id = record["inviter_id"], record["meeting_id"]
        await backend.save(self._text(record), self.key(inviter, meeting_id, "transcript.txt"))
        await backend.save(
            json.dumps(record, ensure_ascii=False).encode(), self.key(inviter, meeting_id, "record.json")
        )
        index_key = self._directory(inviter) + "/index.json"
        previous = await self._read(backend, index_key) or {}
        recent = previous.get("recent") or []
        entries = [self.summary(record), *[row for row in recent if row.get("meeting_id") != meeting_id]]
        entries.sort(key=lambda row: float(row.get("joined_at") or 0), reverse=True)
        await backend.save(
            json.dumps(
                {"app_id": self.app_id, "inviter_id": inviter, "recent": entries[:32]}, ensure_ascii=False
            ).encode(),
            index_key,
        )

    async def recent(self, backend: MediaBackend, inviter: str, *, limit: int = 5) -> list[dict[str, Any]]:
        index = await self._read(backend, self._directory(inviter) + "/index.json")
        if not index or index.get("app_id") != self.app_id or index.get("inviter_id") != inviter:
            return []
        results = []
        for row in (index.get("recent") or [])[:limit]:
            meeting_id = str(row.get("meeting_id") or "")
            if not meeting_id.isascii() or not meeting_id.isdigit():
                continue
            entry = {
                key: row.get(key)
                for key in [
                    "meeting_id",
                    "topic",
                    "joined_at",
                    "meeting_started_at",
                    "stopped_at",
                    "status",
                    "admitted",
                    "transcript_updates",
                    "sentence_count",
                    "saved_at",
                    "end_reason",
                ]
            }
            key = self.key(inviter, meeting_id, "transcript.txt")
            entry["saved"] = await backend.exists(key)
            if entry["saved"]:
                entry["transcript_key"] = key
            results.append(entry)
        return results
