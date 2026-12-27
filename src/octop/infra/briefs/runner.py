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
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import InvalidToken
from langchain_core.messages import AIMessage

from octop.infra.briefs.extractor import UserBriefExtractor
from octop.infra.briefs.normalize import render_preference_context
from octop.infra.connectors.accounts.actor import actor_stream
from octop.infra.crypto.fernet import decrypt_json
from octop.infra.db.repos.audit import ACTOR_SYSTEM
from octop.infra.db.repos.user_briefs import (
    UserBriefSubscriptionRow,
    UserExpertPreferenceRow,
    UserQueryDigestRow,
)
from octop.infra.gateway.process import build_harness_request
from octop.infra.history.projection import message_inputs
from octop.infra.knowledge.default_open import stamp_turn_knowledge_config
from octop.infra.users.groups import expert_visible_to
from octop.infra.utils.llm_text import strip_thinking
from octop.infra.utils.locale import resolve_user_locale
from octop.infra.utils.ulid import new_ulid

if TYPE_CHECKING:
    from octop.infra.agents.manager import AgentManager
    from octop.infra.cron.manager import CronManager
    from octop.infra.db.repos.sessions import SessionRow
    from octop.infra.db.services import RepoBundle
    from octop.infra.gateway.gateway import Gateway

logger = logging.getLogger(__name__)

DAILY_BRIEF_TICK_JOB_ID = "octop_daily_brief_tick"
BRIEF_EXTRACT_JOB_ID = "octop_brief_digest_extract"

_ENTERPRISE_SECRET_PURPOSE = "enterprise_identity_fernet"
_MAX_SUBSCRIPTIONS_PER_BRIEF = 5
_DEFAULT_MAX_DELAY_MINUTES = 120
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


def _resolve_tz(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name or "Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Shanghai")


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
            "1. **一屏内精炼呈现**：控制在 3–5 条要点，总字数简洁清晰。",
            "2. **异常置顶**：数据断更、显著滞后、明显恶化或超标波动置顶标注【异常】；平稳项一句话带过。",
            "3. **保留 P0 `_time_meta` 口径与水位线声明**：每条指标必须用一句话注明统计期间、口径/业务周及最新数据水位线（若数据滞后或断更须明确提示，绝不把缺数当 0）。",
            "4. **结尾提示**：末尾固定附一句「直接回复本消息即可继续追问任意指标明细。」",
        ]
    )
    if pref.only_on_anomaly:
        lines.append(
            "5. **静默判定标记**：若所有订阅项均平稳且无数据断更/滞后异常，请在第一行输出 `[ALL_STABLE]`；若存在任一异常/滞后/显著波动，请在第一行输出 `[ANOMALY]`。"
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
    cleaned = (text or "").strip()
    match = _MARKER_RE.match(cleaned)
    if match:
        marker = match.group(1).upper()
        body = cleaned[match.end() :].strip()
        return (marker == "ANOMALY"), body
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

    for sub in subscriptions[:_MAX_SUBSCRIPTIONS_PER_BRIEF]:
        digest = latest_digests.get(sub.template_key)
        tools = list(
            dict.fromkeys(
                str(item.get("tool") or "") for item in sub.tool_blueprint[:4] if item.get("tool")
            )
        )[:3]
        tool_hint = f"（复用工具：`{'`, `'.join(tools)}`）" if tools else ""
        if digest and digest.answer_summary:
            snippet = digest.answer_summary
            is_anom = text_has_unnegated_anomaly(snippet)
        else:
            snippet = "待定时拉取最新实时数据并核验最新水位线。"
            is_anom = False

        watermark = f"口径与水位线：按 `{timezone_name}` `_time_meta` 最新数据日展示（预演基于最近一次沉淀摘要）"
        bullet = f"- {'【异常关注】' if is_anom else '【平稳追踪】'}**{sub.template_title}**{tool_hint}：{snippet} _{watermark}_"
        if is_anom:
            anomalies.append(bullet)
        else:
            normals.append(bullet)

    ordered = anomalies + normals
    header = f"### 每日专家早报（预演）· {agent_name} · {biz_date}（{timezone_name}）"
    pref_note = ""
    if pref.preferences:
        style = str(pref.preferences.get("style") or "").strip()
        gran = str(pref.preferences.get("preferred_granularity") or "").strip()
        parts = [p for p in [style, f"默认粒度：{gran}" if gran else ""] if p]
        if parts:
            pref_note = f"> 偏好已应用：{' ｜ '.join(parts)}"

    lines = [header]
    if pref_note:
        lines.append(pref_note)
    lines.append("")
    lines.extend(ordered)
    lines.extend(["", "直接回复本消息即可继续追问任意指标明细。"])
    return "\n".join(lines), bool(anomalies)


def _is_feishu_personal_dm(session: SessionRow) -> bool:
    """Strict gate ensuring a Feishu session is a personal DM, never a group/thread chat.

    Note: in Feishu, both p2p DMs and group chats carry ``chat_id="oc_..."``.
    Group chats are blocked via ``chat_type``/``channel_chat_type``/``meta["chat_type"]``
    and by rejecting group recipient handles (``channel_subject_id`` / ``to_handle``).
    """
    if session.channel_type != "feishu" or not session.channel_id:
        return False
    if session.chat_type != "dm":
        return False
    if (session.channel_chat_type or "").lower() in {"group", "topic_group"}:
        return False
    meta = session.channel_metadata or {}
    if str(meta.get("chat_type") or "").lower() in {"group", "topic_group"}:
        return False
    for handle in (
        session.channel_subject_id,
        meta.get("to_handle"),
    ):
        text = str(handle or "").strip()
        if text.startswith(("oc_", "omt_")):
            return False
    return True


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
    ) -> None:
        self._repos = repos
        self._gateway = gateway
        self._agent_manager = agent_manager
        self._timezone = timezone or "Asia/Shanghai"
        self._brief_generator = brief_generator

    def replace_repos(self, repos: RepoBundle) -> None:
        self._repos = repos

    @property
    def extractor(self) -> UserBriefExtractor:
        return UserBriefExtractor(self._repos.db, self._repos.user_brief_repo)

    def _verified_feishu_ids_for_user(self, user_id: int) -> set[str]:
        """Collect server-verified personal Feishu open_id/union_id bindings for ``user_id``."""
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

    def _feishu_session_verified_for_user(self, session: SessionRow, user_id: int) -> bool:
        if not _is_feishu_personal_dm(session):
            return False
        verified_ids = self._verified_feishu_ids_for_user(user_id)
        if not verified_ids:
            return False
        return bool(verified_ids & _session_feishu_personal_ids(session))

    def _channel_held_locally(self, channel_id: str) -> bool:
        if self._gateway is None or not channel_id:
            return False
        manager = getattr(self._gateway, "_channel_manager", None)
        if manager is None or not hasattr(manager, "get_channel"):
            return True
        return manager.get_channel(channel_id) is not None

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
        for row in feishu_channels:
            if self._channel_held_locally(row.channel_id):
                return (row.channel_id, union_id, True)
        return (feishu_channels[0].channel_id, union_id, False)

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
                        and _is_feishu_personal_dm(s)
                        and bool(verified_ids & _session_feishu_personal_ids(s))
                    ),
                    None,
                )

        if delivery_channel == "feishu":
            return feishu_session
        if delivery_channel == "web":
            return web_session
        return feishu_session or web_session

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

        subscriptions = brief_repo.list_subscriptions(
            user_id,
            agent_id,
            status="subscribed",
            limit=_MAX_SUBSCRIPTIONS_PER_BRIEF,
        )
        if not subscriptions and dry_run and include_suggested_in_dry_run:
            subscriptions = brief_repo.list_subscriptions(
                user_id,
                agent_id,
                status="suggested",
                limit=_MAX_SUBSCRIPTIONS_PER_BRIEF,
            )
        if not subscriptions:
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
                    if not self._feishu_session_verified_for_user(session, user_id):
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

        prompt = build_daily_brief_prompt(
            biz_date=biz_date,
            timezone_name=self._timezone,
            pref=pref,
            subscriptions=subscriptions,
        )

        # Generate brief content under the user's own identity (or preview mode).
        try:
            if self._brief_generator is not None:
                raw_text = await self._brief_generator(
                    user_id, agent_id, prompt, subscriptions, pref
                )
                has_anomaly, brief_text = detect_anomaly_status(raw_text)
            elif use_live_agent and self._agent_manager is not None:
                raw_text = await self._run_live_agent_as_user(
                    user_id=user_id,
                    agent_id=agent_id,
                    prompt=prompt,
                    session=session,
                )
                has_anomaly, brief_text = detect_anomaly_status(raw_text)
            else:
                agent_name = str(agent_row.name) if agent_row.name else agent_id
                latest_digests: dict[str, UserQueryDigestRow] = {}
                for sub in subscriptions:
                    d = brief_repo.latest_digest_for_template(user_id, agent_id, sub.template_key)
                    if d is not None:
                        latest_digests[sub.template_key] = d
                brief_text, has_anomaly = render_preview_brief(
                    biz_date=biz_date,
                    timezone_name=self._timezone,
                    agent_name=agent_name,
                    pref=pref,
                    subscriptions=subscriptions,
                    latest_digests=latest_digests,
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
            )

        assert push_id is not None
        if self._gateway is None:
            brief_repo.release_push_slot(push_id)
            raise RuntimeError("gateway is required for non-dry-run brief delivery")

        try:
            if direct_feishu is not None:
                direct_cid, direct_union_id, _ = direct_feishu
                await self._send_feishu_direct_union_id(
                    channel_id=direct_cid,
                    union_id=direct_union_id,
                    brief_text=brief_text,
                )
            else:
                assert session is not None
                await self._gateway.push_text_from_session(
                    agent_id, session.session_key, brief_text
                )
        except Exception as exc:
            brief_repo.release_push_slot(push_id)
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
        brief_repo.mark_subscriptions_pushed(
            user_id=user_id,
            agent_id=agent_id,
            subscription_ids=[s.subscription_id for s in subscriptions],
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
        for pref in prefs:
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

    async def _send_feishu_direct_union_id(
        self,
        *,
        channel_id: str,
        union_id: str,
        brief_text: str,
    ) -> None:
        """Deliver a personal brief directly to a verified Feishu ``union_id`` (`on_...`).

        Mirrors ``board_delivery.send_private_alert``: uses the live ``FeishuChannel``'s
        acknowledged ``_send_message(..., receive_id_type="union_id")`` and verifies
        ``code == 0`` so rejected pushes raise and release the ``running`` slot.
        """
        assert self._gateway is not None
        manager = getattr(self._gateway, "_channel_manager", None)
        channel = manager.get_channel(channel_id) if manager is not None else None
        if channel is None or getattr(channel, "channel_type", "") != "feishu":
            raise RuntimeError(f"feishu channel {channel_id!r} not available on this node")
        result = await channel._send_message(
            receive_id=union_id,
            receive_id_type="union_id",
            msg_type="text",
            content=json.dumps({"text": brief_text}, ensure_ascii=False),
        )
        if not isinstance(result, dict) or result.get("code") != 0:
            raise RuntimeError(f"feishu union_id push rejected: {result!r}")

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
        interaction_required = False
        with write_scope(allowed=False):
            async for chunk in actor_stream(self._agent_manager.stream(agent_id, request), user_id):
                kind = chunk.get("type")
                if kind in ("token", "delta"):
                    parts.append(str(chunk.get("content") or chunk.get("text") or ""))
                elif kind == "hitl_required":
                    interaction_required = True
        if interaction_required:
            raise RuntimeError("daily brief run requires user interaction")
        outbound = strip_thinking("".join(parts)).strip()
        if not outbound:
            raise RuntimeError("daily brief run produced empty output")
        return re.sub(r"^\s+", "", outbound)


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
            await asyncio.to_thread(brief_service.extractor.extract_incremental)
        except Exception:
            logger.exception("incremental brief digest extraction failed")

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
