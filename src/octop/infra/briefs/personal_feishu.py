"""Read-only, per-user personal Feishu data aggregator and chat query tool.

Strictly isolates credentials and CLI state by ``user_id`` (unshared ``feishu-cli``
instances owned by that user only), enforces verified meeting attendance via
``vc:meeting.search:read`` before reading minutes/notes/docx, sanitizes high-SNR
messages, deduplicates tasks against meeting action items, and degrades gracefully
per source without blocking business daily briefs.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from langchain_core.tools import StructuredTool
from langgraph.config import get_config
from pydantic import BaseModel, Field

from octop.infra.briefs.card import BriefMetric, format_personal_watermark
from octop.infra.connectors.accounts.actor import current_vault_actor
from octop.infra.connectors.crypto import decrypt_credentials
from octop.infra.connectors.gateway.cli_dirs import resolve_cli_config_key
from octop.infra.connectors.gateway.cli_runner import run_cli
from octop.infra.connectors.gateway.feishu_creds import prepare_feishu_cli_env
from octop.infra.crypto.fernet import decrypt_json
from octop.infra.utils.paths import PathLayout

if TYPE_CHECKING:
    from octop.infra.db.repos.user_briefs import UserExpertPreferenceRow
    from octop.infra.db.services import RepoBundle

logger = logging.getLogger(__name__)

PERSONAL_FEISHU_SOURCES: tuple[str, ...] = ("calendar", "meetings", "messages", "tasks")
AUTH_DEGRADED_MESSAGE = "飞书个人授权未完成或已过期，请重新扫码授权"

_DEFAULT_SOURCE_TIMEOUT_S = 15.0
_DEFAULT_MEETINGS_TIMEOUT_S = 30.0
_DEFAULT_MEETING_LOOKBACK_HOURS = 48
_DEFAULT_MESSAGE_LOOKBACK_HOURS = 24
_MAX_CALENDAR_TODAY = 8
_MAX_CALENDAR_TOMORROW = 3
_MAX_MEETINGS = 5
_MAX_MESSAGES = 5
_MAX_TASKS = 8
_ENTERPRISE_SECRET_PURPOSE = "enterprise_identity_fernet"
_SAFE_CLI_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")

_INVALID_TOKEN_STATUSES = frozenset({"expired", "invalid", "missing", "revoked"})
_SCOPE_FALLBACK_HINTS = (
    "calendar:calendar.calendar:readonly",
    "missing required scope",
    "permission",
    "scope",
    "99991672",
)
_AUTH_ERROR_HINTS = (
    "token expired",
    "access_token",
    "invalid token",
    "unauthorized",
    "auth login",
    "not logged in",
    "not authorized",
    "用户授权",
    "未授权",
    "99991668",
    "99991663",
)

_AT_TAG_RE = re.compile(r"<at\b[^>]*>(.*?)</at>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_MOBILE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)(\d{4})\d{10}(\d{3}[\dXx])(?!\d)")
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-])([A-Za-z0-9._%+-]*)(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(authorization|bearer|access_token|refresh_token|app_secret|api_key|token|password|passwd|secret)\s*[:=]\s*([^\s,;\"']+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|t-[A-Za-z0-9_\-]{12,}|u-[A-Za-z0-9_\-]{12,}|cli_[A-Za-z0-9]{10,})\b"
)
_URL_RE = re.compile(r"https?://[^\s<>\"'）)]+")
_ACTION_PREFIX_RE = re.compile(
    r"^(?:[\[\(【（]?(?:待办|行动项|跟进|todo|action|task|ai)[\]\)】）]?\s*[:：\-]?\s*)+",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[\W_]+")
_ACTION_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*\[[ xX]?\]\s*|[-*•]\s*(?:待办|行动项|TODO|Action)[:：]\s*|\d+[.)]\s*(?:待办|行动项)[:：]\s*)(.+)$",
    re.IGNORECASE,
)

CliRunnerFn = Callable[[list[str], Mapping[str, str], float], str | Awaitable[str]]
EnvPreparerFn = Callable[[Path, str, str, str], tuple[str, dict[str, str]]]


@dataclass(frozen=True)
class CalendarEventItem:
    title: str
    start_label: str
    end_label: str
    is_tomorrow: bool = False
    location: str = ""
    start_ts: int = 0
    end_ts: int | None = None
    event_id: str = ""

    def compact_line(self) -> str:
        prefix = "明早 " if self.is_tomorrow else ""
        time_part = f"{self.start_label}–{self.end_label}" if self.end_label else self.start_label
        loc = f"（{self.location}）" if self.location else ""
        return f"{prefix}{time_part} {self.title}{loc}".strip()


@dataclass(frozen=True)
class MeetingDigestItem:
    meeting_id: str
    title: str
    time_label: str
    summary: str = ""
    action_items: tuple[str, ...] = ()
    minutes_status: str = "ok"  # ok | unavailable | note_fallback
    start_ts: int | None = None
    ended_ts: int | None = None


@dataclass(frozen=True)
class ImportantMessageItem:
    message_id: str
    tag: str  # 标旗 | @我 | 紧急 | 待确认
    sender: str
    snippet: str
    time_label: str = ""
    priority: int = 0
    ts: int = 0
    replied: bool | None = None

    def compact_line(self) -> str:
        who = f"{self.sender}：" if self.sender else ""
        when = f"（{self.time_label}）" if self.time_label else ""
        return f"[{self.tag}] {who}{self.snippet}{when}".strip()


@dataclass(frozen=True)
class TaskItem:
    task_id: str
    title: str
    due_label: str = ""
    urgency: str = "upcoming"  # overdue | due_today | due_soon | upcoming
    due_ts: int | None = None

    def compact_line(self) -> str:
        tag = {
            "overdue": "⚠️已逾期",
            "due_today": "今日到期",
            "due_soon": "近3日到期",
            "upcoming": "待办",
        }.get(self.urgency, "待办")
        due = f"（{self.due_label}）" if self.due_label else ""
        return f"[{tag}] {self.title}{due}".strip()


@dataclass(frozen=True)
class SourceFetchStatus:
    source: str
    ok: bool
    count: int = 0
    error: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class PersonalFeishuDigest:
    user_id: int
    biz_date: str
    timezone: str
    collected_at: str
    requested_sources: tuple[str, ...]
    auth_ok: bool
    auth_message: str | None = None
    calendar_events: tuple[CalendarEventItem, ...] = ()
    meetings: tuple[MeetingDigestItem, ...] = ()
    messages: tuple[ImportantMessageItem, ...] = ()
    tasks: tuple[TaskItem, ...] = ()
    source_statuses: tuple[SourceFetchStatus, ...] = ()
    deduplicated_count: int = 0


def normalize_personal_feishu_sources(raw: Any) -> list[str]:
    """Validate and preserve canonical order for ``personal_feishu_sources``."""
    if not isinstance(raw, (list, tuple, set)):
        return []
    seen: set[str] = set()
    requested = {str(item).strip().lower() for item in raw if str(item).strip()}
    ordered: list[str] = []
    for source in PERSONAL_FEISHU_SOURCES:
        if source in requested and source not in seen:
            ordered.append(source)
            seen.add(source)
    return ordered


def hub_personal_feishu_sources(pref: UserExpertPreferenceRow) -> list[str]:
    """Return enabled personal Feishu sources iff hub mode is active and explicitly opted in."""
    if not bool(pref.preferences.get("brief_hub_mode")):
        return []
    return normalize_personal_feishu_sources(pref.preferences.get("personal_feishu_sources"))


def user_has_personal_feishu_capability(repos: RepoBundle, user_id: int) -> bool:
    """Return True if ``user_id`` owns an active unshared ``feishu-cli`` or enabled hub sources."""
    for row in repos.connector_repo.list_by_user(user_id):
        if (
            row.user_id == user_id
            and row.kind == "feishu-cli"
            and row.status == "active"
            and not row.shared
            and row.has_credentials
        ):
            return True
    for pref in repos.user_brief_repo.list_preferences_for_user(user_id):
        if hub_personal_feishu_sources(pref):
            return True
    return False


def sanitize_personal_text(text: str, *, max_len: int = 72) -> str:
    """Redact PII/secrets, flatten whitespace/tags, and truncate safely for compact display."""
    cleaned = _AT_TAG_RE.sub(lambda m: m.group(1).strip(), str(text or ""))
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [已脱敏]", cleaned)
    cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=[已脱敏]", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("[已脱敏凭证]", cleaned)
    cleaned = _URL_RE.sub(_sanitize_url_match, cleaned)
    cleaned = _ID_CARD_RE.sub(r"\1**********\2", cleaned)
    cleaned = _MOBILE_RE.sub(r"\1****\2", cleaned)
    cleaned = _EMAIL_RE.sub(r"\1***\3", cleaned)
    cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _sanitize_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
        if not parts.netloc:
            return "[链接]"
        path = parts.path.rstrip("/")
        if len(path) > 24:
            path = path[:23] + "…"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    except Exception:
        return "[链接]"


def normalize_action_title(text: str) -> str:
    """Normalize an action item / task title for lightweight deduplication."""
    stripped = _ACTION_PREFIX_RE.sub("", str(text or "").strip())
    return _NON_WORD_RE.sub("", stripped).lower()


def _titles_overlap(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 6 and shorter in longer


def _resolve_tz(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name or "Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Shanghai")


def _parse_json_payload(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    if not text.startswith("{"):
        idx = text.find("{")
        if idx < 0:
            raise ValueError(f"expected JSON object from lark-cli, got: {text[:200]}")
        text = text[idx:]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON from lark-cli: {text[:200]}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("lark-cli JSON root must be an object")
    if parsed.get("ok") is False:
        err = parsed.get("error")
        msg = (
            str(err.get("message") or err)
            if isinstance(err, dict)
            else str(parsed.get("message") or parsed.get("msg") or "lark-cli error")
        )
        raise ValueError(msg)
    return parsed


def _data_root(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    data = payload.get("data")
    return data if isinstance(data, Mapping) else payload


def _extract_list(payload: Mapping[str, Any], *keys: str) -> list[dict[str, Any]]:
    roots = (_data_root(payload), payload)
    for root in roots:
        for key in keys:
            val = root.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _parse_timestamp(value: Any, tz: ZoneInfo) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, Mapping):
        if value.get("timestamp"):
            return _parse_timestamp(value.get("timestamp"), tz)
        if value.get("date"):
            try:
                day = datetime.fromisoformat(str(value["date"]).strip()[:10])
                return day.replace(tzinfo=tz)
            except ValueError:
                return None
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        if num > 1e12:
            num /= 1000.0
        return datetime.fromtimestamp(num, tz=UTC).astimezone(tz)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_timestamp(int(text), tz)
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(tz) if dt.tzinfo is not None else dt.replace(tzinfo=tz)
    except ValueError:
        return None


def _extract_participant_ids(record: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    for key in (
        "participants",
        "participant_list",
        "participant_ids",
        "attendees",
        "user_ids",
        "members",
    ):
        raw = record.get(key)
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, str) and entry.strip():
                    ids.add(entry.strip())
                elif isinstance(entry, Mapping):
                    for id_key in ("open_id", "user_id", "id", "union_id"):
                        val = str(entry.get(id_key) or "").strip()
                        if val:
                            ids.add(val)
    return ids


def _is_safe_cli_config_key(key: str) -> bool:
    """Allow only single-segment ASCII identifiers to prevent path traversal."""
    return bool(_SAFE_CLI_KEY_RE.fullmatch(str(key or "").strip()))


def _isolated_feishu_config_dir(cli_key: str) -> Path | None:
    """Resolve and verify ``cli_key`` maps strictly to a direct child of feishu-cli root."""
    if not _is_safe_cli_config_key(cli_key):
        return None
    layout = PathLayout.from_env()
    base = (layout.connector_cli_dir / "feishu-cli").resolve()
    target = layout.connector_cli_instance_dir("feishu-cli", cli_key).resolve()
    if target.parent != base or target.name != cli_key:
        return None
    return target


_PARTICIPANT_KEYS = (
    "participants",
    "participant_list",
    "participant_ids",
    "attendees",
    "user_ids",
    "members",
)


def _has_explicit_participants_field(record: Mapping[str, Any]) -> bool:
    return any(key in record for key in _PARTICIPANT_KEYS)


_HIGHLIGHT_TAG_RE = re.compile(r"</?h>", re.IGNORECASE)
_VC_TOPIC_LINE_RE = re.compile(
    r"^(?:会议主题|主题|标题|topic|title)\s*[:：]\s*(.+)$", re.IGNORECASE
)
_VC_TIME_LINE_RE = re.compile(
    r"^(?:开始时间|会议时间|时间|start[_\s-]?time|time)\s*[:：]\s*(.+)$", re.IGNORECASE
)
_VC_DATETIME_RE = re.compile(
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"
    r"(?:[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?\d{2})?)?"
)
_VC_ZH_FULL_DATE_RE = re.compile(
    r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
    r"(?:\s*(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_VC_ZH_MD_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日"
    r"(?:\s*(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_VC_MEETING_NO_LABELED_RE = re.compile(
    r"(?:会议号|meeting[_\s-]?no|meeting[_\s-]?id|\bID)\s*[:：]?\s*(\d{3}[\s-]?\d{3}[\s-]?\d{3})\b",
    re.IGNORECASE,
)
_VC_MEETING_NO_GROUPED_RE = re.compile(r"(?<!\d)(\d{3}[\s-]\d{3}[\s-]\d{3})(?!\d)")
_VC_APP_LINK_NO_RE = re.compile(r"/meeting/(\d{9})(?:[/?#]|$)")
_VC_META_PREFIX_RE = re.compile(
    r"^(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{4}\s*年\s*\d{1,2}\s*月|\d{1,2}\s*月\s*\d{1,2}\s*日|"
    r"组织者|主持人|参会人|会议室|会议号|时间|开始时间|链接|"
    r"organizer|host|participant|room|meeting\s*(?:no|id)|id\s*[:：]|https?://)",
    re.IGNORECASE,
)
_MINUTES_TITLE_SUFFIX_RE = re.compile(r"(?:的?妙记|会议纪要|智能纪要|纪要)$")
_MINUTES_PROXIMITY_SECONDS = 4 * 3600


def _normalize_meeting_no(raw: Any) -> str:
    digits = re.sub(r"[\s-]+", "", str(raw or "").strip())
    return digits if digits.isdigit() and len(digits) == 9 else str(raw or "").strip()


def _normalize_meeting_title(raw: str) -> str:
    cleaned = _HIGHLIGHT_TAG_RE.sub("", str(raw or "")).strip()
    cleaned = _MINUTES_TITLE_SUFFIX_RE.sub("", cleaned).strip()
    return _NON_WORD_RE.sub("", cleaned).lower()


def _infer_year_for_month_day(
    month: int,
    day: int,
    *,
    reference_now: datetime | None,
    explicit_dates: list[tuple[int, int, int]],
) -> int:
    """Resolve missing year for ``M月D日`` safely across year boundaries."""
    for ey, em, ed in explicit_dates:
        if em == month and ed == day:
            return ey
    ref = reference_now or datetime.now(UTC)
    ref_date = ref.date()
    candidates: list[tuple[int, int]] = []
    for year in (ref_date.year - 1, ref_date.year, ref_date.year + 1):
        try:
            cand = date(year, month, day)
        except ValueError:
            continue
        delta_days = (cand - ref_date).days
        # Historical searches look backward; allow up to +2 days for timezone skew,
        # otherwise strongly prefer the nearest past/current year.
        penalty = delta_days + 400 if delta_days > 2 else abs(delta_days)
        candidates.append((penalty, year))
    if candidates:
        candidates.sort()
        return candidates[0][1]
    return ref_date.year


def _extract_datetime_candidate(
    text: str,
    *,
    reference_now: datetime | None = None,
    explicit_dates: list[tuple[int, int, int]] | None = None,
) -> tuple[str, bool]:
    """Extract ISO datetime string and whether it includes a clock time."""
    raw = text or ""
    m = _VC_DATETIME_RE.search(raw)
    if m:
        year, month, day, hour, minute, second, tz_part = m.groups()
        base = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        if hour is None or minute is None:
            return base, False
        sec = f"{int(second):02d}" if second is not None else "00"
        return f"{base}T{int(hour):02d}:{int(minute):02d}:{sec}{tz_part or ''}", True

    zm = _VC_ZH_FULL_DATE_RE.search(raw)
    if zm:
        year, month, day, hour, minute, second = zm.groups()
        base = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        if hour is None or minute is None:
            return base, False
        sec = f"{int(second):02d}" if second is not None else "00"
        return f"{base}T{int(hour):02d}:{int(minute):02d}:{sec}", True

    mdm = _VC_ZH_MD_DATE_RE.search(raw)
    if mdm:
        m_str, d_str, hour, minute, second = mdm.groups()
        mi, di = int(m_str), int(d_str)
        inferred_year = _infer_year_for_month_day(
            mi,
            di,
            reference_now=reference_now,
            explicit_dates=explicit_dates or [],
        )
        base = f"{inferred_year:04d}-{mi:02d}-{di:02d}"
        if hour is None or minute is None:
            return base, False
        sec = f"{int(second):02d}" if second is not None else "00"
        return f"{base}T{int(hour):02d}:{int(minute):02d}:{sec}", True

    return "", False


def _has_clock_time(raw: Any) -> bool:
    if raw is None or raw == "":
        return False
    if isinstance(raw, (int, float)):
        return True
    if isinstance(raw, Mapping):
        return bool(raw.get("timestamp"))
    text = str(raw).strip()
    if text.isdigit():
        return True
    return ":" in text


def _parse_vc_display_info(raw_di: Any, *, reference_now: datetime | None = None) -> dict[str, str]:
    """Parse ``vc +search`` / ``minutes +search`` ``display_info`` (multiline str or dict)."""
    if isinstance(raw_di, Mapping):
        out: dict[str, str] = {}
        topic = str(raw_di.get("topic") or raw_di.get("title") or "").strip()
        if topic:
            out["topic"] = _HIGHLIGHT_TAG_RE.sub("", topic).strip()
        st = str(raw_di.get("start_time") or raw_di.get("create_time") or "").strip()
        if st:
            out["start_time"] = st
        mno = _normalize_meeting_no(raw_di.get("meeting_no"))
        if mno:
            out["meeting_no"] = mno
        return out
    if not isinstance(raw_di, str):
        return {}
    text = raw_di.strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, Mapping):
                return _parse_vc_display_info(obj, reference_now=reference_now)
        except json.JSONDecodeError:
            pass
    cleaned_text = _HIGHLIGHT_TAG_RE.sub("", text)
    explicit_dates: list[tuple[int, int, int]] = []
    for ym in _VC_ZH_FULL_DATE_RE.finditer(cleaned_text):
        explicit_dates.append((int(ym.group(1)), int(ym.group(2)), int(ym.group(3))))
    for ym in _VC_DATETIME_RE.finditer(cleaned_text):
        explicit_dates.append((int(ym.group(1)), int(ym.group(2)), int(ym.group(3))))

    out = {}
    best_time_has_clock = False
    fallback_topic = ""
    for raw_line in cleaned_text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        if "topic" not in out:
            tm = _VC_TOPIC_LINE_RE.match(line)
            if tm and tm.group(1).strip():
                out["topic"] = tm.group(1).strip()
                continue
        if not best_time_has_clock:
            time_m = _VC_TIME_LINE_RE.match(line)
            candidate_time = time_m.group(1) if time_m else line
            parsed_dt, has_clock = _extract_datetime_candidate(
                candidate_time,
                reference_now=reference_now,
                explicit_dates=explicit_dates,
            )
            if parsed_dt and (has_clock or "start_time" not in out):
                out["start_time"] = parsed_dt
                best_time_has_clock = has_clock
        if "meeting_no" not in out:
            nm = _VC_MEETING_NO_LABELED_RE.search(line) or _VC_MEETING_NO_GROUPED_RE.search(line)
            if nm:
                out["meeting_no"] = _normalize_meeting_no(nm.group(1))
        if not fallback_topic and not _VC_META_PREFIX_RE.match(line):
            fallback_topic = line
    if "topic" not in out and fallback_topic:
        out["topic"] = fallback_topic
    return out


def _match_verified_meeting_by_title_and_time(
    *,
    minute_title: str,
    minute_dt: datetime | None,
    minute_has_clock: bool,
    verified_meta: Mapping[str, tuple[str, datetime | None, bool]],
) -> str:
    """Strictly correlate a minute to an already-verified attended meeting by title + time."""
    m_norm = _normalize_meeting_title(minute_title)
    if not m_norm or minute_dt is None:
        return ""
    best_mid = ""
    best_delta: float | None = None
    for mid, (v_norm, v_dt, v_has_clock) in verified_meta.items():
        if not v_norm or v_dt is None:
            continue
        title_ok = m_norm == v_norm or (
            min(len(m_norm), len(v_norm)) >= 4 and (m_norm in v_norm or v_norm in m_norm)
        )
        if not title_ok:
            continue
        if minute_has_clock and v_has_clock:
            delta = abs((minute_dt - v_dt).total_seconds())
            if delta > _MINUTES_PROXIMITY_SECONDS:
                continue
        else:
            if minute_dt.date() != v_dt.date():
                continue
            delta = abs((minute_dt - v_dt).total_seconds())
        if best_delta is None or delta < best_delta:
            best_delta = delta
            best_mid = mid
    return best_mid


def _is_vc_search_record(record: Mapping[str, Any]) -> bool:
    """Detect real ``lark-cli vc +search`` items (``id`` + ``display_info``/``meta_data``)."""
    di = record.get("display_info")
    md = record.get("meta_data")
    has_di = (isinstance(di, str) and bool(di.strip())) or isinstance(di, Mapping)
    has_md = isinstance(md, Mapping)
    return has_di or has_md


def verify_attended_meetings(
    records: Iterable[Mapping[str, Any]],
    *,
    my_open_id: str,
    my_identity_ids: Iterable[str] | None = None,
    server_filtered_participant_id: str | None = None,
) -> list[dict[str, Any]]:
    """Fail-close filter aligned with real ``lark-cli vc +search`` output.

    - Requires non-empty authenticated user identity (``my_open_id`` / ``my_identity_ids``).
    - When a record carries an explicit participants field, requires our identity inside it
      (empty list or other-only participants are strictly excluded).
    - When a record is a real ``lark-cli vc +search`` payload (``id`` + ``display_info``/
      ``meta_data``, which omits ``participants``), accepts it ONLY if the request passed
      ``--participant-ids <my_open_id>`` for this exact authenticated user.
    """
    my_ids = {
        val for raw in (my_open_id, *(my_identity_ids or ())) if (val := str(raw or "").strip())
    }
    if not my_ids:
        return []
    filtered_me = str(server_filtered_participant_id or "").strip()
    server_filter_verified = bool(filtered_me and filtered_me in my_ids)
    verified: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for record in records:
        meeting_id = str(record.get("meeting_id") or record.get("id") or "").strip()
        if not meeting_id or meeting_id in seen_ids:
            continue
        if record.get("attended") is False or record.get("participation_verified") is False:
            continue
        if _has_explicit_participants_field(record):
            participants = _extract_participant_ids(record)
            if not participants or participants.isdisjoint(my_ids):
                continue
        elif not (server_filter_verified and _is_vc_search_record(record)):
            continue
        seen_ids.add(meeting_id)
        verified.append(dict(record))
    return verified


def _is_auth_error(exc: Exception) -> bool:
    lower = str(exc).lower()
    return any(hint in lower for hint in _AUTH_ERROR_HINTS)


def _default_cli_runner(argv: list[str], env: Mapping[str, str], timeout_s: float) -> str:
    return run_cli(argv, env=env, timeout_s=timeout_s)


def _default_env_preparer(
    config_dir: Path, app_id: str, app_secret: str, default_as: str
) -> tuple[str, dict[str, str]]:
    return prepare_feishu_cli_env(
        config_dir,
        app_id=app_id,
        app_secret=app_secret,
        default_as=default_as,
    )


class PersonalFeishuCollector:
    """Strictly per-``user_id`` read-only collector for personal Feishu data."""

    def __init__(
        self,
        *,
        repos: RepoBundle,
        source_timeout_seconds: float = _DEFAULT_SOURCE_TIMEOUT_S,
        meetings_timeout_seconds: float | None = None,
        cli_runner: CliRunnerFn | None = None,
        env_preparer: EnvPreparerFn | None = None,
    ) -> None:
        self._repos = repos
        self._source_timeout_seconds = max(0.05, float(source_timeout_seconds))
        if meetings_timeout_seconds is not None:
            self._meetings_timeout_seconds = max(0.05, float(meetings_timeout_seconds))
        elif self._source_timeout_seconds >= _DEFAULT_SOURCE_TIMEOUT_S:
            self._meetings_timeout_seconds = max(
                _DEFAULT_MEETINGS_TIMEOUT_S, self._source_timeout_seconds
            )
        else:
            self._meetings_timeout_seconds = self._source_timeout_seconds * 2.0
        self._cli_runner: CliRunnerFn = cli_runner or _default_cli_runner
        self._env_preparer: EnvPreparerFn = env_preparer or _default_env_preparer

    def _foreign_or_shared_cli_dirs(self, user_id: int) -> set[Path]:
        """Collect resolved CLI dirs belonging to any other user or any shared feishu-cli."""
        forbidden: set[Path] = set()
        for other in self._repos.connector_repo.list_all():
            if other.kind != "feishu-cli":
                continue
            if other.user_id == user_id and not other.shared:
                continue
            candidate_keys: set[str] = {other.instance_id}
            if other.credential_blob is not None:
                try:
                    other_creds = decrypt_credentials(
                        self._repos.secret_repo, other.credential_blob
                    )
                    raw_key = str(other_creds.get("cli_config_key") or "").strip()
                    if raw_key:
                        candidate_keys.add(raw_key)
                except Exception:
                    pass
            for key in candidate_keys:
                resolved = _isolated_feishu_config_dir(key)
                if resolved is not None:
                    forbidden.add(resolved)
        return forbidden

    def _resolve_user_connector(
        self,
        user_id: int,
        *,
        connector_instance_id: str | None = None,
    ) -> tuple[str, dict[str, Any], Path] | None:
        """Locate an active, unshared ``feishu-cli`` instance strictly isolated to ``user_id``."""
        target_id = str(connector_instance_id or "").strip()
        forbidden_dirs = self._foreign_or_shared_cli_dirs(user_id)
        candidates: list[tuple[int, str, dict[str, Any], Path]] = []
        for row in self._repos.connector_repo.list_by_user(user_id):
            if row.user_id != user_id:
                continue
            if row.kind != "feishu-cli" or row.status != "active" or row.shared:
                continue
            if not row.has_credentials or row.credential_blob is None:
                continue
            if target_id and row.instance_id != target_id:
                continue
            try:
                creds = dict(decrypt_credentials(self._repos.secret_repo, row.credential_blob))
            except Exception:
                continue
            stored_inst_id = str(creds.get("instance_id") or "").strip()
            if stored_inst_id and stored_inst_id != row.instance_id:
                logger.warning(
                    "PersonalFeishuCollector: rejecting mismatched instance_id user=%s row=%s",
                    user_id,
                    row.instance_id,
                )
                continue
            app_id = str(creds.get("app_id") or creds.get("client_id") or "").strip()
            app_secret = str(creds.get("app_secret") or creds.get("api_key") or "").strip()
            if not app_id or not app_secret:
                continue
            cli_key = str(creds.get("cli_config_key") or "").strip() or row.instance_id
            config_dir = _isolated_feishu_config_dir(cli_key)
            if config_dir is None or config_dir in forbidden_dirs:
                logger.warning(
                    "PersonalFeishuCollector: rejecting unsafe or colliding cli_config_key user=%s inst=%s",
                    user_id,
                    row.instance_id,
                )
                continue
            creds["cli_config_key"] = cli_key
            priority = 0 if str(creds.get("default_as") or "").strip().lower() == "user" else 1
            candidates.append((priority, row.instance_id, creds, config_dir))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        _prio, instance_id, creds, config_dir = candidates[0]
        return instance_id, creds, config_dir

    def _fallback_identity_ids(self, user_id: int) -> tuple[str, set[str]]:
        """Best-effort server-verified ``open_id`` and ``union_id`` bindings for ``user_id``."""
        open_id = ""
        all_ids: set[str] = set()
        raw_binding = self._repos.secret_repo.get(f"enterprise.board_sender.{user_id}")
        if raw_binding:
            try:
                payload = decrypt_json(
                    self._repos.secret_repo, _ENTERPRISE_SECRET_PURPOSE, raw_binding
                )
                for key in ("open_id", "sender_open_id"):
                    val = str(payload.get(key) or "").strip()
                    if val.startswith("ou_"):
                        open_id = open_id or val
                        all_ids.add(val)
                for key in ("union_id", "sender_union_id"):
                    val = str(payload.get(key) or "").strip()
                    if val.startswith("on_"):
                        all_ids.add(val)
            except Exception:
                pass
        return open_id, all_ids

    async def _run_cli_json(
        self,
        binary: str,
        env: Mapping[str, str],
        args: list[str],
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        eff_timeout = timeout_s if timeout_s is not None else self._source_timeout_seconds
        argv = [binary, *args]

        async def _invoke() -> str:
            res = self._cli_runner(argv, env, eff_timeout)
            if asyncio.iscoroutine(res) or isinstance(res, Awaitable):
                return str(await res)
            return str(res)

        if inspect.iscoroutinefunction(self._cli_runner):
            raw_text = await asyncio.wait_for(_invoke(), timeout=eff_timeout)
        else:
            raw_val: str | Awaitable[str] = await asyncio.wait_for(
                asyncio.to_thread(self._cli_runner, argv, env, eff_timeout),
                timeout=eff_timeout,
            )
            if asyncio.iscoroutine(raw_val) or isinstance(raw_val, Awaitable):
                raw_text = str(await asyncio.wait_for(raw_val, timeout=eff_timeout))
            else:
                raw_text = str(raw_val)
        return _parse_json_payload(raw_text)

    async def collect(
        self,
        *,
        user_id: int,
        sources: Iterable[str] = PERSONAL_FEISHU_SOURCES,
        now_utc: datetime | None = None,
        timezone_name: str = "Asia/Shanghai",
        connector_instance_id: str | None = None,
        query: str | None = None,
        meeting_lookback_hours: int = _DEFAULT_MEETING_LOOKBACK_HOURS,
        message_lookback_hours: int = _DEFAULT_MESSAGE_LOOKBACK_HOURS,
    ) -> PersonalFeishuDigest:
        """Collect enabled personal Feishu sources for ``user_id`` with graceful degradation."""
        tz = _resolve_tz(timezone_name)
        now = (now_utc or datetime.now(UTC)).astimezone(tz)
        biz_date = now.strftime("%Y-%m-%d")
        collected_at = now.strftime("%Y-%m-%d %H:%M")
        requested = tuple(normalize_personal_feishu_sources(list(sources)))
        if not requested:
            return PersonalFeishuDigest(
                user_id=user_id,
                biz_date=biz_date,
                timezone=timezone_name,
                collected_at=collected_at,
                requested_sources=(),
                auth_ok=True,
            )

        resolved = self._resolve_user_connector(
            user_id, connector_instance_id=connector_instance_id
        )
        if resolved is None:
            return PersonalFeishuDigest(
                user_id=user_id,
                biz_date=biz_date,
                timezone=timezone_name,
                collected_at=collected_at,
                requested_sources=requested,
                auth_ok=False,
                auth_message=AUTH_DEGRADED_MESSAGE,
            )

        _instance_id, creds, isolated_dir = resolved
        try:
            cli_key = resolve_cli_config_key(creds)
            verified_dir = _isolated_feishu_config_dir(cli_key)
            if verified_dir is None or verified_dir != isolated_dir:
                raise ValueError("unsafe feishu-cli config directory")
            config_dir = PathLayout.from_env().ensure_connector_cli_instance_dir(
                "feishu-cli", cli_key
            )
            app_id = str(creds.get("app_id") or creds.get("client_id") or "").strip()
            app_secret = str(creds.get("app_secret") or creds.get("api_key") or "").strip()
            binary, env = await asyncio.wait_for(
                asyncio.to_thread(self._env_preparer, config_dir, app_id, app_secret, "user"),
                timeout=self._source_timeout_seconds,
            )
            status_payload = await self._run_cli_json(binary, env, ["auth", "status", "--json"])
        except Exception as exc:
            logger.warning(
                "PersonalFeishuCollector: auth preflight failed user=%s: %s", user_id, exc
            )
            return PersonalFeishuDigest(
                user_id=user_id,
                biz_date=biz_date,
                timezone=timezone_name,
                collected_at=collected_at,
                requested_sources=requested,
                auth_ok=False,
                auth_message=AUTH_DEGRADED_MESSAGE,
            )

        identities = status_payload.get("identities")
        user_ident = identities.get("user") if isinstance(identities, Mapping) else None
        token_status = str((user_ident or {}).get("tokenStatus") or "").strip().lower()
        user_ok = (
            isinstance(user_ident, Mapping)
            and bool(user_ident.get("available"))
            and token_status not in _INVALID_TOKEN_STATUSES
        )
        if not user_ok:
            return PersonalFeishuDigest(
                user_id=user_id,
                biz_date=biz_date,
                timezone=timezone_name,
                collected_at=collected_at,
                requested_sources=requested,
                auth_ok=False,
                auth_message=AUTH_DEGRADED_MESSAGE,
            )

        my_open_id = ""
        my_identity_ids: set[str] = set()
        if isinstance(user_ident, Mapping):
            for key in ("openId", "open_id", "userOpenId", "user_open_id"):
                val = str(user_ident.get(key) or "").strip()
                if val:
                    my_open_id = my_open_id or val
                    my_identity_ids.add(val)
            for key in ("unionId", "union_id", "userUnionId", "user_union_id"):
                val = str(user_ident.get(key) or "").strip()
                if val:
                    my_identity_ids.add(val)
        fb_open_id, fb_ids = self._fallback_identity_ids(user_id)
        if not my_open_id:
            my_open_id = fb_open_id
        my_identity_ids |= fb_ids

        calendar_items: list[CalendarEventItem] = []
        meeting_items: list[MeetingDigestItem] = []
        message_items: list[ImportantMessageItem] = []
        task_items: list[TaskItem] = []
        statuses: list[SourceFetchStatus] = []
        auth_expired = False

        async def _guarded(
            source: str,
            coro: Awaitable[tuple[Any, str | None]],
            *,
            timeout_s: float | None = None,
        ) -> Any:
            nonlocal auth_expired
            effective_timeout = timeout_s if timeout_s is not None else self._source_timeout_seconds
            try:
                value, note = await asyncio.wait_for(coro, timeout=effective_timeout)
                count = len(value) if isinstance(value, list) else 0
                statuses.append(SourceFetchStatus(source=source, ok=True, count=count, note=note))
                return value
            except TimeoutError:
                logger.warning(
                    "PersonalFeishuCollector: source timeout user=%s source=%s", user_id, source
                )
                statuses.append(
                    SourceFetchStatus(
                        source=source,
                        ok=False,
                        error=f"读取超时（>{effective_timeout:.0f}s）",
                    )
                )
                return []
            except Exception as exc:
                if _is_auth_error(exc):
                    auth_expired = True
                    err_msg = AUTH_DEGRADED_MESSAGE
                else:
                    err_msg = sanitize_personal_text(str(exc), max_len=60) or "读取失败"
                logger.warning(
                    "PersonalFeishuCollector: source failed user=%s source=%s: %s",
                    user_id,
                    source,
                    exc,
                )
                statuses.append(SourceFetchStatus(source=source, ok=False, error=err_msg))
                return []

        if "calendar" in requested:
            calendar_items = await _guarded(
                "calendar", self._fetch_calendar(binary, env, now=now, tz=tz)
            )
        if "meetings" in requested:
            meeting_items = await _guarded(
                "meetings",
                self._fetch_meetings(
                    binary,
                    env,
                    now=now,
                    tz=tz,
                    my_open_id=my_open_id,
                    my_identity_ids=my_identity_ids,
                    lookback_hours=meeting_lookback_hours,
                    query=query,
                ),
                timeout_s=self._meetings_timeout_seconds,
            )
        if "messages" in requested:
            message_items = await _guarded(
                "messages",
                self._fetch_messages(
                    binary,
                    env,
                    now=now,
                    tz=tz,
                    my_open_id=my_open_id,
                    lookback_hours=message_lookback_hours,
                    query=query,
                ),
            )
        if "tasks" in requested:
            task_items = await _guarded(
                "tasks", self._fetch_tasks(binary, env, now=now, tz=tz, query=query)
            )

        deduped_count = 0
        if meeting_items and task_items:
            meeting_items, task_items, deduped_count = _deduplicate_meeting_todos_and_tasks(
                meeting_items, task_items
            )

        all_failed_auth = auth_expired and all(not st.ok for st in statuses)
        return PersonalFeishuDigest(
            user_id=user_id,
            biz_date=biz_date,
            timezone=timezone_name,
            collected_at=collected_at,
            requested_sources=requested,
            auth_ok=not all_failed_auth,
            auth_message=AUTH_DEGRADED_MESSAGE if all_failed_auth else None,
            calendar_events=tuple(calendar_items),
            meetings=tuple(meeting_items),
            messages=tuple(message_items),
            tasks=tuple(task_items),
            source_statuses=tuple(statuses),
            deduplicated_count=deduped_count,
        )

    async def _fetch_calendar(
        self,
        binary: str,
        env: Mapping[str, str],
        *,
        now: datetime,
        tz: ZoneInfo,
    ) -> tuple[list[CalendarEventItem], str | None]:
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow_start = today_start + timedelta(days=1)
        tomorrow_noon = tomorrow_start.replace(hour=12, minute=0, second=0)
        try:
            payload = await self._run_cli_json(
                binary,
                env,
                [
                    "calendar",
                    "+agenda",
                    "--as",
                    "user",
                    "--start",
                    today_start.isoformat(),
                    "--end",
                    tomorrow_noon.isoformat(),
                    "--format",
                    "json",
                ],
            )
        except ValueError as exc:
            lower = str(exc).lower()
            if not any(hint in lower for hint in _SCOPE_FALLBACK_HINTS):
                raise
            primary = await self._run_cli_json(
                binary,
                env,
                ["calendar", "calendars", "primary", "--as", "user", "--format", "json"],
            )
            calendar_id = _extract_primary_calendar_id(primary)
            if not calendar_id:
                raise
            payload = await self._run_cli_json(
                binary,
                env,
                [
                    "calendar",
                    "events",
                    "instance_view",
                    "--as",
                    "user",
                    "--calendar-id",
                    calendar_id,
                    "--start-time",
                    str(int(today_start.timestamp())),
                    "--end-time",
                    str(int(tomorrow_noon.timestamp())),
                    "--format",
                    "json",
                ],
            )

        raw_events = _extract_list(payload, "items", "events", "agenda")
        today_events: list[CalendarEventItem] = []
        tomorrow_events: list[CalendarEventItem] = []
        for event in raw_events:
            status = str(event.get("status") or "").strip().lower()
            rsvp = (
                str(event.get("rsvp_status") or event.get("self_attendee_status") or "")
                .strip()
                .lower()
            )
            if status in {"cancelled", "canceled"} or rsvp == "declined":
                continue
            start_dt = _parse_timestamp(event.get("start_time") or event.get("start"), tz)
            end_dt = _parse_timestamp(event.get("end_time") or event.get("end"), tz)
            if start_dt is None:
                continue
            if start_dt >= tomorrow_noon:
                continue
            if end_dt is not None and end_dt <= today_start:
                continue
            is_tomorrow = start_dt >= tomorrow_start
            is_all_day = bool(event.get("is_all_day")) or (
                isinstance(event.get("start_time"), Mapping)
                and bool(event["start_time"].get("date"))
            )
            title = sanitize_personal_text(
                str(event.get("summary") or event.get("title") or "未命名日程"), max_len=48
            )
            location = _format_event_location(event)
            item = CalendarEventItem(
                title=title,
                start_label="全天" if is_all_day else start_dt.strftime("%H:%M"),
                end_label="" if is_all_day or end_dt is None else end_dt.strftime("%H:%M"),
                is_tomorrow=is_tomorrow,
                location=location,
                start_ts=int(start_dt.timestamp()),
                end_ts=int(end_dt.timestamp()) if end_dt is not None else None,
                event_id=str(event.get("event_id") or event.get("id") or "").strip(),
            )
            if is_tomorrow:
                tomorrow_events.append(item)
            else:
                today_events.append(item)

        today_events.sort(key=lambda item: item.start_ts)
        tomorrow_events.sort(key=lambda item: item.start_ts)
        combined = today_events[:_MAX_CALENDAR_TODAY] + tomorrow_events[:_MAX_CALENDAR_TOMORROW]
        return combined, f"今日 {len(today_events)} 场 / 明早 {len(tomorrow_events)} 场"

    async def _fetch_meetings(
        self,
        binary: str,
        env: Mapping[str, str],
        *,
        now: datetime,
        tz: ZoneInfo,
        my_open_id: str,
        my_identity_ids: set[str],
        lookback_hours: int,
        query: str | None,
    ) -> tuple[list[MeetingDigestItem], str | None]:
        if not my_open_id:
            return [], "缺少本人 open_id 参会核验依据，已跳过会议拉取"
        start_dt = now - timedelta(hours=max(1, min(int(lookback_hours), 168)))
        vc_args = [
            "vc",
            "+search",
            "--as",
            "user",
            "--participant-ids",
            my_open_id,
            "--start",
            start_dt.isoformat(),
            "--end",
            now.isoformat(),
            "--page-size",
            "20",
            "--format",
            "json",
        ]
        if query and query.strip():
            vc_args.extend(["--query", query.strip()[:80]])
        vc_payload = await self._run_cli_json(binary, env, vc_args)
        raw_meetings = _extract_list(vc_payload, "meeting_list", "meetings", "items")
        verified = verify_attended_meetings(
            raw_meetings,
            my_open_id=my_open_id,
            my_identity_ids=my_identity_ids,
            server_filtered_participant_id=my_open_id,
        )
        if not verified:
            return [], f"近 {lookback_hours}h 无已核实参会记录"

        verified = verified[:_MAX_MEETINGS]
        verified_by_id: dict[str, dict[str, Any]] = {}
        verified_by_no: dict[str, str] = {}
        verified_meta: dict[str, tuple[str, datetime | None, bool]] = {}
        parsed_di_by_id: dict[str, dict[str, str]] = {}
        token_by_meeting: dict[str, str] = {}
        note_by_meeting: dict[str, str] = {}
        for rec in verified:
            parsed_di = _parse_vc_display_info(rec.get("display_info"), reference_now=now)
            raw_md = rec.get("meta_data")
            meta_data: Mapping[str, Any] = raw_md if isinstance(raw_md, Mapping) else {}
            mid = str(rec.get("meeting_id") or rec.get("id") or "").strip()
            verified_by_id[mid] = rec
            parsed_di_by_id[mid] = parsed_di
            v_title = str(
                rec.get("topic")
                or rec.get("title")
                or parsed_di.get("topic")
                or meta_data.get("topic")
                or meta_data.get("title")
                or ""
            ).strip()
            v_time_raw = (
                rec.get("start_time")
                or rec.get("create_time")
                or parsed_di.get("start_time")
                or meta_data.get("start_time")
                or meta_data.get("create_time")
            )
            verified_meta[mid] = (
                _normalize_meeting_title(v_title),
                _parse_timestamp(v_time_raw, tz),
                _has_clock_time(v_time_raw),
            )
            app_link_no = ""
            app_link = str(meta_data.get("app_link") or "").strip()
            if app_link:
                lm = _VC_APP_LINK_NO_RE.search(app_link)
                if lm:
                    app_link_no = lm.group(1)
            mno = _normalize_meeting_no(
                rec.get("meeting_no")
                or meta_data.get("meeting_no")
                or parsed_di.get("meeting_no")
                or app_link_no
            )
            if mno:
                verified_by_no[mno] = mid
            tok = str(
                rec.get("minute_token")
                or rec.get("minutes_token")
                or meta_data.get("minute_token")
                or meta_data.get("minutes_token")
                or ""
            ).strip()
            if tok:
                token_by_meeting[mid] = tok
            nid = str(rec.get("note_id") or meta_data.get("note_id") or "").strip()
            if nid:
                note_by_meeting[mid] = nid

        # Match minutes strictly against verified attended meetings (ID/meeting_no first,
        # then normalized title + date/time proximity for real lark-cli token/display_info/meta_data).
        if len(token_by_meeting) < len(verified_by_id):
            try:
                min_args = [
                    "minutes",
                    "+search",
                    "--as",
                    "user",
                    "--participant-ids",
                    "me",
                    "--start",
                    start_dt.isoformat(),
                    "--end",
                    now.isoformat(),
                    "--page-size",
                    "30",
                    "--format",
                    "json",
                ]
                min_payload = await self._run_cli_json(binary, env, min_args)
                for mrec in _extract_list(min_payload, "minutes", "items"):
                    raw_mmd = mrec.get("meta_data")
                    min_meta: Mapping[str, Any] = raw_mmd if isinstance(raw_mmd, Mapping) else {}
                    tok = str(
                        mrec.get("minute_token")
                        or mrec.get("token")
                        or min_meta.get("minute_token")
                        or min_meta.get("token")
                        or ""
                    ).strip()
                    if not tok:
                        continue
                    parsed_min_di = _parse_vc_display_info(
                        mrec.get("display_info"), reference_now=now
                    )
                    linked_mid = str(
                        mrec.get("meeting_id") or min_meta.get("meeting_id") or ""
                    ).strip()
                    linked_no = _normalize_meeting_no(
                        mrec.get("meeting_no")
                        or min_meta.get("meeting_no")
                        or parsed_min_di.get("meeting_no")
                    )
                    matched_mid = ""
                    if linked_mid and linked_mid in verified_by_id:
                        matched_mid = linked_mid
                    elif linked_no and linked_no in verified_by_no:
                        matched_mid = verified_by_no[linked_no]
                    else:
                        min_title = str(
                            mrec.get("title")
                            or min_meta.get("title")
                            or min_meta.get("topic")
                            or parsed_min_di.get("topic")
                            or ""
                        ).strip()
                        min_time_raw = (
                            mrec.get("start_time")
                            or mrec.get("create_time")
                            or min_meta.get("start_time")
                            or min_meta.get("create_time")
                            or parsed_min_di.get("start_time")
                        )
                        matched_mid = _match_verified_meeting_by_title_and_time(
                            minute_title=min_title,
                            minute_dt=_parse_timestamp(min_time_raw, tz),
                            minute_has_clock=_has_clock_time(min_time_raw),
                            verified_meta=verified_meta,
                        )
                    if matched_mid and matched_mid not in token_by_meeting:
                        token_by_meeting[matched_mid] = tok
                    nid = str(mrec.get("note_id") or min_meta.get("note_id") or "").strip()
                    if matched_mid and nid and matched_mid not in note_by_meeting:
                        note_by_meeting[matched_mid] = nid
            except Exception as exc:
                logger.debug("PersonalFeishuCollector: minutes +search skipped: %s", exc)

        detail_by_token: dict[str, dict[str, Any]] = {}
        if token_by_meeting:
            tokens_arg = ",".join(dict.fromkeys(token_by_meeting.values()))
            try:
                detail_payload = await self._run_cli_json(
                    binary,
                    env,
                    [
                        "minutes",
                        "+detail",
                        "--as",
                        "user",
                        "--minute-tokens",
                        tokens_arg,
                        "--summary",
                        "--todo",
                        "--format",
                        "json",
                    ],
                )
                for item in _extract_list(detail_payload, "minutes", "items"):
                    tok = str(item.get("minute_token") or item.get("token") or "").strip()
                    if tok:
                        detail_by_token[tok] = item
            except Exception as exc:
                logger.debug("PersonalFeishuCollector: minutes +detail failed: %s", exc)

        digests: list[MeetingDigestItem] = []
        skipped_minutes = 0
        for mid, rec in verified_by_id.items():
            parsed_di = parsed_di_by_id.get(mid) or _parse_vc_display_info(
                rec.get("display_info"), reference_now=now
            )
            raw_md = rec.get("meta_data")
            meta_data = raw_md if isinstance(raw_md, Mapping) else {}
            title = sanitize_personal_text(
                str(
                    rec.get("topic")
                    or rec.get("title")
                    or parsed_di.get("topic")
                    or meta_data.get("topic")
                    or meta_data.get("title")
                    or f"会议 {mid[-6:]}"
                ),
                max_len=44,
            )
            st_dt = _parse_timestamp(
                rec.get("start_time")
                or rec.get("create_time")
                or parsed_di.get("start_time")
                or meta_data.get("start_time")
                or meta_data.get("create_time"),
                tz,
            )
            end_dt = _parse_timestamp(
                rec.get("end_time") or parsed_di.get("end_time") or meta_data.get("end_time"), tz
            )
            time_label = st_dt.strftime("%m-%d %H:%M") if st_dt else ""
            tok = token_by_meeting.get(mid, "")
            detail = detail_by_token.get(tok, {}) if tok else {}
            if not note_by_meeting.get(mid):
                detail_note = str(detail.get("note_id") or "").strip()
                if detail_note:
                    note_by_meeting[mid] = detail_note

            summary, todos = _extract_minutes_artifacts(detail, my_open_id=my_open_id)
            status = "ok"
            if not summary and not todos and note_by_meeting.get(mid):
                note_summary, note_todos = await self._fetch_note_fallback(
                    binary, env, note_id=note_by_meeting[mid]
                )
                if note_summary or note_todos:
                    summary, todos = note_summary, note_todos
                    status = "note_fallback"
            if not summary and not todos:
                status = "unavailable"
                skipped_minutes += 1

            digests.append(
                MeetingDigestItem(
                    meeting_id=mid,
                    title=title,
                    time_label=time_label,
                    summary=summary,
                    action_items=tuple(todos[:4]),
                    minutes_status=status,
                    start_ts=int(st_dt.timestamp()) if st_dt else None,
                    ended_ts=int(end_dt.timestamp()) if end_dt else None,
                )
            )

        note = f"核实参会 {len(digests)} 场" + (
            f"（{skipped_minutes} 场未生成妙记/纪要）" if skipped_minutes else ""
        )
        return digests, note

    async def _fetch_note_fallback(
        self, binary: str, env: Mapping[str, str], *, note_id: str
    ) -> tuple[str, list[str]]:
        try:
            note_payload = await self._run_cli_json(
                binary,
                env,
                ["note", "+detail", "--as", "user", "--note-id", note_id, "--format", "json"],
            )
        except Exception:
            return "", []
        root = _data_root(note_payload)
        doc_token = _extract_note_doc_token(root)
        if not doc_token:
            return "", []
        try:
            doc_payload = await self._run_cli_json(
                binary,
                env,
                [
                    "docs",
                    "+fetch",
                    "--as",
                    "user",
                    "--doc",
                    doc_token,
                    "--doc-format",
                    "markdown",
                    "--scope",
                    "full",
                ],
            )
        except Exception:
            return "", []
        doc_root = _data_root(doc_payload)
        content = str(
            doc_root.get("markdown") or doc_root.get("content") or doc_root.get("text") or ""
        )
        return _extract_summary_and_todos_from_markdown(content)

    async def _fetch_messages(
        self,
        binary: str,
        env: Mapping[str, str],
        *,
        now: datetime,
        tz: ZoneInfo,
        my_open_id: str,
        lookback_hours: int,
        query: str | None,
    ) -> tuple[list[ImportantMessageItem], str | None]:
        start_dt = now - timedelta(hours=max(1, min(int(lookback_hours), 168)))
        candidates: dict[str, ImportantMessageItem] = {}
        partial_errors: list[str] = []

        # 1. Bookmarked / flagged messages (im:feed.flag:read)
        try:
            flag_payload = await self._run_cli_json(
                binary,
                env,
                ["im", "+flag-list", "--as", "user", "--page-size", "20", "--format", "json"],
            )
            for item in _parse_flag_messages(flag_payload, tz=tz, since=start_dt):
                _merge_message(candidates, item)
        except Exception as exc:
            if _is_auth_error(exc):
                raise
            partial_errors.append("标旗")

        # The shortcut requires reactions access even with --no-reactions. Use
        # native search and batch detail reads with the existing user scopes.
        keyword = (query or "").strip()[:80]
        keyword_specs = (
            [(keyword, "检索", 2)] if keyword else [("待确认", "待确认", 2), ("紧急", "紧急", 2)]
        )
        search_specs = [(keyword, "@我", 3), *keyword_specs]
        tags_by_id: dict[str, tuple[str, int]] = {}
        for text, tag, priority in search_specs:
            body: dict[str, Any] = {
                "query": text,
                "start_time": str(int(start_dt.timestamp())),
                "end_time": str(int(now.timestamp())),
            }
            page_size = 10
            if tag == "@我":
                if not my_open_id.startswith("ou_"):
                    partial_errors.append(tag)
                    continue
                body["at_chatter_ids"] = [my_open_id]
                page_size = 15
            try:
                payload = await self._run_cli_json(
                    binary,
                    env,
                    [
                        "api",
                        "POST",
                        "/open-apis/search/v2/message",
                        "--as",
                        "user",
                        "--params",
                        json.dumps({"page_size": page_size, "user_id_type": "open_id"}),
                        "--data",
                        json.dumps(body, ensure_ascii=False),
                    ],
                )
                ids = _data_root(_data_root(payload)).get("items") or []
                if not isinstance(ids, list):
                    raise ValueError("飞书消息搜索返回了无效的消息列表")
                for message_id in ids[:page_size]:
                    if (
                        isinstance(message_id, str)
                        and re.fullmatch(r"om_[A-Za-z0-9_-]+", message_id)
                        and message_id not in candidates
                    ):
                        tags_by_id.setdefault(message_id, (tag, priority))
            except Exception as exc:
                if _is_auth_error(exc):
                    raise
                partial_errors.append(tag)

        if tags_by_id:
            try:
                details = await self._run_cli_json(
                    binary,
                    env,
                    [
                        "api",
                        "GET",
                        "/open-apis/im/v1/messages/mget",
                        "--as",
                        "user",
                        "--params",
                        json.dumps({"message_ids": list(tags_by_id), "user_id_type": "open_id"}),
                    ],
                )
                for item in _parse_search_messages(details, tags_by_id=tags_by_id, tz=tz):
                    _merge_message(candidates, item)
            except Exception as exc:
                if _is_auth_error(exc):
                    raise
                partial_errors.append("消息正文")

        if not candidates and len(partial_errors) >= (2 + len(keyword_specs)):
            raise ValueError("飞书重要消息子查询均失败")

        ranked = sorted(
            candidates.values(),
            key=lambda m: (m.priority, m.ts, m.message_id),
            reverse=True,
        )[:_MAX_MESSAGES]
        note = f"近 {lookback_hours}h 精选 Top {len(ranked)}"
        if partial_errors:
            note += f"（部分降级：{','.join(dict.fromkeys(partial_errors))}）"
        return ranked, note

    async def _fetch_tasks(
        self,
        binary: str,
        env: Mapping[str, str],
        *,
        now: datetime,
        tz: ZoneInfo,
        query: str | None,
    ) -> tuple[list[TaskItem], str | None]:
        args = [
            "task",
            "+get-my-tasks",
            "--as",
            "user",
            "--complete=false",
            "--page-limit",
            "3",
            "--format",
            "json",
        ]
        if query and query.strip():
            args.extend(["--query", query.strip()[:80]])
        payload = await self._run_cli_json(binary, env, args)
        raw_tasks = _extract_list(payload, "items", "tasks")
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = today_start + timedelta(days=1)
        soon_end = today_start + timedelta(days=4)

        items: list[TaskItem] = []
        seen: set[str] = set()
        for raw in raw_tasks:
            completed_at = str(raw.get("completed_at") or "").strip()
            if completed_at and completed_at != "0":
                continue
            task_id = str(raw.get("guid") or raw.get("task_id") or raw.get("id") or "").strip()
            title = sanitize_personal_text(
                str(raw.get("summary") or raw.get("title") or ""), max_len=52
            )
            if not title:
                continue
            dedup_key = task_id or normalize_action_title(title)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            raw_due = raw.get("due") or raw.get("due_time")
            is_date_only = isinstance(raw_due, Mapping) and bool(raw_due.get("is_all_day"))
            due_dt = _parse_timestamp(raw_due, tz)
            if due_dt is None:
                urgency = "upcoming"
                due_label = ""
                due_ts: int | None = None
            else:
                due_ts = int(due_dt.timestamp())
                due_label = (
                    due_dt.strftime("%m-%d") if is_date_only else due_dt.strftime("%m-%d %H:%M")
                )
                if (due_dt < today_start) if is_date_only else (due_dt < now):
                    urgency = "overdue"
                elif due_dt < today_end:
                    urgency = "due_today"
                elif due_dt < soon_end:
                    urgency = "due_soon"
                else:
                    urgency = "upcoming"
            items.append(
                TaskItem(
                    task_id=task_id,
                    title=title,
                    due_label=due_label,
                    urgency=urgency,
                    due_ts=due_ts,
                )
            )

        urgency_rank = {"overdue": 0, "due_today": 1, "due_soon": 2, "upcoming": 3}
        items.sort(
            key=lambda item: (
                urgency_rank.get(item.urgency, 9),
                item.due_ts if item.due_ts is not None else 10**12,
                item.title,
            )
        )
        capped = items[:_MAX_TASKS]
        overdue_cnt = sum(1 for item in capped if item.urgency == "overdue")
        note = f"未完成 {len(capped)} 项" + (f"（含逾期 {overdue_cnt} 项）" if overdue_cnt else "")
        return capped, note


def _extract_primary_calendar_id(payload: Mapping[str, Any]) -> str:
    root = _data_root(payload)
    calendars = root.get("calendars")
    if isinstance(calendars, list) and calendars:
        first = calendars[0]
        if isinstance(first, Mapping):
            nested_cal = first.get("calendar")
            cal_obj: Mapping[str, Any] = nested_cal if isinstance(nested_cal, Mapping) else first
            cid = str(cal_obj.get("calendar_id") or cal_obj.get("id") or "").strip()
            if cid:
                return cid
    cal = root.get("calendar")
    if isinstance(cal, Mapping):
        cid = str(cal.get("calendar_id") or cal.get("id") or "").strip()
        if cid:
            return cid
    return str(root.get("calendar_id") or "").strip()


def _format_event_location(event: Mapping[str, Any]) -> str:
    loc = event.get("location")
    if isinstance(loc, Mapping):
        name = str(loc.get("name") or loc.get("address") or "").strip()
        if name:
            return sanitize_personal_text(name, max_len=24)
    elif isinstance(loc, str) and loc.strip():
        return sanitize_personal_text(loc, max_len=24)
    vchat = event.get("vchat")
    if isinstance(vchat, Mapping):
        vc_type = str(vchat.get("vc_type") or "").strip().lower()
        meeting_url = str(vchat.get("meeting_url") or "").strip()
        if vc_type in {"vc", "feishu"} or "feishu" in meeting_url or "lark" in meeting_url:
            return "飞书视频会议"
        if meeting_url:
            return "线上会议"
    return ""


def _extract_minutes_artifacts(
    detail: Mapping[str, Any], *, my_open_id: str
) -> tuple[str, list[str]]:
    raw_artifacts = detail.get("artifacts")
    artifacts: Mapping[str, Any] = raw_artifacts if isinstance(raw_artifacts, Mapping) else detail
    summary_raw = artifacts.get("summary") or detail.get("summary") or ""
    if isinstance(summary_raw, Mapping):
        summary_raw = summary_raw.get("text") or summary_raw.get("content") or ""
    summary = sanitize_personal_text(str(summary_raw), max_len=64)

    raw_todos = artifacts.get("todos") or artifacts.get("action_items") or detail.get("todos") or []
    mine: list[str] = []
    others: list[str] = []
    if isinstance(raw_todos, list):
        for entry in raw_todos:
            if isinstance(entry, str):
                cleaned = sanitize_personal_text(entry, max_len=52)
                if cleaned:
                    others.append(cleaned)
            elif isinstance(entry, Mapping):
                text = sanitize_personal_text(
                    str(
                        entry.get("content")
                        or entry.get("title")
                        or entry.get("summary")
                        or entry.get("text")
                        or ""
                    ),
                    max_len=52,
                )
                if not text:
                    continue
                assignee_ids = _extract_participant_ids(
                    {"participants": entry.get("assignees") or entry.get("owners") or []}
                )
                for akey in ("assignee_id", "owner_id", "open_id"):
                    aval = str(entry.get(akey) or "").strip()
                    if aval:
                        assignee_ids.add(aval)
                if my_open_id and my_open_id in assignee_ids:
                    mine.append(text)
                else:
                    others.append(text)
    return summary, mine + others


def _extract_note_doc_token(root: Mapping[str, Any]) -> str:
    for key in ("doc_token", "document_token", "note_doc_token"):
        val = str(root.get(key) or "").strip()
        if val:
            return val
    note = root.get("note")
    if isinstance(note, Mapping):
        for key in ("doc_token", "document_token"):
            val = str(note.get(key) or "").strip()
            if val:
                return val
    docs = root.get("documents")
    if isinstance(docs, list):
        for doc in docs:
            if isinstance(doc, Mapping):
                val = str(doc.get("token") or doc.get("doc_token") or "").strip()
                if val:
                    return val
    return ""


def _extract_summary_and_todos_from_markdown(markdown: str) -> tuple[str, list[str]]:
    summary = ""
    todos: list[str] = []
    for raw_line in (markdown or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _ACTION_LINE_RE.match(line)
        if m:
            item = sanitize_personal_text(_ACTION_PREFIX_RE.sub("", m.group(1)), max_len=52)
            if item:
                todos.append(item)
            continue
        if not summary:
            summary = sanitize_personal_text(line.lstrip("-*• "), max_len=64)
    return summary, todos[:4]


def _extract_message_text(msg: Mapping[str, Any]) -> str:
    for key in ("content_text", "text", "snippet", "summary"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return val
    body = msg.get("body")
    if isinstance(body, Mapping):
        content = body.get("content")
        if isinstance(content, str):
            return _unwrap_feishu_body_content(content)
    content = msg.get("content")
    if isinstance(content, str):
        return _unwrap_feishu_body_content(content)
    if isinstance(content, Mapping):
        return str(content.get("text") or content.get("title") or "")
    return ""


def _unwrap_feishu_body_content(raw: str) -> str:
    text = raw.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                text_val = obj.get("text")
                if isinstance(text_val, str):
                    return text_val
                title_val = obj.get("title")
                if isinstance(title_val, str):
                    return title_val
        except json.JSONDecodeError:
            pass
    return text


def _extract_sender_label(msg: Mapping[str, Any]) -> str:
    sender = msg.get("sender")
    if isinstance(sender, Mapping):
        for key in ("name", "sender_name", "display_name"):
            val = str(sender.get(key) or "").strip()
            if val:
                return sanitize_personal_text(val, max_len=16)
    for key in ("sender_name", "from_name"):
        val = str(msg.get(key) or "").strip()
        if val:
            return sanitize_personal_text(val, max_len=16)
    return ""


def _parse_flag_messages(
    payload: Mapping[str, Any], *, tz: ZoneInfo, since: datetime
) -> list[ImportantMessageItem]:
    root = _data_root(payload)
    msg_by_id: dict[str, Mapping[str, Any]] = {}
    for msg in _extract_list(payload, "messages"):
        mid = str(msg.get("message_id") or msg.get("id") or "").strip()
        if mid:
            msg_by_id[mid] = msg
    items: list[ImportantMessageItem] = []
    flag_items = root.get("flag_items")
    if not isinstance(flag_items, list):
        return items
    for flag in reversed(flag_items):
        if not isinstance(flag, Mapping):
            continue
        item_id = str(flag.get("item_id") or flag.get("message_id") or "").strip()
        raw_flag_msg = flag.get("message")
        flag_msg: Mapping[str, Any] = (
            raw_flag_msg if isinstance(raw_flag_msg, Mapping) else msg_by_id.get(item_id, flag)
        )
        dt = _parse_timestamp(
            flag.get("update_time") or flag_msg.get("create_time") or flag.get("create_time"), tz
        )
        if dt is not None and dt < since:
            continue
        snippet = sanitize_personal_text(_extract_message_text(flag_msg), max_len=64)
        if not snippet:
            continue
        items.append(
            ImportantMessageItem(
                message_id=item_id or normalize_action_title(snippet),
                tag="标旗",
                sender=_extract_sender_label(flag_msg),
                snippet=snippet,
                time_label=dt.strftime("%H:%M") if dt else "",
                priority=4,
                ts=int(dt.timestamp()) if dt else 0,
                replied=flag_msg["replied"] if isinstance(flag_msg.get("replied"), bool) else None,
            )
        )
    return items


def _parse_search_messages(
    payload: Mapping[str, Any], *, tags_by_id: Mapping[str, tuple[str, int]], tz: ZoneInfo
) -> list[ImportantMessageItem]:
    items: list[ImportantMessageItem] = []
    for msg in _extract_list(_data_root(payload), "messages", "items"):
        mid = str(msg.get("message_id") or msg.get("id") or "").strip()
        if mid not in tags_by_id or msg.get("deleted") is True:
            continue
        snippet = sanitize_personal_text(_extract_message_text(msg), max_len=64)
        if not snippet:
            continue
        tag, priority = tags_by_id[mid]
        dt = _parse_timestamp(msg.get("create_time") or msg.get("created_at"), tz)
        items.append(
            ImportantMessageItem(
                message_id=mid,
                tag=tag,
                sender=_extract_sender_label(msg),
                snippet=snippet,
                time_label=dt.strftime("%H:%M") if dt else "",
                priority=priority,
                ts=int(dt.timestamp()) if dt else 0,
                replied=msg["replied"] if isinstance(msg.get("replied"), bool) else None,
            )
        )
    return items


def _merge_message(
    bucket: dict[str, ImportantMessageItem], candidate: ImportantMessageItem
) -> None:
    existing = bucket.get(candidate.message_id)
    if existing is None or candidate.priority > existing.priority:
        bucket[candidate.message_id] = candidate


def _deduplicate_meeting_todos_and_tasks(
    meetings: list[MeetingDigestItem],
    tasks: list[TaskItem],
) -> tuple[list[MeetingDigestItem], list[TaskItem], int]:
    """Remove duplicate action titles between meeting todos and Feishu tasks."""
    deduped = 0
    task_norms_with_due = [
        (normalize_action_title(task.title), task.due_ts is not None) for task in tasks
    ]
    updated_meetings: list[MeetingDigestItem] = []
    kept_meeting_norms: list[str] = []
    for meeting in meetings:
        kept_todos: list[str] = []
        for todo in meeting.action_items:
            norm = normalize_action_title(todo)
            if any(
                has_due and _titles_overlap(norm, tnorm) for tnorm, has_due in task_norms_with_due
            ):
                deduped += 1
                continue
            kept_todos.append(todo)
            if norm:
                kept_meeting_norms.append(norm)
        updated_meetings.append(
            MeetingDigestItem(
                meeting_id=meeting.meeting_id,
                title=meeting.title,
                time_label=meeting.time_label,
                summary=meeting.summary,
                action_items=tuple(kept_todos),
                minutes_status=meeting.minutes_status,
                start_ts=meeting.start_ts,
                ended_ts=meeting.ended_ts,
            )
        )

    updated_tasks: list[TaskItem] = []
    for task in tasks:
        if task.due_ts is None:
            tnorm = normalize_action_title(task.title)
            if any(_titles_overlap(tnorm, mnorm) for mnorm in kept_meeting_norms):
                deduped += 1
                continue
        updated_tasks.append(task)
    return updated_meetings, updated_tasks, deduped


def personal_feishu_to_brief_metrics(
    digest: PersonalFeishuDigest,
) -> tuple[list[BriefMetric], str, list[str]]:
    """Convert a ``PersonalFeishuDigest`` into card-ready metrics, markdown text, and watermarks."""
    metrics: list[BriefMetric] = []
    md_lines: list[str] = ["## 个人飞书全场景"]
    watermark = format_personal_watermark(
        sources=digest.requested_sources,
        collected_at=digest.collected_at,
    )
    if digest.deduplicated_count:
        watermark += f" · 已去重 {digest.deduplicated_count} 条"

    if not digest.auth_ok:
        notice = digest.auth_message or AUTH_DEGRADED_MESSAGE
        metrics.append(
            BriefMetric(
                title="个人飞书 · 授权提醒",
                lines=[notice, f"口径：{digest.biz_date}（{digest.timezone}）个人飞书只读同步"],
            )
        )
        md_lines.extend(["### 授权提醒", notice, f"口径：{digest.biz_date}（{digest.timezone}）"])
        return metrics, "\n".join(md_lines), [watermark]

    status_by_source = {st.source: st for st in digest.source_statuses}

    def _add_section(title: str, source: str, lines: list[str], empty_text: str) -> None:
        st = status_by_source.get(source)
        if st is not None and not st.ok:
            body = [f"拉取降级：{st.error or '暂不可用'}"]
        elif not lines:
            body = [empty_text]
        else:
            body = lines[:4]
            if len(lines) > 4:
                body = [*lines[:3], f"{lines[3]}（其余 {len(lines) - 4} 条可对话追问）"]
        scope_detail = st.note if (st and st.note) else f"截至 {digest.collected_at}"
        scope_line = f"口径：{scope_detail}（{digest.timezone}）"
        metrics.append(BriefMetric(title=f"个人飞书 · {title}", lines=[*body, scope_line]))
        md_lines.extend([f"### {title}", *(f"- {line}" for line in (lines or body)), scope_line])

    if "calendar" in digest.requested_sources:
        cal_lines = [ev.compact_line() for ev in digest.calendar_events]
        _add_section("今日日程", "calendar", cal_lines, "今日及明早暂无日程安排")

    if "meetings" in digest.requested_sources:
        meet_lines: list[str] = []
        for mt in digest.meetings:
            when = f"{mt.time_label} " if mt.time_label else ""
            if mt.action_items:
                todos_str = "；".join(mt.action_items[:2])
                meet_lines.append(f"{when}{mt.title}｜待办：{todos_str}")
            elif mt.summary:
                meet_lines.append(f"{when}{mt.title}｜{mt.summary}")
            else:
                meet_lines.append(f"{when}{mt.title}｜未开启录制或妙记未生成，已跳过纪要")
        _add_section("会议待办", "meetings", meet_lines, "近 48h 无已核实参会纪要或行动项")

    if "messages" in digest.requested_sources:
        msg_lines = [msg.compact_line() for msg in digest.messages]
        _add_section("重要消息", "messages", msg_lines, "近 24h 无标旗或高优 @我 消息")

    if "tasks" in digest.requested_sources:
        task_lines = [task.compact_line() for task in digest.tasks]
        _add_section("即将到期任务", "tasks", task_lines, "暂无即将到期或逾期任务")

    return metrics, "\n".join(md_lines), [watermark]


def format_personal_feishu_tool_reply(digest: PersonalFeishuDigest) -> str:
    """Format a personal Feishu digest for direct conversational agent responses."""
    _metrics, markdown, notes = personal_feishu_to_brief_metrics(digest)
    return "\n\n".join([markdown, *notes])


class _QueryPersonalFeishuArgs(BaseModel):
    sources: list[str] | None = Field(
        default=None,
        description=(
            "Optional subset of sources to query: 'calendar' (今日/明早日程), "
            "'meetings' (本人真实参会会议与妙记待办), 'messages' (标旗/@我/紧急重要消息), "
            "'tasks' (我的未完成待办). Defaults to all four."
        ),
    )
    query: str | None = Field(
        default=None,
        max_length=80,
        description="Optional keyword filter for meetings, messages, or tasks.",
    )
    hours: int | None = Field(
        default=None,
        ge=1,
        le=168,
        description="Optional lookback hours for meetings/messages (default: meetings 48h, messages 24h).",
    )


def build_personal_feishu_tools(
    *,
    repos: RepoBundle,
    user_id: int,
    timezone: str = "Asia/Shanghai",
    collector: PersonalFeishuCollector | None = None,
) -> list[StructuredTool]:
    """Build the read-only conversational tool bound strictly to ``user_id``."""
    active_collector = collector or PersonalFeishuCollector(repos=repos)

    async def query_personal_feishu(
        sources: list[str] | None = None,
        query: str | None = None,
        hours: int | None = None,
    ) -> str:
        scoped, actor = current_vault_actor()
        if not scoped:
            try:
                cfg = get_config().get("configurable") or {}
                actor = cfg.get("octop_authenticated_user_id")
                if actor is None:
                    actor = cfg.get("user")
            except RuntimeError:
                actor = None
        if isinstance(actor, bool) or not isinstance(actor, int) or actor != user_id:
            return "无权读取其他用户的个人飞书数据（仅限本人授权会话调用）。"

        user_row = await asyncio.to_thread(repos.user_repo.get, user_id)
        if user_row is None or user_row.disabled:
            return "当前用户账号不可用，无法读取个人飞书数据。"

        chosen = (
            normalize_personal_feishu_sources(sources) if sources else list(PERSONAL_FEISHU_SOURCES)
        )
        if not chosen:
            chosen = list(PERSONAL_FEISHU_SOURCES)

        digest = await active_collector.collect(
            user_id=user_id,
            sources=chosen,
            timezone_name=timezone,
            query=query,
            meeting_lookback_hours=hours if hours is not None else _DEFAULT_MEETING_LOOKBACK_HOURS,
            message_lookback_hours=hours if hours is not None else _DEFAULT_MESSAGE_LOOKBACK_HOURS,
        )
        return format_personal_feishu_tool_reply(digest)

    return [
        StructuredTool.from_function(
            coroutine=query_personal_feishu,
            name="query_personal_feishu",
            args_schema=_QueryPersonalFeishuArgs,
            description=(
                "Read-only personal Feishu assistant query for the current authenticated user: "
                "today/tomorrow-AM calendar agenda, strictly verified attended meetings & minutes "
                "action items, high-SNR flagged/@me/urgent messages, and pending tasks. "
                "Never fabricates missing minutes; degrades gracefully if personal OAuth is missing."
            ),
        )
    ]
