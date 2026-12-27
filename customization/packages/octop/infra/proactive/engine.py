"""Deterministic discovery over authorized, read-only source snapshots."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from datetime import time as local_time
from hashlib import sha256
from typing import Literal, Protocol, cast
from zoneinfo import ZoneInfo

from octop.infra.briefs.personal_feishu import sanitize_personal_text
from octop.infra.db.repos._base import DbRow
from octop.infra.db.repos.proactive import ProactiveRepo, public_evidence
from octop.infra.proactive.contracts import (
    SCENARIO_CATEGORIES,
    UNKNOWN_EXTERNAL_MCP,
    WEEKLY_SCENARIOS,
    CardAction,
    CardActionResult,
    DeliveryKind,
    EvidenceMeta,
    Priority,
    ProactiveFinding,
    Scenario,
)
from octop.infra.proactive.loops_weekly import LoopsWeeklyInputs, evaluate_loops_and_weekly
from octop.infra.proactive.memory_guard import ProactiveMemory
from octop.infra.proactive.radar_opportunities import (
    RadarOpportunityInputs,
    evaluate_radar_and_opportunities,
)
from octop.infra.utils.ulid import new_ulid

type Observation = Mapping[str, object]


class SourceHealthReportLike(Protocol):
    def to_dict(self) -> Mapping[str, object]: ...


def _text(value: object, limit: int = 120) -> str:
    return sanitize_personal_text(value, max_len=limit) if isinstance(value, str) else ""


def _mapping(value: object) -> Observation:
    return cast(Observation, value) if isinstance(value, Mapping) else {}


def _time(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return int(parsed.timestamp()) if parsed.tzinfo is not None else None
        except ValueError:
            return None
    return None


def _number(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _source_is_stale(item: Observation, now: int) -> bool:
    if item.get("watermark_status") in ("stale", "missing", "discontinued", "断更"):
        return True
    observed = _time(item.get("last_available_at"))
    expected_by = _time(item.get("expected_by"))
    return (
        expected_by is not None
        and expected_by < now
        and (observed is None or observed < expected_by)
    )


def _refs(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for entry in value if (item := _text(entry, 200))]


def _watermark(record: Observation) -> str | None:
    meta = _mapping(record.get("_time_meta"))
    return (
        _text(
            meta.get("watermark")
            or meta.get("data_cutoff")
            or meta.get("as_of")
            or meta.get("cutoff_at")
        )
        or None
    )


@dataclass(frozen=True)
class _Candidate:
    code: Scenario
    priority: Priority
    source_id: str
    source_name: str
    key: str
    title: str
    summary: str
    evidence: EvidenceMeta
    draft: str = ""
    confidence: float = 1.0
    impact: float = 0.5
    loop_id: str | None = None
    valid_until: int | None = None

    @property
    def fingerprint(self) -> str:
        # For E3 the candidate key is the source's schema fingerprint from discovery.
        key = json.dumps((self.code, self.source_id, self.key), ensure_ascii=False)
        return sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class ScanInput:
    metrics: Sequence[Observation] = ()
    sources: Sequence[Observation] = ()
    source_health_reports: Sequence[Observation | SourceHealthReportLike] = ()
    authorizations: Sequence[Observation] = ()
    messages: Sequence[Observation] = ()
    tasks: Sequence[Observation] = ()
    calendar: Sequence[Observation] = ()
    evening_items: Sequence[Observation] = ()
    radar: RadarOpportunityInputs = field(default_factory=RadarOpportunityInputs)
    loops_weekly: LoopsWeeklyInputs = field(default_factory=LoopsWeeklyInputs)


class ProactiveEngine:
    def __init__(
        self,
        repo: ProactiveRepo,
        *,
        timezone: str = "Asia/Shanghai",
        clock: Callable[[], float] = time.time,
        open_memory: Callable[[int, str], AbstractContextManager[ProactiveMemory]] | None = None,
    ) -> None:
        self.repo = repo
        self.zone = ZoneInfo(timezone)
        self.clock = clock
        self.open_memory = open_memory

    def local_datetime(self, current: int) -> datetime:
        return datetime.fromtimestamp(current, self.zone)

    def _evidence(
        self,
        record: Observation,
        now: int,
        *,
        status: str = "reference",
        watermark: str | None = None,
    ) -> EvidenceMeta:
        source_id = _text(record.get("source_id"))
        return {
            "watermark": watermark,
            "collected_at": self.local_datetime(_time(record.get("collected_at")) or now).isoformat(
                timespec="seconds"
            ),
            "completeness": _text(record.get("completeness")) or "unknown",
            "watermark_status": status,
            "source_refs": _refs(record.get("source_refs")) or ([source_id] if source_id else []),
            "memory_refs": [],
        }

    def _candidate(
        self,
        record: Observation,
        code: Scenario,
        priority: Priority,
        key: str,
        title: str,
        summary: str,
        now: int,
        *,
        watermark: str | None = None,
        status: str = "reference",
    ) -> _Candidate | None:
        source_id = _text(record.get("source_id"))
        source_name = _text(record.get("source_name"))
        if not all((source_id, source_name, key, title, summary)):
            return None
        return _Candidate(
            code,
            priority,
            source_id,
            source_name,
            key,
            title,
            summary,
            self._evidence(record, now, status=status, watermark=watermark),
            confidence=0.5 if status == UNKNOWN_EXTERNAL_MCP else 1.0,
            impact={"P0": 1.0, "P1": 0.75, "P2": 0.5, "P3": 0.25}[priority],
        )

    def _metric(
        self, item: Observation, now: int, rules: Mapping[tuple[str, str], object]
    ) -> _Candidate | None:
        metric_id = _text(item.get("metric_id"))
        metric = _text(item.get("metric_name"))
        unit = _text(item.get("unit"), 20)
        comparison = _text(item.get("comparison_period") or item.get("baseline_label"))
        value = _number(item.get("value"))
        baseline = _number(item.get("baseline"))
        source_id = _text(item.get("source_id"))
        threshold_rule = _mapping(rules.get(("threshold", f"{source_id}:{metric_id}")))
        threshold = _number(threshold_rule.get("threshold", item.get("threshold")))
        direction = threshold_rule.get("direction", item.get("direction", "above"))
        watermark = _watermark(item)
        freshness = item.get("watermark_status")
        completeness = _text(
            _mapping(item.get("_time_meta")).get("completeness") or item.get("completeness")
        )
        collected_at = _time(item.get("collected_at"))
        valid_until = _time(item.get("valid_until"))
        if (
            not metric_id
            or not metric
            or not unit
            or not any(c.isalpha() or c in "%‰°¥$€" for c in unit)
            or not comparison
            or value is None
            or baseline is None
            or threshold is None
            or direction not in ("above", "below")
            or freshness in ("stale", "missing", "invalid", "discontinued")
            or completeness.casefold()
            in {"missing", "stale", "incomplete", "partial", "缺失", "断更"}
            or (valid_until is not None and valid_until <= now)
            or (
                collected_at is not None
                and (
                    collected_at > now
                    or self.local_datetime(collected_at).date() != self.local_datetime(now).date()
                )
            )
            or (not watermark and freshness != UNKNOWN_EXTERNAL_MCP)
        ):
            return None
        if (direction == "above" and value <= threshold) or (
            direction == "below" and value >= threshold
        ):
            return None
        status = UNKNOWN_EXTERNAL_MCP if freshness == UNKNOWN_EXTERNAL_MCP else "verified"
        critical = _number(threshold_rule.get("critical_threshold", item.get("critical_threshold")))
        priority: Priority = "P1"
        if status == UNKNOWN_EXTERNAL_MCP:
            priority = "P2"
        elif critical is not None and (
            (direction == "above" and value >= critical > threshold)
            or (direction == "below" and value <= critical < threshold)
        ):
            priority = "P0"
        waterline = f"数据截至 {watermark}" if status == "verified" else "外部新 MCP，口径待核"
        candidate = self._candidate(
            {**item, "completeness": completeness},
            "R1",
            priority,
            metric_id,
            f"{metric}越线",
            f"{metric} {value:g}{unit}，{comparison}为 {baseline:g}{unit}，"
            f"阈值 {threshold:g}{unit}。来源 {_text(item.get('source_name'))}。{waterline}。",
            now,
            status=status,
            watermark=watermark,
        )
        return replace(candidate, valid_until=valid_until) if candidate is not None else None

    def _source_health(
        self,
        report: Observation | SourceHealthReportLike,
        user_id: int,
        hub_agent_id: str,
        now: int,
    ) -> Iterable[_Candidate | None]:
        payload = report if isinstance(report, Mapping) else report.to_dict()
        source = _mapping(payload.get("source"))
        visible = source.get("visible_agent_ids")
        if source.get("user_id") != user_id or not isinstance(visible, (list, tuple)):
            return
        action = payload.get("recommended_action")
        trust = source.get("trust_state")
        if visible:
            if hub_agent_id not in visible:
                return
        elif (
            source.get("source_kind") not in ("enterprise_mcp", "custom_mcp", "builtin_connector")
            or trust not in ("candidate_unverified", "trusted_readonly", "blocked_write")
            or action == "auth_expired"
        ):
            # Slice A's user-authorized connector inventory can have no expert
            # binding. Empty visibility is valid only for these MCP sources.
            return
        if not _text(source.get("schema_fingerprint")):
            return
        raw_evidences = payload.get("evidences")
        evidence_rows = (
            [_mapping(entry) for entry in raw_evidences]
            if isinstance(raw_evidences, (list, tuple))
            else []
        )
        verified = [
            row
            for row in evidence_rows
            if row.get("ok") is True
            and row.get("watermark_status") == "verified"
            and _text(row.get("watermark"))
        ]
        meta = max(verified, key=lambda row: _time(row.get("collected_at")) or 0, default={})
        status = (
            "verified"
            if meta and payload.get("has_valid_time_meta") is True
            else UNKNOWN_EXTERNAL_MCP
        )
        watermark = _text(meta.get("watermark")) if status == "verified" else None
        record = {
            "source_id": source.get("source_id"),
            "source_name": source.get("display_name"),
            "collected_at": meta.get("collected_at"),
            "completeness": meta.get("completeness"),
            "source_refs": [
                _text(row.get("tool_name")) for row in evidence_rows if row.get("ok") is True
            ],
        }
        name = _text(record["source_name"])
        key = _text(source.get("schema_fingerprint"))
        if action == "auth_expired":
            yield self._candidate(
                record,
                "R7",
                "P1",
                "reauthorize",
                f"{name}授权失效",
                "个人授权需要本人重新确认。",
                now,
            )
            return
        detail = {
            "ready_for_onboarding": "只读体检完成。",
            "candidate_manual_review": "只读体检待复核。",
            "blocked": "数据源未通过只读体检。",
        }.get(action if isinstance(action, str) else "")
        if detail is None:
            return
        if status == UNKNOWN_EXTERNAL_MCP:
            detail += "外部新 MCP，口径待核。"
        yield self._candidate(
            record,
            "R6",
            "P2",
            key,
            f"{name}首日体检",
            detail,
            now,
            watermark=watermark,
            status=status,
        )
        if action == "ready_for_onboarding" and trust == "trusted_readonly":
            yield self._candidate(
                record,
                "E3",
                "P3",
                key,
                f"{name}纳管确认",
                "已完成只读体检，纳管由本人确认。"
                + ("数据口径待核。" if status == UNKNOWN_EXTERNAL_MCP else ""),
                now,
                watermark=watermark,
                status=status,
            )

    def _other_findings(self, inputs: ScanInput, now: int) -> Iterable[_Candidate | None]:
        local = self.local_datetime(now)
        today = local.date()
        for item in inputs.authorizations:
            if item.get("status") in ("auth_expired", "expired", "revoked"):
                yield self._candidate(
                    item,
                    "R7",
                    "P1",
                    "reauthorize",
                    "个人授权失效",
                    "个人授权需要本人重新确认。",
                    now,
                )
        for item in inputs.messages:
            sent_at = _time(item.get("sent_at"))
            if (
                sent_at is not None
                and now - sent_at > 4 * 3600
                and item.get("replied") is False
                and any(item.get(flag) is True for flag in ("mentions_me", "flagged", "urgent"))
            ):
                yield self._candidate(
                    item,
                    "C2",
                    "P2",
                    _text(item.get("message_id")),
                    "有待回复的重要消息",
                    _text(item.get("title")) or "重要消息已超过四小时未回复。",
                    now,
                )
        tasks: list[tuple[int, _Candidate]] = []
        for item in inputs.tasks:
            due = _time(item.get("due_at"))
            if item.get("status") != "open" or due is None:
                continue
            days = (self.local_datetime(due).date() - today).days
            if days <= 3:
                title = (
                    "任务已逾期"
                    if due < now
                    else ("任务今日到期" if days == 0 else "任务三日内到期")
                )
                candidate = self._candidate(
                    item,
                    "C3",
                    "P1" if due < now else "P2",
                    _text(item.get("task_id")),
                    title,
                    f"{_text(item.get('title')) or '未完成任务'}，截止 {self.local_datetime(due):%Y-%m-%d %H:%M}。",
                    now,
                )
                if candidate is not None:
                    tasks.append((due, candidate))
        yield from (
            candidate for _, candidate in sorted(tasks, key=lambda pair: (pair[0], pair[1].key))[:3]
        )
        yield from self._calendar_conflicts(inputs.calendar, local)
        if local.time() >= local_time(18, 30):
            candidates = [
                (_time(item.get("due_at")) or now, candidate)
                for item in inputs.evening_items
                if item.get("status") == "open"
                and (
                    candidate := self._candidate(
                        item,
                        "E2",
                        "P2",
                        _text(item.get("item_id")),
                        "今日未收口事项",
                        _text(item.get("title")) or "今日仍有待收口的事项。",
                        now,
                    )
                )
                is not None
            ]
            yield from (
                candidate
                for _, candidate in sorted(candidates, key=lambda pair: (pair[0], pair[1].key))[:3]
            )

    def _calendar_conflicts(
        self, calendar: Sequence[Observation], local: datetime
    ) -> Iterable[_Candidate | None]:
        tomorrow = local.date() + timedelta(days=1)
        start = int(datetime.combine(tomorrow, local_time.min, self.zone).timestamp())
        end = int(
            datetime.combine(tomorrow + timedelta(days=1), local_time.min, self.zone).timestamp()
        )
        events = []
        for item in calendar:
            begins, finishes = _time(item.get("start_at")), _time(item.get("end_at"))
            event_id = _text(item.get("event_id"))
            if (
                begins is not None
                and finishes is not None
                and event_id
                and max(begins, start) < min(finishes, end)
                and item.get("status") not in ("cancelled", "declined", "free")
                and item.get("all_day") is not True
            ):
                events.append((max(begins, start), min(finishes, end), event_id, item))
        events.sort(key=lambda event: event[:3])
        for index, (begins, finishes, event_id, item) in enumerate(events):
            for other_begins, other_finishes, other_id, other in events[index + 1 :]:
                if other_begins >= finishes:
                    break
                if event_id == other_id:
                    continue
                refs = _refs(item.get("source_refs")) + _refs(other.get("source_refs")) or [
                    event_id,
                    other_id,
                ]
                overlap_end = self.local_datetime(min(finishes, other_finishes))
                overlap_start = self.local_datetime(max(begins, other_begins))
                yield self._candidate(
                    {**item, "source_refs": refs},
                    "E1",
                    "P2",
                    "|".join(sorted((event_id, other_id))),
                    "明日日程时间重叠",
                    f"{_text(item.get('title')) or '日程一'}与{_text(other.get('title')) or '日程二'}"
                    f"在 {overlap_start:%H:%M}–{overlap_end:%H:%M} 重叠。",
                    int(local.timestamp()),
                )

    def discover(
        self, user_id: int, hub_agent_id: str, inputs: ScanInput, *, now: int | None = None
    ) -> list[ProactiveFinding]:
        current = int(self.clock()) if now is None else now
        rules = self.repo.get_rule_values(user_id, hub_agent_id)
        stale_observations = [item for item in inputs.sources if _source_is_stale(item, current)]
        stale_sources = {
            source_id for item in stale_observations if (source_id := _text(item.get("source_id")))
        }
        for source_id in stale_sources:
            self.repo.invalidate_source_findings(
                user_id, hub_agent_id, source_id, "R1", now=current
            )
        health_reports = inputs.source_health_reports
        if health_reports and not self.repo.owns_hub(user_id, hub_agent_id):
            health_reports = ()
        candidates = [
            *(
                self._metric(item, current, rules)
                for item in inputs.metrics
                if _text(item.get("source_id")) not in stale_sources
            ),
            *(
                self._candidate(
                    item,
                    "R4",
                    "P1",
                    "freshness",
                    "数据源断更",
                    "当前统计期缺少更新。该期数据缺失，需重新读取来源。",
                    current,
                    watermark=_watermark(item),
                    status="stale",
                )
                for item in stale_observations
            ),
            *self._other_findings(inputs, current),
            *(
                finding
                for report in health_reports
                for finding in self._source_health(report, user_id, hub_agent_id, current)
            ),
        ]
        findings: dict[str, ProactiveFinding] = {}
        for candidate in candidates:
            if candidate is None:
                continue
            category = SCENARIO_CATEGORIES[candidate.code]
            if (
                rules.get(("mute_category", category))
                or rules.get(("mute_source", candidate.source_id))
                or (candidate.code == "E3" and rules.get(("accept_source", candidate.fingerprint)))
            ):
                continue
            finding = self._save(user_id, hub_agent_id, candidate, current)
            if finding["status"] in ("active", "expanded"):
                findings[finding["finding_id"]] = finding
        if self.repo.owns_hub(user_id, hub_agent_id):
            p3b_findings = [
                *evaluate_radar_and_opportunities(
                    user_id,
                    hub_agent_id,
                    replace(inputs.radar, timezone=str(self.zone)),
                    now=current,
                ),
                *evaluate_loops_and_weekly(
                    user_id, hub_agent_id, inputs.loops_weekly, now=current, timezone=str(self.zone)
                ),
            ]
            for item in p3b_findings:
                if rules.get(("mute_category", item["category"])) or rules.get(
                    ("mute_source", item["source_id"])
                ):
                    continue
                evidence = item["evidence_meta"]
                valid_until = min(
                    self._next_day(current), evidence.get("send_until", self._next_day(current))
                )
                row = self.repo.upsert_finding(
                    {
                        **item,
                        "loop_id": None,
                        "evidence_meta": json.dumps(evidence, ensure_ascii=False),
                        "confidence": 1.0 if evidence["watermark_status"] == "verified" else 0.5,
                        "impact": {"P0": 1.0, "P1": 0.75, "P2": 0.5, "P3": 0.25}[item["priority"]],
                        "valid_until": valid_until,
                    }
                )
                if row["status"] in ("active", "expanded"):
                    findings[row["finding_id"]] = self._public(row)
        return sorted(
            findings.values(), key=lambda finding: (finding["priority"], finding["finding_id"])
        )

    def _next_day(self, now: int) -> int:
        next_day = self.local_datetime(now).date() + timedelta(days=1)
        return int(datetime.combine(next_day, local_time.min, self.zone).timestamp())

    def _save(
        self, user_id: int, hub_agent_id: str, candidate: _Candidate, now: int
    ) -> ProactiveFinding:
        # Daily observations need a fresh read in the next scan; a priority upgrade
        # can be re-delivered as soon as a newer observation substantiates it.
        valid_until = self._next_day(now)
        if candidate.valid_until is not None:
            valid_until = min(valid_until, candidate.valid_until)
        return self._public(
            self.repo.upsert_finding(
                {
                    "finding_id": new_ulid(),
                    "user_id": user_id,
                    "hub_agent_id": hub_agent_id,
                    "loop_id": candidate.loop_id,
                    "scenario_code": candidate.code,
                    "category": SCENARIO_CATEGORIES[candidate.code],
                    "priority": candidate.priority,
                    "source_id": candidate.source_id,
                    "source_name": candidate.source_name,
                    "title": candidate.title,
                    "summary": candidate.summary,
                    "draft_markdown": candidate.draft,
                    "evidence_meta": json.dumps(candidate.evidence, ensure_ascii=False),
                    "confidence": candidate.confidence,
                    "impact": candidate.impact,
                    "valid_until": valid_until,
                    "fingerprint": candidate.fingerprint,
                    "created_at": now,
                    "updated_at": now,
                }
            )
        )

    @staticmethod
    def _public(row: DbRow) -> ProactiveFinding:
        fields = {key: row[key] for key in ProactiveFinding.__annotations__}
        fields["evidence_meta"] = public_evidence(row["evidence_meta"])
        return cast(ProactiveFinding, fields)

    def select_morning_brief_findings(
        self, user_id: int, hub_agent_id: str, limit: int = 3, *, now: int | None = None
    ) -> list[ProactiveFinding]:
        current = int(self.clock()) if now is None else now
        rows = self.repo.list_pending_findings(
            user_id,
            hub_agent_id,
            biz_date=self.local_datetime(current).date().isoformat(),
            now=current,
        )
        return [
            self._public(row)
            for row in rows
            if row["scenario_code"] not in WEEKLY_SCENARIOS | {"C5", "C7", "E5", "O3"}
        ][: max(0, min(3, limit))]

    def reserve_delivery(
        self,
        user_id: int,
        hub_agent_id: str,
        *,
        kind: DeliveryKind,
        delivery_key: str,
        finding_ids: Sequence[str] = (),
        standalone_fingerprint: str | None = None,
        now: int | None = None,
    ) -> str | None:
        current = int(self.clock()) if now is None else now
        return self.repo.reserve_delivery(
            user_id,
            hub_agent_id,
            kind=kind,
            delivery_key=delivery_key,
            biz_date=self.local_datetime(current).date().isoformat(),
            finding_ids=finding_ids,
            standalone_fingerprint=standalone_fingerprint,
            now=current,
        )

    def handle_card_action(
        self,
        action_id: str,
        actor_user_id: int,
        message_id: str,
        channel_id: str,
        *,
        now: int | None = None,
        hub_agent_id: str | None = None,
        expected_action: str | None = None,
        expected_finding: str | None = None,
    ) -> CardActionResult:
        current = int(self.clock()) if now is None else now

        def apply_memory(action: str, hub_id: str, memory_ids: list[str]) -> bool:
            if self.open_memory is None:
                return False
            try:
                with self.open_memory(actor_user_id, hub_id) as memory:
                    return memory.apply_health_check(action, memory_ids, now=current)
            except PermissionError:
                return False

        status, action, row, repeated = self.repo.apply_card_action(
            action_id,
            actor_user_id,
            message_id,
            channel_id,
            now=current,
            hub_agent_id=hub_agent_id,
            expected_action=expected_action,
            expected_finding=expected_finding,
            apply_memory=apply_memory,
        )
        tokens: dict[str, str] = {}
        if (
            row is not None
            and status == "applied"
            and not repeated
            and action == "proactive_expand"
        ):
            if row["scenario_code"] == "E5":
                tokens = self.repo.pending_memory_card_actions(
                    actor_user_id,
                    row["hub_agent_id"],
                    row["finding_id"],
                    channel_id,
                    message_id,
                    now=current,
                )
            else:
                tokens = self.repo.issue_card_actions(
                    actor_user_id,
                    row["hub_agent_id"],
                    row["finding_id"],
                    channel_id,
                    message_id=message_id,
                    expires_at=min(row["valid_until"], current + 86400),
                    expected_revision=row["revision"],
                )
        return {
            "status": cast(Literal["applied", "stale", "invalid"], status),
            "action": cast(CardAction | None, action),
            "finding": self._public(row) if row is not None else None,
            "repeated": repeated,
            # Expansion keeps the original sibling buttons usable. Give it a
            # distinct patch revision between the base and terminal DB revisions.
            "revision": row["revision"] * 2 + int(action == "proactive_expand")
            if row is not None
            else None,
            "action_tokens": tokens,
        }
