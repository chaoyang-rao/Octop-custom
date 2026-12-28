"""Daily proactive brief runner & CronManager scheduler integration.

Strictly executes under the target user's own identity (`user_id`, MCP permissions,
visible knowledge bases, and verified personal delivery session), enforces P0
`_time_meta` watermark statements, uses an atomic ``running`` lease slot before LLM
invocation, and deduplicates delivery idempotently by `(user_id, agent_id, biz_date)`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import InvalidToken
from langchain_core.messages import AIMessage
from octop_harness.messages import is_model_retry_failure_text, message_content, message_role

from octop.i18n import tr
from octop.infra.briefs.card import (
    FOLLOWUP,
    SECTION_HEADINGS,
    WATERMARK_HEADING,
    BriefMetric,
    BriefPresentation,
    BriefSection,
    brief_watermark,
    build_brief_card,
    clean_expert_display_name,
    clean_generated_brief,
    plain_brief_line,
    present_brief,
    render_brief_fallback,
)
from octop.infra.briefs.extractor import UserBriefExtractor
from octop.infra.briefs.normalize import render_preference_context
from octop.infra.briefs.personal_feishu import (
    PersonalFeishuCollector,
    hub_personal_feishu_sources,
    personal_feishu_to_brief_metrics,
)
from octop.infra.briefs.suggestion import (
    BRIEF_SUB_ACTIONS,
    BRIEF_SUB_DISMISS,
    MAX_SUBSCRIBED_PER_EXPERT,
    SUGGESTION_DAY_END_HOUR,
    SUGGESTION_DAY_START_HOUR,
    build_suggestion_card,
    build_suggestion_result_card,
    suggestion_fallback_text,
    suggestion_schedule_label,
)
from octop.infra.connectors.accounts.actor import actor_stream
from octop.infra.crypto.fernet import decrypt_json
from octop.infra.db.repos.audit import ACTOR_SYSTEM
from octop.infra.db.repos.user_briefs import (
    UserBriefSubscriptionRow,
    UserExpertPreferenceRow,
    UserQueryDigestRow,
)
from octop.infra.gateway.feishu_delivery import (
    FeishuCardPush,
    interactive_card_accepted,
    is_feishu_personal_dm,
    send_feishu_card,
)
from octop.infra.gateway.process import build_harness_request
from octop.infra.history.projection import message_inputs
from octop.infra.knowledge.default_open import stamp_turn_knowledge_config
from octop.infra.proactive.onboarding import local_onboarding_enabled, pilot_delivery_allowed
from octop.infra.users.groups import expert_visible_to
from octop.infra.utils.llm_text import strip_thinking
from octop.infra.utils.locale import Locale, locale_from_user_row, resolve_user_locale
from octop.infra.utils.ulid import new_ulid

if TYPE_CHECKING:
    from octop.config import OctopConfig
    from octop.infra.agents.manager import AgentManager
    from octop.infra.cron.manager import CronManager
    from octop.infra.db.repos.sessions import SessionRow
    from octop.infra.db.services import RepoBundle
    from octop.infra.gateway.gateway import Gateway
    from octop.infra.proactive.engine import ProactiveEngine

logger = logging.getLogger(__name__)

DAILY_BRIEF_TICK_JOB_ID = "octop_daily_brief_tick"
BRIEF_EXTRACT_JOB_ID = "octop_brief_digest_extract"

_ENTERPRISE_SECRET_PURPOSE = "enterprise_identity_fernet"
_MAX_SUBSCRIPTIONS_PER_BRIEF = 5
_MAX_HUB_SUBSCRIPTIONS = 8
_DEFAULT_MAX_DELAY_MINUTES = 120
_DEFAULT_PER_SOURCE_TIMEOUT_SECONDS = 90.0
_PUSH_LEASE_SECONDS = 600

_MARKER_RE = re.compile(
    r"^\s*(?:[#>*_`~\-\s]*)\[(ALL_STABLE|ANOMALY)\](?:[*_`~\s:：\-]*)",
    re.IGNORECASE,
)

_ANOMALY_KEYWORDS = (
    "异常",
    "断更",
    "滞后",
    "失败",
    "下滑",
    "恶化",
    "飙升",
    "告警",
    "风险",
    "超标",
    "缺失",
    "未上传",
    "不可用",
    "anomaly",
    "stale",
    "failed",
)

_NEGATION_PREFIX_RE = re.compile(
    r"(?:无|未|未见|未发现|并非|非|没有|不存在|均无|暂无|零|0%|"
    r"\bno\s+|\bnot\s+|\bwithout\s+|\bzero\s+)\s*$",
    re.IGNORECASE,
)
_ZERO_RATE_SUFFIX_RE = re.compile(
    r"^\s*(?:率|数|量|占比)?\s*(?:为|是|:|：|=)?\s*0(?:\.0+)?(?:\s*[%％条单个次])?",
)

BriefGenerator = Callable[
    [int, str, str, list[UserBriefSubscriptionRow], UserExpertPreferenceRow],
    Awaitable[str],
]


@dataclass(frozen=True)
class BriefRunResult:
    user_id: int
    agent_id: str
    biz_date: str
    status: str
    delivered: bool
    dry_run: bool
    has_anomaly: bool
    delivery_channel: str
    session_key: str
    brief_text: str
    items: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    preview: BriefPresentation | None = None


def _resolve_tz(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name or "Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Shanghai")


def preference_is_brief_hub(pref: UserExpertPreferenceRow) -> bool:
    return bool(pref.preferences.get("brief_hub_mode"))


def hub_aggregate_agent_ids(pref: UserExpertPreferenceRow) -> list[str] | None:
    raw = pref.preferences.get("aggregate_agent_ids")
    if not isinstance(raw, list) or not raw:
        return None
    ids = [str(item).strip() for item in raw if str(item).strip()]
    return ids or None


def hub_covers_agent(hub_pref: UserExpertPreferenceRow, agent_id: str) -> bool:
    """Return whether ``agent_id`` is inside this hub's aggregation scope."""
    if agent_id == hub_pref.agent_id:
        return True
    whitelist = hub_aggregate_agent_ids(hub_pref)
    if whitelist is None:
        return True
    return agent_id in whitelist


def agent_can_host_brief_hub(agent_row: Any, user_id: int) -> bool:
    """Hub mode is limited to an enabled, unshared expert/team owned by this user."""
    if agent_row is None or not getattr(agent_row, "enabled", False):
        return False
    if bool(getattr(agent_row, "is_shared", False)):
        return False
    owner_id = getattr(agent_row, "user_id", None)
    return owner_id is not None and int(owner_id) == int(user_id)


def authorized_proactive_hubs(
    repos: RepoBundle, user_id: int, hub_agent_id: str | None = None
) -> list[UserExpertPreferenceRow]:
    user = repos.user_repo.get(user_id)
    if user is None or user.disabled:
        return []
    preferences = (
        repos.user_brief_repo.list_preferences_for_user(user_id)
        if hub_agent_id is None
        else [repos.user_brief_repo.get_preference(user_id, hub_agent_id)]
    )
    return [
        pref
        for pref in preferences
        if pref.preferences.get("brief_hub_mode") is True
        and agent_can_host_brief_hub(repos.agent_repo.get(pref.agent_id), user_id)
    ]


def parse_hhmm(hhmm: str) -> tuple[int, int]:
    parts = (hhmm or "08:30").strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid push_time: {hhmm!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"push_time out of range: {hhmm!r}")
    return hour, minute


def is_brief_due(
    pref: UserExpertPreferenceRow,
    *,
    now_utc: datetime,
    timezone_name: str = "Asia/Shanghai",
    max_delay_minutes: int = _DEFAULT_MAX_DELAY_MINUTES,
) -> tuple[bool, str, str]:
    """Check whether a preference row is due for today's brief push.

    Returns ``(due, biz_date, reason)``. Prevents late-night accidental pushes by
    capping eligibility to ``max_delay_minutes`` after ``push_time``.
    """
    local_now = now_utc.astimezone(_resolve_tz(timezone_name))
    biz_date = local_now.strftime("%Y-%m-%d")
    if not pref.daily_brief_enabled:
        return False, biz_date, "disabled"
    if pref.weekdays_only and local_now.weekday() >= 5:
        return False, biz_date, "weekend"
    try:
        target_h, target_m = parse_hhmm(pref.push_time)
    except ValueError:
        return False, biz_date, "invalid_push_time"
    now_minutes = local_now.hour * 60 + local_now.minute
    target_minutes = target_h * 60 + target_m
    delta_minutes = now_minutes - target_minutes
    if delta_minutes < 0:
        return False, biz_date, "before_push_time"
    if max_delay_minutes > 0 and delta_minutes > max_delay_minutes:
        return False, biz_date, "window_expired"
    return True, biz_date, "due"


def next_brief_schedule_label(
    pref: UserExpertPreferenceRow, *, now_utc: datetime, timezone_name: str
) -> str:
    local_now = now_utc.astimezone(_resolve_tz(timezone_name))
    hour, minute = parse_hhmm(pref.push_time)
    scheduled = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if scheduled <= local_now:
        scheduled += timedelta(days=1)
    while pref.weekdays_only and scheduled.weekday() >= 5:
        scheduled += timedelta(days=1)
    weekday = "一二三四五六日"[scheduled.weekday()]
    return f"{scheduled:%Y-%m-%d} 周{weekday} {scheduled:%H:%M}"


def build_daily_brief_prompt(
    *,
    biz_date: str,
    timezone_name: str,
    pref: UserExpertPreferenceRow,
    subscriptions: list[UserBriefSubscriptionRow],
) -> str:
    """Build a deterministic, P0-compliant daily brief generation prompt."""
    lines: list[str] = [
        f"请为当前用户生成 {biz_date}（{timezone_name}）的【每日专家早报】。",
        "",
        "## 已订阅关注项（按优先级最多 5 项，请优先按工具骨架确定性拉取最新数据）",
    ]
    for idx, sub in enumerate(subscriptions[:_MAX_SUBSCRIPTIONS_PER_BRIEF], 1):
        lines.append(f"{idx}. **{sub.template_title}**")
        lines.append(f"   - 关注问题：{sub.canonical_prompt}")
        if sub.tool_blueprint:
            compact_tools = json.dumps(sub.tool_blueprint[:4], ensure_ascii=False)
            lines.append(f"   - 建议复用工具骨架：{compact_tools}")

    pref_block = render_preference_context(pref, locale="zh")
    if pref_block:
        lines.extend(["", pref_block])

    lines.extend(
        [
            "",
            "## 输出硬性要求（必须遵守）",
            "1. **只输出完整早报**：查询过程一律不出现在助手文本中（包括准备调用工具、加载 schema、正在查询、打算拉取数据等旁白）。不用表格、HTML 或内部控制标签。",
            f"2. 直接从「## 异常项」或「## 平稳项」起笔，按上述顺序接「## {WATERMARK_HEADING}」，省略空节。指标用「### 指标名」。异常只列真正明显的异常波动、业务阈值超标或数据断更，每板块最多 2 条，风险最大优先。标题下一行给核心值和变化量，次行用不超过 40 字说明对比或判断。正常微幅变化（例如 0.05pp）归入平稳，平稳每板块只留 1–2 条核心摘要，每条一行。",
            "3. **依据 P0 `_time_meta` 核验业务统计期、数据截止时间和完整性**。指标之间的关键口径差异简写在对应值或判断中，不单独添加口径行。数据滞后、断更或未核验须明确提示，绝不把缺数当 0。",
            f"4. 水位线节只写一行不超过 45 字的中文，合并本板块的统计期、唯一或不同的截止时间及必要的完整性提示。示例：截至 12-26，积压快照 12-27 17:05。勿输出字段名、公式、英文变量或技术段落。末尾附「{FOLLOWUP}」。",
            "5. **所有指标数值及变化量必须带真实单位**，如天、小时、%、件、单、pp。交付时效只用已核实的天或小时，不能把比率或小时当成天。资料未给单位或无法确认指标口径时写「单位待核验」并省略该数值，禁止输出 0.09 这类无单位裸数字。",
        ]
    )
    return "\n".join(lines)


def text_has_unnegated_anomaly(text: str) -> bool:
    """Return True only when an anomaly keyword appears without a negation prefix or zero rate."""
    if not text:
        return False
    lowered = text.lower()
    for keyword in _ANOMALY_KEYWORDS:
        start = 0
        while True:
            idx = lowered.find(keyword, start)
            if idx < 0:
                break
            prefix = lowered[max(0, idx - 10) : idx]
            suffix = lowered[idx + len(keyword) : idx + len(keyword) + 12]
            if not _NEGATION_PREFIX_RE.search(prefix) and not _ZERO_RATE_SUFFIX_RE.match(suffix):
                return True
            start = idx + len(keyword)
    return False


def detect_anomaly_status(text: str) -> tuple[bool, str]:
    """Detect anomaly flag from generated brief text and strip control marker."""
    original = strip_thinking(text or "")
    match = _MARKER_RE.match(original)
    cleaned = clean_generated_brief(original[match.end() :] if match else original)
    if not cleaned:
        return False, ""
    if any(
        plain_brief_line(line).strip("【】 ：:") in SECTION_HEADINGS
        for line in cleaned.splitlines()
    ):
        preview = present_brief(cleaned, expert_name="", has_anomaly=False, timezone_name="")
        return any(section.kind == "anomaly" for section in preview.sections), cleaned
    if match:
        return match.group(1).upper() == "ANOMALY", cleaned
    return text_has_unnegated_anomaly(cleaned), cleaned


def render_preview_brief(
    *,
    biz_date: str,
    timezone_name: str,
    agent_name: str,
    pref: UserExpertPreferenceRow,
    subscriptions: list[UserBriefSubscriptionRow],
    latest_digests: dict[str, UserQueryDigestRow],
) -> tuple[str, bool]:
    """Render a deterministic dry-run preview without calling an LLM or pushing."""
    anomalies: list[str] = []
    normals: list[str] = []

    agent_name = clean_expert_display_name(agent_name)
    for sub in subscriptions[:_MAX_SUBSCRIPTIONS_PER_BRIEF]:
        digest = latest_digests.get(sub.template_key)
        snippet = digest.answer_summary if digest else ""
        section = anomalies if text_has_unnegated_anomaly(snippet) else normals
        title = " ".join(sub.template_title.split())
        summary = "\n".join(plain_brief_line(line) for line in snippet.splitlines()) or tr(
            "briefs.previewPending", "zh"
        )
        section.extend([f"### {title}", "", summary, ""])

    lines = [f"# 每日专家早报（预演）· {agent_name} · {biz_date}（{timezone_name}）", ""]
    preference = _brief_preference_note(pref)
    if preference:
        lines.extend([f"> {preference}", ""])
    if anomalies:
        lines.extend(["## 异常关注", "", *anomalies])
    if normals:
        if anomalies:
            lines.extend(["---", ""])
        lines.extend(["## 平稳追踪", "", *normals])
    lines.extend(
        [
            f"## {WATERMARK_HEADING}",
            "",
            tr("briefs.previewWatermark", "zh", timezone=timezone_name),
            "",
            f"{FOLLOWUP}。",
        ]
    )
    return "\n".join(lines), bool(anomalies)


def _brief_preference_note(pref: UserExpertPreferenceRow, locale: Locale = "zh") -> str:
    if not render_preference_context(pref, locale=locale):
        return ""
    style = " ".join(plain_brief_line(str(pref.preferences.get("style") or "")).split())
    label = tr("briefs.preference", locale)
    return f"{label}：{style[:80]}" if style else label


def _session_feishu_personal_ids(session: SessionRow) -> set[str]:
    """Extract candidate personal Feishu identifiers (open_id / union_id) from a DM session."""
    meta = session.channel_metadata or {}
    ids: set[str] = set()
    for candidate in (
        session.channel_subject_id,
        meta.get("sender_union_id"),
        meta.get("sender_open_id"),
        meta.get("union_id"),
        meta.get("open_id"),
        meta.get("to_handle"),
    ):
        text = str(candidate or "").strip()
        if text and not text.startswith(("oc_", "omt_")):
            ids.add(text)
    return ids


class DailyBriefService:
    """Orchestrates incremental extraction, dry-run preview, and daily brief push."""

    def __init__(
        self,
        *,
        repos: RepoBundle,
        gateway: Gateway | None = None,
        agent_manager: AgentManager | None = None,
        timezone: str = "Asia/Shanghai",
        brief_generator: BriefGenerator | None = None,
        per_source_timeout_seconds: float = _DEFAULT_PER_SOURCE_TIMEOUT_SECONDS,
        personal_feishu_collector: PersonalFeishuCollector | None = None,
        proactive_engine: ProactiveEngine | None = None,
    ) -> None:
        self._repos = repos
        self._gateway = gateway
        self._agent_manager = agent_manager
        self._timezone = timezone or "Asia/Shanghai"
        self._brief_generator = brief_generator
        self._per_source_timeout_seconds = float(per_source_timeout_seconds)
        self._personal_feishu_collector = personal_feishu_collector
        self.proactive_engine = proactive_engine
        self.pilot_config: OctopConfig | None = None
        self.proactive_morning_gate: Callable[[int, str, int], Awaitable[bool]] | None = None

    def replace_repos(self, repos: RepoBundle) -> None:
        self._repos = repos

    @property
    def extractor(self) -> UserBriefExtractor:
        return UserBriefExtractor(self._repos.db, self._repos.user_brief_repo)

    def _pilot_delivery_allowed(self, user_id: int, agent_id: str | None = None) -> bool:
        config = self.pilot_config
        return config is None or pilot_delivery_allowed(config, self._repos, user_id, agent_id)

    def _uses_onboarding_target(self, user_id: int) -> bool:
        config = self.pilot_config
        if config is None:
            return False
        if config.proactive_pilot_mode:
            return True
        if not local_onboarding_enabled(config):
            return False
        row = self._repos.proactive_onboarding_repo.by_user(user_id)
        return bool(row and row["app_id"])

    def extract_due_digests(self) -> None:
        config = self.pilot_config
        if config is None or not (config.proactive_pilot_mode or local_onboarding_enabled(config)):
            self.extractor.extract_incremental()
            return
        for user in self._repos.user_repo.list():
            if self._pilot_delivery_allowed(user.id):
                self.extractor.extract_incremental(user_id=user.id)

    def _verified_feishu_ids_for_user(self, user_id: int) -> set[str]:
        """Collect server-verified personal Feishu open_id/union_id bindings for ``user_id``."""
        if self._uses_onboarding_target(user_id):
            row = self._repos.proactive_onboarding_repo.by_user(user_id)
            if row and self._pilot_delivery_allowed(user_id):
                return {str(row["union_id"]), str(row["open_id"])}
            return set()
        ids: set[str] = set()
        # 1. Enterprise Feishu verified sender (stored by authorize_feishu_sender).
        raw_sender = self._repos.secret_repo.get(f"enterprise.board_sender.{user_id}")
        if raw_sender:
            with suppress(InvalidToken, ValueError, TypeError):
                sender = decrypt_json(
                    self._repos.secret_repo,
                    _ENTERPRISE_SECRET_PURPOSE,
                    raw_sender,
                )
                if isinstance(sender, dict):
                    for key in ("union_id", "open_id"):
                        val = str(sender.get(key) or "").strip()
                        if val and not val.startswith(("oc_", "omt_")):
                            ids.add(val)

        # 2. Enterprise Feishu SSO identity in settings_repo (`enterprise.feishu.{user_id}`).
        raw_feishu = self._repos.settings_repo.get(f"enterprise.feishu.{user_id}")
        if raw_feishu:
            with suppress(ValueError, TypeError):
                feishu_ident = json.loads(raw_feishu)
                if isinstance(feishu_ident, dict):
                    subj = str(feishu_ident.get("subject") or "").strip()
                    if subj.startswith(("on_", "ou_")):
                        ids.add(subj)

        # 3. User SSO identities (multi-identity table + legacy sso_subject).
        for ident in self._repos.user_repo.list_sso_identities(user_id):
            subj = str(ident.subject or "").strip()
            if not subj or subj.startswith(("oc_", "omt_")):
                continue
            if str(ident.kind or "").lower() == "feishu" or subj.startswith(("ou_", "on_")):
                ids.add(subj)

        user_row = self._repos.user_repo.get(user_id)
        if user_row is not None and user_row.sso_subject:
            subj = str(user_row.sso_subject).strip()
            if subj.startswith(("ou_", "on_")):
                ids.add(subj)
        return ids

    def _verified_feishu_session_recipient(self, session: SessionRow, user_id: int) -> str:
        if not is_feishu_personal_dm(session):
            return ""
        matched = self._verified_feishu_ids_for_user(user_id) & _session_feishu_personal_ids(
            session
        )
        return next(
            (identity for identity in sorted(matched) if identity.startswith(("on_", "ou_"))), ""
        )

    def _channel_held_locally(self, channel_id: str) -> bool:
        if self._gateway is None or not channel_id:
            return False
        manager = getattr(self._gateway, "_channel_manager", None)
        if manager is None or not hasattr(manager, "get_channel"):
            return True
        channel = manager.get_channel(channel_id)
        if channel is None:
            return False
        if getattr(channel, "_running", True) is False:
            return False
        held = getattr(self._gateway, "_held_channels", None)
        if isinstance(held, dict) and channel_id not in held:
            return False
        row = self._repos.channel_repo.get(channel_id)
        if row is None or not row.enabled:
            return False
        now = int(time.time())
        instance_id = getattr(self._gateway, "_instance_id", None)
        lease_until = row.runtime_lease_until
        lease_owner = row.runtime_lease_owner
        lease_token = row.runtime_lease_token
        if not lease_owner or not lease_token or lease_until is None or lease_until < now:
            return False
        if isinstance(instance_id, str) and instance_id and lease_owner != instance_id:
            return False
        if isinstance(held, dict):
            held_lease = held.get(channel_id)
            held_token = getattr(held_lease, "token", None)
            held_generation = getattr(held_lease, "generation", None)
            if held_token != lease_token or held_generation != row.runtime_generation:
                return False
        return True

    def _node_holds_session_channel(self, session: SessionRow) -> bool:
        """Check whether this process holds the live IM channel lease for ``session``."""
        if session.channel_type in ("dashboard", "cli"):
            return True
        if not session.channel_id:
            return False
        return self._channel_held_locally(session.channel_id)

    def _resolve_feishu_direct_target(
        self,
        *,
        user_id: int,
        agent_id: str,
    ) -> tuple[str, str, bool] | None:
        """Resolve a verified direct ``union_id`` (`on_...`) + enabled Feishu channel on ``agent_id``.

        Returns ``(channel_id, union_id, held_locally)`` or ``None`` when unavailable.
        """
        if self._uses_onboarding_target(user_id):
            row = self._repos.proactive_onboarding_repo.by_user(user_id)
            if (
                row
                and self._pilot_delivery_allowed(user_id)
                and row["hub_agent_id"] == agent_id
                and row["open_id"]
            ):
                channel = self._repos.channel_repo.get(row["channel_id"])
                if channel and channel.user_id == user_id and channel.agent_id == agent_id:
                    return (
                        channel.channel_id,
                        row["open_id"],
                        self._channel_held_locally(channel.channel_id),
                    )
            return None
        verified_ids = self._verified_feishu_ids_for_user(user_id)
        union_id = next((v for v in sorted(verified_ids) if v.startswith("on_")), None)
        if not union_id:
            return None
        feishu_channels = [
            row
            for row in self._repos.channel_repo.list_by_agent(agent_id, include_disabled=False)
            if row.kind == "feishu" and row.enabled
        ]
        if not feishu_channels:
            return None
        for feishu_channel in feishu_channels:
            if self._channel_held_locally(feishu_channel.channel_id):
                return (feishu_channel.channel_id, union_id, True)
        return (feishu_channels[0].channel_id, union_id, False)

    def _selected_brief_hub(
        self, user_id: int, *, require_enabled: bool
    ) -> UserExpertPreferenceRow | None:
        user_row = self._repos.user_repo.get(user_id)
        if user_row is None or user_row.disabled:
            return None
        is_admin = str(user_row.role or "") == "admin"
        candidates: list[UserExpertPreferenceRow] = []
        for pref in self._repos.user_brief_repo.list_preferences_for_user(user_id):
            if not preference_is_brief_hub(pref):
                continue
            if require_enabled and not pref.daily_brief_enabled:
                continue
            if (
                require_enabled
                and self.pilot_config is not None
                and local_onboarding_enabled(self.pilot_config)
                and not self._pilot_delivery_allowed(user_id, pref.agent_id)
            ):
                continue
            agent_row = self._repos.agent_repo.get(pref.agent_id)
            if not agent_can_host_brief_hub(agent_row, user_id):
                continue
            if not expert_visible_to(self._repos, agent_row, user_id=user_id, is_admin=is_admin):
                continue
            candidates.append(pref)
        if not candidates:
            return None
        enabled = [pref for pref in candidates if pref.daily_brief_enabled]
        pool = enabled or candidates
        return sorted(pool, key=lambda pref: pref.agent_id)[0]

    def _user_enabled_brief_hub(self, user_id: int) -> UserExpertPreferenceRow | None:
        return self._selected_brief_hub(user_id, require_enabled=True)

    def _hub_covers_agent(self, hub_pref: UserExpertPreferenceRow, agent_id: str) -> bool:
        return hub_covers_agent(hub_pref, agent_id)

    def _hub_join_preference(
        self,
        *,
        user_id: int,
        agent_id: str,
        subscription_id: str | None = None,
    ) -> UserExpertPreferenceRow | None:
        hub = self._user_enabled_brief_hub(user_id)
        if hub is None or not self._hub_covers_agent(hub, agent_id):
            return None
        if subscription_id is None:
            return hub
        collected = self._collect_hub_subscriptions(
            user_id=user_id, hub_agent_id=hub.agent_id, pref=hub
        )
        if any(item.subscription_id == subscription_id for item in collected):
            return hub
        return None

    def _collect_hub_subscriptions(
        self,
        *,
        user_id: int,
        hub_agent_id: str,
        pref: UserExpertPreferenceRow,
    ) -> list[UserBriefSubscriptionRow]:
        picked: list[UserBriefSubscriptionRow] = []
        for sub in self._repos.user_brief_repo.list_user_subscriptions(
            user_id, status="subscribed", limit=200
        ):
            if not self._hub_covers_agent(pref, sub.agent_id):
                continue
            if not self._brief_actor_allowed(user_id, sub.agent_id):
                continue
            picked.append(sub)
            if len(picked) >= _MAX_HUB_SUBSCRIPTIONS:
                break
        return picked

    def _hub_includes_agent(
        self, hub_pref: UserExpertPreferenceRow, user_id: int, agent_id: str
    ) -> bool:
        collected = self._collect_hub_subscriptions(
            user_id=user_id, hub_agent_id=hub_pref.agent_id, pref=hub_pref
        )
        collected_ids = {item.subscription_id for item in collected}
        child_subs = self._repos.user_brief_repo.list_subscriptions(
            user_id, agent_id, status="subscribed", limit=200
        )
        return bool(child_subs) and all(
            item.subscription_id in collected_ids for item in child_subs
        )

    def _hub_would_accept_subscription(
        self,
        *,
        hub_pref: UserExpertPreferenceRow,
        user_id: int,
        subscription: UserBriefSubscriptionRow,
    ) -> bool:
        if not self._hub_covers_agent(hub_pref, subscription.agent_id):
            return False
        if not self._brief_actor_allowed(user_id, subscription.agent_id):
            return False
        ranked = [
            item
            for item in self._repos.user_brief_repo.list_user_subscriptions(
                user_id, status="subscribed", limit=200
            )
            if item.subscription_id != subscription.subscription_id
            and self._hub_covers_agent(hub_pref, item.agent_id)
            and self._brief_actor_allowed(user_id, item.agent_id)
        ]
        ranked.append(subscription)
        ranked.sort(key=lambda item: (item.hit_count, item.last_asked_at, item.id), reverse=True)
        return any(
            item.subscription_id == subscription.subscription_id
            for item in ranked[:_MAX_HUB_SUBSCRIPTIONS]
        )

    def _resolve_suggestion_feishu_target(
        self, *, user_id: int, agent_id: str
    ) -> tuple[str, str, bool] | None:
        target = self._resolve_feishu_direct_target(user_id=user_id, agent_id=agent_id)
        if target is not None and target[2]:
            return target
        hub = self._user_enabled_brief_hub(user_id)
        if hub is None or hub.agent_id == agent_id or not self._hub_covers_agent(hub, agent_id):
            return target
        hub_target = self._resolve_feishu_direct_target(user_id=user_id, agent_id=hub.agent_id)
        if hub_target is not None and hub_target[2]:
            return hub_target
        return target

    def resolve_target_session(
        self,
        *,
        user_id: int,
        agent_id: str,
        delivery_channel: str,
    ) -> SessionRow | None:
        """Select a safe delivery session verified to belong strictly to ``user_id``.

        - Feishu delivery ONLY accepts personal DM sessions whose ``open_id``/``union_id``
          matches ``user_id``'s server-verified Feishu identity binding (never group chats
          and never colleagues' DMs).
        - Web delivery ONLY accepts ``dashboard`` sessions with ``session.user_id == user_id``.
        """
        owned_sessions = [
            s
            for s in self._repos.session_repo.list_by_agent_user(agent_id, user_id, limit=20)
            if s.user_id == user_id and s.agent_id == agent_id
        ]
        web_session = next(
            (
                s
                for s in owned_sessions
                if s.channel_type == "dashboard" and ":task-" not in s.session_key
            ),
            None,
        ) or next((s for s in owned_sessions if s.channel_type == "dashboard"), None)

        feishu_session: SessionRow | None = None
        if delivery_channel in ("feishu", "auto"):
            verified_ids = self._verified_feishu_ids_for_user(user_id)
            if verified_ids:
                # Query Feishu DM sessions directly so busy web chats never crowd them out.
                candidates = self._repos.session_repo.list_feishu_dm_by_agent(agent_id, limit=100)
                feishu_session = next(
                    (
                        s
                        for s in candidates
                        if s.agent_id == agent_id
                        and is_feishu_personal_dm(s)
                        and bool(verified_ids & _session_feishu_personal_ids(s))
                    ),
                    None,
                )

        if delivery_channel == "feishu":
            return feishu_session
        if delivery_channel == "web":
            return web_session
        return feishu_session or web_session

    def _build_morning_card(
        self,
        presentation: BriefPresentation,
        *,
        user_id: int,
        hub_agent_id: str,
        biz_date: str,
        has_anomaly: bool,
        locale: Locale,
        now: int,
        allow_findings: bool = True,
    ) -> tuple[dict[str, Any], str | None, bool]:
        base = build_brief_card(
            presentation, biz_date=biz_date, has_anomaly=has_anomaly, locale=locale
        )
        engine = self.proactive_engine
        if engine is None:
            return base, None, False
        key = f"morning:{biz_date}"
        try:
            findings = (
                engine.select_morning_brief_findings(user_id, hub_agent_id, limit=3, now=now)
                if allow_findings
                else []
            )
            while findings:
                candidate = build_brief_card(
                    presentation,
                    biz_date=biz_date,
                    has_anomaly=has_anomaly,
                    locale=locale,
                    proactive_findings=findings,
                )
                if candidate == base:
                    # Illegal characters or the 24 KB overlay budget failed: keep the original brief.
                    break
                reservation = engine.reserve_delivery(
                    user_id,
                    hub_agent_id,
                    kind="morning",
                    delivery_key=key,
                    finding_ids=[finding["finding_id"] for finding in findings],
                    standalone_fingerprint=key,
                    now=now,
                )
                if reservation:
                    return candidate, reservation, True
                findings = findings[:-1]
        except Exception:
            logger.warning("Unable to add proactive findings to morning brief", exc_info=True)
        try:
            reservation = engine.reserve_delivery(
                user_id,
                hub_agent_id,
                kind="morning",
                delivery_key=key,
                standalone_fingerprint=key,
                now=now,
            )
        except Exception:
            logger.warning("Unable to reserve morning brief delivery", exc_info=True)
            reservation = None
        return base, reservation, False

    def _settle_morning_card(
        self,
        user_id: int,
        hub_agent_id: str,
        reservation: str,
        *,
        sent: bool,
        base_fingerprint: str | None = None,
    ) -> None:
        if self.proactive_engine is not None:
            try:
                self.proactive_engine.repo.settle_delivery(
                    user_id, hub_agent_id, reservation, sent=sent, base_fingerprint=base_fingerprint
                )
            except Exception:
                logger.warning("Unable to reconcile morning brief delivery", exc_info=True)

    async def run_for_user_agent(
        self,
        *,
        user_id: int,
        agent_id: str,
        dry_run: bool = False,
        use_live_agent: bool = False,
        now_utc: datetime | None = None,
        include_suggested_in_dry_run: bool = False,
    ) -> BriefRunResult:
        """Generate (and optionally deliver) one daily brief strictly for `(user_id, agent_id)`."""
        now = now_utc or datetime.now(UTC)
        local_now = now.astimezone(_resolve_tz(self._timezone))
        biz_date = local_now.strftime("%Y-%m-%d")

        brief_repo = self._repos.user_brief_repo
        pref = brief_repo.get_preference(user_id, agent_id)

        if not dry_run and not self._pilot_delivery_allowed(user_id, agent_id):
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="pilot_disabled",
                delivered=False,
                dry_run=False,
                has_anomaly=False,
                delivery_channel=pref.delivery_channel,
                session_key="",
                brief_text="",
            )

        # P0-2: Always re-verify user active status and expert visibility before pulling data.
        user_row = self._repos.user_repo.get(user_id)
        if user_row is None or user_row.disabled:
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="user_disabled",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=pref.delivery_channel,
                session_key="",
                brief_text="",
                error="user account is disabled or missing",
            )

        agent_row = self._repos.agent_repo.get(agent_id)
        if agent_row is None or not agent_row.enabled:
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="agent_unavailable",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=pref.delivery_channel,
                session_key="",
                brief_text="",
                error="agent is disabled or missing",
            )

        if not expert_visible_to(
            self._repos,
            agent_row,
            user_id=user_id,
            is_admin=(str(user_row.role or "") == "admin"),
        ):
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="access_revoked",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=pref.delivery_channel,
                session_key="",
                brief_text="",
                error="user no longer has access to this expert",
            )

        selected_hub = self._selected_brief_hub(
            user_id,
            require_enabled=(
                not dry_run
                and self.pilot_config is not None
                and local_onboarding_enabled(self.pilot_config)
            ),
        )
        is_hub_run = selected_hub is not None and selected_hub.agent_id == agent_id
        personal_sources = hub_personal_feishu_sources(pref) if is_hub_run else []
        if is_hub_run:
            subscriptions = self._collect_hub_subscriptions(
                user_id=user_id, hub_agent_id=agent_id, pref=pref
            )
        else:
            subscriptions = brief_repo.list_subscriptions(
                user_id,
                agent_id,
                status="subscribed",
                limit=_MAX_SUBSCRIPTIONS_PER_BRIEF,
            )
            enabled_hub = self._user_enabled_brief_hub(user_id)
            if enabled_hub is not None and enabled_hub.agent_id != agent_id:
                collected_ids = {
                    item.subscription_id
                    for item in self._collect_hub_subscriptions(
                        user_id=user_id,
                        hub_agent_id=enabled_hub.agent_id,
                        pref=enabled_hub,
                    )
                }
                overflow = [
                    item
                    for item in brief_repo.list_subscriptions(
                        user_id, agent_id, status="subscribed", limit=200
                    )
                    if item.subscription_id not in collected_ids
                ]
                subscriptions = overflow[:_MAX_SUBSCRIPTIONS_PER_BRIEF]
        if not subscriptions and dry_run and include_suggested_in_dry_run:
            subscriptions = brief_repo.list_subscriptions(
                user_id,
                agent_id,
                status="suggested",
                limit=_MAX_SUBSCRIPTIONS_PER_BRIEF,
            )
        if not subscriptions and not personal_sources:
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="no_subscriptions",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=pref.delivery_channel,
                session_key="",
                brief_text="",
            )

        session = self.resolve_target_session(
            user_id=user_id,
            agent_id=agent_id,
            delivery_channel=pref.delivery_channel,
        )
        # P0-R2: Support direct Feishu union_id (on_...) delivery when no verified Feishu DM
        # session row exists (legacy sessions missing sender_union_id or first-time shared users).
        direct_feishu: tuple[str, str, bool] | None = None
        if self._uses_onboarding_target(user_id):
            session = None
        if (
            session is None
            or (pref.delivery_channel == "auto" and session.channel_type != "feishu")
        ) and pref.delivery_channel in ("feishu", "auto"):
            direct_feishu = self._resolve_feishu_direct_target(
                user_id=user_id,
                agent_id=agent_id,
            )
            if direct_feishu is not None:
                session = None

        feishu_recipient = ""
        if not dry_run:
            if direct_feishu is not None:
                _direct_cid, _direct_uid, held_locally = direct_feishu
                if not held_locally:
                    return BriefRunResult(
                        user_id=user_id,
                        agent_id=agent_id,
                        biz_date=biz_date,
                        status="channel_not_held_locally",
                        delivered=False,
                        dry_run=False,
                        has_anomaly=False,
                        delivery_channel="feishu",
                        session_key=f"{agent_id}:feishu:{_direct_uid}:dm",
                        brief_text="",
                    )
            elif session is None:
                if pref.delivery_channel == "feishu":
                    self._audit_best_effort(
                        action="brief.feishu_blocked",
                        target=f"{user_id}:{agent_id}",
                        payload="no verified personal Feishu DM session or union_id channel for user",
                    )
                return BriefRunResult(
                    user_id=user_id,
                    agent_id=agent_id,
                    biz_date=biz_date,
                    status="no_session",
                    delivered=False,
                    dry_run=False,
                    has_anomaly=False,
                    delivery_channel=pref.delivery_channel,
                    session_key="",
                    brief_text="",
                    error="no verified personal delivery session for this user and expert",
                )
            else:
                # P0-1 defense-in-depth verification before any LLM work or push.
                if session.channel_type == "feishu":
                    feishu_recipient = self._verified_feishu_session_recipient(session, user_id)
                    if not feishu_recipient:
                        self._audit_best_effort(
                            action="brief.feishu_blocked",
                            target=f"{user_id}:{agent_id}",
                            payload=f"unverified feishu session={session.session_key}",
                        )
                        return BriefRunResult(
                            user_id=user_id,
                            agent_id=agent_id,
                            biz_date=biz_date,
                            status="feishu_identity_unverified",
                            delivered=False,
                            dry_run=False,
                            has_anomaly=False,
                            delivery_channel="feishu",
                            session_key=session.session_key,
                            brief_text="",
                            error="refused unverified Feishu target session",
                        )
                elif session.user_id != user_id:
                    raise PermissionError(
                        f"refusing cross-user brief delivery: session owner {session.user_id} != {user_id}"
                    )

                # P0-3: On multi-node deployments, skip if this node does not hold the IM channel lease.
                if not self._node_holds_session_channel(session):
                    return BriefRunResult(
                        user_id=user_id,
                        agent_id=agent_id,
                        biz_date=biz_date,
                        status="channel_not_held_locally",
                        delivered=False,
                        dry_run=False,
                        has_anomaly=False,
                        delivery_channel=session.channel_type,
                        session_key=session.session_key,
                        brief_text="",
                    )

        if direct_feishu is not None:
            resolved_channel = "feishu"
            resolved_session_key = f"{agent_id}:feishu:{direct_feishu[1]}:dm"
        else:
            resolved_channel = session.channel_type if session else pref.delivery_channel
            resolved_session_key = session.session_key if session else ""

        # P0-3: Atomically claim `running` slot BEFORE calling LLM to prevent double-run races.
        push_id: str | None = None
        if not dry_run:
            push_id = brief_repo.claim_push_slot(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                lease_seconds=_PUSH_LEASE_SECONDS,
            )
            if push_id is None:
                existing_log = brief_repo.get_push_log(user_id, agent_id, biz_date)
                return BriefRunResult(
                    user_id=user_id,
                    agent_id=agent_id,
                    biz_date=biz_date,
                    status="already_pushed",
                    delivered=False,
                    dry_run=False,
                    has_anomaly=False,
                    delivery_channel=existing_log.delivery_channel
                    if existing_log
                    else resolved_channel,
                    session_key=existing_log.session_key if existing_log else resolved_session_key,
                    brief_text=existing_log.summary_preview if existing_log else "",
                )

        items_payload = [
            {
                "subscription_id": s.subscription_id,
                "template_key": s.template_key,
                "template_title": s.template_title,
                "canonical_prompt": s.canonical_prompt,
                "tool_blueprint": s.tool_blueprint,
                "hit_count": s.hit_count,
                "status": s.status,
            }
            for s in subscriptions
        ]
        if personal_sources:
            _pf_labels = {
                "calendar": "个人飞书 · 今日日程",
                "meetings": "个人飞书 · 会议待办",
                "messages": "个人飞书 · 重要消息",
                "tasks": "个人飞书 · 即将到期任务",
            }
            for src in personal_sources:
                items_payload.append(
                    {
                        "subscription_id": f"personal_feishu:{src}",
                        "template_key": f"personal_feishu:{src}",
                        "template_title": _pf_labels.get(src, f"个人飞书 · {src}"),
                        "canonical_prompt": "",
                        "tool_blueprint": [],
                        "hit_count": 0,
                        "status": "personal_feishu",
                    }
                )

        agent_name = clean_expert_display_name(str(agent_row.name)) if agent_row.name else agent_id
        locale = locale_from_user_row(user_row)
        # Generate brief content under the user's own identity (or preview mode).
        try:
            rendered_source_ids = [agent_id]
            if is_hub_run:
                (
                    brief_text,
                    has_anomaly,
                    presentation,
                    rendered_source_ids,
                ) = await self._generate_hub_brief(
                    user_id=user_id,
                    hub_agent_id=agent_id,
                    hub_name=agent_name,
                    hub_pref=pref,
                    subscriptions=subscriptions,
                    personal_sources=personal_sources,
                    now_utc=now,
                    biz_date=biz_date,
                    use_live_agent=use_live_agent,
                    session=session,
                    locale=locale,
                    want_presentation=dry_run or resolved_channel == "feishu",
                )
            else:
                brief_text, has_anomaly = await self._generate_source_brief(
                    user_id=user_id,
                    agent_id=agent_id,
                    agent_name=agent_name,
                    pref=pref,
                    subscriptions=subscriptions,
                    biz_date=biz_date,
                    use_live_agent=use_live_agent,
                    session=session,
                )
                presentation = (
                    present_brief(
                        brief_text,
                        expert_name=agent_name,
                        has_anomaly=has_anomaly,
                        timezone_name=self._timezone,
                        preference=_brief_preference_note(pref, locale),
                        locale=locale,
                    )
                    if dry_run or resolved_channel == "feishu"
                    else None
                )
        except Exception as exc:
            if push_id is not None:
                brief_repo.release_push_slot(push_id)
            logger.warning(
                "DailyBriefService: generation failed user=%s agent=%s: %s",
                user_id,
                agent_id,
                exc,
                exc_info=True,
            )
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="error",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                brief_text="",
                items=items_payload,
                error=str(exc),
            )

        if not self._brief_actor_allowed(user_id, agent_id):
            if push_id is not None:
                brief_repo.release_push_slot(push_id)
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="access_revoked",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                brief_text="",
                items=items_payload,
                error="user or expert became unavailable before delivery",
            )

        if is_hub_run and not brief_text.strip():
            if push_id is not None:
                brief_repo.release_push_slot(push_id)
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="no_subscriptions",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                brief_text="",
                items=items_payload,
                error="no remaining authorized hub sources before delivery",
            )

        preview = presentation if dry_run and brief_text else None
        if pref.only_on_anomaly and not has_anomaly:
            if push_id is not None:
                brief_repo.finalize_push_slot(
                    push_id=push_id,
                    status="skipped_no_anomaly",
                    delivery_channel=resolved_channel,
                    session_key=resolved_session_key,
                    summary_preview=brief_text[:240],
                )
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="skipped_no_anomaly",
                delivered=False,
                dry_run=dry_run,
                has_anomaly=False,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                brief_text=brief_text,
                items=items_payload,
                preview=preview,
            )

        if dry_run:
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="dry_run",
                delivered=False,
                dry_run=True,
                has_anomaly=has_anomaly,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                brief_text=brief_text,
                items=items_payload,
                preview=preview,
            )

        assert push_id is not None
        if self._gateway is None:
            brief_repo.release_push_slot(push_id)
            raise RuntimeError("gateway is required for non-dry-run brief delivery")

        def _rendered_sources_still_allowed() -> bool:
            if not self._pilot_delivery_allowed(user_id, agent_id) or not self._brief_actor_allowed(
                user_id, agent_id
            ):
                return False
            return all(
                self._brief_actor_allowed(user_id, source_id) for source_id in rendered_source_ids
            )

        reservation = None
        send_started = [False]
        receipt: dict[str, Any] | None = None
        includes_findings = False
        try:
            if not _rendered_sources_still_allowed():
                raise RuntimeError("hub source became unavailable before send")
            if direct_feishu is not None or feishu_recipient:
                assert presentation is not None
                if is_hub_run:
                    gate = self.proactive_morning_gate
                    observation_at = int(now.timestamp())
                    allow_findings = gate is None or await gate(user_id, agent_id, observation_at)
                    card, reservation, includes_findings = self._build_morning_card(
                        presentation,
                        user_id=user_id,
                        hub_agent_id=agent_id,
                        biz_date=biz_date,
                        has_anomaly=has_anomaly,
                        locale=locale,
                        now=observation_at,
                        allow_findings=allow_findings,
                    )
                    if self.proactive_engine is not None and reservation is None:
                        raise RuntimeError(
                            "proactive morning delivery could not reserve the shared ledger"
                        )
                else:
                    card = build_brief_card(
                        presentation, biz_date=biz_date, has_anomaly=has_anomaly, locale=locale
                    )
                card_push = FeishuCardPush(
                    receive_id=direct_feishu[1] if direct_feishu else feishu_recipient,
                    card=card,
                    fallback_text=render_brief_fallback(
                        presentation, biz_date=biz_date, has_anomaly=has_anomaly, locale=locale
                    ),
                )
                if direct_feishu is not None:
                    receipt = await send_feishu_card(
                        self._gateway.channel_manager,
                        direct_feishu[0],
                        card_push,
                        pre_send_check=_rendered_sources_still_allowed,
                        **({"send_started": send_started} if reservation else {}),
                    )
                else:
                    assert session is not None
                    receipt = await self._gateway.push_text_from_session(
                        agent_id,
                        session.session_key,
                        brief_text,
                        feishu_card=card_push,
                        pre_send_check=_rendered_sources_still_allowed,
                        **({"send_started": send_started} if reservation else {}),
                    )
            else:
                assert session is not None
                if is_hub_run:
                    await self._gateway.push_text_from_session(
                        agent_id,
                        session.session_key,
                        brief_text,
                        pre_send_check=_rendered_sources_still_allowed,
                    )
                else:
                    await self._gateway.push_text_from_session(
                        agent_id, session.session_key, brief_text
                    )
        except (Exception, asyncio.CancelledError) as exc:
            if reservation and not send_started[0]:
                self._settle_morning_card(user_id, agent_id, reservation, sent=False)
            brief_repo.release_push_slot(push_id)
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.warning(
                "DailyBriefService: delivery failed user=%s agent=%s session=%s: %s",
                user_id,
                agent_id,
                resolved_session_key,
                exc,
                exc_info=True,
            )
            return BriefRunResult(
                user_id=user_id,
                agent_id=agent_id,
                biz_date=biz_date,
                status="error",
                delivered=False,
                dry_run=False,
                has_anomaly=has_anomaly,
                delivery_channel=resolved_channel,
                session_key=resolved_session_key,
                brief_text=brief_text,
                items=items_payload,
                error=str(exc),
            )

        if reservation:
            # The text fallback contains only the base brief.
            self._settle_morning_card(
                user_id,
                agent_id,
                reservation,
                sent=True,
                base_fingerprint=f"morning:{biz_date}"
                if includes_findings and not interactive_card_accepted(receipt)
                else None,
            )

        # P1-2 & P1-R1: Persist delivered brief into target thread history ONLY when owned by user_id.
        if session is not None:
            await self._persist_brief_to_session_history(
                user_id=user_id,
                agent_id=agent_id,
                session=session,
                push_id=push_id,
                brief_text=brief_text,
                biz_date=biz_date,
            )

        brief_repo.finalize_push_slot(
            push_id=push_id,
            status="pushed",
            delivery_channel=resolved_channel,
            session_key=resolved_session_key,
            summary_preview=brief_text[:240],
        )
        marked: dict[str, list[str]] = {}
        for sub in subscriptions:
            marked.setdefault(sub.agent_id, []).append(sub.subscription_id)
        for source_agent_id, subscription_ids in marked.items():
            brief_repo.mark_subscriptions_pushed(
                user_id=user_id,
                agent_id=source_agent_id,
                subscription_ids=subscription_ids,
            )
        return BriefRunResult(
            user_id=user_id,
            agent_id=agent_id,
            biz_date=biz_date,
            status="pushed",
            delivered=True,
            dry_run=False,
            has_anomaly=has_anomaly,
            delivery_channel=resolved_channel,
            session_key=resolved_session_key,
            brief_text=brief_text,
            items=items_payload,
        )

    async def _generate_source_brief(
        self,
        *,
        user_id: int,
        agent_id: str,
        agent_name: str,
        pref: UserExpertPreferenceRow,
        subscriptions: list[UserBriefSubscriptionRow],
        biz_date: str,
        use_live_agent: bool,
        session: SessionRow | None,
    ) -> tuple[str, bool]:
        prompt = build_daily_brief_prompt(
            biz_date=biz_date,
            timezone_name=self._timezone,
            pref=pref,
            subscriptions=subscriptions,
        )
        if self._brief_generator is not None:
            raw_text = await self._brief_generator(user_id, agent_id, prompt, subscriptions, pref)
            has_anomaly, brief_text = detect_anomaly_status(raw_text)
            return brief_text, has_anomaly
        if use_live_agent and self._agent_manager is not None:
            raw_text = await self._run_live_agent_as_user(
                user_id=user_id,
                agent_id=agent_id,
                prompt=prompt,
                session=session,
            )
            has_anomaly, brief_text = detect_anomaly_status(raw_text)
            return brief_text, has_anomaly
        latest_digests: dict[str, UserQueryDigestRow] = {}
        for sub in subscriptions:
            digest = self._repos.user_brief_repo.latest_digest_for_template(
                user_id, agent_id, sub.template_key
            )
            if digest is not None:
                latest_digests[sub.template_key] = digest
        return render_preview_brief(
            biz_date=biz_date,
            timezone_name=self._timezone,
            agent_name=agent_name,
            pref=pref,
            subscriptions=subscriptions,
            latest_digests=latest_digests,
        )

    async def _generate_hub_brief(
        self,
        *,
        user_id: int,
        hub_agent_id: str,
        hub_name: str,
        hub_pref: UserExpertPreferenceRow,
        subscriptions: list[UserBriefSubscriptionRow],
        personal_sources: list[str],
        now_utc: datetime,
        biz_date: str,
        use_live_agent: bool,
        session: SessionRow | None,
        locale: Locale,
        want_presentation: bool,
    ) -> tuple[str, bool, BriefPresentation | None, list[str]]:
        grouped: dict[str, list[UserBriefSubscriptionRow]] = {}
        for sub in subscriptions:
            grouped.setdefault(sub.agent_id, []).append(sub)
        anomaly_metrics: list[BriefMetric] = []
        stable_metrics: list[BriefMetric] = []
        notes: list[str] = []
        text_parts: list[str] = []
        rendered_source_ids: list[str] = []
        has_anomaly = False
        completed: list[tuple[str, str, str, bool, BriefPresentation | None]] = []
        for source_id, source_subs in grouped.items():
            if not self._brief_actor_allowed(user_id, source_id):
                continue
            source_name = source_id
            try:
                source_row = self._repos.agent_repo.get(source_id)
                source_name = (
                    clean_expert_display_name(str(source_row.name))
                    if source_row and source_row.name
                    else source_id
                )
                source_pref = self._repos.user_brief_repo.get_preference(user_id, source_id)
                brief_text, source_anomaly = await asyncio.wait_for(
                    self._generate_source_brief(
                        user_id=user_id,
                        agent_id=source_id,
                        agent_name=source_name,
                        pref=source_pref,
                        subscriptions=source_subs,
                        biz_date=biz_date,
                        use_live_agent=use_live_agent,
                        session=session if source_id == hub_agent_id else None,
                    ),
                    timeout=self._per_source_timeout_seconds,
                )
                presented = present_brief(
                    brief_text,
                    expert_name=source_name,
                    has_anomaly=source_anomaly,
                    timezone_name=self._timezone,
                    locale=locale,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "DailyBriefService: hub source failed user=%s hub=%s source=%s: %s",
                    user_id,
                    hub_agent_id,
                    source_id,
                    exc,
                )
                completed.append((source_id, source_name, "来源暂不可用", True, None))
                continue
            completed.append((source_id, source_name, brief_text, source_anomaly, presented))
        for source_id, source_name, brief_text, source_anomaly, source_presented in completed:
            if not self._brief_actor_allowed(user_id, source_id):
                continue
            rendered_source_ids.append(source_id)
            if source_presented is None:
                has_anomaly = True
                anomaly_metrics.append(
                    BriefMetric(title=tr("briefs.sourceUnavailable", locale), source=source_name)
                )
                notes.append(
                    brief_watermark(
                        [tr("briefs.sourceUnavailable", locale)], source=source_name, locale=locale
                    )
                )
                text_parts.append(f"## {source_name}\n来源暂不可用")
                continue
            has_anomaly = has_anomaly or source_anomaly
            text_parts.append(f"## {source_name}\n{brief_text}")
            for section in source_presented.sections:
                bucket = anomaly_metrics if section.kind == "anomaly" else stable_metrics
                bucket.extend(
                    BriefMetric(title=metric.title, lines=metric.lines, source=source_name)
                    for metric in section.metrics
                )
            notes.extend(source_presented.notes)

        if personal_sources and self._brief_actor_allowed(user_id, hub_agent_id):
            collector = self._personal_feishu_collector or PersonalFeishuCollector(
                repos=self._repos
            )
            connector_id = (
                str(hub_pref.preferences.get("personal_feishu_connector_id") or "").strip() or None
            )
            try:
                digest = await collector.collect(
                    user_id=user_id,
                    sources=personal_sources,
                    now_utc=now_utc,
                    timezone_name=self._timezone,
                    connector_instance_id=connector_id,
                )
                pf_metrics, pf_markdown, pf_notes = personal_feishu_to_brief_metrics(digest)
                stable_metrics.extend(pf_metrics)
                if pf_markdown:
                    text_parts.append(pf_markdown)
                notes.extend(pf_notes)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "DailyBriefService: personal Feishu aggregation degraded user=%s hub=%s: %s",
                    user_id,
                    hub_agent_id,
                    exc,
                )
                degraded = "飞书个人授权未完成或已过期，请重新扫码授权"
                stable_metrics.append(BriefMetric(title="个人飞书 · 授权提醒", lines=[degraded]))
                text_parts.append(f"## 个人飞书全场景\n{degraded}")

        brief_text = "\n\n".join(text_parts)
        presentation = None
        if want_presentation:
            sections: list[BriefSection] = []
            if anomaly_metrics:
                sections.append(BriefSection("anomaly", anomaly_metrics))
            if stable_metrics:
                sections.append(BriefSection("stable", stable_metrics))
            presentation = BriefPresentation(
                expert_name=hub_name,
                preference=_brief_preference_note(hub_pref, locale),
                sections=sections,
                notes=notes,
                aggregate=True,
            )
        return brief_text, has_anomaly, presentation, rendered_source_ids

    async def run_due_briefs(
        self,
        *,
        now_utc: datetime | None = None,
        use_live_agent: bool = True,
    ) -> list[BriefRunResult]:
        """Scan enabled `(user_id, agent_id)` brief preferences and dispatch due briefs."""
        now = now_utc or datetime.now(UTC)
        prefs = self._repos.user_brief_repo.list_enabled_brief_preferences()
        results: list[BriefRunResult] = []
        hub_by_user: dict[int, UserExpertPreferenceRow | None] = {}
        for pref in prefs:
            if not self._pilot_delivery_allowed(pref.user_id, pref.agent_id):
                continue
            if pref.user_id not in hub_by_user:
                hub_by_user[pref.user_id] = self._user_enabled_brief_hub(pref.user_id)
            hub = hub_by_user[pref.user_id]
            if preference_is_brief_hub(pref):
                if hub is None or hub.agent_id != pref.agent_id:
                    continue
            elif hub is not None and self._hub_includes_agent(hub, pref.user_id, pref.agent_id):
                continue
            due, biz_date, _reason = is_brief_due(
                pref,
                now_utc=now,
                timezone_name=self._timezone,
            )
            if not due:
                continue
            try:
                res = await self.run_for_user_agent(
                    user_id=pref.user_id,
                    agent_id=pref.agent_id,
                    dry_run=False,
                    use_live_agent=use_live_agent,
                    now_utc=now,
                )
            except Exception as exc:
                logger.warning(
                    "DailyBriefService: isolated error for user=%s agent=%s: %s",
                    pref.user_id,
                    pref.agent_id,
                    exc,
                    exc_info=True,
                )
                res = BriefRunResult(
                    user_id=pref.user_id,
                    agent_id=pref.agent_id,
                    biz_date=biz_date,
                    status="error",
                    delivered=False,
                    dry_run=False,
                    has_anomaly=False,
                    delivery_channel=pref.delivery_channel,
                    session_key="",
                    brief_text="",
                    error=str(exc),
                )
            results.append(res)
        return results

    async def _persist_brief_to_session_history(
        self,
        *,
        user_id: int,
        agent_id: str,
        session: SessionRow,
        push_id: str,
        brief_text: str,
        biz_date: str,
    ) -> None:
        """Append the delivered brief to target thread checkpointer & projection best-effort.

        P1-R1: Strictly verifies ``session.user_id == user_id`` AND ``thread_row.user_id == user_id``
        so a shared expert non-owner's private brief is never written into the expert owner's thread.
        """
        if session.user_id != user_id:
            return
        thread_row = self._repos.thread_repo.get(session.thread_id)
        if thread_row is None or thread_row.user_id != user_id:
            return
        ai_msg = AIMessage(
            content=brief_text,
            id=f"brief:{push_id}:assistant",
            additional_kwargs={"octop_daily_brief": True, "biz_date": biz_date},
        )
        projected = message_inputs([ai_msg], dedupe_missing_ids=True)
        if self._agent_manager is not None:
            try:
                harness = self._agent_manager.get_agent(agent_id)
                appended = await harness.aappend_messages(session.thread_id, [ai_msg])
                projected = message_inputs(appended, dedupe_missing_ids=True)
            except Exception:
                logger.debug(
                    "DailyBriefService: failed to append brief to harness checkpointer thread=%s",
                    session.thread_id,
                    exc_info=True,
                )
        try:
            self._repos.thread_message_repo.append_if_ready(session.thread_id, projected)
        except Exception:
            logger.debug(
                "DailyBriefService: failed to project brief message thread=%s",
                session.thread_id,
                exc_info=True,
            )
        if self._gateway is not None and hasattr(self._gateway, "thread_registry"):
            try:
                self._gateway.thread_registry.set_title_if_null(
                    session.thread_id,
                    f"每日早报 · {biz_date}",
                )
            except Exception:
                logger.debug(
                    "DailyBriefService: failed to title brief thread=%s",
                    session.thread_id,
                    exc_info=True,
                )

    def _audit_best_effort(self, *, action: str, target: str, payload: str) -> None:
        try:
            self._repos.audit_repo.write(
                actor=ACTOR_SYSTEM,
                action=action,
                target=target,
                payload=payload[:500],
            )
        except Exception:
            logger.debug("DailyBriefService: audit write failed action=%s", action, exc_info=True)

    async def _run_live_agent_as_user(
        self,
        *,
        user_id: int,
        agent_id: str,
        prompt: str,
        session: SessionRow | None,
    ) -> str:
        """Execute the agent read-only strictly under `user_id` identity, MCP, and KB permissions."""
        assert self._agent_manager is not None
        from octop.infra.agents.teams import is_team_agent  # noqa: PLC0415
        from octop.infra.connectors.gateway.adapters.agently_cli import write_scope  # noqa: PLC0415
        from octop.infra.knowledge.meeting_scope import scoped_meeting_bases  # noqa: PLC0415

        servers: list[str] = []
        if not is_team_agent(self._agent_manager.get_row(agent_id)):
            extra_defaults = self._agent_manager.default_mcp_servers(agent_id)
            servers = (
                self._agent_manager.merge_turn_mcp_servers(
                    user_id,
                    None,
                    apply_defaults=True,
                    extra_defaults=extra_defaults,
                )
                or []
            )
            if servers:
                failed = await self._agent_manager.prepare_chat_mcp(
                    agent_id,
                    servers,
                    connector_user_id=user_id,
                )
                if failed:
                    raise RuntimeError(f"mcp load failed: {', '.join(failed)}")

        channel_type = session.channel_type if session else "dashboard"
        locale = resolve_user_locale(
            user_repo=self._repos.user_repo,
            user_id=user_id,
            channel_type=channel_type,
        )
        ephemeral_thread_id = f"brief_{new_ulid()}"
        request = build_harness_request(
            thread_id=ephemeral_thread_id,
            user_id=user_id,
            agent_id=agent_id,
            session_key=session.session_key if session else None,
            source=channel_type,
            text=prompt,
        )
        if servers:
            request["mcp_servers"] = servers
        # Do not pollute user's long-term memory with synthetic brief prompts, and stamp locale.
        configurable = request.setdefault("configurable", {})
        configurable["octop_memory_capture_exclude"] = True
        configurable["locale"] = locale

        # Align with CronDeliveryService: attach knowledge bases visible to this user.
        user_row = self._repos.user_repo.get(user_id)
        is_admin = str(getattr(user_row, "role", "") or "") == "admin"
        bases = (
            self._repos.knowledge_repo.list_all()
            if is_admin
            else self._repos.knowledge_repo.list_visible(user_id)
        )
        bases = scoped_meeting_bases(self._repos, bases, user_id)
        stamp_turn_knowledge_config(
            request,
            visible_bases=bases,
            explicit_ids=None,
            owner_user_id=user_id,
            extra_ids=self._agent_manager.default_knowledge_base_ids(agent_id),
            is_admin=is_admin,
            locale=locale,
        )

        parts: list[str] = []
        final = ""
        in_tool_turn = False
        with write_scope(allowed=False):
            chunks = cast(
                AsyncGenerator[Any, None],
                actor_stream(self._agent_manager.stream(agent_id, request), user_id),
            )
            async with aclosing(chunks):
                async for chunk in chunks:
                    kind = chunk.get("type")
                    if kind == "hitl_required":
                        raise RuntimeError("daily brief run requires user interaction")
                    if kind == "error":
                        raise RuntimeError("daily brief run failed before the final answer")
                    if kind in ("tool_call_chunk", "tool_start", "tool_result", "tool_end"):
                        parts.clear()
                        final = ""
                        in_tool_turn = kind in ("tool_call_chunk", "tool_start")
                    elif (
                        kind in ("token", "delta")
                        and not in_tool_turn
                        and chunk.get("team_final") is not False
                    ):
                        parts.append(str(chunk.get("content") or chunk.get("text") or ""))
                    elif kind in ("state_snapshot", "state_update", "done"):
                        data = chunk.get("data")
                        messages = (data if isinstance(data, dict) else chunk).get("messages")
                        if not isinstance(messages, list):
                            continue
                        for message in reversed(messages):
                            value = (
                                message.get("data", message)
                                if isinstance(message, dict)
                                else message
                            )
                            role = message_role(message)
                            if role not in ("assistant", "ai", "tool", "human", "user"):
                                role = message_role(value)
                            if role not in ("assistant", "ai", "tool", "human", "user"):
                                continue
                            parts.clear()
                            final = ""
                            if role in ("assistant", "ai"):
                                calls = (
                                    value.get("tool_calls") or value.get("invalid_tool_calls")
                                    if isinstance(value, dict)
                                    else getattr(value, "tool_calls", None)
                                    or getattr(value, "invalid_tool_calls", None)
                                )
                                in_tool_turn = bool(calls)
                                metadata = (
                                    value.get("additional_kwargs")
                                    if isinstance(value, dict)
                                    else getattr(value, "additional_kwargs", None)
                                )
                                if not in_tool_turn and (
                                    not isinstance(metadata, dict)
                                    or metadata.get("team_final") is not False
                                ):
                                    final = message_content(value)
                            else:
                                in_tool_turn = False
                            break
        outbound = strip_thinking(final or "".join(parts))
        if (
            in_tool_turn
            or not clean_generated_brief(outbound)
            or is_model_retry_failure_text(outbound)
        ):
            raise RuntimeError("daily brief run produced no final answer")
        return outbound

    def suggestion_day_bounds(self, now_utc: datetime | None = None) -> tuple[datetime, int, int]:
        """Return Shanghai-local now plus [start, end) unix bounds for the daytime window."""
        now = now_utc or datetime.now(UTC)
        local_now = now.astimezone(_resolve_tz("Asia/Shanghai"))
        start = local_now.replace(hour=SUGGESTION_DAY_START_HOUR, minute=0, second=0, microsecond=0)
        return (
            local_now,
            int(start.timestamp()),
            int(
                local_now.replace(
                    hour=SUGGESTION_DAY_END_HOUR, minute=0, second=0, microsecond=0
                ).timestamp()
            ),
        )

    def is_suggestion_daytime(self, now_utc: datetime | None = None) -> bool:
        local_now, start_ts, end_ts = self.suggestion_day_bounds(now_utc)
        now_ts = int(local_now.timestamp())
        return start_ts <= now_ts < end_ts

    async def push_suggestion_cards(self, *, now_utc: datetime | None = None) -> int:
        """Send at most one daytime Feishu suggestion card per user for pending items."""
        if not self.is_suggestion_daytime(now_utc):
            return 0
        local_now, day_start_ts, _end_ts = self.suggestion_day_bounds(now_utc)
        sent = 0
        seen_users: set[int] = set()
        for sub in self._repos.user_brief_repo.list_pending_suggestion_cards():
            if sub.user_id in seen_users or not self._pilot_delivery_allowed(sub.user_id):
                continue
            if self._repos.user_brief_repo.user_sent_suggestion_card_since(
                sub.user_id, day_start_ts
            ):
                seen_users.add(sub.user_id)
                continue
            if (
                self._repos.user_brief_repo.count_subscriptions(
                    sub.user_id, sub.agent_id, status="subscribed"
                )
                >= MAX_SUBSCRIBED_PER_EXPERT
            ):
                continue
            if not self._brief_actor_allowed(sub.user_id, sub.agent_id):
                continue
            agent_row = self._repos.agent_repo.get(sub.agent_id)
            if agent_row is None:
                continue
            target = self._resolve_suggestion_feishu_target(
                user_id=sub.user_id, agent_id=sub.agent_id
            )
            if target is None:
                continue
            channel_id, union_id, held_locally = target
            if not held_locally:
                continue
            claimed_at = self._repos.user_brief_repo.claim_suggestion_card_send(
                subscription_id=sub.subscription_id,
                user_id=sub.user_id,
                day_start_ts=day_start_ts,
                claimed_at=int(local_now.timestamp()),
            )
            if claimed_at is None:
                if self._repos.user_brief_repo.user_sent_suggestion_card_since(
                    sub.user_id, day_start_ts
                ):
                    seen_users.add(sub.user_id)
                continue
            manager = (
                getattr(self._gateway, "_channel_manager", None)
                if self._gateway is not None
                else None
            )
            schedule_pref = self._repos.user_brief_repo.get_preference(sub.user_id, sub.agent_id)
            hub = self._user_enabled_brief_hub(sub.user_id)
            hub_mode = hub is not None and self._hub_would_accept_subscription(
                hub_pref=hub, user_id=sub.user_id, subscription=sub
            )
            if hub_mode and hub is not None:
                schedule_pref = hub
            card = build_suggestion_card(
                expert_name=agent_row.name,
                template_title=sub.template_title,
                hit_count=sub.hit_count,
                subscription_id=sub.subscription_id,
                user_id=sub.user_id,
                agent_id=sub.agent_id,
                push_time=schedule_pref.push_time,
                weekdays_only=schedule_pref.weekdays_only,
                hub_mode=hub_mode,
            )
            biz_date = local_now.date().isoformat()
            delivery_key = f"brief_sug:{sub.subscription_id}:{biz_date}"

            adapter_before = manager.get_channel(channel_id) if manager is not None else None

            def _lease_still_held(
                cid: str = channel_id,
                adapter: Any = adapter_before,
                mgr: Any = manager,
                uid: int = sub.user_id,
            ) -> bool:
                current = mgr.get_channel(cid) if mgr is not None else None
                return (
                    current is adapter
                    and self._channel_held_locally(cid)
                    and self._pilot_delivery_allowed(uid)
                )

            send_started = [False]
            try:
                result = await send_feishu_card(
                    manager,
                    channel_id,
                    FeishuCardPush(
                        receive_id=union_id,
                        card=card,
                        fallback_text=suggestion_fallback_text(
                            expert_name=agent_row.name,
                            template_title=sub.template_title,
                            hit_count=sub.hit_count,
                        ),
                        allow_text_fallback=False,
                        delivery_key=delivery_key,
                    ),
                    pre_send_check=_lease_still_held,
                    send_started=send_started,
                )
            except asyncio.CancelledError:
                if not send_started[0]:
                    self._repos.user_brief_repo.release_suggestion_card_claim(
                        subscription_id=sub.subscription_id,
                        claimed_at=claimed_at,
                    )
                raise
            except Exception as exc:
                if self._suggestion_send_definitely_unsent(exc):
                    self._repos.user_brief_repo.release_suggestion_card_claim(
                        subscription_id=sub.subscription_id,
                        claimed_at=claimed_at,
                    )
                    logger.exception(
                        "brief suggestion card rejected user=%s agent=%s sub=%s",
                        sub.user_id,
                        sub.agent_id,
                        sub.subscription_id,
                    )
                else:
                    logger.warning(
                        "brief suggestion card receipt uncertain; keeping daily claim "
                        "user=%s agent=%s sub=%s err=%s",
                        sub.user_id,
                        sub.agent_id,
                        sub.subscription_id,
                        exc,
                    )
                continue
            if not interactive_card_accepted(result):
                code = result.get("code") if isinstance(result, dict) else None
                if type(code) is int and code != 0:
                    self._repos.user_brief_repo.release_suggestion_card_claim(
                        subscription_id=sub.subscription_id,
                        claimed_at=claimed_at,
                    )
                logger.warning(
                    "brief suggestion card was not accepted as interactive "
                    "user=%s agent=%s sub=%s result=%s",
                    sub.user_id,
                    sub.agent_id,
                    sub.subscription_id,
                    result,
                )
                continue
            seen_users.add(sub.user_id)
            sent += 1
        return sent

    def _suggestion_send_definitely_unsent(self, exc: BaseException) -> bool:
        text = str(exc)
        return any(
            marker in text
            for marker in (
                "card rejected",
                "lease lost",
                "not available",
                "plain-text fallback rejected",
                "aborted before request",
            )
        )

    def _brief_actor_allowed(self, user_id: int, agent_id: str) -> bool:
        """Reuse the daily-brief account and expert visibility checks."""
        user_row = self._repos.user_repo.get(user_id)
        if user_row is None or user_row.disabled:
            return False
        agent_row = self._repos.agent_repo.get(agent_id)
        if agent_row is None or not agent_row.enabled:
            return False
        return expert_visible_to(
            self._repos,
            agent_row,
            user_id=user_id,
            is_admin=(str(user_row.role or "") == "admin"),
        )

    def _suggestion_result_payload(
        self,
        *,
        confirmed: bool,
        template_title: str,
        preference: UserExpertPreferenceRow | None = None,
        hub_pref: UserExpertPreferenceRow | None = None,
        source_agent_id: str = "",
    ) -> dict[str, Any]:
        schedule_pref = hub_pref if hub_pref is not None else preference
        push_time = schedule_pref.push_time if schedule_pref is not None else "08:30"
        weekdays_only = schedule_pref.weekdays_only if schedule_pref is not None else True
        brief_enabled = preference.daily_brief_enabled if preference is not None else True
        hub_mode = confirmed and hub_pref is not None
        expert_name = ""
        total_subscribed = 0
        next_push = ""
        if confirmed and source_agent_id:
            agent = self._repos.agent_repo.get(source_agent_id)
            expert_name = clean_expert_display_name(str(agent.name)) if agent and agent.name else ""
        if hub_mode and hub_pref is not None:
            total_subscribed = len(
                self._collect_hub_subscriptions(
                    user_id=hub_pref.user_id, hub_agent_id=hub_pref.agent_id, pref=hub_pref
                )
            )
            with suppress(ValueError):
                next_push = next_brief_schedule_label(
                    hub_pref, now_utc=datetime.now(UTC), timezone_name=self._timezone
                )
        schedule = suggestion_schedule_label(push_time=push_time, weekdays_only=weekdays_only)
        paused = "已订阅此主题（当前每日早报已暂停推送）"
        if hub_mode:
            toast = "订阅已生效"
        elif confirmed and not brief_enabled:
            toast = paused
        elif confirmed:
            toast = f"已加入每日早报，{schedule} 自动推送"
        else:
            toast = "已忽略该项建议"
        return {
            "toast": {
                "type": "success" if confirmed else "info",
                "content": toast,
            },
            "card": {
                "type": "raw",
                "data": build_suggestion_result_card(
                    confirmed=confirmed,
                    template_title=template_title,
                    push_time=push_time,
                    weekdays_only=weekdays_only,
                    brief_enabled=brief_enabled,
                    hub_mode=hub_mode,
                    expert_name=expert_name,
                    total_subscribed=total_subscribed,
                    next_push=next_push,
                ),
            },
        }

    def handle_feishu_card_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply a verified Feishu card click and return toast + in-place card update."""
        action = str(payload.get("action") or "")
        subscription_id = str(payload.get("subscription_id") or "").strip()
        operator_ids = {
            str(payload.get("operator_union_id") or "").strip(),
            str(payload.get("operator_open_id") or "").strip(),
        }
        operator_ids.discard("")
        invalid = {
            "toast": {"type": "error", "content": "无法处理该操作，请稍后重试"},
        }
        if action not in BRIEF_SUB_ACTIONS or not subscription_id or not operator_ids:
            return invalid
        repo = self._repos.user_brief_repo
        sub = repo.get_subscription_by_id(subscription_id)
        if sub is None:
            return {"toast": {"type": "error", "content": "未找到对应的早报建议"}}
        claimed_user = payload.get("user_id")
        claimed_agent = str(payload.get("agent_id") or "").strip()
        if claimed_user is not None:
            try:
                claimed_uid = int(claimed_user)
            except (TypeError, ValueError):
                return {"toast": {"type": "error", "content": "只能由本人操作这张卡片"}}
            if claimed_uid != sub.user_id:
                return {"toast": {"type": "error", "content": "只能由本人操作这张卡片"}}
        if claimed_agent and claimed_agent != sub.agent_id:
            return {"toast": {"type": "error", "content": "只能由本人操作这张卡片"}}
        verified = self._verified_feishu_ids_for_user(sub.user_id)
        if not (verified & operator_ids):
            return {"toast": {"type": "error", "content": "只能由本人操作这张卡片"}}
        if not self._brief_actor_allowed(sub.user_id, sub.agent_id):
            return {"toast": {"type": "error", "content": "无权限执行该操作"}}

        if sub.status == "dismissed":
            return self._suggestion_result_payload(
                confirmed=False, template_title=sub.template_title
            )
        hub_pref = self._hub_join_preference(
            user_id=sub.user_id,
            agent_id=sub.agent_id,
            subscription_id=sub.subscription_id if sub.status == "subscribed" else None,
        )
        if sub.status == "subscribed":
            preference = repo.get_preference(sub.user_id, sub.agent_id)
            payload = self._suggestion_result_payload(
                confirmed=True,
                source_agent_id=sub.agent_id,
                template_title=sub.template_title,
                preference=preference,
                hub_pref=hub_pref,
            )
            payload["toast"]["type"] = "info"
            if hub_pref is None and preference.daily_brief_enabled:
                payload["toast"]["content"] = "已加入每日早报"
            return payload
        if sub.status != "suggested":
            return invalid

        if action == BRIEF_SUB_DISMISS:
            updated = repo.transition_subscription_status(
                user_id=sub.user_id,
                agent_id=sub.agent_id,
                subscription_id=sub.subscription_id,
                from_status="suggested",
                to_status="dismissed",
            )
            if updated is None or updated.status not in {"subscribed", "dismissed"}:
                latest = repo.get_subscription_by_id(subscription_id)
                if latest is None or latest.status not in {"subscribed", "dismissed"}:
                    return invalid
                updated = latest
            if updated.status == "subscribed":
                preference = repo.get_preference(sub.user_id, sub.agent_id)
                replay_hub = self._hub_join_preference(
                    user_id=sub.user_id,
                    agent_id=sub.agent_id,
                    subscription_id=updated.subscription_id,
                )
                payload = self._suggestion_result_payload(
                    confirmed=True,
                    source_agent_id=sub.agent_id,
                    template_title=updated.template_title,
                    preference=preference,
                    hub_pref=replay_hub,
                )
                payload["toast"]["type"] = "info"
                if replay_hub is None and preference.daily_brief_enabled:
                    payload["toast"]["content"] = "已加入每日早报"
                return payload
            return {
                "toast": {"type": "success", "content": "已忽略，后续不再推荐此项"},
                "card": {
                    "type": "raw",
                    "data": build_suggestion_result_card(
                        confirmed=False, template_title=updated.template_title
                    ),
                },
            }

        covering_hub = self._user_enabled_brief_hub(sub.user_id)
        join_without_child = covering_hub is not None and self._hub_covers_agent(
            covering_hub, sub.agent_id
        )
        confirmed_row = repo.confirm_subscription_and_enable_brief(
            user_id=sub.user_id,
            agent_id=sub.agent_id,
            subscription_id=sub.subscription_id,
            enable_brief=not join_without_child,
        )
        if confirmed_row is None or confirmed_row[0].status not in {"subscribed", "dismissed"}:
            latest = repo.get_subscription_by_id(subscription_id)
            if latest is None or latest.status not in {"subscribed", "dismissed"}:
                return invalid
            if latest.status == "dismissed":
                return self._suggestion_result_payload(
                    confirmed=False, template_title=latest.template_title
                )
            preference = repo.get_preference(sub.user_id, sub.agent_id)
            payload = self._suggestion_result_payload(
                confirmed=True,
                source_agent_id=sub.agent_id,
                template_title=latest.template_title,
                preference=preference,
                hub_pref=self._hub_join_preference(
                    user_id=sub.user_id,
                    agent_id=sub.agent_id,
                    subscription_id=latest.subscription_id,
                ),
            )
            payload["toast"]["type"] = "info"
            if hub_pref is None and preference.daily_brief_enabled:
                payload["toast"]["content"] = "已加入每日早报"
            return payload
        updated, preference = confirmed_row
        if updated.status != "subscribed":
            return self._suggestion_result_payload(
                confirmed=False, template_title=updated.template_title
            )
        hub_pref = self._hub_join_preference(
            user_id=sub.user_id,
            agent_id=sub.agent_id,
            subscription_id=updated.subscription_id,
        )
        if join_without_child and hub_pref is None and not preference.daily_brief_enabled:
            repo.upsert_preference(
                user_id=sub.user_id,
                agent_id=sub.agent_id,
                daily_brief_enabled=True,
                delivery_channel="feishu",
            )
            preference = repo.get_preference(sub.user_id, sub.agent_id)
        return self._suggestion_result_payload(
            confirmed=True,
            source_agent_id=sub.agent_id,
            template_title=updated.template_title,
            preference=preference,
            hub_pref=hub_pref,
        )


def install_daily_brief_jobs(
    cron_manager: CronManager,
    *,
    brief_service: DailyBriefService,
) -> None:
    """Register periodic digest extraction and daily brief dispatch on CronManager."""
    cron_manager.unschedule_system_job(DAILY_BRIEF_TICK_JOB_ID)
    cron_manager.unschedule_system_job(BRIEF_EXTRACT_JOB_ID)

    async def _run_brief_tick() -> None:
        try:
            await brief_service.run_due_briefs(use_live_agent=True)
        except Exception:
            logger.exception("daily brief tick failed")

    async def _run_extract_tick() -> None:
        try:
            await asyncio.to_thread(brief_service.extract_due_digests)
        except Exception:
            logger.exception("incremental brief digest extraction failed")
        try:
            await brief_service.push_suggestion_cards()
        except Exception:
            logger.exception("brief suggestion card push failed")

    cron_manager.schedule_system_job(
        DAILY_BRIEF_TICK_JOB_ID,
        trigger="cron: * * * * *",
        func=_run_brief_tick,
    )
    cron_manager.schedule_system_job(
        BRIEF_EXTRACT_JOB_ID,
        trigger="interval: 600",
        func=_run_extract_tick,
    )
    logger.info(
        "Daily brief scheduler jobs registered (%s, %s)",
        DAILY_BRIEF_TICK_JOB_ID,
        BRIEF_EXTRACT_JOB_ID,
    )
