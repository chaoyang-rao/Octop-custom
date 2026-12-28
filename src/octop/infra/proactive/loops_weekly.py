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
_PRIVATE_TEXT_RE = re.compile(
    r"<at\b|(?:私聊原文|审批意见|会议逐字稿)\s*[:：]",
    re.IGNORECASE,
)
_SYNONYM_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("落实", "推进"),
    ("跟进", "推进"),
    ("执行", "推进"),
    ("推动", "推进"),
    ("解决", "处理"),
    ("修复", "处理"),
    ("整改", "处理"),
    ("延迟", "超时"),
    ("滞后", "超时"),
    ("逾期", "超时"),
    ("回顾", "复盘"),
    ("总结", "复盘"),
    ("发布", "上线"),
    ("交付", "上线"),
    ("排查", "核查"),
    ("检查", "核查"),
    ("核验", "核查"),
    ("复核", "核查"),
    ("改进", "优化"),
    ("升级", "优化"),
    ("撰写", "整理"),
    ("输出", "整理"),
    ("梳理", "整理"),
    ("计划", "方案"),
)
_CJK_STOP_CHARS = frozenset("的了和与及在对把被将做为中上下后前并或请需待")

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
_PLACEHOLDER_TOKENS = _EMPTY_PROGRESS_TOKENS | frozenset(
    {"unknown", "未知", "待补充", "待确认", "无结论", "暂无结论", "暂无更新", "无更新"}
)
_INVALID_WATERMARK_STATUSES = frozenset(
    {"unknown", "missing", "stale", "invalid", "discontinued", "unknown_external_mcp"}
)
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


def _source_id(record: Observation, fallback: str) -> str:
    value = record.get("source_id") or record.get("source")
    return value if isinstance(value, str) and value.strip() else fallback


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


_EDGE_PUNCT_CHARS = " \t\r\n.,;:!?()[]{}<>\"'`~-–—。，；：！？（）【】《》「」『』、…·"
_WATERMARK_PREFIX_RE = re.compile(
    r"^(?:(?:数据)?(?:截至|截止)|watermark|as\s+of|data\s+cutoff)\s*[:：]?\s*",
    re.IGNORECASE,
)
_SLASH_DATE_PREFIX_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})(?=$|[ T])")


def _is_placeholder_text(text: str) -> bool:
    stripped = text.strip(_EDGE_PUNCT_CHARS).casefold()
    return not stripped or stripped in _PLACEHOLDER_TOKENS


def _has_valid_watermark_date(watermark: str, zone: ZoneInfo, *, now: int) -> bool:
    if _is_placeholder_text(watermark):
        return False
    normalized = _WATERMARK_PREFIX_RE.sub("", watermark.strip()).strip()
    normalized = _SLASH_DATE_PREFIX_RE.sub(r"\1-\2-\3", normalized)
    ts = _parse_ts(normalized, zone)
    if ts is None:
        return False
    today = datetime.fromtimestamp(now, zone).date()
    wm_date = datetime.fromtimestamp(ts, zone).date()
    return ts <= now and wm_date <= today


def _is_private_raw(record: Observation) -> bool:
    if record.get("is_private_raw") is True:
        return True
    origin = str(record.get("origin") or "").strip().casefold()
    source_id = str(record.get("source_id") or "").strip().casefold()
    chat_type = str(record.get("chat_type") or "").strip().casefold()
    if origin in _PRIVATE_ORIGINS or source_id in _PRIVATE_SOURCE_IDS:
        return True
    if chat_type in {"p2p", "private", "dm", "direct"}:
        return True
    for key in (
        "title",
        "name",
        "summary",
        "text",
        "assertion",
        "conclusion",
        "meeting_title",
        "description",
        "action",
    ):
        val = record.get(key)
        if isinstance(val, str) and _PRIVATE_TEXT_RE.search(val):
            return True
    for key in ("conclusions", "open_action_items", "next_steps"):
        seq = record.get(key)
        if isinstance(seq, (list, tuple)) and any(
            isinstance(entry, str) and _PRIVATE_TEXT_RE.search(entry) for entry in seq
        ):
            return True
    return False


def _canonicalize_synonyms(text: str) -> str:
    cleaned = _ACTION_PREFIX_RE.sub("", text.strip()).casefold()
    for src, dst in _SYNONYM_REPLACEMENTS:
        cleaned = cleaned.replace(src, dst)
    return cleaned


def _normalize_title(text: str) -> str:
    cleaned = _ACTION_PREFIX_RE.sub("", text.strip())
    return _NON_WORD_RE.sub("", cleaned).casefold()


def _extract_tokens(text: str) -> set[str]:
    cleaned = _canonicalize_synonyms(text)
    tokens: set[str] = set(_ASCII_WORD_RE.findall(cleaned))
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            if run not in _CJK_STOP_CHARS:
                tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _extract_content_units(text: str) -> set[str]:
    cleaned = _canonicalize_synonyms(text)
    units: set[str] = set(_ASCII_WORD_RE.findall(cleaned))
    for run in _CJK_RUN_RE.findall(cleaned):
        for ch in run:
            if ch not in _CJK_STOP_CHARS:
                units.add(ch)
    return units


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
    canon_l = _NON_WORD_RE.sub("", _canonicalize_synonyms(left))
    canon_r = _NON_WORD_RE.sub("", _canonicalize_synonyms(right))
    if canon_l and canon_l == canon_r:
        return True
    shorter = min(len(norm_l), len(norm_r))
    if shorter >= 4 and (norm_l in norm_r or norm_r in norm_l):
        return True
    shorter_c = min(len(canon_l), len(canon_r))
    if shorter_c >= 4 and (canon_l in canon_r or canon_r in canon_l):
        return True
    tok_l = _extract_tokens(left)
    tok_r = _extract_tokens(right)
    if tok_l and tok_r:
        inter = tok_l & tok_r
        if inter:
            jaccard = len(inter) / len(tok_l | tok_r)
            overlap = len(inter) / min(len(tok_l), len(tok_r))
            if jaccard >= 0.40:
                return True
            if len(inter) >= 2 and overlap >= 0.55:
                return True
            if same_owner and len(inter) >= 2 and overlap >= 0.35:
                return True
    if same_owner:
        units_l = _extract_content_units(left)
        units_r = _extract_content_units(right)
        if units_l and units_r:
            shared = units_l & units_r
            ratio = len(shared) / min(len(units_l), len(units_r))
            if len(shared) >= 4 and ratio >= 0.60:
                return True
    return False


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
        "scenario_code": code,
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


def _short_date_label(record: Observation, zone: ZoneInfo, *, now: int | None = None) -> str:
    watermark = _watermark(record)
    if watermark:
        full_match = re.search(r"\b\d{4}-(\d{2})-(\d{2})\b", watermark)
        if full_match:
            return f"{full_match.group(1)}-{full_match.group(2)}"
        short_match = re.search(r"(?<!\d)(\d{2})-(\d{2})(?!\d)", watermark)
        if short_match:
            return f"{short_match.group(1)}-{short_match.group(2)}"
    for key in (
        "occurred_at",
        "ended_at",
        "completed_at",
        "collected_at",
        "updated_at",
        "created_at",
    ):
        ts = _parse_ts(record.get(key), zone)
        if ts is not None:
            return datetime.fromtimestamp(ts, zone).strftime("%m-%d")
    return datetime.fromtimestamp(now, zone).strftime("%m-%d") if now is not None else ""


def _extract_progress_text(value: object, *, max_len: int = 400) -> str:
    """Extract sanitized text from string or structured (list/dict) weekly progress."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        cleaned = _text(value, max_len)
        return "" if cleaned.strip().casefold() in _EMPTY_PROGRESS_TOKENS else cleaned
    if isinstance(value, (int, float)) and math.isfinite(value):
        return f"{value:g}"
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        parts: list[str] = []
        for elem in value:
            piece = _extract_progress_text(elem, max_len=200)
            if piece:
                parts.append(piece)
            if len(parts) >= 5:
                break
        joined = "；".join(parts)
        return _text(joined, max_len) if joined else ""
    if isinstance(value, Mapping):
        preferred = ("summary", "content", "text", "progress", "note", "status", "items", "updates")
        seen: set[str] = set()
        parts = []
        for key in (*preferred, *(str(k) for k in value)):
            if key in seen or key not in value:
                continue
            seen.add(key)
            piece = _extract_progress_text(value[key], max_len=200)
            if piece:
                parts.append(piece)
            if len(parts) >= 5:
                break
        joined = "；".join(parts)
        return _text(joined, max_len) if joined else ""
    return ""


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

    normalized_tasks: list[tuple[str, str, str, str]] = []
    for task in existing_tasks:
        if _is_private_raw(task):
            continue
        task_title = _text(task.get("title") or task.get("summary") or task.get("name"), 200)
        task_extra = " ".join(
            part
            for part in (
                task_title,
                _text(task.get("description"), 160),
                *_str_list(task.get("keywords"), limit=40),
                *_str_list(task.get("tags"), limit=40),
            )
            if part
        )
        task_owner = _text(task.get("owner") or task.get("assignee"), 60)
        linked_action = _text(
            task.get("source_action_id") or task.get("meeting_action_id"),
            100,
        )
        if task_title or task_extra or linked_action:
            normalized_tasks.append((task_title, task_extra, task_owner, linked_action))

    unlanded: list[dict[str, str]] = []
    source_refs: list[str] = []
    latest_watermark: str | None = None

    for item in meeting_action_items:
        if _is_private_raw(item):
            continue
        # Fail-closed: only explicitly verified attendance may enter C1.
        if item.get("verified_attendance") is not True:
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
        for task_title, task_extra, task_owner, linked_action in normalized_tasks:
            if action_id and linked_action and action_id == linked_action:
                landed = True
                break
            same_owner = _owners_match(owner, task_owner)
            candidates = (task_title, task_extra) if task_extra != task_title else (task_title,)
            if any(
                cand
                and (
                    _titles_similar(action_title, cand, same_owner=same_owner)
                    or (keywords and _titles_similar(match_text, cand, same_owner=same_owner))
                )
                for cand in candidates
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

        source_id = _source_id(item, "promanage")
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
        cleaned_weekly = _extract_progress_text(raw_weekly, max_len=400)
        weekly_empty = item.get("weekly_progress_empty") is True or (
            has_weekly_key and not cleaned_weekly
        )
        over_threshold = days_stagnant is not None and days_stagnant >= threshold_days
        if not over_threshold and not weekly_empty:
            continue

        owner = _text(item.get("owner") or item.get("assignee"), 60) or "未标注"
        last_progress = (
            _extract_progress_text(item.get("last_progress"), max_len=400)
            or _extract_progress_text(item.get("latest_progress"), max_len=400)
            or cleaned_weekly
            or "（周进展为空）"
        )
        watermark = _watermark(item)
        if watermark and _is_placeholder_text(watermark):
            watermark = None
        waterline = f"数据截至 {watermark}" if watermark else "数据源水位线未知"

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
            f"- **数据源水位线**：{watermark or '未知（源数据未提供水位线）'}",
            "",
            f"**建议跟进草稿（待确认）**：@{owner} 请同步「{name}」最新进展及当前卡点。",
        ]
        evidence: EvidenceMeta = {
            "watermark": watermark,
            "collected_at": datetime.fromtimestamp(
                _parse_ts(item.get("collected_at"), zone) or now, zone
            ).isoformat(timespec="seconds"),
            "completeness": _text(item.get("completeness"), 32) or "complete",
            "watermark_status": "verified" if watermark else "unknown",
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

        # Match verified historical meetings that have real conclusions or open action items.
        matched_meetings: list[tuple[int, Observation, list[str], list[str]]] = []
        for meeting in historical_meetings:
            if _is_private_raw(meeting) or meeting.get("verified_attendance") is not True:
                continue
            if not _event_matches_record(event_title, event_topic, event_series, meeting):
                continue
            conclusions = [
                line
                for line in _str_list(meeting.get("conclusions"), limit=200)
                if not _is_placeholder_text(line)
            ]
            if not conclusions:
                single_conclusion = _text(meeting.get("conclusion") or meeting.get("summary"), 240)
                if single_conclusion and not _is_placeholder_text(single_conclusion):
                    conclusions = [single_conclusion]
            open_items = [
                line
                for line in _str_list(
                    meeting.get("open_action_items") or meeting.get("action_items"),
                    limit=180,
                )
                if not _is_placeholder_text(line)
            ]
            if not conclusions and not open_items:
                continue
            ts = _parse_ts(
                meeting.get("ended_at")
                or meeting.get("occurred_at")
                or meeting.get("published_at"),
                zone,
            )
            if ts is None or ts >= now:
                continue
            matched_meetings.append((ts, meeting, conclusions, open_items))
        matched_meetings.sort(key=lambda pair: -pair[0])

        # Match authorized business metrics with real numeric values, units, and verified watermarks (<=2)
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
            wm_status = (
                str(
                    metric.get("watermark_status")
                    or _mapping(metric.get("_time_meta")).get("watermark_status")
                    or ""
                )
                .strip()
                .casefold()
            )
            if (
                not metric_name
                or val is None
                or not unit
                or not any(c.isalpha() or c in "%‰°¥$€" for c in unit)
                or not watermark
                or not _has_valid_watermark_date(watermark, zone, now=now)
                or wm_status in _INVALID_WATERMARK_STATUSES
            ):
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

        # Strict anti-empty-shell rule: skip if no substantive meeting AND no valid metric linked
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
            latest_ts, latest_meeting, conclusions, open_items = matched_meetings[0]
            m_title = (
                _text(latest_meeting.get("title") or latest_meeting.get("meeting_title"), 100)
                or "上次会议"
            )
            m_date = (
                datetime.fromtimestamp(latest_ts, zone).strftime("%m-%d") if latest_ts > 0 else ""
            )
            source_refs.append(m_title)
            if conclusions:
                draft_lines.append("")
                date_suffix = f"（{m_date}）" if m_date else ""
                draft_lines.append(f"**上次相关会议结论**｜{m_title}{date_suffix}")
                for line in conclusions[:3]:
                    draft_lines.append(f"- {line}")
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
            "send_until": start_at - min_sec + 1,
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
    grouped: dict[str, list[tuple[int | None, str, dict[str, str]]]] = {}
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
        if due_at is not None:
            # Strict gate: future deadlines are never overdue regardless of other flags.
            if due_at > now:
                continue
            age_days = max(1, (now - due_at) // 86400) if due_at < now else 0
        elif explicit_days is not None and explicit_days > 0:
            age_days = int(explicit_days)
        elif ticket.get("is_overdue") is True:
            # Do not fabricate aging days when deadline & overdue_days are missing.
            age_days = None
        else:
            continue

        title = _text(ticket.get("title") or ticket.get("summary") or ticket.get("issue"), 140)
        if not title:
            continue
        source_id = _source_id(ticket, "weekly-dashboard")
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
                    "age_label": f"超期 {age_days} 天"
                    if age_days is not None
                    else "已超期（截止日缺失）",
                },
            )
        )

    findings: list[ProactiveFinding] = []
    for source_id in sorted(grouped):
        entries = sorted(
            grouped[source_id],
            key=lambda item: (item[0] is None, -(item[0] or 0), item[1]),
        )
        total_overdue = len(entries)
        known_ages = [entry[0] for entry in entries if entry[0] is not None]
        max_age_days = max(known_ages) if known_ages else None
        top3 = [entry[2] for entry in entries[:3]]
        source_name = source_names[source_id]
        watermark = watermarks.get(source_id)
        waterline = f"截至 {watermark}" if watermark else "截至本次巡检"

        age_summary = (
            f"最长账龄 {max_age_days} 天"
            if max_age_days is not None
            else "账龄待补齐（源数据缺失截止日）"
        )
        summary = f"{source_name}存在 {total_overdue} 条超期未闭环整改/点检工单，{age_summary}（{waterline}）。"
        draft_lines = [
            f"- **超期总条数**：{total_overdue} 条",
            f"- **最长账龄**：{f'{max_age_days} 天' if max_age_days is not None else '待补齐（源数据缺失截止日）'}",
            f"- **数据源水位线**：{watermark or datetime.fromtimestamp(now, zone).strftime('%Y-%m-%d %H:%M')}",
            "",
            "**Top 3 超期工单摘要**",
        ]
        for idx, row in enumerate(top3, start=1):
            loc = f"｜{row['store']}" if row["store"] else ""
            draft_lines.append(
                f"{idx}. **{row['title']}**｜{row['age_label']}｜负责人：{row['owner']}{loc}"
            )

        evidence: EvidenceMeta = {
            "watermark": watermark,
            "collected_at": datetime.fromtimestamp(now, zone).isoformat(timespec="seconds"),
            "completeness": "complete" if max_age_days is not None else "partial",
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
                key=f"overdue:{total_overdue}:{max_age_days if max_age_days is not None else 'unknown'}:{top3[0]['ticket_id']}",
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
        if _is_private_raw(meeting) or meeting.get("verified_attendance") is not True:
            continue
        ts = _parse_ts(
            meeting.get("ended_at") or meeting.get("occurred_at") or meeting.get("published_at"),
            zone,
        )
        if ts is not None and ts < week_start_ts:
            continue
        # Never fabricate a source label: drop meetings without an explicit compliant source title.
        m_title = _text(
            meeting.get("title") or meeting.get("meeting_title") or meeting.get("source_name"),
            100,
        )
        if not m_title:
            continue
        date_str = _short_date_label(meeting, zone, now=None)
        conclusions = _str_list(meeting.get("conclusions"), limit=180)
        if not conclusions:
            single = _text(meeting.get("conclusion") or meeting.get("summary"), 180)
            if single:
                conclusions = [single]
        for line in conclusions[:2]:
            if _DIGIT_RE.search(line) and not date_str:
                continue
            attr = f"（来源：{m_title} {date_str}）" if date_str else f"（来源：{m_title}）"
            progress_items.append(f"- {line}{attr}")
        if m_title not in source_refs:
            source_refs.append(m_title)
        for follow_up in _str_list(
            meeting.get("open_action_items") or meeting.get("next_steps"), limit=160
        )[:2]:
            if _DIGIT_RE.search(follow_up) and not date_str:
                continue
            suffix = f"（来源：{m_title} {date_str}）" if date_str else f"（来源：{m_title}）"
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
        # Never fabricate a source label for tasks lacking an explicit source.
        src_name = _text(task.get("source_name") or task.get("source_id"), 60)
        if not src_name:
            continue
        date_str = _short_date_label(task, zone, now=None)
        if _DIGIT_RE.search(t_title) and not date_str:
            continue
        status = _status_lower(task)
        attr = f"（来源：{src_name} {date_str}）" if date_str else f"（来源：{src_name}）"
        if status in _PROGRESSED_STATUSES:
            progress_items.append(f"- {t_title}{attr}")
            if src_name not in source_refs:
                source_refs.append(src_name)
        elif status in {"open", "todo", "pending", "待处理", "未开始"}:
            next_week_items.append(f"- 跟进：{t_title}{attr}")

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
        # Drop any finding lacking an explicit compliant source (especially numeric items).
        src_name = _text(finding.get("source_name"), 60)
        if not src_name:
            continue
        date_str = _short_date_label(finding, zone, now=None)
        if _DIGIT_RE.search(f_summary) and not date_str:
            continue
        attr = f"（来源：{src_name} {date_str}）" if date_str else f"（来源：{src_name}）"
        data_risk_items.append(f"- {f_summary}{attr}")
        if src_name not in source_refs:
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


def _coerce_stale_fact(
    item: MemoryFact | Observation,
    zone: ZoneInfo,
    *,
    allowed_states: frozenset[str],
) -> dict[str, object] | None:
    if isinstance(item, MemoryFact):
        if item.state not in allowed_states:
            return None
        if _PRIVATE_TEXT_RE.search(item.text):
            return None
        text = sanitize_personal_text(item.text, max_len=160)
        memory_id = sanitize_personal_text(item.memory_id, max_len=100)
        if not text or not memory_id:
            return None
        ftype_label = sanitize_personal_text(
            _FACT_TYPE_LABELS.get(item.fact_type, "其他记忆"), max_len=32
        )
        return {
            "memory_id": memory_id,
            "fact_type": item.fact_type,
            "fact_type_label": ftype_label,
            "summary": text,
            "written_at": item.written_at,
            "written_date": datetime.fromtimestamp(item.written_at, zone).strftime("%Y-%m-%d"),
            "last_verified_at": item.last_verified_at,
            "state": item.state,
            "reason": sanitize_personal_text(_stale_reason(item.fact_type, item.state), max_len=80),
        }
    if not isinstance(item, Mapping) or _is_private_raw(item):
        return None
    state = str(item.get("state") or item.get("staleness_status") or "").strip().casefold()
    if state not in allowed_states:
        return None
    memory_id = sanitize_personal_text(
        str(item.get("memory_id") or item.get("id") or ""), max_len=100
    )
    raw_text = item.get("text") or item.get("assertion") or item.get("summary")
    text = sanitize_personal_text(str(raw_text or ""), max_len=160)
    if not memory_id or not text:
        return None
    raw_fact_type = str(item.get("fact_type") or "in_progress").strip().casefold()
    fact_type = raw_fact_type if raw_fact_type in _FACT_TYPE_LABELS else "in_progress"
    ftype_label = sanitize_personal_text(_FACT_TYPE_LABELS[fact_type], max_len=32)
    written_ts = _parse_ts(item.get("written_at") or item.get("created_at"), zone) or 0
    verified_ts = _parse_ts(item.get("last_verified_at"), zone) or written_ts
    written_date = (
        datetime.fromtimestamp(written_ts, zone).strftime("%Y-%m-%d") if written_ts > 0 else "未知"
    )
    return {
        "memory_id": memory_id,
        "fact_type": fact_type,
        "fact_type_label": ftype_label,
        "summary": text,
        "written_at": written_ts,
        "written_date": written_date,
        "last_verified_at": verified_ts,
        "state": state,
        "reason": sanitize_personal_text(_stale_reason(fact_type, state), max_len=80),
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
    """Build Sunday patrol (expired+needs_verification) or non-Sunday expired-hit E5 card."""
    zone = ZoneInfo(timezone)
    local_dt = datetime.fromtimestamp(now, zone)
    is_sunday_patrol = force or local_dt.weekday() == 6
    if not is_sunday_patrol and not recall_hit_stale:
        return []
    allowed_states = (
        frozenset({"expired", "needs_verification"}) if is_sunday_patrol else frozenset({"expired"})
    )

    raw_items: list[MemoryFact | Observation] = []
    if memory_guard is not None:
        # Read full candidate set before filtering by allowed_states / privacy so valid
        # expired items are never dropped behind older needs_verification items before Top-5 cut.
        facts_fn = getattr(memory_guard, "_facts", None)
        if callable(facts_fn):
            raw_items.extend(cast(Sequence[MemoryFact], facts_fn(now)))
        else:
            raw_items.extend(memory_guard.list_stale_or_unverified_memories(now=now, limit=5))
    raw_items.extend(stale_memories)

    deduped: dict[str, dict[str, object]] = {}
    for entry in raw_items:
        normalized = _coerce_stale_fact(entry, zone, allowed_states=allowed_states)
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
        ftype_label = sanitize_personal_text(str(row["fact_type_label"]), max_len=32)
        item_summary = sanitize_personal_text(str(row["summary"]), max_len=160)
        written_date = str(row["written_date"])
        reason = sanitize_personal_text(str(row["reason"]), max_len=80)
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
        memory_refs.append(
            sanitize_personal_text(f"{ftype_label}：{item_summary[:36]}", max_len=60)
        )

    safe_url = _safe_panel_url(panel_url)
    evidence: dict[str, object] = {
        "watermark": local_dt.strftime("%Y-%m-%d %H:%M"),
        "collected_at": local_dt.isoformat(timespec="seconds"),
        "completeness": "complete",
        "watermark_status": "verified",
        "source_refs": ["proactive_memory_guard"],
        "memory_refs": memory_refs,
        "memory_items": memory_items_meta,
        "memory_ids": [str(row["memory_id"]) for row in top5],
        "confirmable_memory_ids": [
            str(row["memory_id"]) for row in top5 if row["state"] == "needs_verification"
        ],
    }
    if safe_url:
        evidence["panel_url"] = safe_url

    key = "|".join(str(row["memory_id"]) for row in top5)
    title = (
        f"周日记忆体检：待核实/过期 {len(top5)} 条"
        if is_sunday_patrol
        else f"记忆过期提醒：命中过期记忆 {len(top5)} 条"
    )
    return [
        _make_finding(
            user_id=user_id,
            hub_agent_id=hub_agent_id,
            code="E5",
            priority="P3",
            source_id="proactive_memory_guard",
            source_name="记忆体检",
            key=key,
            title=title,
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
            (*inputs.existing_tasks, *inputs.projects_and_demands),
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
