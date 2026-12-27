"""Typed facts for proactive work, stored in an isolated octop-memory namespace."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from octop_memory import Memory, MemoryNode

from octop.infra.briefs.personal_feishu import sanitize_personal_text
from octop.infra.db.repos._base import DbRow

type FactType = Literal["preference", "in_progress", "closed", "business_snapshot"]
type FactState = Literal["active", "background", "expired", "needs_verification", "disabled"]
type CaptureOrigin = Literal[
    "confirmed_summary",
    "verified_business_summary",
    "feishu_private_raw",
    "approval_opinion",
    "meeting_transcript",
    "mcp_raw",
]

_FACT_TYPES = frozenset(("preference", "in_progress", "closed", "business_snapshot"))
_RELATIVE = re.compile(
    r"今天|昨天|前天|明天|后天|本周|上周|下周|(?<!\w)(?:today|yesterday|tomorrow|this week)(?!\w)",
    re.IGNORECASE,
)
_DATE_ONLY = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_PRIVATE_PATTERN = re.compile(
    r"<at\b|https?://|\b(?:ou|oc|om|on)_[\da-zA-Z]+\b|"
    r"\b[+]?\d[\d ()-]{8,}\d\b|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|"
    r"(?:(?:审批意见|会议逐字稿|私聊原文|身份证号|家庭住址|住址|联系人|收件人)\s*[:：])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MemoryFact:
    memory_id: str
    fact_type: FactType
    domain: str
    text: str
    written_at: int
    last_verified_at: int
    source_session_id: str
    state: FactState = "active"

    @property
    def requires_mcp_refresh(self) -> bool:
        return self.fact_type == "business_snapshot" and self.state == "expired"


def _normalize_dates(text: str, date: datetime) -> str:
    today = date.date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    week = f"{monday.isoformat()} 至 {(monday + timedelta(days=6)).isoformat()}"
    days = {
        "今天": today,
        "today": today,
        "昨天": yesterday,
        "yesterday": yesterday,
        "前天": today - timedelta(days=2),
        "明天": tomorrow,
        "tomorrow": tomorrow,
        "后天": today + timedelta(days=2),
    }
    dates = {
        **{word: day.isoformat() for word, day in days.items()},
        "本周": week,
        "this week": week,
        "上周": f"{monday - timedelta(days=7):%Y-%m-%d} 至 {monday - timedelta(days=1):%Y-%m-%d}",
        "下周": f"{monday + timedelta(days=7):%Y-%m-%d} 至 {monday + timedelta(days=13):%Y-%m-%d}",
    }
    return _RELATIVE.sub(lambda match: dates[match[0].casefold()], text)


def _safe_summary(text: str) -> str:
    cleaned = sanitize_personal_text(text, max_len=1500)
    # The sanitizer masks common PII for display. Even masked source PII is
    # unnecessary in durable memory. Discard candidates that needed redaction.
    if (
        _PRIVATE_PATTERN.search(_DATE_ONLY.sub(" ", text))
        or cleaned != " ".join(text.split())
        or not cleaned
    ):
        return ""
    return cleaned


def trim_hot_context(chronological_segments: Sequence[str], safe_window: int) -> list[str]:
    """Keep a contiguous suffix of complete turns within the safe input window."""
    budget = max(0, min(24_000, safe_window))
    retained = []
    for segment in reversed(chronological_segments):
        cost = len(segment.encode("utf-8")) + 8
        if cost > budget:
            break
        retained.append(segment)
        budget -= cost
    return list(reversed(retained))


def select_open_loop_refs(rows: Iterable[DbRow], domain: str, *, biz_date: str) -> list[str]:
    """Current-domain references only. The ledger owns draft and conversation text."""
    selected = []
    for row in rows:
        if row["domain"] == domain and row["biz_date"] == biz_date and row["status"] == "open":
            selected.append(str(row["loop_id"]))
            if len(selected) == 3:
                break
    return selected


class _MemoryTargetUnavailable(Exception):
    """A target changed after the health-check card was issued."""


class ProactiveMemory:
    """Persistence and recall for facts from the caller's authorized hub namespace."""

    def __init__(self, memory: Memory, *, timezone: str = "Asia/Shanghai") -> None:
        self._memory = memory
        self._zone = ZoneInfo(timezone)

    def capture(
        self,
        *,
        fact_type: FactType,
        domain: str,
        text: str,
        source_session_id: str,
        origin: CaptureOrigin,
        now: int,
        last_verified_at: int | None = None,
    ) -> MemoryFact | None:
        if (
            fact_type not in _FACT_TYPES
            or not source_session_id.strip()
            or origin not in ("confirmed_summary", "verified_business_summary")
            or (fact_type == "business_snapshot") != (origin == "verified_business_summary")
            or (last_verified_at is not None and not 0 < last_verified_at <= now)
        ):
            return None
        cleaned = _safe_summary(text)
        area = _safe_summary(domain.strip().casefold())
        if not cleaned or not area or len(area) > 80:
            return None
        metadata = {
            "fact_type": fact_type,
            "domain": area,
            "written_at": now,
            "last_verified_at": now if last_verified_at is None else last_verified_at,
            "source_session_id": source_session_id,
        }
        node = self._memory.store(
            _normalize_dates(cleaned, datetime.fromtimestamp(now, self._zone)),
            topic=f"{area}/{fact_type}",
            conversation_id=source_session_id,
            metadata={"proactive_fact": metadata},
        )
        return self._fact(node, now)

    def _fact(self, node: MemoryNode, now: int) -> MemoryFact | None:
        raw = node.metadata.get("proactive_fact")
        if not isinstance(raw, dict) or node.atom_id is None or not _safe_summary(node.content):
            return None
        try:
            kind = raw["fact_type"]
            if kind not in _FACT_TYPES:
                return None
            fact = MemoryFact(
                node.id,
                cast(FactType, kind),
                str(raw["domain"]),
                node.content,
                int(raw["written_at"]),
                int(raw["last_verified_at"]),
                str(raw["source_session_id"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if (
            not fact.source_session_id
            or not 0 < fact.last_verified_at <= now
            or not 0 < fact.written_at <= now
        ):
            return None
        if raw.get("disabled") is True:
            return replace(fact, state="disabled")
        atom = self._memory.get_atom(node.atom_id)
        if atom is None or atom.deprecated_at is not None:
            return replace(fact, state="disabled")
        today = datetime.fromtimestamp(now, self._zone).date()
        written_date = datetime.fromtimestamp(fact.written_at, self._zone).date()
        since_verified = now - fact.last_verified_at
        if fact.fact_type == "business_snapshot" and (
            today != written_date or now - fact.written_at >= 86400
        ):
            return replace(fact, state="expired")
        if fact.fact_type == "closed":
            return replace(fact, state="background")
        if fact.fact_type in ("preference", "in_progress") and since_verified >= 7 * 86400:
            return replace(fact, state="needs_verification")
        return fact

    def _facts(self, now: int) -> list[MemoryFact]:
        return [
            fact for node in self._memory.get_tree() if (fact := self._fact(node, now)) is not None
        ]

    def _domain_facts(self, domain: str, now: int) -> Iterable[MemoryFact]:
        domain = domain.strip().casefold()
        return (
            fact
            for fact in self._facts(now)
            if fact.domain == domain or (fact.domain == "*" and fact.fact_type == "preference")
        )

    def recall(
        self,
        *,
        domain: str,
        now: int,
        include_background: bool = False,
        limit: int = 5,
        token_budget: int = 1500,
    ) -> list[MemoryFact]:
        today = datetime.fromtimestamp(now, self._zone).date()
        facts = [
            fact
            for fact in self._domain_facts(domain, now)
            if fact.state == "active" or (include_background and fact.state == "background")
        ]

        def rank(fact: MemoryFact) -> tuple[int, int, str]:
            is_today = datetime.fromtimestamp(fact.last_verified_at, self._zone).date() == today
            order = (
                3
                if fact.state == "background"
                else 0
                if is_today
                else 1
                if fact.fact_type == "preference"
                else 2
            )
            return order, -fact.last_verified_at, fact.memory_id

        recalled: list[MemoryFact] = []
        remaining = max(0, min(1500, token_budget))
        max_facts = max(0, min(5, limit))
        for fact in sorted(facts, key=rank):
            if len(recalled) == max_facts:
                break
            # UTF-8 bytes bound byte-based tokenizers, including bullet framing.
            label = "已结束，仅作背景 " if fact.state == "background" else ""
            cost = len((label + fact.text).encode("utf-8")) + 8
            if cost <= remaining:
                recalled.append(fact)
                remaining -= cost
        return recalled

    def filter_memory_refs(self, references: Iterable[str], *, domain: str, now: int) -> list[str]:
        """Revalidate references on every use, including after a correction or disable."""
        active = {
            fact.memory_id for fact in self._domain_facts(domain, now) if fact.state == "active"
        }
        return [reference for reference in dict.fromkeys(references) if reference in active]

    def list_stale_or_unverified_memories(self, *, now: int, limit: int = 5) -> list[MemoryFact]:
        facts = (
            fact for fact in self._facts(now) if fact.state in ("expired", "needs_verification")
        )
        return sorted(facts, key=lambda fact: (fact.last_verified_at, fact.memory_id))[
            : max(0, min(limit, 5))
        ]

    def disable(self, memory_id: str, *, now: int) -> bool:
        node = self._memory.get(memory_id)
        fact = self._fact(node, now) if node is not None else None
        return bool(
            node is not None
            and node.atom_id
            and fact is not None
            and fact.state != "disabled"
            and self._memory.deprecate_atom(
                node.atom_id, when=datetime.fromtimestamp(now, self._zone)
            )
        )

    def confirm(self, memory_id: str, *, now: int) -> bool:
        node = self._memory.get(memory_id)
        fact = self._fact(node, now) if node is not None else None
        if (
            node is None
            or fact is None
            or fact.state in ("disabled", "expired")
            or fact.fact_type == "business_snapshot"
        ):
            return False
        metadata = {**node.metadata["proactive_fact"], "last_verified_at": now}
        return bool(
            self._memory.update(memory_id, metadata={**node.metadata, "proactive_fact": metadata})
        )

    def apply_health_check(self, action: str, memory_ids: Sequence[str], *, now: int) -> bool:
        """Apply a verified card's batch atomically in the authorized memory namespace."""
        if not memory_ids or action not in ("proactive_memory_keep", "proactive_memory_disable"):
            return False
        change = self.confirm if action == "proactive_memory_keep" else self.disable
        try:
            with self._memory.backend.transaction():
                for memory_id in memory_ids:
                    if not change(memory_id, now=now):
                        raise _MemoryTargetUnavailable
        except _MemoryTargetUnavailable:
            return False
        return True

    def correct(
        self, memory_id: str, *, text: str, source_session_id: str, now: int
    ) -> MemoryFact | None:
        node = self._memory.get(memory_id)
        existing = self._fact(node, now) if node is not None else None
        if (
            existing is None
            or existing.state == "disabled"
            or existing.fact_type == "business_snapshot"
        ):
            return None
        with self._memory.backend.transaction():
            corrected = self.capture(
                fact_type=existing.fact_type,
                domain=existing.domain,
                text=text,
                source_session_id=source_session_id,
                origin="confirmed_summary",
                now=now,
            )
            if corrected is not None and not self.disable(memory_id, now=now):
                raise ValueError("memory was already superseded")
            return corrected
