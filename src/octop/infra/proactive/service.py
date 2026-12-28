"""ProactiveCareService — proactive care push service.

Procedural flow (bypasses the LangGraph ReAct loop):
1. Read the last N days of episodes from Memory.
2. Query push records and filter out already-pushed episodes.
3. Use EpisodePicker to select the Top-3 most care-worthy episodes.
4. Read the agent's SOUL.md and embed it into the LLM system prompt.
5. Call a lightweight LLM to generate a care message (<=200 chars).
6. Push to the current session via Gateway.push_text_from_session.
7. Write a dedup record to care_push_records after a successful push.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage, SystemMessage

from octop.i18n.loader import tr as i18n_tr
from octop.infra.briefs.personal_feishu import (
    PersonalFeishuCollector,
    PersonalFeishuDigest,
    hub_personal_feishu_sources,
)
from octop.infra.briefs.proactive_card import (
    ONBOARDING_CONFIRM,
    build_proactive_action_result_card,
    build_proactive_card,
)
from octop.infra.connectors.proactive_discovery import (
    ProactiveSource,
    SourceHealthReport,
    build_http_probe_runtime,
    discover_proactive_sources,
    enterprise_mcp_needs_reauthorization,
    run_first_day_health_check,
    source_still_authorized,
)
from octop.infra.connectors.service import ConnectorService
from octop.infra.gateway.feishu_delivery import (
    FeishuCardPush,
    FeishuCardRejected,
    is_feishu_personal_dm,
    send_feishu_card,
)
from octop.infra.gateway.process.usage_record import record_turn_usage, turn_usage_from_messages
from octop.infra.history.projection import _wire_text
from octop.infra.proactive.contracts import WEEKLY_SCENARIOS, DeliveryKind, ProactiveFinding
from octop.infra.proactive.engine import ProactiveEngine, ScanInput
from octop.infra.proactive.loops_weekly import LoopsWeeklyInputs
from octop.infra.proactive.memory_guard import trim_hot_context
from octop.infra.proactive.onboarding import (
    confirm_onboarding,
    pilot_delivery_allowed,
)
from octop.infra.proactive.open_loops import (
    LoopDelivery,
    LoopObservation,
    LoopState,
    OpenLoopTracker,
)
from octop.infra.proactive.picker import EpisodePicker
from octop.infra.proactive.radar_opportunities import SourceEvidence, WeeklyReviewRecord
from octop.infra.proactive.scan_sources import scan_inputs, usage_period
from octop.infra.utils.llm_text import ainvoke_text, ainvoke_text_with_message
from octop.infra.utils.locale import normalize_locale

if TYPE_CHECKING:
    from octop.infra.agents.manager import AgentManager
    from octop.infra.briefs.runner import DailyBriefService
    from octop.infra.connectors.enterprise_mcp_sync import EnterpriseMcpSync
    from octop.infra.db.repos._base import DbRow
    from octop.infra.db.repos.care_push import CarePushRepo
    from octop.infra.db.repos.sessions import SessionRow
    from octop.infra.db.repos.threads import ThreadRow
    from octop.infra.db.repos.user_briefs import UserExpertPreferenceRow
    from octop.infra.db.services import SharedServices
    from octop.infra.enterprise_resources.node import ResourceSync
    from octop.infra.gateway.gateway import Gateway

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_CARE_TEXT_LEN = 200  # max length of a care message (chars)
_DEFAULT_WINDOW_DAYS = 7  # default time window (days)
_FALLBACK_WINDOW_DAYS = 30  # fallback time window (days)


def _today_in_timezone(now: datetime, timezone_name: str, *, locale: str) -> str:
    """Format *now* as a calendar date in the configured server timezone."""
    try:
        local = now.astimezone(ZoneInfo(timezone_name))
    except Exception:
        local = now.astimezone()
    if locale == "zh":
        return local.strftime("%Y-%m-%d")
    return local.strftime("%B %d, %Y")


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------


def _format_episodes_for_prompt(episodes: list[Any]) -> str:
    """Format the episode list into LLM prompt context.

    Uses plain English field names — this is structured data for the LLM,
    not user-facing text, so locale does not matter here.
    """
    lines: list[str] = []
    for i, ep in enumerate(episodes, 1):
        occurred = ep.occurred_at.strftime("%Y-%m-%d") if ep.occurred_at else "unknown date"
        people_str = ", ".join(ep.people) if ep.people else ""
        people_note = f" (involves: {people_str})" if people_str else ""
        lines.append(
            f"{i}. [{occurred}] {ep.summary}{people_note}\n"
            f"   Quote: {ep.verbatim_quote}\n"
            f"   Emotion: {ep.emotion} (intensity {ep.intensity}/5)"
        )
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# ProactiveCareService
# ---------------------------------------------------------------------------


class ProactiveCareService:
    """Proactive care push service.

    A procedural flow driven directly by the scheduler, not going through the
    LangGraph agent's ReAct loop.

    Args:
        gateway: Gateway instance used to push messages.
        care_push_repo: CarePushRepo instance used for dedup records.
        agent_manager: AgentManager instance used to obtain HarnessAgent and Memory.
    """

    def __init__(
        self,
        *,
        gateway: Gateway,
        care_push_repo: CarePushRepo,
        agent_manager: AgentManager,
        timezone: str = "Asia/Shanghai",
        usage_repo: Any | None = None,
    ) -> None:
        self._gateway = gateway
        self._usage_repo = usage_repo
        self._care_push_repo = care_push_repo
        self._agent_manager = agent_manager
        self._timezone = timezone or "Asia/Shanghai"
        self._picker = EpisodePicker(
            top_k=3,
            window_days=_DEFAULT_WINDOW_DAYS,
            fallback_days=_FALLBACK_WINDOW_DAYS,
        )

    def replace_care_push_repo(self, care_push_repo: CarePushRepo) -> None:
        """Point dedup storage at a rebound control-plane pool."""
        self._care_push_repo = care_push_repo

    async def run(
        self,
        agent_id: str,
        session_key: str,
        *,
        can_send: Callable[[], bool] | None = None,
    ) -> None:
        """Run one proactive care push.

        Args:
            agent_id: The agent ID to push for.
            session_key: The session key to push to.
            can_send: Rechecked after the message is written and before it is
                delivered. A false result drops the message, matching finnie's
                discard when the user starts a turn during generation.
        """
        logger.info(
            "ProactiveCareService: starting push agent=%s session=%s", agent_id, session_key
        )

        # 1. Get the Memory instance
        try:
            agent = self._agent_manager.get_agent(agent_id)
            memory = agent.memory
            if memory is None:
                logger.info(
                    "ProactiveCareService: memory not enabled, skipping push agent=%s", agent_id
                )
                return
        except Exception as exc:
            logger.warning(
                "ProactiveCareService: failed to get agent memory agent=%s: %s", agent_id, exc
            )
            return

        # 2. Read all episodes from the last fallback_days days (picker filters by window internally)
        now = datetime.now(UTC)
        after = now - timedelta(days=_FALLBACK_WINDOW_DAYS)
        try:
            episodes = memory.list_episodes(after=after, limit=200)
        except Exception as exc:
            logger.warning("ProactiveCareService: list_episodes failed agent=%s: %s", agent_id, exc)
            return

        logger.info(
            "ProactiveCareService: read %d episodes agent=%s",
            len(episodes),
            agent_id,
        )
        if not episodes:
            logger.info(
                "ProactiveCareService: no recent episodes, skipping push agent=%s", agent_id
            )
            return

        # 3. Query pushed records
        try:
            pushed_ids = self._care_push_repo.list_pushed_episode_ids(
                agent_id, after_days=_FALLBACK_WINDOW_DAYS
            )
        except Exception as exc:
            logger.warning(
                "ProactiveCareService: failed to query push records agent=%s: %s", agent_id, exc
            )
            pushed_ids = set()

        logger.info(
            "ProactiveCareService: found %d existing push records agent=%s",
            len(pushed_ids),
            agent_id,
        )

        # 4. Pick the Top-K episodes
        pick_result = self._picker.pick(episodes, pushed_ids=pushed_ids, now=now)
        if not pick_result.episodes:
            logger.info(
                "ProactiveCareService: no new episodes to push, skipping agent=%s", agent_id
            )
            return
        logger.info(
            "ProactiveCareService: picker selected %d episodes (window_days=%d) agent=%s",
            len(pick_result.episodes),
            pick_result.window_days,
            agent_id,
        )

        # 5. Read SOUL.md and embed it into the system prompt
        soul_md = ""
        try:
            ws = agent.workspace
            soul_md = await ws.aread_text("SOUL.md") or ""
        except Exception as exc:
            logger.debug(
                "ProactiveCareService: failed to read SOUL.md agent=%s: %s (falling back to default prompt)",
                agent_id,
                exc,
            )

        # Resolve locale from agent config; default to zh.
        agent_config = getattr(agent, "config", None)
        raw_locale = getattr(agent_config, "locale", None) if agent_config is not None else None
        locale = normalize_locale(str(raw_locale) if raw_locale is not None else None)

        # Build the system prompt from i18n JSON.
        today_str = _today_in_timezone(now, self._timezone, locale=locale)
        soul_md_stripped = soul_md.strip()
        if soul_md_stripped:
            system_prompt = i18n_tr(
                "proactive_care.system_prompt_with_soul",
                locale,
                today=today_str,
                soul_md=soul_md_stripped,
            )
        else:
            system_prompt = i18n_tr(
                "proactive_care.system_prompt",
                locale,
                today=today_str,
            )

        # 6. Call the LLM to generate the care message
        episode_context = _format_episodes_for_prompt(pick_result.episodes)
        try:
            llm = agent.model_factory.get(agent.config.pick_default_model_ref())
            messages = [
                SystemMessage(content=system_prompt),
                HumanMessage(content=f"User's recent life events:\n\n{episode_context}"),
            ]
            if self._usage_repo is None:
                care_text = await ainvoke_text(llm, messages, timeout=30.0)
            else:
                care_text, raw = await ainvoke_text_with_message(llm, messages, timeout=30.0)
                usage = turn_usage_from_messages([raw])
                if usage:
                    session = await asyncio.to_thread(
                        self._gateway.thread_registry.get_session, session_key
                    )
                    if session is not None and session.user_id:
                        await asyncio.to_thread(
                            record_turn_usage,
                            self._usage_repo,
                            user_id=session.user_id,
                            agent_id=agent_id,
                            thread_id=session.thread_id or "",
                            source="proactive_care",
                            usage=usage,
                        )
            # Truncate to the max length
            if len(care_text) > _MAX_CARE_TEXT_LEN:
                care_text = care_text[:_MAX_CARE_TEXT_LEN]
            logger.info(
                "ProactiveCareService: LLM generated care message (%d chars) agent=%s: %s",
                len(care_text),
                agent_id,
                care_text[:50] + "..." if len(care_text) > 50 else care_text,
            )
        except Exception as exc:
            logger.warning("ProactiveCareService: LLM call failed agent=%s: %s", agent_id, exc)
            return  # do not push, do not write a record

        # 7. Push the message directly without invoking the agent.
        if can_send is not None and not can_send():
            logger.info(
                "ProactiveCareService: user activity changed during generation, discarding agent=%s",
                agent_id,
            )
            return
        try:
            await self._gateway.push_text_from_session(agent_id, session_key, care_text)
        except Exception as exc:
            logger.warning(
                "ProactiveCareService: push failed agent=%s session=%s: %s",
                agent_id,
                session_key,
                exc,
            )
            return  # do not write a record

        # 8. Write the dedup record (only after a successful push)
        episode_ids = [ep.id for ep in pick_result.episodes]
        try:
            self._care_push_repo.insert(
                agent_id=agent_id,
                session_key=session_key,
                episode_ids=episode_ids,
            )
        except Exception as exc:
            # A failed write does not affect the push result; just log it
            logger.warning(
                "ProactiveCareService: failed to write push record agent=%s: %s", agent_id, exc
            )

        logger.info(
            "ProactiveCareService: push succeeded agent=%s session=%s episodes=%d window_days=%d",
            agent_id,
            session_key,
            len(episode_ids),
            pick_result.window_days,
        )


_RECENT_FEISHU_ACTIVITY_SECONDS = 120
_PENDING_DRAFT = re.compile(
    r"(?:草稿|初稿|备选方案)[：:]\s*([\s\S]+?)\s*(?:待你确认|请你确认|等你确认)[。！]?\s*$"
)


class ProactiveAdvisorService:
    """Discover and deliver scoped findings through the private Feishu hub."""

    def __init__(
        self,
        *,
        services: SharedServices,
        gateway: Gateway,
        briefs: DailyBriefService,
        agent_manager: AgentManager,
    ) -> None:
        self._gateway = gateway
        self._briefs = briefs
        self._agents = agent_manager
        self._worker: asyncio.Task[None] | None = None
        self.enterprise_sync: EnterpriseMcpSync | None = None
        self.enterprise_resources: ResourceSync | None = None
        self.replace_services(services)

    def replace_services(self, services: SharedServices) -> None:
        self._repos = services.repos
        self._pilot_config = services.config
        self._briefs.pilot_config = services.config
        from octop.infra.agents.memory.scopes import MemoryScopePolicy

        self._memory = MemoryScopePolicy(self._repos, self._agents.teams, services.config)
        self.engine = ProactiveEngine(
            self._repos.proactive_repo,
            timezone=services.config.default_timezone,
            open_memory=self._memory.open_proactive_memory,
        )
        self._briefs.proactive_engine = self.engine
        self._briefs.proactive_morning_gate = self._morning_gate
        self._loops = OpenLoopTracker(self.engine)
        self._calendar = PersonalFeishuCollector(repos=self._repos)
        self._connectors = ConnectorService(
            repo=services.connector_repo,
            secret_repo=services.secret_repo,
            settings_repo=services.settings_repo,
            config=services.config,
        )

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="proactive-advisor")

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.warning("Proactive advisor tick failed", exc_info=True)
            await asyncio.sleep(60)

    def _in_window(self, hub: UserExpertPreferenceRow, now: int, *, delivery: bool) -> bool:
        local = self.engine.local_datetime(now)
        value = local.time()
        if local.weekday() == 6:
            return time(9) <= value < time(18, 30)
        if local.weekday() == 5 or not time(8) <= value < time(20):
            return False
        # Protect both the conventional slot and the user's configured brief.
        minutes = local.hour * 60 + local.minute
        try:
            hour, minute = map(int, hub.push_time.split(":"))
        except ValueError:
            return False
        if abs(minutes - 510) <= 15 or abs(minutes - (hour * 60 + minute)) <= 15:
            return False
        return not delivery or value >= time(9)

    def _scoped_hubs(self) -> list[UserExpertPreferenceRow]:
        from octop.infra.briefs.runner import authorized_proactive_hubs

        hubs = []
        for user in self._repos.user_repo.list():
            if not pilot_delivery_allowed(self._pilot_config, self._repos, user.id):
                continue
            owned = [
                hub
                for hub in authorized_proactive_hubs(self._repos, user.id)
                if pilot_delivery_allowed(self._pilot_config, self._repos, user.id, hub.agent_id)
            ]
            if (
                len(owned) == 1
                and owned[0].daily_brief_enabled
                and owned[0].delivery_channel != "web"
            ):
                hubs.append(owned[0])
        return hubs

    async def tick(self, *, now: int | None = None) -> None:
        current = int(self.engine.clock()) if now is None else now
        local = self.engine.local_datetime(current)
        if not time(8) <= local.time() < time(20) or local.weekday() == 5:
            return
        eligible = [
            hub
            for hub in self._scoped_hubs()
            if local.minute % 15 == hub.user_id % 15
            and self._in_window(hub, current, delivery=False)
        ]
        # Each A round invokes its tools sequentially, so two hubs means at most
        # two simultaneous MCP probes. The DB lease serializes a hub across nodes.
        for offset in range(0, len(eligible), 2):
            async with asyncio.TaskGroup() as group:
                for hub in eligible[offset : offset + 2]:
                    group.create_task(self._run_hub(hub, current))

    async def _run_hub(self, hub: UserExpertPreferenceRow, now: int) -> None:
        try:
            await self.scan_hub(hub, now=now)
        except Exception:
            logger.warning(
                "Proactive advisor scan failed user=%s hub=%s",
                hub.user_id,
                hub.agent_id,
                exc_info=True,
            )

    def handle_feishu_card_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        from octop.infra.briefs.runner import (
            _session_feishu_personal_ids,
            authorized_proactive_hubs,
        )

        channel_id = str(payload.get("channel_id") or "")
        message_id = str(payload.get("open_message_id") or "")
        action_id = str(payload.get("action_id") or "")
        channel = self._repos.channel_repo.get(channel_id)
        forbidden = {
            "status": "forbidden",
            "repeated": False,
            "revision": None,
            "card": None,
            "toast": {"type": "error", "content": "只能由本人操作这张卡片"},
        }
        if (
            channel is None
            or channel.kind != "feishu"
            or not self._briefs._channel_held_locally(channel_id)
        ):
            return forbidden
        if payload.get("action") == ONBOARDING_CONFIRM:
            return confirm_onboarding(self._pilot_config, self._repos, payload)
        if not pilot_delivery_allowed(
            self._pilot_config, self._repos, channel.user_id, channel.agent_id
        ):
            return forbidden
        agent = self._repos.agent_repo.get(channel.agent_id)
        if agent is None or agent.user_id is None:
            return forbidden
        user_id, hub_id = agent.user_id, agent.agent_id
        if channel.user_id != user_id:
            return forbidden
        if not authorized_proactive_hubs(self._repos, user_id, hub_id):
            return forbidden
        verified = self._briefs._verified_feishu_ids_for_user(user_id)
        union_id = str(payload.get("operator_union_id") or "")
        open_id = str(payload.get("operator_open_id") or "")
        if union_id:
            if not union_id.startswith("on_") or union_id not in verified:
                return forbidden
        elif not (
            open_id.startswith("ou_")
            and open_id in verified
            and any(
                session.channel_id == channel_id
                and session.user_id == user_id
                and is_feishu_personal_dm(session)
                and open_id in _session_feishu_personal_ids(session)
                for session in self._repos.session_repo.list_feishu_dm_by_agent(
                    hub_id, user_id=user_id
                )
            )
        ):
            return forbidden

        result = self.engine.handle_card_action(
            action_id=action_id,
            actor_user_id=user_id,
            message_id=message_id,
            channel_id=channel_id,
            hub_agent_id=hub_id,
            expected_action=str(payload["action"]) if payload.get("action") else None,
            expected_finding=str(payload["finding_id"]) if payload.get("finding_id") else None,
        )
        response: dict[str, Any] = {
            "status": result["status"],
            "repeated": result["repeated"],
            "revision": result["revision"],
            "card": None,
            "toast": {
                "type": "info",
                "content": "该操作已处理"
                if result["repeated"]
                else "这张卡片已失效，请查看最新提醒",
            },
        }
        action, finding = result["action"], result["finding"]
        if result["status"] == "applied" and not result["repeated"] and action and finding:
            card = build_proactive_action_result_card(
                finding,
                action=action,
                action_tokens=result["action_tokens"],
            )
            response["card"] = {"type": "raw", "data": card}
            response["toast"] = {"type": "success", "content": "已更新"}
        return response

    def _private_target(self, uid: int, hub_id: str) -> tuple[str, str] | None:
        direct = self._briefs._resolve_feishu_direct_target(user_id=uid, agent_id=hub_id)
        if direct is not None and direct[2]:
            row = self._repos.channel_repo.get(direct[0])
            if row is not None and row.user_id == uid:
                return direct[:2]
        if self._briefs._uses_onboarding_target(uid):
            return None
        for session in self._repos.session_repo.list_feishu_dm_by_agent(hub_id, user_id=uid):
            channel_id = session.channel_id
            if not channel_id or not self._briefs._channel_held_locally(channel_id):
                continue
            row = self._repos.channel_repo.get(channel_id)
            if row is None or row.user_id != uid or row.agent_id != hub_id:
                continue
            recipient = self._briefs._verified_feishu_session_recipient(session, uid)
            if recipient:
                return channel_id, recipient
        return None

    async def scan_hub(self, hub: UserExpertPreferenceRow, *, now: int) -> None:
        from octop.infra.briefs.runner import authorized_proactive_hubs

        user_id, hub_id = hub.user_id, hub.agent_id
        if not pilot_delivery_allowed(self._pilot_config, self._repos, user_id, hub_id):
            return
        if not self._in_window(hub, now, delivery=False):
            return
        target = self._private_target(user_id, hub_id)
        if target is None or not authorized_proactive_hubs(self._repos, user_id, hub_id):
            return
        repo = self.engine.repo
        local = self.engine.local_datetime(now)
        slot = f"scan:{local.date()}:{local.hour:02}:{local.minute // 15}"
        run_id = repo.claim_run(user_id, hub_id, slot, now=now, lease_seconds=600)
        if run_id is None:
            return
        loop_clock = asyncio.get_running_loop().time
        started = loop_clock()
        succeeded = False
        try:
            async with asyncio.timeout(540):
                await self._scan_and_deliver(hub, target, now)
            succeeded = True
        finally:
            repo.finish_run(
                user_id,
                hub_id,
                run_id,
                now=now + int(loop_clock() - started),
                succeeded=succeeded,
            )

    async def _scan_and_deliver(
        self,
        hub: UserExpertPreferenceRow,
        target: tuple[str, str],
        now: int,
    ) -> None:
        uid, hub_id = hub.user_id, hub.agent_id
        local = self.engine.local_datetime(now)
        date = local.date().isoformat()
        sunday = local.weekday() == 6
        repo = self.engine.repo
        visible_sources: dict[str, ProactiveSource] = {}
        current_memos: set[str] = set()
        current_memory_checks: set[str] = set()
        if sunday:
            with self._memory.open_proactive_memory(uid, hub_id) as memory:
                current_memory_checks = {
                    item["finding_id"]
                    for item in self.engine.discover(
                        uid,
                        hub_id,
                        ScanInput(loops_weekly=LoopsWeeklyInputs(memory_guard=memory)),
                        now=now,
                    )
                }
            digest = await self._collect_calendar(uid, now)
        else:
            digest = await self._collect_calendar(
                uid,
                now,
                extra_sources=hub_personal_feishu_sources(hub),
                connector_instance_id=str(hub.preferences.get("personal_feishu_connector_id") or "")
                or None,
            )
            visible_sources, reports = await self._scan_business_sources(hub, now)
            weekly_records, weekly_findings = self._weekly_sources(uid, hub_id, local)
            findings = self.engine.discover(
                uid,
                hub_id,
                scan_inputs(
                    digest,
                    reports,
                    local=local,
                    usage=usage_period(self._repos.usage_repo, uid, local)
                    if local.time() >= time(18, 30)
                    else None,
                    weekly_records=weekly_records,
                    weekly_findings=weekly_findings,
                ),
                now=now,
            )
            current_memos = {
                finding["finding_id"] for finding in findings if finding["scenario_code"] == "C5"
            }

        for pending in repo.list_pending_findings(uid, hub_id, biz_date=date, now=now):
            if pending["scenario_code"] not in ("R6", "E3"):
                continue
            current_source = visible_sources.get(pending["source_id"])
            if current_source is None or not source_still_authorized(
                self._connectors, current_source, user_id=uid
            ):
                repo.invalidate_source_findings(
                    uid,
                    hub_id,
                    pending["source_id"],
                    pending["scenario_code"],
                    now=now,
                )

        current = max(now, int(self.engine.clock()))
        if not self._in_window(hub, current, delivery=True) or self._agents.is_agent_active(hub_id):
            return
        # An unavailable personal calendar postpones all unsolicited delivery.
        if not self._calendar_clear(digest, current):
            return
        if local.time() < time(18, 30):
            allowed = {"E5"} if sunday else None
        else:
            allowed = {"R2", "R3", "R5", "C1", "C4", "C5", "C6", "E2", "O3"}
            if local.weekday() == 4:
                allowed.update(WEEKLY_SCENARIOS)
        pending_rows = repo.list_pending_findings(uid, hub_id, biz_date=date, now=current)
        for pending in sorted(pending_rows, key=lambda row: row["scenario_code"] != "C5"):
            code = pending["scenario_code"]
            if code == "C7" or (allowed is not None and code not in allowed):
                continue
            if code == "C5" and pending["finding_id"] not in current_memos:
                continue
            if code == "E5" and pending["finding_id"] not in current_memory_checks:
                continue
            if code in ("O3", "E5") and allowed is None:
                continue
            if code in WEEKLY_SCENARIOS and local.weekday() != 4:
                continue
            finding = self.engine._public(pending)
            kind: DeliveryKind = (
                "weekly"
                if code in WEEKLY_SCENARIOS
                else "afternoon"
                if local.time() >= time(18, 30)
                else "intraday"
            )
            key = f"{kind}:{finding['finding_id']}:{finding['priority']}:{date}"
            source_ids = {
                ref.split("#", 1)[0]
                for ref in (finding["source_id"], *finding["evidence_meta"]["source_refs"])
                if ref.startswith(("corp:", "custom:", "conn:"))
            }
            if not source_ids <= visible_sources.keys():
                continue
            reservation = self.engine.reserve_delivery(
                uid,
                hub_id,
                kind=kind,
                delivery_key=key,
                finding_ids=[finding["finding_id"]],
                now=current,
            )
            if reservation:
                await self._send_finding(
                    hub,
                    target,
                    finding,
                    key,
                    reservation,
                    current,
                    sources=tuple(visible_sources[source] for source in sorted(source_ids)),
                    send_until=pending["valid_until"],
                    calendar=digest,
                )
                if kind != "weekly" and code != "C5":
                    break
        if sunday or local.time() >= time(18, 30):
            return
        self._observe_private_drafts(uid, hub_id, now)
        for loop in self._loops.collect_due(
            uid,
            hub_id,
            lambda row: self._loop_state(row, now),
            now=now,
            memory_refs=lambda row: self._memory_references(row, now),
        ):
            session = self._repos.session_repo.get(loop.session_id)
            recipient = (
                self._briefs._verified_feishu_session_recipient(session, uid) if session else ""
            )
            if session is None or not session.channel_id or not recipient:
                repo.settle_delivery(
                    uid, hub_id, loop.delivery_id, sent=False, loop_id=loop.loop_id
                )
                continue
            await self._send_finding(
                hub,
                (session.channel_id, recipient),
                loop.finding,
                f"c7:{loop.loop_id}",
                loop.delivery_id,
                now,
                loop=loop,
                calendar=digest,
            )

    async def _scan_business_sources(
        self, hub: UserExpertPreferenceRow, now: int
    ) -> tuple[dict[str, ProactiveSource], list[SourceHealthReport]]:
        from octop.infra.briefs.runner import hub_covers_agent

        uid, hub_id = hub.user_id, hub.agent_id
        user = self._repos.user_repo.get(uid)
        if user is None or user.disabled:
            return {}, []
        sources = discover_proactive_sources(
            uid,
            services=self._repos,
            connector_service=self._connectors,
            is_admin=user.role == "admin",
            enterprise_resources=self.enterprise_resources,
            enterprise_user=user,
        )
        date = self.engine.local_datetime(now).date().isoformat()
        repo = self.engine.repo
        visible_sources: dict[str, ProactiveSource] = {}
        reports: list[SourceHealthReport] = []
        # Preserve the first-day claim. Refresh verified business snapshots once
        # in the evening so the delivery uses a fresh watermark.
        phase = "evening" if self.engine.local_datetime(now).time() >= time(18, 30) else "day"
        for source in sources:
            if source.source_kind in ("enterprise_expert", "local_expert"):
                continue
            if source.visible_agent_ids and hub_id not in source.visible_agent_ids:
                if not any(
                    hub_covers_agent(hub, agent_id) for agent_id in source.visible_agent_ids
                ):
                    continue
                source.visible_agent_ids.append(hub_id)
            visible_sources[source.source_id] = source
            if source.source_kind == "enterprise_mcp" and source_still_authorized(
                self._connectors, source, user_id=uid
            ):
                # A previous authorization warning can outlive its probe's daily lease.
                repo.invalidate_source_findings(uid, hub_id, source.source_id, "R7", now=now)
            # Refresh sources whose earlier daily check could leave stale findings behind.
            key = f"health:v2:{date}:{phase}:{source.source_id}:{source.config_fingerprint}"
            lease_start = int(self.engine.clock())
            claim = repo.claim_run(uid, hub_id, key, now=lease_start, lease_seconds=540)
            if claim is None:
                continue
            success = False
            runtime = None
            try:
                runtime = await build_http_probe_runtime(
                    self._connectors,
                    uid,
                    concurrency=1,
                    enterprise_sync=self.enterprise_sync,
                )
                report = await run_first_day_health_check(source, runtime=runtime)
                if report.retryable and report.recommended_action != "auth_expired":
                    continue
                authorized = source_still_authorized(self._connectors, source, user_id=uid)
                if not report.retryable and authorized:
                    for code in ("R6", "R7"):
                        repo.invalidate_source_findings(
                            uid, hub_id, source.source_id, code, now=now
                        )
                if phase == "day":
                    self.engine.discover(
                        uid, hub_id, ScanInput(source_health_reports=[report]), now=now
                    )
                if report.verified_snapshots and authorized:
                    reports.append(report)
                success = not report.retryable
            except Exception:
                logger.warning(
                    "Proactive read failed for source %s", source.source_id, exc_info=True
                )
            finally:
                if runtime is not None:
                    await runtime.aclose()
                repo.finish_run(uid, hub_id, claim, now=int(self.engine.clock()), succeeded=success)

        return visible_sources, reports

    def _weekly_sources(
        self, uid: int, hub_id: str, local: datetime
    ) -> tuple[list[WeeklyReviewRecord], list[DbRow]]:
        if local.weekday() != 4:
            return [], []
        monday = datetime.combine(local.date() - timedelta(days=4), time(), self.engine.zone)
        rows = self.engine.repo.list_delivered_findings(
            uid, hub_id, since=int(monday.timestamp()), now=int(local.timestamp())
        )
        records = []
        findings: list[DbRow] = []
        for row in rows:
            finding = self.engine._public(row)
            evidence = finding["evidence_meta"]
            if evidence["watermark_status"] != "verified":
                continue
            records.append(
                WeeklyReviewRecord(
                    uid,
                    hub_id,
                    finding["fingerprint"],
                    finding["title"],
                    row["delivered_priority"],
                    "done" if finding["status"] == "done" else "open",
                    self.engine.local_datetime(row["delivered_at"]),
                    SourceEvidence(
                        finding["source_id"],
                        finding["source_name"],
                        {"watermark": evidence["watermark"], "completeness": "verified"},
                        "verified",
                        evidence["source_refs"],
                    ),
                )
            )
            findings.append(
                {
                    **finding,
                    "_time_meta": evidence,
                    "created_at": row["delivered_at"],
                }
            )
        return records, findings

    async def _collect_calendar(
        self,
        user_id: int,
        now: int,
        *,
        extra_sources: list[str] | None = None,
        connector_instance_id: str | None = None,
    ) -> PersonalFeishuDigest:
        return await self._calendar.collect(
            user_id=user_id,
            sources=tuple(dict.fromkeys(("calendar", *(extra_sources or [])))),
            now_utc=self.engine.local_datetime(now),
            timezone_name=str(self.engine.zone),
            connector_instance_id=connector_instance_id,
            meeting_lookback_hours=168,
        )

    async def _calendar_is_clear(self, user_id: int, now: int) -> bool:
        return self._calendar_clear(await self._collect_calendar(user_id, now), now)

    def _calendar_clear(self, digest: PersonalFeishuDigest, now: int) -> bool:
        if not digest.auth_ok or not any(
            s.source == "calendar" and s.ok for s in digest.source_statuses
        ):
            return False
        for event in digest.calendar_events:
            if event.is_tomorrow or event.start_ts > now or event.start_label == "全天":
                continue
            end_ts = event.end_ts
            if end_ts is None and event.end_label:
                start = self.engine.local_datetime(event.start_ts)
                end = datetime.combine(
                    start.date(), time.fromisoformat(event.end_label), self.engine.zone
                )
                if end < start:
                    end += timedelta(days=1)
                end_ts = int(end.timestamp())
            if end_ts is None or now < end_ts:
                return False
        return True

    async def _morning_gate(self, user_id: int, hub_id: str, now: int) -> bool:
        if self._hub_busy(user_id, hub_id, now):
            return False
        try:
            return await self._calendar_is_clear(user_id, now) and not self._hub_busy(
                user_id, hub_id, now
            )
        except Exception:
            logger.warning("Unable to verify the morning proactive window", exc_info=True)
            return False

    def _hub_busy(self, user_id: int, hub_id: str, now: int) -> bool:
        return self._agents.is_agent_active(hub_id) or any(
            now - thread.last_active < _RECENT_FEISHU_ACTIVITY_SECONDS
            for session in self._repos.session_repo.list_feishu_dm_by_agent(hub_id, user_id=user_id)
            if (thread := self._private_thread(session, user_id, hub_id)) is not None
        )

    def _private_thread(self, session: SessionRow, uid: int, hub_id: str) -> ThreadRow | None:
        if (
            session.user_id != uid
            or session.agent_id != hub_id
            or not is_feishu_personal_dm(session)
        ):
            return None
        thread = self._repos.thread_repo.get(session.thread_id)
        if thread is None or thread.archived or thread.user_id != uid or thread.agent_id != hub_id:
            return None
        return thread

    def _verified_private_thread(
        self, session: SessionRow, uid: int, hub_id: str
    ) -> ThreadRow | None:
        thread = self._private_thread(session, uid, hub_id)
        if (
            thread is not None
            and thread.channel_type == "feishu"
            and thread.session_key == session.session_key
            and self._briefs._verified_feishu_session_recipient(session, uid)
        ):
            return thread
        return None

    def _observe_private_drafts(self, uid: int, hub_id: str, now: int) -> None:
        for session in self._repos.session_repo.list_feishu_dm_by_agent(hub_id, user_id=uid):
            if self._verified_private_thread(session, uid, hub_id) is None:
                continue
            turns = self._repos.thread_message_repo.latest_turn_messages(session.thread_id)
            user_message = next((m for m in turns if m.role in ("human", "user")), None)
            reply = next((m for m in turns if m.role in ("ai", "assistant")), None)
            if not user_message or not user_message.message_id or not reply or not reply.message_id:
                continue
            bounded = trim_hot_context([_wire_text(reply)], 6000)
            match = _PENDING_DRAFT.search(bounded[0]) if bounded else None
            if match is None:
                continue
            self._loops.observe(
                uid,
                hub_id,
                LoopObservation(
                    session_id=session.session_key,
                    message_id=user_message.message_id,
                    topic_key=user_message.message_id,
                    domain="private_draft",
                    intent_summary="私聊草稿待本人确认",
                    last_user_at=user_message.created_at,
                    intent_kind="confirmation",
                    hub_private_chat=True,
                    pending_work=True,
                    draft_markdown=match.group(1),
                    evidence_ref=reply.message_id,
                    artifact_kind="draft",
                ),
                now=now,
            )

    def _loop_state(self, row: DbRow, now: int) -> LoopState | None:
        session = self._repos.session_repo.get(row["session_id"])
        if session is None:
            return None
        thread = self._verified_private_thread(session, row["user_id"], row["hub_agent_id"])
        if thread is None:
            return None
        turns = self._repos.thread_message_repo.latest_turn_messages(session.thread_id)
        latest = next((m for m in turns if m.role in ("human", "user")), None)
        if latest is None:
            return None
        if latest.message_id != row["message_id"]:
            # A newer turn invalidates the draft. Without a verified topic match,
            # it cannot close the original work on the user's behalf.
            return None
        pending = self._gateway.processor.hitl_coordinator.store.resolve_for_session(
            session.session_key,
            agent_id=session.agent_id,
        )
        return LoopState(
            checked=True,
            latest_user_at=latest.created_at,
            running_turn=self._agents.is_agent_active(session.agent_id),
            waiting_hitl=pending is not None,
            typing=now - thread.last_active < _RECENT_FEISHU_ACTIVITY_SECONDS,
        )

    async def _send_finding(
        self,
        hub: UserExpertPreferenceRow,
        target: tuple[str, str],
        finding: ProactiveFinding,
        key: str,
        reservation: str,
        now: int,
        *,
        source: ProactiveSource | None = None,
        sources: tuple[ProactiveSource, ...] = (),
        loop: LoopDelivery | None = None,
        send_until: int | None = None,
        calendar: PersonalFeishuDigest | None = None,
    ) -> None:
        from octop.infra.briefs.runner import authorized_proactive_hubs

        uid, hub_id = hub.user_id, hub.agent_id
        channel_id, recipient = target
        checked_sources = (*sources, source) if source is not None else sources
        repo = self.engine.repo
        started = [False]
        try:
            tokens = repo.issue_card_actions(
                uid, hub_id, finding["finding_id"], channel_id, expires_at=now + 86400
            )
            if not tokens:
                return

            def still_authorized() -> bool:
                if not pilot_delivery_allowed(self._pilot_config, self._repos, uid, hub_id):
                    return False
                current = max(now, int(self.engine.clock()))
                current_hubs = authorized_proactive_hubs(self._repos, uid, hub_id)
                channel = self._repos.channel_repo.get(channel_id)
                if not (
                    len(current_hubs) == 1
                    and current_hubs[0].daily_brief_enabled
                    and current_hubs[0].delivery_channel != "web"
                    and channel is not None
                    and channel.user_id == uid
                    and channel.agent_id == hub_id
                    and (send_until is None or current < send_until)
                    and (calendar is None or self._calendar_clear(calendar, current))
                    and self._in_window(current_hubs[0], current, delivery=True)
                    and not self._hub_busy(uid, hub_id, current)
                    and self._briefs._channel_held_locally(channel_id)
                ):
                    return False
                if loop is None:
                    if self._private_target(uid, hub_id) != (channel_id, recipient):
                        return False
                    if (
                        finding["scenario_code"] == "R7"
                        and checked_sources
                        and all(
                            source.source_kind == "enterprise_mcp" for source in checked_sources
                        )
                    ):
                        return all(
                            enterprise_mcp_needs_reauthorization(
                                self._connectors, source, user_id=uid
                            )
                            for source in checked_sources
                        )
                    return all(
                        source_still_authorized(self._connectors, source, user_id=uid)
                        for source in checked_sources
                    )
                refs = finding["evidence_meta"]["memory_refs"]
                if refs:
                    with self._memory.open_proactive_memory(uid, hub_id) as memory:
                        if memory.filter_memory_refs(refs, domain=loop.domain, now=current) != refs:
                            return False
                session = self._repos.session_repo.get(loop.session_id)
                return (
                    session is not None
                    and session.channel_id == channel_id
                    and self._verified_private_thread(session, uid, hub_id) is not None
                    and recipient == self._briefs._verified_feishu_session_recipient(session, uid)
                    and self._repos.thread_message_repo.latest_user_message_id(session.thread_id)
                    == loop.message_id
                    and self._gateway.processor.hitl_coordinator.store.resolve_for_session(
                        session.session_key, agent_id=hub_id
                    )
                    is None
                )

            receipt = await send_feishu_card(
                self._gateway.channel_manager,
                channel_id,
                FeishuCardPush(
                    receive_id=recipient,
                    card=build_proactive_card(finding, action_tokens=tokens),
                    fallback_text=None,
                    allow_text_fallback=False,
                    delivery_key=sha256(f"{channel_id}:{uid}:{hub_id}:{key}".encode()).hexdigest()[
                        :32
                    ],
                ),
                pre_send_check=still_authorized,
                send_started=started,
            )
            repo.settle_delivery(uid, hub_id, reservation, sent=True)
            data = receipt.get("data") or {}
            message_id = data.get("message_id") if isinstance(data, dict) else None
            if not isinstance(message_id, str) or not repo.bind_card_actions(
                uid,
                hub_id,
                list(tokens.values()),
                channel_id,
                message_id,
            ):
                logger.warning(
                    "Proactive card acknowledged without bound buttons user=%s hub=%s", uid, hub_id
                )
        except FeishuCardRejected:
            started[0] = False
            logger.warning("Proactive card rejected user=%s hub=%s", uid, hub_id, exc_info=True)
        except Exception:
            logger.warning(
                "Proactive card delivery incomplete user=%s hub=%s", uid, hub_id, exc_info=True
            )
        finally:
            if not started[0]:
                repo.settle_delivery(
                    uid, hub_id, reservation, sent=False, loop_id=loop.loop_id if loop else None
                )

    def _memory_references(self, row: DbRow, now: int) -> list[str]:
        try:
            with self._memory.open_proactive_memory(row["user_id"], row["hub_agent_id"]) as memory:
                return [fact.memory_id for fact in memory.recall(domain=row["domain"], now=now)]
        except Exception:
            logger.warning("Proactive memory unavailable for draft", exc_info=True)
            return []
