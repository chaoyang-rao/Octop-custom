"""Coverage checks and evidence shared by automatic and on-demand meeting summaries."""

from __future__ import annotations

import logging
from datetime import datetime
from itertools import pairwise
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import aiohttp
from octop_gateway.channels.feishu import FeishuChannel
from octop_gateway.channels.feishu_meeting_artifacts import (
    MeetingArtifacts,
    fetch_meeting_artifacts,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from octop.i18n import tr

logger = logging.getLogger(__name__)
# Silence is a signal to look for evidence, not proof that a speaker was missed.
_JOIN_GRACE = 60
_EDGE_GAP = 120
_INTERNAL_GAP = 300
NATIVE_WAIT_SECONDS = 30 * 60
MaterialKind = Literal["note", "summary", "chapters", "todos", "verbatim", "transcript"]


def _times(record: dict[str, Any]) -> list[float]:
    return sorted(
        line["timestamp"]
        for line in record["lines"]
        if line["text"].strip() and line["timestamp"] > 0
    )


def _gaps(record: dict[str, Any], start: float, end: float) -> list[tuple[float, float]]:
    times = _times(record)
    if not times:
        return [(start, end)]
    gaps = []
    if record["joined_at"] - start >= _JOIN_GRACE or times[0] - start >= _EDGE_GAP:
        gaps.append((start, min(times[0], end)))
    gaps.extend((a, b) for a, b in pairwise(times) if b - a >= _INTERNAL_GAP)
    if end - times[-1] >= _EDGE_GAP or record.get("status") == "stopped":
        gaps.append((times[-1], end))
    return gaps


def needs_native_materials(record: dict[str, Any]) -> bool:
    start = record["meeting_started_at"]
    return (
        record["status"] == "stopped"
        or not start
        or bool(_gaps(record, start, record["stopped_at"]))
    )


class MeetingSupplement(BaseModel):
    """Evidence or an explicit, timed-out partial capture for a single meeting."""

    model_config = ConfigDict(extra="forbid")
    meeting_id: str = Field(pattern=r"^[0-9]{1,40}$")
    started_at: float = Field(ge=0)
    ended_at: float = Field(gt=0)
    materials: dict[
        MaterialKind, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    ]
    interrupted: bool = False

    @model_validator(mode="after")
    def check_sources(self) -> MeetingSupplement:
        if self.ended_at <= self.started_at or self.materials.keys() == {"todos"}:
            raise ValueError("Missing meeting evidence or invalid time range")
        return self

    def describe(self, record: dict[str, Any], locale: str, timezone: str) -> str:
        zone = ZoneInfo(timezone)

        def clock(ts: float) -> str:
            return datetime.fromtimestamp(ts, zone).strftime("%H:%M:%S")

        gaps = _gaps(
            {**record, "status": "stopped"} if self.interrupted else record,
            self.started_at,
            self.ended_at,
        )
        ranges = [f"{clock(a)}–{clock(b)}" for a, b in gaps if 0 < a < b]
        if not ranges:
            ranges = [tr("knowledge.meetings.native.unknown", locale)]
        sources = " / ".join(
            tr("knowledge.meetings.native." + kind, locale) for kind in self.materials
        )
        key = "coverage" if sources else "partial"
        return tr(
            "knowledge.meetings.native." + key,
            locale,
            sources=sources,
            gaps=", ".join(ranges),
            zone=timezone,
        )

    def combine(self, captured: str, count: int, locale: str) -> str:
        # Retain live [S1]..[Sn]. Native sources are independently attributed.
        parts = [captured] if captured else []
        for kind, material in self.materials.items():
            label = tr("knowledge.meetings.native." + kind, locale)
            for offset in range(0, len(material), 6000):
                count += 1
                parts.append(f"[S{count}] {label}\n" + material[offset : offset + 6000])
        return "\n\n".join(parts)


async def read_supplement(
    bot: FeishuChannel, record: dict[str, Any], now: float
) -> MeetingSupplement | None:
    try:
        native = await fetch_meeting_artifacts(bot, record["meeting_id"])
    except (aiohttp.ClientError, OSError, RuntimeError, ValueError):
        logger.warning("Feishu native meeting data unavailable: %s", record["meeting_id"])
        native = None
    return select_supplement(record, native, now)


def select_supplement(
    record: dict[str, Any], native: MeetingArtifacts | None, now: float
) -> MeetingSupplement | None:
    """Wait for publication. Only an ended meeting with real speech may time out to partial."""
    if native is not None and native.meeting_id != record["meeting_id"]:
        return None
    interrupted = record["status"] == "stopped"
    if interrupted and native is None:
        return None
    start = native.started_at if native else record["meeting_started_at"]
    end = native.ended_at if native else record["stopped_at"]
    if not end or end > now:
        return None
    materials = native.materials if native else {}
    if not materials.keys() - {"todos"}:
        if now < end + NATIVE_WAIT_SECONDS or not any(
            line["text"].strip() for line in record["lines"]
        ):
            return None
        materials = {}
    elif now < end + NATIVE_WAIT_SECONDS and not ("note" in materials or "summary" in materials):
        return None
    elif now < end + 300 and not ("note" in materials and "summary" in materials):
        # Feishu publishes note and recording artifacts independently.
        return None
    return MeetingSupplement.model_validate(
        {
            "meeting_id": record["meeting_id"],
            "started_at": start,
            "ended_at": end,
            "materials": materials,
            "interrupted": interrupted,
        }
    )


def annotate_summary(summary: str, coverage: str) -> str:
    heading, separator, rest = summary.strip().partition("\n")
    return f"{heading}\n{coverage}{separator}{rest}"
