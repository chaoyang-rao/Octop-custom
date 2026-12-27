"""Deterministic evaluators for P3-B loop closures (C1/C4/C5/C6) and weekly efficiency (E4/E5).

All evaluators are pure, read-only, deterministic functions over caller-provided
authorized snapshots. They never perform write operations (such as creating tasks
or modifying external systems) and reuse ``ProactiveFinding`` from ``contracts.py``.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as local_time
from hashlib import sha256
from typing import Literal, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from octop.infra.briefs.personal_feishu import sanitize_personal_text
from octop.infra.proactive.contracts import (
    Category,
    EvidenceMeta,
    Priority,
    ProactiveFinding,
    Scenario,
)
from octop.infra.proactive.memory_guard import MemoryFact, ProactiveMemory
from octop.infra.utils.ulid import new_ulid

type Observation = Mapping[str, object]
type LoopWeeklyScenario = Literal["C1", "C4", "C5", "C6", "E4", "E5"]

LOOP_WEEKLY_CATEGORIES: dict[LoopWeeklyScenario, Category] = {
    "C1": "loop",
    "C4": "loop",
    "C5": "loop",
    "C6": "loop",
    "E4": "efficiency",
    "E5": "efficiency",
}

_FACT_TYPE_LABELS: dict[str, str] = {
    "preference": "长期偏好",
    "in_progress": "进行中事项",
    "closed": "已结案背景",
    "business_snapshot": "业务快照",
}

_ACTION_PREFIX_RE = re.compile(
    r"^(?:[\[\(【（]?(?:待办|行动项|跟进|todo|action|task|ai)[\]\)】）]?\s*[:：\-]?\s*)+",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[\W_]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_DIGIT_RE = re.compile(r"\d")

_DONE_STATUSES = frozenset(
    {
        "done",
        "closed",
        "completed",
        "resolved",
        "cancelled",
        "canceled",
        "archived",
        "released",
        "online",
        "已关闭",
        "已完成",
        "已取消",
        "已上线",
        "已结项",
        "已归档",
        "已闭环",
    }
)
_PROGRESSED_STATUSES = frozenset(
    {
        "done",
        "completed",
        "closed",
        "in_progress",
        "progressed",
        "active",
        "已完成",
        "推进中",
        "进行中",
        "已推进",
    }
)
_EMPTY_PROGRESS_TOKENS = frozenset({"", "-", "--", "无", "暂无", "none", "n/a", "null"})
_PRIVATE_ORIGINS = frozenset(
    {"feishu_private_raw", "private_chat_raw", "approval_opinion", "meeting_transcript"}
)
_PRIVATE_SOURCE_IDS = frozenset({"feishu_private_raw", "private_chat_raw"})


@dataclass(frozen=True)
class LoopsWeeklyInputs:
    """Authorized read-only snapshots consumed by ``evaluate_loops_and_weekly``."""

    meeting_action_items: Sequence[Observation] = ()
    existing_tasks: Sequence[Observation] = ()
    projects_and_demands: Sequence[Observation] = ()
    upcoming_events: Sequence[Observation] = ()
    historical_meetings: Sequence[Observation] = ()
    business_metrics: Sequence[Observation] = ()
    overdue_tickets: Sequence[Observation] = ()
    weekly_findings: Sequence[Observation] = ()
    stale_memories: Sequence[MemoryFact | Observation] = ()
    memory_guard: ProactiveMemory | None = None
    recall_hit_stale: bool = False
    memory_panel_url: str | None = None
    c1_min_age_hours: float = 24.0
    c4_stagnant_days: int = 7
    c5_min_minutes: int = 15
    c5_max_minutes: int = 40
    force_e4: bool = False
    force_e5: bool = False


def _text(value: object, limit: int = 200) -> str:
    return sanitize_personal_text(value, max_len=limit) if isinstance(value, str) else ""


def _mapping(value: object) -> Observation:
    return cast(Observation, value) if isinstance(value, Mapping) else {}


def _number(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _parse_ts(value: object, zone: ZoneInfo) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return int(value) if value > 0 else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
                parsed = datetime.fromisoformat(raw).replace(tzinfo=zone)
                return int(parsed.timestamp())
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=zone)
            return int(parsed.timestamp())
        except ValueError:
            return None
    return None


def _watermark(record: Observation) -> str | None:
    meta = _mapping(record.get("_time_meta"))
    for candidate in (
        meta.get("watermark"),
        meta.get("data_cutoff"),
        meta.get("as_of"),
        meta.get("cutoff_at"),
        record.get("watermark"),
        record.get("data_cutoff"),
    ):
        cleaned = _text(candidate, 80)
        if cleaned:
            return cleaned
    return None


def _str_list(value: object, *, limit: int = 120) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        cleaned = _text(item, limit)
        if cleaned:
            out.append(cleaned)
    return out


def _status_lower(record: Observation) -> str:
    raw = record.get("status")
    return str(raw).strip().casefold() if isinstance(raw, str) else ""


def _is_private_raw(record: Observation) -> bool:
    if record.get("is_private_raw") is True:
        return True
    origin = str(record.get("origin") or "").strip().casefold()
    source_id = str(record.get("source_id") or "").strip().casefold()
    return origin in _PRIVATE_ORIGINS or source_id in _PRIVATE_SOURCE_IDS


def _normalize_title(text: str) -> str:
    cleaned = _ACTION_PREFIX_RE.sub("", text.strip())
    return _NON_WORD_RE.sub("", cleaned).casefold()


def _extract_tokens(text: str) -> set[str]:
    cleaned = _ACTION_PREFIX_RE.sub("", text.strip()).casefold()
    tokens: set[str] = set(_ASCII_WORD_RE.findall(cleaned))
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _titles_similar(
    left: str,
    right: str,
    *,
    same_owner: bool = False,
) -> bool:
    norm_l = _normalize_title(left)
    norm_r = _normalize_title(right)
    if not norm_l or not norm_r:
        return False
    if norm_l == norm_r:
        return True
    shorter = min(len(norm_l), len(norm_r))
    if shorter >= 4 and (norm_l in norm_r or norm_r in norm_l):
        return True
    tok_l = _extract_tokens(left)
    tok_r = _extract_tokens(right)
    if not tok_l or not tok_r:
        return False
    inter = tok_l & tok_r
    if not inter:
        return False
    jaccard = len(inter) / len(tok_l | tok_r)
    overlap = len(inter) / min(len(tok_l), len(tok_r))
    if jaccard >= 0.45:
        return True
    if len(inter) >= 2 and overlap >= 0.60:
        return True
    return bool(same_owner and len(inter) >= 2 and overlap >= 0.40)


def _owners_match(left: str, right: str) -> bool:
    norm_l = _NON_WORD_RE.sub("", left.strip()).casefold()
    norm_r = _NON_WORD_RE.sub("", right.strip()).casefold()
    return bool(norm_l and norm_r and (norm_l == norm_r or norm_l in norm_r or norm_r in norm_l))


def _fingerprint(code: LoopWeeklyScenario, source_id: str, key: str) -> str:
    raw = json.dumps((code, source_id, key), ensure_ascii=False)
    return sha256(raw.encode("utf-8")).hexdigest()


def _make_finding(
    *,
    user_id: int,
    hub_agent_id: str,
    code: LoopWeeklyScenario,
    priority: Priority,
    source_id: str,
    source_name: str,
    key: str,
    title: str,
    summary: str,
    draft_markdown: str,
    evidence_meta: EvidenceMeta,
    now: int,
) -> ProactiveFinding:
    return {
        "finding_id": new_ulid(),
        "user_id": user_id,
        "hub_agent_id": hub_agent_id,
        "scenario_code": cast(Scenario, code),
        "category": LOOP_WEEKLY_CATEGORIES[code],
        "priority": priority,
        "source_id": source_id,
        "source_name": source_name,
        "title": title,
        "summary": summary,
        "draft_markdown": draft_markdown,
        "evidence_meta": evidence_meta,
        "fingerprint": _fingerprint(code, source_id, key),
        "status": "active",
        "helpful_at": None,
        "created_at": now,
        "updated_at": now,
    }


def _safe_panel_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\t", " ")):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    return None


def _short_date_label(record: Observation, zone: ZoneInfo, *, now: int) -> str:
    watermark = _watermark(record)
    if watermark:
        full_match = re.search(r"\b\d{4}-(\d{2})-(\d{2})\b", watermark)
        if full_match:
            return f"{full_match.group(1)}-{full_match.group(2)}"
        short_match = re.search(r"(?<!\d)(\d{2})-(\d{2})(?!\d)", watermark)
        if short_match:
            return f"{short_match.group(1)}-{short_match.group(2)}"
    for key in ("occurred_at", "ended_at", "completed_at", "collected_at", "updated_at"):
        ts = _parse_ts(record.get(key), zone)
        if ts is not None:
            return datetime.fromtimestamp(ts, zone).strftime("%m-%d")
    return datetime.fromtimestamp(now, zone).strftime("%m-%d")


# ---------------------------------------------------------------------------
# C1: 会拍未落地 (Meeting action items unlanded after >=24h)
# ---------------------------------------------------------------------------


def evaluate_c1_unlanded_meeting_actions(
    user_id: int,
    hub_agent_id: str,
    meeting_action_items: Sequence[Observation],
    existing_tasks: Sequence[Observation],
    *,
    now: int,
    timezone: str = "Asia/Shanghai",
    min_age_hours: float = 24.0,
) -> list[ProactiveFinding]:
    """Detect verified-attendance meeting action items still unlanded after >=24h."""
    zone = ZoneInfo(timezone)
    min_age_sec = max(1, int(min_age_hours * 3600))

    normalized_tasks: list[tuple[str, str, str]] = []
    for task in existing_tasks:
        if _is_private_raw(task):
            continue
        task_title = _text(task.get("title") or task.get("summary") or task.get("name"), 200)
        task_owner = _text(task.get("owner") or task.get("assignee"), 60)
        linked_action = _text(
            task.get("source_action_id") or task.get("meeting_action_id"),
            100,
        )
        if task_title or linked_action:
            normalized_tasks.append((task_title, task_owner, linked_action))

    unlanded: list[dict[str, str]] = []
    source_refs: list[str] = []
    latest_watermark: str | None = None

    for item in meeting_action_items:
        if _is_private_raw(item):
            continue
        if item.get("verified_attendance") is False:
            continue
        if _status_lower(item) in _DONE_STATUSES:
            continue
        published_at = _parse_ts(
            item.get("published_at") or item.get("meeting_ended_at") or item.get("created_at"),
            zone,
        )
        if published_at is None or (now - published_at) < min_age_sec:
            continue
        action_title = _text(item.get("title") or item.get("action") or item.get("text"), 180)
        if not action_title:
            continue
        action_id = _text(item.get("action_id") or item.get("id"), 100)
        owner = _text(item.get("owner") or item.get("assignee"), 60) or "待指定"
        meeting_title = (
            _text(item.get("meeting_title") or item.get("source_name"), 100) or "飞书妙记"
        )
        keywords = _str_list(item.get("keywords"), limit=40)
        match_text = " ".join([action_title, *keywords])

        landed = False
        for task_title, task_owner, linked_action in normalized_tasks:
            if action_id and linked_action and action_id == linked_action:
                landed = True
                break
            same_owner = _owners_match(owner, task_owner)
            if _titles_similar(action_title, task_title, same_owner=same_owner) or (
                keywords and _titles_similar(match_text, task_title, same_owner=same_owner)
            ):
                landed = True
                break
        if landed:
            continue

        age_hours = max(1, (now - published_at) // 3600)
        pub_label = datetime.fromtimestamp(published_at, zone).strftime("%m-%d %H:%M")
        unlanded.append(
            {
                "action_id": action_id or _normalize_title(action_title)[:32],
                "title": action_title,
                "owner": owner,
                "meeting_title": meeting_title,
                "published_label": pub_label,
                "age_hours": str(age_hours),
            }
        )
        if meeting_title not in source_refs:
            source_refs.append(meeting_title)
        wm = _watermark(item)
        if wm:
            latest_watermark = wm

    if not unlanded:
        return []

    unlanded.sort(key=lambda row: (-int(row["age_hours"]), row["action_id"]))
    shown = unlanded[:8]
    count = len(unlanded)
    lead_item = shown[0]

    summary = (
        f"共 {count} 项已核实参会的会拍行动项发布满 {int(min_age_hours)} 小时仍未在任务/项目/需求系统落地，"
        f"最早一项「{lead_item['title']}」来自「{lead_item['meeting_title']}」（已过 {lead_item['age_hours']}h）。"
    )

    draft_lines = ["**未落地会拍行动项清单**"]
    for idx, row in enumerate(shown, start=1):
        draft_lines.append(
            f"{idx}. **{row['title']}**｜责任人：{row['owner']}｜"
            f"会议来源：{row['meeting_title']}（发布于 {row['published_label']}，已满 {row['age_hours']}h）"
        )
    draft_lines.append("")
    draft_lines.append("**待确认的任务创建草稿（须本人确认，系统不会自动创建任务）**")
    for row in shown[:5]:
        draft_lines.append(
            f"- [待确认] 标题：{row['title']}｜建议责任人：{row['owner']}｜来源会议：{row['meeting_title']}"
        )

    evidence: EvidenceMeta = {
        "watermark": latest_watermark
        or datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d %H:%M"),
        "collected_at": datetime.fromtimestamp(now, zone).isoformat(timespec="seconds"),
        "completeness": "complete",
        "watermark_status": "verified",
        "source_refs": source_refs[:5] or ["feishu_minutes"],
        "memory_refs": [],
    }
    key = "|".join(sorted(row["action_id"] for row in shown))
    return [
        _make_finding(
            user_id=user_id,
            hub_agent_id=hub_agent_id,
            code="C1",
            priority="P2",
            source_id="feishu_minutes",
            source_name="飞书妙记",
            key=key,
            title=f"{count} 项会拍行动项满 {int(min_age_hours)}h 未落地",
            summary=summary,
            draft_markdown="\n".join(draft_lines),
            evidence_meta=evidence,
            now=now,
        )
    ]


# ---------------------------------------------------------------------------
# C4: 项目/需求停滞 (Stagnant projects or demands)
# ---------------------------------------------------------------------------


def evaluate_c4_stagnant_projects(
    user_id: int,
    hub_agent_id: str,
    items: Sequence[Observation],
    *,
    now: int,
    timezone: str = "Asia/Shanghai",
    stagnant_days: int = 7,
) -> list[ProactiveFinding]:
    """Detect active promanage/demand items with >=7d no updates or empty weekly progress."""
    zone = ZoneInfo(timezone)
    threshold_days = max(1, stagnant_days)
    ranked: list[tuple[int, str, ProactiveFinding]] = []

    for item in items:
        if _is_private_raw(item):
            continue
        if _status_lower(item) in _DONE_STATUSES:
            continue
        name = _text(item.get("name") or item.get("title"), 120)
        if not name:
            continue

        source_id = _text(item.get("source_id") or item.get("source"), 60) or "promanage"
        source_name = _text(item.get("source_name"), 60) or (
            "需求管理" if "demand" in source_id.casefold() else "项目管理"
        )
        item_id = _text(
            item.get("item_id")
            or item.get("project_id")
            or item.get("demand_id")
            or item.get("id"),
            80,
        )
        if not item_id:
            item_id = _normalize_title(name)[:40]

        last_updated = _parse_ts(
            item.get("last_updated_at") or item.get("updated_at") or item.get("last_progress_at"),
            zone,
        )
        days_stagnant = max(0, (now - last_updated) // 86400) if last_updated is not None else None

        has_weekly_key = "weekly_progress" in item
        raw_weekly = item.get("weekly_progress")
        cleaned_weekly = _text(raw_weekly, 400) if isinstance(raw_weekly, str) else ""
        weekly_empty = item.get("weekly_progress_empty") is True or (
            has_weekly_key
            and (raw_weekly is None or cleaned_weekly.strip().casefold() in _EMPTY_PROGRESS_TOKENS)
        )
        over_threshold = days_stagnant is not None and days_stagnant >= threshold_days
        if not over_threshold and not weekly_empty:
            continue

        owner = _text(item.get("owner") or item.get("assignee"), 60) or "未标注"
        last_progress = (
            _text(item.get("last_progress") or item.get("latest_progress"), 400)
            or cleaned_weekly
            or "（周进展为空）"
        )
        watermark = _watermark(item)
        waterline = f"数据截至 {watermark}" if watermark else "数据水位线以采集时间为准"

        effective_days = days_stagnant if days_stagnant is not None else threshold_days
        if over_threshold:
            title = f"{name}已停滞 {effective_days} 天"
            reason = f"已连续 {effective_days} 天无进展更新"
        else:
            title = f"{name}本周进展为空"
            reason = "本周进展未填写"

        summary = f"「{name}」（负责人：{owner}）{reason}。来源：{source_name}（{waterline}）。"
        draft_lines = [
            f"- **项目/需求**：{name}",
            f"- **停滞天数**：{effective_days} 天"
            if days_stagnant is not None
            else "- **停滞状态**：本周进展为空",
            f"- **负责人**：{owner}",
            f"- **最后进展原文**：{last_progress}",
            f"- **数据源水位线**：{watermark or datetime.fromtimestamp(now, zone).strftime('%Y-%m-%d %H:%M')}",
            "",
            f"**建议跟进草稿（待确认）**：@{owner} 请同步「{name}」最新进展及当前卡点。",
        ]
        evidence: EvidenceMeta = {
            "watermark": watermark,
            "collected_at": datetime.fromtimestamp(
                _parse_ts(item.get("collected_at"), zone) or now, zone
            ).isoformat(timespec="seconds"),
            "completeness": _text(item.get("completeness"), 32) or "complete",
            "watermark_status": "verified" if watermark else "reference",
            "source_refs": _str_list(item.get("source_refs")) or [f"{source_name}:{item_id}"],
            "memory_refs": [],
        }
        finding = _make_finding(
            user_id=user_id,
            hub_agent_id=hub_agent_id,
            code="C4",
            priority="P1",
            source_id=source_id,
            source_name=source_name,
            key=item_id,
            title=title,
            summary=summary,
            draft_markdown="\n".join(draft_lines),
            evidence_meta=evidence,
            now=now,
        )
        ranked.append((effective_days, item_id, finding))

    ranked.sort(key=lambda entry: (-entry[0], entry[1]))
    return [entry[2] for entry in ranked[:5]]


# ---------------------------------------------------------------------------
# C5: 会前 30 分钟智能备忘 (Pre-meeting smart memo, 15-40 min window)
# ---------------------------------------------------------------------------


def _event_matches_record(
    event_title: str, event_topic: str, event_series: str, record: Observation
) -> bool:
    rec_series = _text(record.get("series_id") or record.get("recurring_id"), 100).casefold()
    if event_series and rec_series and event_series == rec_series:
        return True
    rec_topic = _text(
        record.get("topic_key") or record.get("project_key") or record.get("domain"),
        100,
    ).casefold()
    if event_topic and rec_topic and event_topic == rec_topic:
        return True
    rec_title = _text(
        record.get("title") or record.get("meeting_title") or record.get("metric_name"),
        160,
    )
    if rec_title and _titles_similar(event_title, rec_title):
        return True
    tags = _str_list(record.get("tags"), limit=60)
    event_tokens = _extract_tokens(f"{event_title} {event_topic}")
    for tag in tags:
        tag_tokens = _extract_tokens(tag)
        if tag_tokens and (
            len(event_tokens & tag_tokens) >= 2 or (event_topic and tag.casefold() == event_topic)
        ):
            return True
    if rec_topic and len(_extract_tokens(rec_topic) & event_tokens) >= 1 and len(rec_topic) >= 2:
        return rec_topic in event_title.casefold()
    return False


def evaluate_c5_pre_meeting_memo(
    user_id: int,
    hub_agent_id: str,
    upcoming_events: Sequence[Observation],
    historical_meetings: Sequence[Observation],
    business_metrics: Sequence[Observation] = (),
    *,
    now: int,
    timezone: str = "Asia/Shanghai",
    min_minutes: int = 15,
    max_minutes: int = 40,
) -> list[ProactiveFinding]:
    """Generate pre-meeting memos 15-40 min before start; skip when no real context links."""
    zone = ZoneInfo(timezone)
    min_sec = max(60, min_minutes * 60)
    max_sec = max(min_sec, max_minutes * 60)
    findings: list[ProactiveFinding] = []

    for event in upcoming_events:
        if _is_private_raw(event):
            continue
        if event.get("all_day") is True:
            continue
        if _status_lower(event) in {"cancelled", "canceled", "declined", "free"}:
            continue
        start_at = _parse_ts(event.get("start_at"), zone)
        if start_at is None:
            continue
        lead_sec = start_at - now
        if not (min_sec <= lead_sec <= max_sec):
            continue
        event_title = _text(event.get("title"), 120)
        event_id = _text(event.get("event_id") or event.get("id"), 100)
        if not event_title or not event_id:
            continue

        event_topic = _text(
            event.get("topic_key") or event.get("project_key") or event.get("domain"),
            100,
        ).casefold()
        event_series = _text(event.get("series_id") or event.get("recurring_id"), 100).casefold()

        # Match verified historical meetings (newest first)
        matched_meetings: list[tuple[int, Observation]] = []
        for meeting in historical_meetings:
            if _is_private_raw(meeting) or meeting.get("verified_attendance") is False:
                continue
            if _event_matches_record(event_title, event_topic, event_series, meeting):
                ts = (
                    _parse_ts(
                        meeting.get("ended_at")
                        or meeting.get("occurred_at")
                        or meeting.get("published_at"),
                        zone,
                    )
                    or 0
                )
                matched_meetings.append((ts, meeting))
        matched_meetings.sort(key=lambda pair: -pair[0])

        # Match authorized business metrics with real numeric values, units, and watermarks (<=2)
        matched_metrics: list[dict[str, str]] = []
        for metric in business_metrics:
            if _is_private_raw(metric):
                continue
            if not _event_matches_record(event_title, event_topic, event_series, metric):
                continue
            metric_name = _text(metric.get("metric_name") or metric.get("name"), 80)
            val = _number(metric.get("value"))
            unit = _text(metric.get("unit"), 20)
            watermark = _watermark(metric)
            if not metric_name or val is None or not unit or not watermark:
                continue
            src_name = _text(metric.get("source_name"), 60) or "业务看板"
            matched_metrics.append(
                {
                    "name": metric_name,
                    "value": f"{val:g}{unit}",
                    "watermark": watermark,
                    "source_name": src_name,
                }
            )
            if len(matched_metrics) >= 2:
                break

        # Strict anti-empty-shell rule: skip if no verified meeting AND no valid metric linked
        if not matched_meetings and not matched_metrics:
            continue

        start_label = datetime.fromtimestamp(start_at, zone).strftime("%H:%M")
        mins_left = max(1, round(lead_sec / 60))
        draft_lines: list[str] = [
            f"**会议**：{event_title}（{start_label} 开始，距开会约 {mins_left} 分钟）"
        ]
        source_refs: list[str] = [event_title]
        watermark_out: str | None = None

        if matched_meetings:
            latest_ts, latest_meeting = matched_meetings[0]
            m_title = (
                _text(latest_meeting.get("title") or latest_meeting.get("meeting_title"), 100)
                or "上次会议"
            )
            m_date = (
                datetime.fromtimestamp(latest_ts, zone).strftime("%m-%d") if latest_ts > 0 else ""
            )
            conclusions = _str_list(latest_meeting.get("conclusions"), limit=200)
            if not conclusions:
                single_conclusion = _text(
                    latest_meeting.get("conclusion") or latest_meeting.get("summary"), 240
                )
                if single_conclusion:
                    conclusions = [single_conclusion]
            draft_lines.append("")
            date_suffix = f"（{m_date}）" if m_date else ""
            draft_lines.append(f"**上次相关会议结论**｜{m_title}{date_suffix}")
            for line in conclusions[:3] or ["已关联历史纪要，暂无结构化结论摘要。"]:
                draft_lines.append(f"- {line}")
            source_refs.append(m_title)

            open_items = _str_list(
                latest_meeting.get("open_action_items") or latest_meeting.get("action_items"),
                limit=180,
            )
            if open_items:
                draft_lines.append("")
                draft_lines.append("**未闭环行动项**")
                for item_text in open_items[:4]:
                    draft_lines.append(f"- {item_text}")

        if matched_metrics:
            draft_lines.append("")
            draft_lines.append("**今日最新相关业务指标**")
            for m in matched_metrics[:2]:
                draft_lines.append(
                    f"- **{m['name']}**：{m['value']}（来源：{m['source_name']}，截至 {m['watermark']}）"
                )
                if m["source_name"] not in source_refs:
                    source_refs.append(m["source_name"])
                if watermark_out is None:
                    watermark_out = m["watermark"]

        context_bits: list[str] = []
        if matched_meetings:
            context_bits.append(f"关联 {len(matched_meetings)} 场历史妙记")
        if matched_metrics:
            context_bits.append(f"{len(matched_metrics)} 项今日业务指标")
        summary = (
            f"「{event_title}」将于 {start_label} 开始（约 {mins_left} 分钟后），"
            f"已为你整理{'与'.join(context_bits)}。"
        )
        memory_refs = _str_list(event.get("memory_refs"), limit=120)
        evidence: EvidenceMeta = {
            "watermark": watermark_out
            or datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d %H:%M"),
            "collected_at": datetime.fromtimestamp(now, zone).isoformat(timespec="seconds"),
            "completeness": "complete",
            "watermark_status": "verified",
            "source_refs": source_refs[:5],
            "memory_refs": memory_refs[:5],
        }
        findings.append(
            _make_finding(
                user_id=user_id,
                hub_agent_id=hub_agent_id,
                code="C5",
                priority="P2",
                source_id="feishu_calendar",
                source_name="会前智能备忘",
                key=f"{event_id}:{start_at}",
                title=f"会前备忘：{event_title}",
                summary=summary,
                draft_markdown="\n".join(draft_lines),
                evidence_meta=evidence,
                now=now,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# C6: 整改/工单超期未关 (Overdue rectification/inspection tickets)
# ---------------------------------------------------------------------------


def evaluate_c6_overdue_tickets(
    user_id: int,
    hub_agent_id: str,
    tickets: Sequence[Observation],
    *,
    now: int,
    timezone: str = "Asia/Shanghai",
) -> list[ProactiveFinding]:
    """Detect overdue open rectification/inspection tickets from weekly-dashboard/dianjian."""
    zone = ZoneInfo(timezone)
    grouped: dict[str, list[tuple[int, str, dict[str, str]]]] = {}
    source_names: dict[str, str] = {}
    watermarks: dict[str, str] = {}

    for ticket in tickets:
        if _is_private_raw(ticket):
            continue
        if _status_lower(ticket) in _DONE_STATUSES:
            continue
        due_at = _parse_ts(ticket.get("due_at") or ticket.get("deadline"), zone)
        explicit_days = _number(ticket.get("overdue_days"))
        age_days: int | None = None
        if due_at is not None and due_at < now:
            age_days = max(1, (now - due_at) // 86400)
        elif explicit_days is not None and explicit_days > 0:
            age_days = max(1, int(explicit_days))
        elif ticket.get("is_overdue") is True:
            age_days = 1
        if age_days is None:
            continue

        title = _text(ticket.get("title") or ticket.get("summary") or ticket.get("issue"), 140)
        if not title:
            continue
        source_id = _text(ticket.get("source_id") or ticket.get("source"), 60) or "weekly-dashboard"
        source_name = _text(ticket.get("source_name"), 60) or (
            "点检工单" if "dianjian" in source_id.casefold() else "周报整改看板"
        )
        source_names[source_id] = source_name
        wm = _watermark(ticket)
        if wm:
            watermarks[source_id] = wm

        ticket_id = (
            _text(ticket.get("ticket_id") or ticket.get("id"), 60) or _normalize_title(title)[:24]
        )
        owner = _text(ticket.get("owner") or ticket.get("assignee"), 60) or "未指派"
        store = _text(ticket.get("store_name") or ticket.get("region"), 60)
        grouped.setdefault(source_id, []).append(
            (
                age_days,
                ticket_id,
                {
                    "ticket_id": ticket_id,
                    "title": title,
                    "owner": owner,
                    "store": store,
                    "age_days": str(age_days),
                },
            )
        )

    findings: list[ProactiveFinding] = []
    for source_id in sorted(grouped):
        entries = sorted(grouped[source_id], key=lambda item: (-item[0], item[1]))
        total_overdue = len(entries)
        max_age_days = entries[0][0]
        top3 = [entry[2] for entry in entries[:3]]
        source_name = source_names[source_id]
        watermark = watermarks.get(source_id)
        waterline = f"截至 {watermark}" if watermark else "截至本次巡检"

        summary = (
            f"{source_name}存在 {total_overdue} 条超期未闭环整改/点检工单，"
            f"最长账龄 {max_age_days} 天（{waterline}）。"
        )
        draft_lines = [
            f"- **超期总条数**：{total_overdue} 条",
            f"- **最长账龄**：{max_age_days} 天",
            f"- **数据源水位线**：{watermark or datetime.fromtimestamp(now, zone).strftime('%Y-%m-%d %H:%M')}",
            "",
            "**Top 3 超期工单摘要**",
        ]
        for idx, row in enumerate(top3, start=1):
            loc = f"｜{row['store']}" if row["store"] else ""
            draft_lines.append(
                f"{idx}. **{row['title']}**｜超期 {row['age_days']} 天｜负责人：{row['owner']}{loc}"
            )

        evidence: EvidenceMeta = {
            "watermark": watermark,
            "collected_at": datetime.fromtimestamp(now, zone).isoformat(timespec="seconds"),
            "completeness": "complete",
            "watermark_status": "verified" if watermark else "reference",
            "source_refs": [f"{source_name}:{row['ticket_id']}" for row in top3],
            "memory_refs": [],
        }
        findings.append(
            _make_finding(
                user_id=user_id,
                hub_agent_id=hub_agent_id,
                code="C6",
                priority="P1",
                source_id=source_id,
                source_name=source_name,
                key=f"overdue:{total_overdue}:{max_age_days}:{top3[0]['ticket_id']}",
                title=f"{source_name} {total_overdue} 条工单超期未关",
                summary=summary,
                draft_markdown="\n".join(draft_lines),
                evidence_meta=evidence,
                now=now,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# E4: 周五周报素材预写 (Friday weekly report draft)
# ---------------------------------------------------------------------------


def evaluate_e4_weekly_report_draft(
    user_id: int,
    hub_agent_id: str,
    *,
    historical_meetings: Sequence[Observation] = (),
    tasks: Sequence[Observation] = (),
    weekly_findings: Sequence[Observation] = (),
    now: int,
    timezone: str = "Asia/Shanghai",
    force: bool = False,
) -> list[ProactiveFinding]:
    """Assemble Friday copy-ready 3-part weekly report draft with attributed numbers only."""
    zone = ZoneInfo(timezone)
    local_dt = datetime.fromtimestamp(now, zone)
    if not force and local_dt.weekday() != 4:
        return []

    monday = local_dt.date() - timedelta(days=local_dt.weekday())
    week_start_ts = int(datetime.combine(monday, local_time.min, zone).timestamp())

    progress_items: list[str] = []
    data_risk_items: list[str] = []
    next_week_items: list[str] = []
    source_refs: list[str] = []

    for meeting in historical_meetings:
        if _is_private_raw(meeting) or meeting.get("verified_attendance") is False:
            continue
        ts = _parse_ts(
            meeting.get("ended_at") or meeting.get("occurred_at") or meeting.get("published_at"),
            zone,
        )
        if ts is not None and ts < week_start_ts:
            continue
        m_title = _text(meeting.get("title") or meeting.get("meeting_title"), 100)
        date_str = _short_date_label(meeting, zone, now=now)
        conclusions = _str_list(meeting.get("conclusions"), limit=180)
        if not conclusions:
            single = _text(meeting.get("conclusion") or meeting.get("summary"), 180)
            if single:
                conclusions = [single]
        for line in conclusions[:2]:
            source_label = m_title or "已核实妙记"
            if _DIGIT_RE.search(line):
                progress_items.append(f"- {line}（来源：{source_label} {date_str}）")
            else:
                progress_items.append(f"- {line}（{source_label} {date_str}）")
        if m_title and m_title not in source_refs:
            source_refs.append(m_title)
        for follow_up in _str_list(
            meeting.get("open_action_items") or meeting.get("next_steps"), limit=160
        )[:2]:
            if _DIGIT_RE.search(follow_up) and not m_title:
                continue
            suffix = f"（来源：{m_title or '本周会议'} {date_str}）"
            next_week_items.append(f"- {follow_up}{suffix}")

    for task in tasks:
        if _is_private_raw(task):
            continue
        ts = _parse_ts(
            task.get("completed_at") or task.get("updated_at") or task.get("created_at"), zone
        )
        if ts is not None and ts < week_start_ts:
            continue
        t_title = _text(task.get("title") or task.get("name"), 160)
        if not t_title:
            continue
        status = _status_lower(task)
        src_name = _text(task.get("source_name") or task.get("source_id"), 60) or "任务进展"
        date_str = _short_date_label(task, zone, now=now)
        if status in _PROGRESSED_STATUSES:
            progress_items.append(f"- {t_title}（来源：{src_name} {date_str}）")
            if src_name not in source_refs:
                source_refs.append(src_name)
        elif status in {"open", "todo", "pending", "待处理", "未开始"}:
            next_week_items.append(f"- 跟进：{t_title}（来源：{src_name} {date_str}）")

    for finding in weekly_findings:
        if _is_private_raw(finding):
            continue
        ts = _parse_ts(
            finding.get("created_at") or finding.get("updated_at") or finding.get("collected_at"),
            zone,
        )
        if ts is not None and ts < week_start_ts:
            continue
        f_summary = _text(finding.get("summary") or finding.get("title"), 200)
        if not f_summary:
            continue
        src_name = _text(finding.get("source_name"), 60)
        date_str = _short_date_label(finding, zone, now=now)
        # Strict attribution: never emit unattributed numbers in weekly report material
        if _DIGIT_RE.search(f_summary) and not src_name:
            continue
        attr = f"（来源：{src_name} {date_str}）" if src_name else f"（{date_str}）"
        data_risk_items.append(f"- {f_summary}{attr}")
        if src_name and src_name not in source_refs:
            source_refs.append(src_name)

    if not progress_items and not data_risk_items and not next_week_items:
        return []

    week_label = f"{monday:%m-%d} 至 {local_dt.date():%m-%d}"
    draft_sections = [
        f"**一、本周重点推进（{week_label}）**",
        *(progress_items[:6] or ["- 本周已核实会议与任务推进项待补充。"]),
        "",
        "**二、关键数据与风险处理**",
        *(data_risk_items[:6] or ["- 本周无额外高优异常指标记录。"]),
        "",
        "**三、下周重点计划**",
        *(next_week_items[:5] or ["- 持续跟进本周未闭环事项与例行巡检。"]),
    ]

    summary = (
        f"已汇总本周（{week_label}）{len(progress_items)} 项推进、"
        f"{len(data_risk_items)} 条数据/风险与 {len(next_week_items)} 项下周计划素材，可直接复制微调。"
    )
    evidence: EvidenceMeta = {
        "watermark": local_dt.strftime("%Y-%m-%d %H:%M"),
        "collected_at": local_dt.isoformat(timespec="seconds"),
        "completeness": "complete",
        "watermark_status": "verified",
        "source_refs": source_refs[:6] or ["weekly_report_synthesizer"],
        "memory_refs": [],
    }
    return [
        _make_finding(
            user_id=user_id,
            hub_agent_id=hub_agent_id,
            code="E4",
            priority="P3",
            source_id="weekly_report_synthesizer",
            source_name="周报素材预写",
            key=f"week:{monday.isoformat()}",
            title=f"周五周报素材预写（{week_label}）",
            summary=summary,
            draft_markdown="\n".join(draft_sections),
            evidence_meta=evidence,
            now=now,
        )
    ]


# ---------------------------------------------------------------------------
# E5: 周日飞书记忆体检卡 (Sunday / stale-hit memory health check)
# ---------------------------------------------------------------------------


def _stale_reason(fact_type: str, state: str) -> str:
    if fact_type == "business_snapshot" and state == "expired":
        return "业务快照已跨日或超 24 小时，需重新读取最新业务源"
    if state == "needs_verification":
        return "距上次核验已超 7 天，需确认是否仍有效"
    return "记忆已过期，建议停用或重新核验"


def _coerce_stale_fact(item: MemoryFact | Observation, zone: ZoneInfo) -> dict[str, object] | None:
    if isinstance(item, MemoryFact):
        if item.state not in ("expired", "needs_verification"):
            return None
        text = _text(item.text, 160)
        if not text:
            return None
        return {
            "memory_id": item.memory_id,
            "fact_type": item.fact_type,
            "fact_type_label": _FACT_TYPE_LABELS.get(item.fact_type, item.fact_type),
            "summary": text,
            "written_at": item.written_at,
            "written_date": datetime.fromtimestamp(item.written_at, zone).strftime("%Y-%m-%d"),
            "last_verified_at": item.last_verified_at,
            "state": item.state,
            "reason": _stale_reason(item.fact_type, item.state),
        }
    if not isinstance(item, Mapping):
        return None
    state = str(item.get("state") or item.get("staleness_status") or "").strip().casefold()
    if state not in ("expired", "needs_verification"):
        return None
    memory_id = _text(item.get("memory_id") or item.get("id"), 100)
    text = _text(item.get("text") or item.get("assertion") or item.get("summary"), 160)
    if not memory_id or not text:
        return None
    fact_type = str(item.get("fact_type") or "in_progress").strip().casefold()
    written_ts = _parse_ts(item.get("written_at") or item.get("created_at"), zone) or 0
    verified_ts = _parse_ts(item.get("last_verified_at"), zone) or written_ts
    written_date = (
        datetime.fromtimestamp(written_ts, zone).strftime("%Y-%m-%d") if written_ts > 0 else "未知"
    )
    return {
        "memory_id": memory_id,
        "fact_type": fact_type,
        "fact_type_label": _FACT_TYPE_LABELS.get(fact_type, fact_type),
        "summary": text,
        "written_at": written_ts,
        "written_date": written_date,
        "last_verified_at": verified_ts,
        "state": state,
        "reason": _stale_reason(fact_type, state),
    }


def evaluate_e5_memory_health_check(
    user_id: int,
    hub_agent_id: str,
    *,
    memory_guard: ProactiveMemory | None = None,
    stale_memories: Sequence[MemoryFact | Observation] = (),
    recall_hit_stale: bool = False,
    panel_url: str | None = None,
    now: int,
    timezone: str = "Asia/Shanghai",
    force: bool = False,
) -> list[ProactiveFinding]:
    """Build Sunday (or stale-recall-triggered) Top-5 memory health check card finding."""
    zone = ZoneInfo(timezone)
    local_dt = datetime.fromtimestamp(now, zone)
    if not force and not recall_hit_stale and local_dt.weekday() != 6:
        return []

    raw_items: list[MemoryFact | Observation] = []
    if memory_guard is not None:
        raw_items.extend(memory_guard.list_stale_or_unverified_memories(now=now, limit=5))
    raw_items.extend(stale_memories)

    deduped: dict[str, dict[str, object]] = {}
    for entry in raw_items:
        normalized = _coerce_stale_fact(entry, zone)
        if normalized is None:
            continue
        mid = str(normalized["memory_id"])
        if mid not in deduped:
            deduped[mid] = normalized

    if not deduped:
        return []

    top5 = sorted(
        deduped.values(),
        key=lambda row: (int(cast(int, row["last_verified_at"])), str(row["memory_id"])),
    )[:5]

    expired_count = sum(1 for row in top5 if row["state"] == "expired")
    unverified_count = len(top5) - expired_count
    summary_parts: list[str] = []
    if expired_count:
        summary_parts.append(f"{expired_count} 条已过期")
    if unverified_count:
        summary_parts.append(f"{unverified_count} 条待核实")
    summary = (
        f"本次记忆体检发现 {'、'.join(summary_parts)}（展示 Top {len(top5)} 条），"
        "请确认仍有效或一键停用过期记忆。"
    )

    draft_lines = ["**待体检记忆清单（Top 5）**"]
    memory_items_meta: list[dict[str, str]] = []
    memory_refs: list[str] = []
    for idx, row in enumerate(top5, start=1):
        ftype_label = str(row["fact_type_label"])
        item_summary = str(row["summary"])
        written_date = str(row["written_date"])
        reason = str(row["reason"])
        draft_lines.append(
            f"{idx}. 【{ftype_label}】{item_summary}｜写入日：{written_date}｜原因：{reason}"
        )
        memory_items_meta.append(
            {
                "fact_type": ftype_label,
                "summary": item_summary,
                "written_date": written_date,
                "reason": reason,
                "state": str(row["state"]),
            }
        )
        memory_refs.append(f"{ftype_label}：{item_summary[:36]}")

    safe_url = _safe_panel_url(panel_url)
    evidence: dict[str, object] = {
        "watermark": local_dt.strftime("%Y-%m-%d %H:%M"),
        "collected_at": local_dt.isoformat(timespec="seconds"),
        "completeness": "complete",
        "watermark_status": "verified",
        "source_refs": ["proactive_memory_guard"],
        "memory_refs": memory_refs,
        "memory_items": memory_items_meta,
    }
    if safe_url:
        evidence["panel_url"] = safe_url

    key = "|".join(str(row["memory_id"]) for row in top5)
    return [
        _make_finding(
            user_id=user_id,
            hub_agent_id=hub_agent_id,
            code="E5",
            priority="P3",
            source_id="proactive_memory_guard",
            source_name="记忆体检",
            key=key,
            title=f"周日记忆体检：待核实/过期 {len(top5)} 条",
            summary=summary,
            draft_markdown="\n".join(draft_lines),
            evidence_meta=cast(EvidenceMeta, evidence),
            now=now,
        )
    ]


# ---------------------------------------------------------------------------
# Unified entry point
# ---------------------------------------------------------------------------


def evaluate_loops_and_weekly(
    user_id: int,
    hub_agent_id: str,
    inputs: LoopsWeeklyInputs,
    *,
    now: int | None = None,
    timezone: str = "Asia/Shanghai",
) -> list[ProactiveFinding]:
    """Run all 6 P3-B Slice 2 evaluators (C1/C4/C5/C6/E4/E5) and return sorted findings."""
    current = int(time.time()) if now is None else now
    findings: list[ProactiveFinding] = [
        *evaluate_c1_unlanded_meeting_actions(
            user_id,
            hub_agent_id,
            inputs.meeting_action_items,
            inputs.existing_tasks,
            now=current,
            timezone=timezone,
            min_age_hours=inputs.c1_min_age_hours,
        ),
        *evaluate_c4_stagnant_projects(
            user_id,
            hub_agent_id,
            inputs.projects_and_demands,
            now=current,
            timezone=timezone,
            stagnant_days=inputs.c4_stagnant_days,
        ),
        *evaluate_c5_pre_meeting_memo(
            user_id,
            hub_agent_id,
            inputs.upcoming_events,
            inputs.historical_meetings,
            inputs.business_metrics,
            now=current,
            timezone=timezone,
            min_minutes=inputs.c5_min_minutes,
            max_minutes=inputs.c5_max_minutes,
        ),
        *evaluate_c6_overdue_tickets(
            user_id,
            hub_agent_id,
            inputs.overdue_tickets,
            now=current,
            timezone=timezone,
        ),
        *evaluate_e4_weekly_report_draft(
            user_id,
            hub_agent_id,
            historical_meetings=inputs.historical_meetings,
            tasks=inputs.existing_tasks,
            weekly_findings=inputs.weekly_findings,
            now=current,
            timezone=timezone,
            force=inputs.force_e4,
        ),
        *evaluate_e5_memory_health_check(
            user_id,
            hub_agent_id,
            memory_guard=inputs.memory_guard,
            stale_memories=inputs.stale_memories,
            recall_hit_stale=inputs.recall_hit_stale,
            panel_url=inputs.memory_panel_url,
            now=current,
            timezone=timezone,
            force=inputs.force_e5,
        ),
    ]
    return sorted(
        findings,
        key=lambda finding: (
            finding["priority"],
            finding["scenario_code"],
            finding["finding_id"],
        ),
    )


__all__ = [
    "LOOP_WEEKLY_CATEGORIES",
    "LoopWeeklyScenario",
    "LoopsWeeklyInputs",
    "evaluate_c1_unlanded_meeting_actions",
    "evaluate_c4_stagnant_projects",
    "evaluate_c5_pre_meeting_memo",
    "evaluate_c6_overdue_tickets",
    "evaluate_e4_weekly_report_draft",
    "evaluate_e5_memory_health_check",
    "evaluate_loops_and_weekly",
]
