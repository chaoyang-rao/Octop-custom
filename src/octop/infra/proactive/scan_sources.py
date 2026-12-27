"""Adapt current, user-authorized reads for the proactive evaluators."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError

from octop.infra.briefs.personal_feishu import PersonalFeishuDigest, sanitize_personal_text
from octop.infra.connectors.proactive_discovery import SourceHealthReport
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.proactive.engine import Observation, ScanInput
from octop.infra.proactive.loops_weekly import LoopsWeeklyInputs
from octop.infra.proactive.radar_opportunities import (
    BenchmarkComparison,
    DailyMetricSeries,
    IncidentMetric,
    InspectionPlan,
    LinkedMetricChain,
    RadarOpportunityInputs,
    SourceEvidence,
    TokenUsageLine,
    TokenUsagePeriod,
    TrainingCoverage,
    WeeklyLoss,
    WeeklyReviewRecord,
)

_RADAR_MODELS: dict[str, TypeAdapter[Any]] = {
    "daily_metrics": TypeAdapter(DailyMetricSeries),
    "linked_chains": TypeAdapter(LinkedMetricChain),
    "inspection_plans": TypeAdapter(InspectionPlan),
    "benchmarks": TypeAdapter(BenchmarkComparison),
    "weekly_losses": TypeAdapter(WeeklyLoss),
    "incidents": TypeAdapter(IncidentMetric),
    "training_coverage": TypeAdapter(TrainingCoverage),
}
_OBSERVATION_KEYS = ("business_metrics", "projects_and_demands", "overdue_tickets", "sources")


def _stamp_sources(value: Any, evidence: SourceEvidence) -> Any:
    if isinstance(value, list):
        return [_stamp_sources(item, evidence) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key != "source":
            result[key] = _stamp_sources(item, evidence)
            continue
        supplied = item if isinstance(item, dict) else {}
        sub_id = sanitize_personal_text(str(supplied.get("source_id") or ""), max_len=60)
        sub_id = sub_id.replace("#", "_")
        sub_name = sanitize_personal_text(str(supplied.get("source_name") or ""), max_len=60)
        sub_meta = supplied.get("time_meta")
        result[key] = {
            **asdict(evidence),
            "source_id": f"{evidence.source_id}#{sub_id}" if sub_id else evidence.source_id,
            "source_name": f"{evidence.source_name} / {sub_name}"
            if sub_name
            else evidence.source_name,
            "time_meta": {
                **(evidence.time_meta or {}),
                **(sub_meta if isinstance(sub_meta, dict) else {}),
            },
            "watermark_status": supplied.get("watermark_status") or evidence.watermark_status,
        }
    return result


def usage_period(repo: UsageRepo, user_id: int, local: datetime) -> TokenUsagePeriod | None:
    today = local.date()
    yesterday = today - timedelta(days=1)

    def by_model(day: str) -> dict[str, int]:
        result = repo.summary(
            user_id=user_id, window=f"day:{day}", granularity="by_model", timezone=str(local.tzinfo)
        )
        return {row["key"]: row["total_tokens"] for row in result["buckets"]}

    current, previous = by_model(today.isoformat()), by_model(yesterday.isoformat())
    if not current or not previous:
        return None
    return TokenUsagePeriod(
        period=today.isoformat(),
        comparison_period=yesterday.isoformat(),
        unit="Token",
        source=SourceEvidence(
            "octop_usage",
            "Octop 词元统计",
            {"watermark": local.isoformat(), "completeness": "verified"},
            "verified",
        ),
        lines=[
            TokenUsageLine(model, "本人", current.get(model, 0), previous.get(model, 0), True)
            for model in sorted(current.keys() | previous.keys())
        ],
    )


def scan_inputs(
    digest: PersonalFeishuDigest,
    reports: Iterable[SourceHealthReport],
    *,
    local: datetime,
    usage: TokenUsagePeriod | None = None,
    weekly_records: list[WeeklyReviewRecord] | None = None,
    weekly_findings: list[Observation] | None = None,
) -> ScanInput:
    radar: dict[str, Any] = {key: [] for key in _RADAR_MODELS}
    observations: dict[str, list[Observation]] = {key: [] for key in _OBSERVATION_KEYS}
    for report in reports:
        for probe, snapshot in report.verified_snapshots:
            evidence = SourceEvidence(
                report.source.source_id,
                report.source.display_name,
                {"watermark": probe.watermark, "completeness": probe.completeness},
                probe.watermark_status,
                (probe.tool_name,),
            )
            for key, adapter in _RADAR_MODELS.items():
                raw = snapshot.get(key)
                if not isinstance(raw, list):
                    continue
                for item in raw[:100]:
                    try:
                        radar[key].append(adapter.validate_python(_stamp_sources(item, evidence)))
                    except ValidationError:
                        continue
            for key in observations:
                raw = snapshot.get(key)
                if isinstance(raw, list):
                    observations[key].extend(
                        {
                            **item,
                            "source_id": evidence.source_id,
                            "source_name": evidence.source_name,
                            "_time_meta": dict(evidence.time_meta or {}),
                            "collected_at": local.isoformat(),
                            "watermark_status": (
                                item.get("watermark_status") if key == "sources" else "verified"
                            ),
                        }
                        for item in raw[:100]
                        if isinstance(item, dict)
                    )

    available = (
        {status.source for status in digest.source_statuses if status.ok}
        if digest.auth_ok
        else set()
    )
    calendar: list[Observation] = [
        {
            "source_id": "feishu_calendar",
            "source_name": "飞书日历",
            "event_id": event.event_id,
            "title": event.title,
            "start_at": event.start_ts,
            "end_at": event.end_ts,
            "all_day": event.start_label == "全天",
        }
        for event in digest.calendar_events
        if "calendar" in available and event.event_id and event.title != "未命名日程"
    ]
    meetings: list[Observation] = [
        {
            "meeting_id": meeting.meeting_id,
            "title": meeting.title,
            "published_at": meeting.ended_ts,
            "ended_at": meeting.ended_ts,
            "start_at": meeting.start_ts,
            "verified_attendance": True,
            "summary": meeting.summary,
            "action_items": meeting.action_items,
        }
        for meeting in digest.meetings
        if "meetings" in available and meeting.minutes_status != "unavailable"
    ]
    meeting_actions: list[Observation] = [
        {
            "action_id": f"{meeting.meeting_id}:{index}",
            "meeting_title": meeting.title,
            "published_at": meeting.ended_ts,
            "verified_attendance": True,
            "title": action,
        }
        for meeting in digest.meetings
        if "meetings" in available and meeting.ended_ts
        for index, action in enumerate(meeting.action_items)
    ]
    tasks: list[Observation] = [
        {
            "source_id": "feishu_tasks",
            "source_name": "飞书任务",
            "task_id": task.task_id,
            "item_id": task.task_id,
            "title": task.title,
            "due_at": task.due_ts,
            "status": "open",
        }
        for task in digest.tasks
        if "tasks" in available
    ]
    messages: list[Observation] = [
        {
            "source_id": "feishu_messages",
            "source_name": "飞书重要消息",
            "message_id": message.message_id,
            "sent_at": message.ts,
            "title": "有待回复的重要消息",
            "replied": message.replied,
            "flagged": message.tag == "标旗",
            "mentions_me": message.tag == "@我",
            "urgent": message.tag == "紧急",
        }
        for message in digest.messages
        if "messages" in available and message.replied is False
    ]
    return ScanInput(
        calendar=calendar,
        tasks=tasks,
        messages=messages,
        evening_items=tasks,
        metrics=observations["business_metrics"],
        sources=observations["sources"],
        radar=RadarOpportunityInputs(
            **radar,
            token_usage=[usage] if usage is not None else (),
            weekly_records=weekly_records or (),
            weekly_watermark=SourceEvidence(
                "proactive_delivery_ledger",
                "主动提醒送达账本",
                {"watermark": local.isoformat(), "completeness": "verified"},
                "verified",
            ),
        ),
        loops_weekly=LoopsWeeklyInputs(
            meeting_action_items=meeting_actions if "tasks" in available else (),
            existing_tasks=tasks,
            projects_and_demands=observations["projects_and_demands"],
            upcoming_events=calendar,
            historical_meetings=meetings,
            business_metrics=observations["business_metrics"],
            overdue_tickets=observations["overdue_tickets"],
            weekly_findings=weekly_findings or (),
        ),
    )
