"""Unit tests for P1 per-(user, agent) query digests, preferences, and daily briefs."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.infra.agents.middleware.user_brief_preferences import UserBriefPreferenceMiddleware
from octop.infra.briefs.card import iter_card_nodes
from octop.infra.briefs.extractor import UserBriefExtractor
from octop.infra.briefs.normalize import (
    extract_human_question,
    extract_tool_blueprint,
    normalize_question_template,
    redact_text,
    render_preference_context,
    summarize_conclusion,
)
from octop.infra.briefs.runner import (
    DailyBriefService,
    build_daily_brief_prompt,
    detect_anomaly_status,
    is_brief_due,
    render_preview_brief,
    text_has_unnegated_anomaly,
)
from octop.infra.crypto.fernet import encrypt_json
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.proactive_care_config import ProactiveCareConfig
from octop.infra.db.services import RepoBundle
from octop.infra.history.trajectory.types import TrajectoryEvent


@pytest.fixture
def repos(tmp_path: Path) -> RepoBundle:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    bundle = RepoBundle.from_pool(pool)
    yield bundle
    pool.close()


def _seed_user_and_agent(repos: RepoBundle) -> tuple[int, int, str]:
    u1 = repos.user_repo.create(username="alice", password_hash="hash1", role="user")
    u2 = repos.user_repo.create(username="bob", password_hash="hash2", role="user")
    repos.agent_repo.create(
        agent_id="exp_quality",
        name="售后质量专家",
        user_id=u1,
    )
    return u1, u2, "exp_quality"


def _add_turn(
    repos: RepoBundle,
    *,
    thread_id: str,
    user_id: int,
    agent_id: str,
    question: str,
    answer: str,
    asked_at: int,
    tool_calls: list[dict[str, Any]] | None = None,
    traj_tools: list[tuple[str, dict[str, Any], bool]] | None = None,
    channel_type: str = "dashboard",
) -> None:
    if repos.thread_repo.get(thread_id) is None:
        repos.thread_repo.insert(
            thread_id=thread_id,
            agent_id=agent_id,
            user_id=user_id,
            channel_type=channel_type,
            session_key=f"{agent_id}:{channel_type}:{user_id}:dm",
            title=question[:30],
            last_active=asked_at,
        )
    seq_base = repos.thread_message_repo.head(thread_id)
    from octop.infra.db.repos.thread_messages import ThreadMessageInput

    human_msg = json.dumps(
        {"type": "human", "data": {"content": question, "additional_kwargs": {}}},
        ensure_ascii=False,
    )
    ai_msg = json.dumps(
        {
            "type": "ai",
            "data": {
                "content": answer,
                "tool_calls": tool_calls or [],
                "additional_kwargs": {},
            },
        },
        ensure_ascii=False,
    )
    repos.thread_message_repo.append_if_ready(
        thread_id,
        [
            ThreadMessageInput(
                message_id=f"{thread_id}:h:{seq_base + 1}",
                role="human",
                message_json=human_msg,
                created_at=asked_at,
            ),
            ThreadMessageInput(
                message_id=f"{thread_id}:a:{seq_base + 2}",
                role="ai",
                message_json=ai_msg,
                created_at=asked_at + 1,
            ),
        ],
    )
    for idx, (tool_name, args, is_err) in enumerate(traj_tools or [], start=1):
        repos.trajectory_event_repo.append(
            TrajectoryEvent(
                event_id=f"{thread_id}:evt:{seq_base}:{idx}",
                agent_id=agent_id,
                thread_id=thread_id,
                seq=seq_base * 10 + idx,
                ts=float(asked_at),
                kind="tool",
                turn_id=f"{thread_id}:turn:{seq_base + 1}",
                request_seq=seq_base + 1,
                is_error=is_err,
                summary=f"tool {tool_name}",
                payload={"name": tool_name, "args": json.dumps(args, ensure_ascii=False)},
            )
        )


def test_migration_035_idempotent_and_preserves_proactive_care(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed_user_and_agent(repos)
    repos.proactive_care_config_repo.upsert(
        ProactiveCareConfig(agent_id=agent_id, enabled=True, active_hours_start="09:00")
    )
    repos.care_push_repo.insert(
        agent_id=agent_id,
        session_key=f"{agent_id}:dashboard:{u1}:dm",
        episode_ids=["ep_1", "ep_2"],
    )

    # Re-running migrations must remain idempotent and keep existing proactive care intact.
    run_migrations(repos.db)
    with repos.db.connect() as conn:
        version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert version == 39
    assert {
        "user_expert_preferences",
        "user_query_digests",
        "user_brief_subscriptions",
        "user_brief_push_logs",
        "user_brief_cursors",
    }.issubset(tables)
    assert repos.proactive_care_config_repo.get(agent_id).enabled is True
    assert repos.care_push_repo.list_pushed_episode_ids(agent_id) == {"ep_1", "ep_2"}


def test_template_normalization_merges_date_variants_and_redacts() -> None:
    q1 = normalize_question_template("帮我查一下昨天 B端和C端质退率情况")
    q2 = normalize_question_template("请查一下 2026-12-25 B端和C端质退率情况")
    q3 = normalize_question_template("上周 12月18日到12月24日 B端和C端质退率情况怎么样？")
    assert q1 is not None and q2 is not None and q3 is not None
    assert q1.template_key == q2.template_key == q3.template_key

    # Task briefs and low-signal pings are ignored.
    assert (
        extract_human_question(json.dumps({"data": {"content": '{"brief":{"kind":"task_brief"}}'}}))
        is None
    )
    assert extract_human_question(json.dumps({"data": {"content": "好的"}})) is None

    # Redaction strips API keys & tokens.
    summary = summarize_conclusion(
        "结论：B端质退率 1.2%，token=abc123456 sk-secretkey1234567890。第二句正常。"
    )
    assert "sk-secretkey1234567890" not in summary
    assert "abc123456" not in summary
    assert "[REDACTED_KEY]" in summary


def test_tool_blueprint_dedates_args_and_excludes_builtins() -> None:
    blueprint = extract_tool_blueprint(
        ai_tool_calls=[
            {"id": "c1", "name": "execute", "args": {"command": "ls"}},
            {
                "id": "c2",
                "name": "corp_f05c_query_metrics",
                "args": {
                    "startDate": "2026-12-18",
                    "endDate": "2026-12-24",
                    "metric": "timeoutRate",
                },
            },
            {
                "id": "c3",
                "name": "corp_f05c_query_metrics",
                "args": {
                    "startDate": "2026-12-11",
                    "endDate": "2026-12-17",
                    "metric": "timeoutRate",
                },
            },
        ],
        trajectory_tool_events=[
            {"is_error": False, "payload": {"name": "corp_f05c_query_ranking", "args": ""}},
            {
                "is_error": True,
                "payload": {"call_id": "c_err", "name": "corp_bad_tool", "args": ""},
            },
        ],
    )
    assert len(blueprint) == 2
    assert blueprint[0] == {
        "tool": "corp_f05c_query_metrics",
        "args_template": {
            "startDate": "{{window_start}}",
            "endDate": "{{window_end}}",
            "metric": "timeoutRate",
        },
    }
    assert blueprint[1]["tool"] == "corp_f05c_query_ranking"


def test_threshold_promotion_dismiss_permanence_and_user_isolation(repos: RepoBundle) -> None:
    u1, u2, agent_id = _seed_user_and_agent(repos)
    now = int(time.time())
    extractor = UserBriefExtractor(repos.db, repos.user_brief_repo)

    # User 1 asks the same intent 3 times with different dates.
    for idx, q in enumerate(
        [
            "帮我查一下昨天 B端C端质退率情况",
            "查一下 2026-12-20 B端C端质退率情况",
            "查一下上周 B端C端质退率情况",
        ],
        start=1,
    ):
        _add_turn(
            repos,
            thread_id=f"thr_u1_{idx}",
            user_id=u1,
            agent_id=agent_id,
            question=q,
            answer="结论：B端净质退率 1.8%，数据截至 2026-12-25。",
            asked_at=now - (4 - idx) * 86400,
            tool_calls=[
                {
                    "id": f"tc_{idx}",
                    "name": "corp_2a48_get_metric_overview",
                    "args": {
                        "dateStart": f"2026-12-1{idx}",
                        "dateEnd": f"2026-12-2{idx}",
                        "side": "B",
                    },
                }
            ],
        )

    # User 2 asks a completely different question once.
    _add_turn(
        repos,
        thread_id="thr_u2_1",
        user_id=u2,
        agent_id=agent_id,
        question="查一下杭州仓维修积压趋势",
        answer="结论：杭州仓积压 42 台，处于正常水平。",
        asked_at=now - 3600,
    )

    stats = extractor.extract_incremental(now_ts=now)
    assert stats.digests_inserted == 4
    assert stats.newly_suggested == 1

    # Strict cross-user isolation: User 2 sees zero of User 1's digests or suggestions.
    u1_subs = repos.user_brief_repo.list_subscriptions(u1, agent_id)
    u2_subs = repos.user_brief_repo.list_subscriptions(u2, agent_id)
    assert len(u1_subs) == 1
    assert u1_subs[0].status == "suggested"
    assert u1_subs[0].hit_count == 3
    assert u1_subs[0].tool_blueprint[0]["tool"] == "corp_2a48_get_metric_overview"
    assert len(u2_subs) == 1
    assert u2_subs[0].status == "candidate"
    assert u2_subs[0].template_key != u1_subs[0].template_key

    # Idempotent re-run produces 0 duplicate digests.
    stats_again = extractor.extract_incremental(now_ts=now)
    assert stats_again.digests_inserted == 0

    # Dismissing prevents re-suggesting even when asked a 4th time.
    repos.user_brief_repo.set_subscription_status(
        user_id=u1,
        agent_id=agent_id,
        subscription_id=u1_subs[0].subscription_id,
        status="dismissed",
    )
    _add_turn(
        repos,
        thread_id="thr_u1_4",
        user_id=u1,
        agent_id=agent_id,
        question="查一下 2026-12-26 B端C端质退率情况",
        answer="结论：B端净质退率 1.9%。",
        asked_at=now,
    )
    extractor.extract_incremental(now_ts=now)
    refreshed = repos.user_brief_repo.get_subscription(u1, agent_id, u1_subs[0].subscription_id)
    assert refreshed is not None
    assert refreshed.status == "dismissed"
    assert refreshed.hit_count == 4


def test_user_edited_preference_preserved_and_middleware_isolated(repos: RepoBundle) -> None:
    u1, u2, agent_id = _seed_user_and_agent(repos)
    repos.user_brief_repo.upsert_preference(
        user_id=u1,
        agent_id=agent_id,
        preferences={"style": "三行内结论优先", "focus_topics": ["杭州仓"]},
        user_edited=True,
    )
    # Inferred update must NOT overwrite explicit user edit.
    changed = repos.user_brief_repo.update_inferred_preferences(
        user_id=u1,
        agent_id=agent_id,
        inferred={"style": "自动推断风格"},
    )
    assert changed is False
    assert (
        repos.user_brief_repo.get_preference(u1, agent_id).preferences["style"] == "三行内结论优先"
    )

    # Preference context rendering strictly scopes per user.
    u1_block = render_preference_context(repos.user_brief_repo.get_preference(u1, agent_id))
    u2_block = render_preference_context(repos.user_brief_repo.get_preference(u2, agent_id))
    assert "三行内结论优先" in u1_block
    assert "杭州仓" in u1_block
    assert u2_block == ""

    # Middleware never leaks u1's preferences into u2's request.
    mw = UserBriefPreferenceMiddleware(brief_repo=repos.user_brief_repo, agent_id=agent_id)

    class _FakeRuntime:
        def __init__(self, uid: int) -> None:
            self.config = {"configurable": {"octop_execution_user_id": uid, "agent_id": agent_id}}

    class _FakeReq:
        def __init__(self, uid: int) -> None:
            self.runtime = _FakeRuntime(uid)
            self.system_message = None

    assert "三行内结论优先" in mw._load_block(_FakeReq(u1))  # type: ignore[arg-type]
    assert mw._load_block(_FakeReq(u2)) == ""  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_daily_brief_schedule_idempotency_anomaly_and_dry_run(repos: RepoBundle) -> None:
    u1, u2, agent_id = _seed_user_and_agent(repos)
    # Configure u1 with daily brief enabled at 08:30 Asia/Shanghai, weekdays only.
    pref = repos.user_brief_repo.upsert_preference(
        user_id=u1,
        agent_id=agent_id,
        daily_brief_enabled=True,
        push_time="08:30",
        weekdays_only=True,
        only_on_anomaly=False,
        delivery_channel="auto",
    )
    # Saturday 2026-12-26 09:00 CST (01:00 UTC) -> skipped due to weekdays_only.
    sat_utc = datetime(2026, 12, 26, 1, 0, tzinfo=UTC)
    due, biz_date, reason = is_brief_due(pref, now_utc=sat_utc, timezone_name="Asia/Shanghai")
    assert due is False and reason == "weekend" and biz_date == "2026-12-26"

    # Monday 2026-12-28 08:15 CST (00:15 UTC) -> before 08:30.
    mon_early = datetime(2026, 12, 28, 0, 15, tzinfo=UTC)
    due, _, reason = is_brief_due(pref, now_utc=mon_early, timezone_name="Asia/Shanghai")
    assert due is False and reason == "before_push_time"

    # Monday 2026-12-28 08:35 CST (00:35 UTC) -> due!
    mon_due = datetime(2026, 12, 28, 0, 35, tzinfo=UTC)
    due, biz_date, reason = is_brief_due(pref, now_utc=mon_due, timezone_name="Asia/Shanghai")
    assert due is True and biz_date == "2026-12-28" and reason == "due"

    # Add a confirmed subscription for u1 and a Feishu session for u1 (plus another for u2).
    sub = repos.user_brief_repo.create_manual_subscription(
        user_id=u1,
        agent_id=agent_id,
        template_key="tpl_quality_overview",
        template_title="B/C端质退率追踪",
        canonical_prompt="查看最新 B/C 端质退率与异常波动",
        tool_blueprint=[{"tool": "corp_2a48_get_metric_overview", "args_template": {}}],
    )
    # Bind u1's verified Feishu identity and create personal DM sessions for u1 & u2.
    repos.secret_repo.set(
        f"enterprise.board_sender.{u1}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": "on_u1_verified", "tenant_key": "tenant_1"},
        ),
    )
    repos.thread_repo.insert(
        thread_id="thr_feishu_u1",
        agent_id=agent_id,
        user_id=u1,
        channel_type="feishu",
        session_key=f"{agent_id}:feishu:ou_u1_open:dm",
        title=None,
        last_active=int(time.time()),
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:ou_u1_open:dm",
        agent_id=agent_id,
        user_id=u1,
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_feishu_u1",
        channel_subject_id="ou_u1_open",
        channel_chat_type="p2p",
        channel_metadata={"chat_type": "p2p", "sender_union_id": "on_u1_verified"},
        channel_id="ch_feishu_1",
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:ou_u2_open:dm",
        agent_id=agent_id,
        user_id=u2,
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_feishu_u2",
        channel_subject_id="ou_u2_open",
        channel_chat_type="p2p",
        channel_metadata={"chat_type": "p2p", "sender_union_id": "on_u2_verified"},
        channel_id="ch_feishu_1",
    )

    # Verify prompt enforces P0 _time_meta watermark rule.
    prompt = build_daily_brief_prompt(
        biz_date="2026-12-28",
        timezone_name="Asia/Shanghai",
        pref=pref,
        subscriptions=[sub],
    )
    assert "_time_meta" in prompt
    assert "corp_2a48_get_metric_overview" in prompt
    assert "0.05pp" in prompt
    assert "最多 2 条" in prompt
    assert "所有指标数值及变化量必须带真实单位" in prompt

    repos.channel_repo.create(
        channel_id="ch_feishu_1",
        agent_id=agent_id,
        user_id=u1,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    claimed = repos.channel_repo.claim_runtime_lease(
        "ch_feishu_1", owner="node-a", lease_seconds=120
    )
    assert claimed is not None
    gateway = MagicMock()
    gateway.push_text_from_session = AsyncMock()
    gateway._channel_manager.get_channel.return_value = object()
    gateway._instance_id = "node-a"
    gateway._held_channels = {
        "ch_feishu_1": type(
            "Lease",
            (),
            {
                "token": claimed.runtime_lease_token,
                "generation": claimed.runtime_generation,
            },
        )()
    }
    invoked_users: list[int] = []

    async def fake_generator(uid: int, aid: str, _prompt: str, _subs: Any, _pref: Any) -> str:
        invoked_users.append(uid)
        return "[ANOMALY]\n- 【异常】B端质退率上升至 3.2%（数据截至 2026-12-27）。\n直接回复本消息即可继续追问任意指标明细。"

    svc = DailyBriefService(
        repos=repos,
        gateway=gateway,
        timezone="Asia/Shanghai",
        brief_generator=fake_generator,
    )

    # 1. Dry-run never pushes or logs.
    dry = await svc.run_for_user_agent(
        user_id=u1,
        agent_id=agent_id,
        dry_run=True,
        now_utc=mon_due,
    )
    assert dry.status == "dry_run" and dry.delivered is False and dry.has_anomaly is True
    assert gateway.push_text_from_session.await_count == 0
    assert repos.user_brief_repo.get_push_log(u1, agent_id, "2026-12-28") is None

    # 2. Live due run pushes strictly to u1's Feishu session under u1's user_id.
    res1 = await svc.run_due_briefs(now_utc=mon_due)
    assert len(res1) == 1
    assert res1[0].status == "pushed" and res1[0].delivered is True
    assert res1[0].session_key == f"{agent_id}:feishu:ou_u1_open:dm"
    assert invoked_users[-1] == u1
    assert gateway.push_text_from_session.await_count == 1
    card_push = gateway.push_text_from_session.await_args.kwargs["feishu_card"]
    assert card_push.receive_id == "on_u1_verified"
    assert card_push.card["header"]["template"] == "orange"
    # P1-2: Delivered brief is persisted into target session's thread_messages.
    msgs, _ = repos.thread_message_repo.page("thr_feishu_u1", limit=10)
    assert any("B端质退率上升" in m.message_json for m in msgs)

    # 3. Running again on the same biz_date is idempotent (no duplicate push).
    res2 = await svc.run_due_briefs(now_utc=mon_due)
    assert len(res2) == 1
    assert res2[0].status == "already_pushed" and res2[0].delivered is False
    assert gateway.push_text_from_session.await_count == 1

    # 4. only_on_anomaly respects negation even when the model omits its marker.
    repos.user_brief_repo.upsert_preference(
        user_id=u1,
        agent_id=agent_id,
        only_on_anomaly=True,
    )

    async def stable_generator(uid: int, aid: str, _prompt: str, _subs: Any, _pref: Any) -> str:
        return "## 平稳项\n### 质退率\n未发现异常，失败率为 0%（数据截至 2026-12-28）。"

    svc_stable = DailyBriefService(
        repos=repos,
        gateway=gateway,
        timezone="Asia/Shanghai",
        brief_generator=stable_generator,
    )
    tue_due = datetime(2026, 12, 29, 0, 35, tzinfo=UTC)
    res_tue = await svc_stable.run_due_briefs(now_utc=tue_due)
    assert len(res_tue) == 1
    assert res_tue[0].status == "skipped_no_anomaly" and res_tue[0].delivered is False
    assert gateway.push_text_from_session.await_count == 1  # unchanged!
    log_tue = repos.user_brief_repo.get_push_log(u1, agent_id, "2026-12-29")
    assert log_tue is not None and log_tue.status == "skipped_no_anomaly"


@pytest.mark.asyncio
async def test_p0_1_feishu_blocks_group_and_colleague_dm_and_supports_shared_verified_dm(
    repos: RepoBundle,
) -> None:
    owner_id, colleague_id, agent_id = _seed_user_and_agent(repos)
    repos.agent_repo.set_shared(agent_id, True)
    repos.user_brief_repo.create_manual_subscription(
        user_id=owner_id,
        agent_id=agent_id,
        template_key="tpl_owner",
        template_title="质退率日报",
        canonical_prompt="查最新质退率",
    )
    repos.user_brief_repo.create_manual_subscription(
        user_id=colleague_id,
        agent_id=agent_id,
        template_key="tpl_colleague",
        template_title="杭州仓日报",
        canonical_prompt="查杭州仓最新数据",
    )

    # Bind owner's verified Feishu union_id only (NOT colleague's yet).
    repos.secret_repo.set(
        f"enterprise.board_sender.{owner_id}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": "on_owner_real", "tenant_key": "t1"},
        ),
    )

    # Seed: (1) Feishu GROUP session owned by owner_id, (2) colleague's DM stored under owner_id,
    # (3) owner's Web dashboard session.
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:oc_group_123:group",
        agent_id=agent_id,
        user_id=owner_id,
        channel_type="feishu",
        chat_type="group",
        thread_id="thr_grp",
        channel_subject_id="oc_group_123",
        channel_chat_type="group",
        channel_metadata={"chat_type": "group", "sender_union_id": "on_owner_real"},
        channel_id="ch_feishu_1",
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:ou_colleague_dm:dm",
        agent_id=agent_id,
        user_id=owner_id,  # matches resolve_user_id_for_message assigning IM sessions to agent owner
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_colleague_dm",
        channel_subject_id="ou_colleague_dm",
        channel_chat_type="p2p",
        channel_metadata={"chat_type": "p2p", "sender_union_id": "on_colleague_real"},
        channel_id="ch_feishu_1",
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:dashboard:{owner_id}:dm",
        agent_id=agent_id,
        user_id=owner_id,
        channel_type="dashboard",
        chat_type="dm",
        thread_id="thr_owner_web",
    )

    svc = DailyBriefService(repos=repos, gateway=AsyncMock(), timezone="Asia/Shanghai")

    # Owner with delivery_channel='feishu' MUST reject both group chat and colleague DM.
    assert (
        svc.resolve_target_session(user_id=owner_id, agent_id=agent_id, delivery_channel="feishu")
        is None
    )
    # With delivery_channel='auto', safely falls back to owner's Web session (never group/colleague).
    auto_sess = svc.resolve_target_session(
        user_id=owner_id, agent_id=agent_id, delivery_channel="auto"
    )
    assert auto_sess is not None and auto_sess.channel_type == "dashboard"

    # Non-owner colleague on shared expert without verified Feishu identity cannot deliver to Feishu.
    assert (
        svc.resolve_target_session(
            user_id=colleague_id, agent_id=agent_id, delivery_channel="feishu"
        )
        is None
    )

    # Once colleague has a server-verified Feishu binding matching their DM, their personal DM works!
    repos.secret_repo.set(
        f"enterprise.board_sender.{colleague_id}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": "on_colleague_real", "tenant_key": "t1"},
        ),
    )
    colleague_sess = svc.resolve_target_session(
        user_id=colleague_id, agent_id=agent_id, delivery_channel="feishu"
    )
    assert colleague_sess is not None
    assert colleague_sess.session_key == f"{agent_id}:feishu:ou_colleague_dm:dm"
    # And owner STILL cannot be routed to colleague's DM!
    assert (
        svc.resolve_target_session(user_id=owner_id, agent_id=agent_id, delivery_channel="feishu")
        is None
    )


@pytest.mark.asyncio
async def test_p0_2_skips_disabled_user_and_revoked_shared_expert(repos: RepoBundle) -> None:
    owner_id, peer_id, agent_id = _seed_user_and_agent(repos)
    repos.agent_repo.set_shared(agent_id, True)
    repos.user_brief_repo.upsert_preference(
        user_id=peer_id, agent_id=agent_id, daily_brief_enabled=True, push_time="08:30"
    )
    repos.user_brief_repo.create_manual_subscription(
        user_id=peer_id,
        agent_id=agent_id,
        template_key="tpl_peer",
        template_title="质退率",
        canonical_prompt="查质退率",
    )
    svc = DailyBriefService(repos=repos, gateway=AsyncMock(), timezone="Asia/Shanghai")
    mon_due = datetime(2026, 12, 28, 0, 35, tzinfo=UTC)

    # 1. Revoke shared visibility -> access_revoked, no LLM/push.
    repos.agent_repo.set_shared(agent_id, False)
    res_revoked = await svc.run_for_user_agent(
        user_id=peer_id, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_revoked.status == "access_revoked" and res_revoked.delivered is False

    # 2. Re-share, then disable user -> excluded from list_enabled_brief_preferences and user_disabled.
    repos.agent_repo.set_shared(agent_id, True)
    repos.user_repo.set_disabled(peer_id, True)
    assert all(p.user_id != peer_id for p in repos.user_brief_repo.list_enabled_brief_preferences())
    res_disabled = await svc.run_for_user_agent(
        user_id=peer_id, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_disabled.status == "user_disabled" and res_disabled.delivered is False
    assert owner_id != peer_id


@pytest.mark.asyncio
async def test_p0_3_multinode_channel_skip_running_lease_retry_and_isolation(
    repos: RepoBundle,
) -> None:
    u1, u2, agent_id = _seed_user_and_agent(repos)
    repos.agent_repo.set_shared(agent_id, True)
    for uid in (u1, u2):
        repos.user_brief_repo.upsert_preference(
            user_id=uid,
            agent_id=agent_id,
            daily_brief_enabled=True,
            push_time="08:30",
            delivery_channel="web",
        )
        repos.user_brief_repo.create_manual_subscription(
            user_id=uid,
            agent_id=agent_id,
            template_key=f"tpl_{uid}",
            template_title="日报",
            canonical_prompt="查最新指标",
        )
        repos.session_repo.upsert(
            session_key=f"{agent_id}:dashboard:{uid}:dm",
            agent_id=agent_id,
            user_id=uid,
            channel_type="dashboard",
            chat_type="dm",
            thread_id=f"thr_web_{uid}",
        )

    # Part A: Node not holding Feishu channel skips without claiming push log or invoking generator.
    repos.secret_repo.set(
        f"enterprise.board_sender.{u1}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": "on_u1", "tenant_key": "t1"},
        ),
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:ou_u1:dm",
        agent_id=agent_id,
        user_id=u1,
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_feishu_u1",
        channel_subject_id="ou_u1",
        channel_chat_type="p2p",
        channel_metadata={"chat_type": "p2p", "sender_union_id": "on_u1"},
        channel_id="ch_on_other_node",
    )
    repos.user_brief_repo.upsert_preference(
        user_id=u1, agent_id=agent_id, delivery_channel="feishu"
    )
    other_node_gw = MagicMock()
    other_node_gw.push_text_from_session = AsyncMock()
    other_node_gw._channel_manager.get_channel.return_value = None
    gen_calls: list[int] = []

    async def gen_ok(uid: int, _aid: str, _p: str, _s: Any, _pref: Any) -> str:
        gen_calls.append(uid)
        return "正常推送内容"

    mon_due = datetime(2026, 12, 28, 0, 35, tzinfo=UTC)
    svc_other = DailyBriefService(
        repos=repos, gateway=other_node_gw, timezone="Asia/Shanghai", brief_generator=gen_ok
    )
    res_skip = await svc_other.run_for_user_agent(
        user_id=u1, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_skip.status == "channel_not_held_locally"
    assert gen_calls == []
    assert repos.user_brief_repo.get_push_log(u1, agent_id, "2026-12-28") is None

    # Part B: Transient failure on u1 releases running slot for retry AND does not stop u2.
    repos.user_brief_repo.upsert_preference(user_id=u1, agent_id=agent_id, delivery_channel="web")
    flaky_gw = MagicMock()
    flaky_gw.push_text_from_session = AsyncMock()
    fail_u1 = True

    async def flaky_push(_aid: str, session_key: str, _text: str) -> None:
        if fail_u1 and f":{u1}:" in session_key:
            raise RuntimeError("transient network error")

    flaky_gw.push_text_from_session.side_effect = flaky_push
    svc_flaky = DailyBriefService(
        repos=repos, gateway=flaky_gw, timezone="Asia/Shanghai", brief_generator=gen_ok
    )
    batch1 = await svc_flaky.run_due_briefs(now_utc=mon_due)
    by_user1 = {r.user_id: r for r in batch1}
    assert by_user1[u1].status == "error" and by_user1[u1].delivered is False
    assert by_user1[u2].status == "pushed" and by_user1[u2].delivered is True
    # u1's running slot was released so retry succeeds!
    assert repos.user_brief_repo.get_push_log(u1, agent_id, "2026-12-28") is None

    fail_u1 = False
    batch2 = await svc_flaky.run_due_briefs(now_utc=mon_due)
    by_user2 = {r.user_id: r for r in batch2}
    assert by_user2[u1].status == "pushed" and by_user2[u1].delivered is True
    assert by_user2[u2].status == "already_pushed" and by_user2[u2].delivered is False


def test_p1_4_atomic_upsert_and_p1_5_negation_safe_anomaly_and_p2_fixes(
    repos: RepoBundle,
) -> None:
    u1, _u2, agent_id = _seed_user_and_agent(repos)

    # P1-4: Atomic upsert preserves dismissed & subscribed states.
    row = repos.user_brief_repo.upsert_observed_subscription(
        user_id=u1,
        agent_id=agent_id,
        template_key="tpl_atomic",
        template_title="原标题",
        canonical_prompt="原提问",
        tool_blueprint=[],
        hit_count=2,
        last_asked_at=100,
        promote_to_suggested=False,
    )
    repos.user_brief_repo.set_subscription_status(
        user_id=u1, agent_id=agent_id, subscription_id=row.subscription_id, status="dismissed"
    )
    after_dismiss = repos.user_brief_repo.upsert_observed_subscription(
        user_id=u1,
        agent_id=agent_id,
        template_key="tpl_atomic",
        template_title="新标题",
        canonical_prompt="新提问",
        tool_blueprint=[{"tool": "corp_x", "args_template": {}}],
        hit_count=5,
        last_asked_at=200,
        promote_to_suggested=True,
    )
    assert after_dismiss.status == "dismissed"
    assert after_dismiss.hit_count == 5
    assert after_dismiss.tool_blueprint == [{"tool": "corp_x", "args_template": {}}]

    # P1-5: Markdown-wrapped [ALL_STABLE] and Chinese negations are NOT misclassified as anomaly.
    has_anom, body = detect_anomaly_status(
        "**[ALL_STABLE]**\n今日各指标无异常、未见滞后、无风险，失败率为 0%。"
    )
    assert has_anom is False
    assert "无异常" in body
    assert (
        text_has_unnegated_anomaly("今日整体平稳，无异常，未发现滞后，无风险，失败率为 0%。")
        is False
    )
    assert text_has_unnegated_anomaly("杭州仓数据断更，滞后 3 天，存在异常波动。") is True

    pref = repos.user_brief_repo.get_preference(u1, agent_id)
    preview_text, preview_anom = render_preview_brief(
        biz_date="2026-12-28",
        timezone_name="Asia/Shanghai",
        agent_name="售后质量专家",
        pref=pref,
        subscriptions=[after_dismiss],
        latest_digests={},
    )
    assert preview_anom is False and "## 平稳追踪" in preview_text

    # P2-1: Redaction catches app_secret/access_token without eating Chinese text, and preserves 到货时效/B-端.
    redacted = redact_text(
        "app_secret=topsecret999，到货时效2.1天；access_token=tok_xyz12345，B-端正常"
    )
    assert "topsecret999" not in redacted and "tok_xyz12345" not in redacted
    assert "到货时效2.1天" in redacted and "B-端正常" in redacted

    norm = normalize_question_template("查 2026-12-01 到 2026-12-07 外部供应商到货时效与B-端表现")
    assert norm is not None
    assert "到货时效" in norm.template_title
    assert "B-端" in norm.template_title

    # P2-2: Expiry window cap prevents late-night pushes for morning push_time.
    pref_enabled = repos.user_brief_repo.upsert_preference(
        user_id=u1, agent_id=agent_id, daily_brief_enabled=True, push_time="08:30"
    )
    late_night_utc = datetime(2026, 12, 28, 13, 0, tzinfo=UTC)  # 21:00 CST
    due, _, reason = is_brief_due(
        pref_enabled, now_utc=late_night_utc, timezone_name="Asia/Shanghai"
    )
    assert due is False and reason == "window_expired"

    # P2-3: Middleware degrades cleanly on transient DB error.
    class _BrokenRepo:
        def get_preference(self, _u: int, _a: str) -> Any:
            raise RuntimeError("db locked")

    mw = UserBriefPreferenceMiddleware(brief_repo=_BrokenRepo(), agent_id=agent_id)  # type: ignore[arg-type]

    class _FakeRt:
        config = {"configurable": {"octop_execution_user_id": u1, "agent_id": agent_id}}

    class _FakeReq:
        runtime = _FakeRt()
        system_message = None

    assert mw._load_block(_FakeReq()) == ""  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_p1_3_live_agent_attaches_kb_locale_and_rejects_hitl(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed_user_and_agent(repos)
    captured_requests: list[dict[str, Any]] = []

    class _FakeAgentManager:
        def __init__(self, emit_hitl: bool) -> None:
            self._emit_hitl = emit_hitl

        def get_row(self, aid: str) -> Any:
            return repos.agent_repo.get(aid)

        def default_mcp_servers(self, _aid: str) -> list[str]:
            return []

        def merge_turn_mcp_servers(self, *_args: Any, **_kwargs: Any) -> list[str]:
            return []

        def default_knowledge_base_ids(self, _aid: str) -> list[str]:
            return []

        async def stream(self, _aid: str, request: dict[str, Any]) -> Any:
            captured_requests.append(request)
            if self._emit_hitl:
                yield {"type": "hitl_required", "payload": {}}
            else:
                yield {"type": "token", "content": "我会先加载工具 schema"}
                yield {"type": "tool_call_chunk", "id": "query_data"}
                yield {
                    "type": "state_update",
                    "data": {
                        "messages": [
                            {
                                "type": "ai",
                                "data": {
                                    "content": "带工具调用的助手旁白",
                                    "tool_calls": [{"id": "query_data", "name": "query"}],
                                },
                            },
                        ]
                    },
                }
                yield {"type": "token", "content": "工具未完成时的旁白"}
                yield {"type": "tool_result", "messages": [{"role": "tool", "content": "工具数据"}]}
                yield {"type": "token", "content": "中间回复"}
                yield {
                    "type": "state_update",
                    "data": {"messages": [{"role": "assistant", "content": "中间回复"}]},
                }
                yield {"type": "tool_call_chunk", "id": "query_next"}
                yield {"type": "tool_result"}
                yield {"type": "token", "content": "正常早报"}
                yield {"type": "token", "content": "正文"}
                yield {
                    "type": "state_snapshot",
                    "data": {
                        "messages": [
                            {"role": "user", "content": "生成早报"},
                            {
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "thinking": "内部推理"},
                                    {"type": "text", "text": "正常早报正文"},
                                ],
                            },
                        ]
                    },
                }

    svc_ok = DailyBriefService(
        repos=repos,
        agent_manager=_FakeAgentManager(emit_hitl=False),  # type: ignore[arg-type]
        timezone="Asia/Shanghai",
    )
    out = await svc_ok._run_live_agent_as_user(
        user_id=u1,
        agent_id=agent_id,
        prompt="生成早报",
        session=None,
    )
    assert out == "正常早报正文"
    assert svc_ok._per_source_timeout_seconds == 90.0
    assert len(captured_requests) == 1
    cfg = captured_requests[0]["configurable"]
    assert cfg["octop_execution_user_id"] == u1
    assert cfg["locale"] in ("zh", "en")
    assert cfg["octop_memory_capture_exclude"] is True
    assert "octop_knowledge" in cfg or "knowledge_bases" in cfg or "locale" in cfg

    svc_hitl = DailyBriefService(
        repos=repos,
        agent_manager=_FakeAgentManager(emit_hitl=True),  # type: ignore[arg-type]
        timezone="Asia/Shanghai",
    )
    with pytest.raises(RuntimeError, match="requires user interaction"):
        await svc_hitl._run_live_agent_as_user(
            user_id=u1,
            agent_id=agent_id,
            prompt="生成早报",
            session=None,
        )


@pytest.mark.asyncio
async def test_p0_r1_r2_realistic_feishu_inbound_union_id_direct_and_p1_r1_history_isolation(
    repos: RepoBundle,
) -> None:
    """Round-2 regression test using real sanitize_im_metadata() payloads."""
    from octop_gateway.models import ChannelSubject, InboundMessage, TextContent

    from octop.infra.gateway.process.message_keys import sanitize_im_metadata

    owner_id, colleague_id, agent_id = _seed_user_and_agent(repos)
    repos.agent_repo.set_shared(agent_id, True)
    repos.channel_repo.create(
        channel_id="ch_feishu_live",
        user_id=owner_id,
        agent_id=agent_id,
        kind="feishu",
        name="Feishu Quality Bot",
        config_json="{}",
    )
    for uid, key in ((owner_id, "tpl_r2_owner"), (colleague_id, "tpl_r2_colleague")):
        repos.user_brief_repo.upsert_preference(
            user_id=uid,
            agent_id=agent_id,
            daily_brief_enabled=True,
            push_time="08:30",
            delivery_channel="feishu",
        )
        repos.user_brief_repo.create_manual_subscription(
            user_id=uid,
            agent_id=agent_id,
            template_key=key,
            template_title="质退率日报",
            canonical_prompt="查最新质退率",
        )

    # Bind identities via settings_repo enterprise.feishu.{uid} (real enterprise format).
    repos.settings_repo.set(
        f"enterprise.feishu.{owner_id}",
        json.dumps({"client_id": "cli_test", "subject": "on_owner_1"}),
    )
    repos.settings_repo.set(
        f"enterprise.feishu.{colleague_id}",
        json.dumps({"client_id": "cli_test", "subject": "on_colleague_2"}),
    )

    # 1. Build REAL inbound Feishu p2p DM (notice chat_id="oc_p2p_123"!) via sanitize_im_metadata.
    p2p_owner_msg = InboundMessage(
        channel_type="feishu",
        channel_id="ch_feishu_live",
        tenant_id=agent_id,
        channel_subject=ChannelSubject(subject_id="ou_owner_1", chat_type="p2p"),
        content=[TextContent(text="查质退率")],
        metadata={
            "chat_type": "p2p",
            "chat_id": "oc_p2p_owner_123",
            "to_handle": "ou_owner_1",
            "sender_union_id": "on_owner_1",
            "msg_id": "om_ephemeral_1",
        },
    )
    owner_meta = sanitize_im_metadata(p2p_owner_msg)
    assert owner_meta["chat_id"] == "oc_p2p_owner_123"
    assert owner_meta["sender_union_id"] == "on_owner_1"
    assert "msg_id" not in owner_meta

    # 2. Build REAL inbound Feishu GROUP chat via sanitize_im_metadata (must strip sender_union_id & be blocked).
    group_msg = InboundMessage(
        channel_type="feishu",
        channel_id="ch_feishu_live",
        tenant_id=agent_id,
        channel_subject=ChannelSubject(subject_id="oc_group_999", chat_type="group"),
        content=[TextContent(text="@bot 查质退率")],
        metadata={
            "chat_type": "group",
            "chat_id": "oc_group_999",
            "to_handle": "oc_group_999",
            "sender_union_id": "on_owner_1",
        },
    )
    group_meta = sanitize_im_metadata(group_msg)
    assert "sender_union_id" not in group_meta

    # 3. Build REAL inbound Feishu DM from colleague (stored under owner_id per Octop IM rule).
    p2p_colleague_msg = InboundMessage(
        channel_type="feishu",
        channel_id="ch_feishu_live",
        tenant_id=agent_id,
        channel_subject=ChannelSubject(subject_id="ou_colleague_2", chat_type="p2p"),
        content=[TextContent(text="查杭州仓")],
        metadata={
            "chat_type": "p2p",
            "chat_id": "oc_p2p_colleague_456",
            "to_handle": "ou_colleague_2",
            "sender_union_id": "on_colleague_2",
        },
    )
    colleague_meta = sanitize_im_metadata(p2p_colleague_msg)

    # Persist all 3 sessions plus 60 newer dashboard sessions (tests P2-R1 crowding fix!).
    repos.thread_repo.insert(
        thread_id="thr_owner_p2p",
        agent_id=agent_id,
        user_id=owner_id,
        channel_type="feishu",
        session_key=f"{agent_id}:feishu:ou_owner_1:dm",
        last_active=int(time.time()),
    )
    repos.thread_repo.insert(
        thread_id="thr_owner_owns_colleague_dm",
        agent_id=agent_id,
        user_id=owner_id,
        channel_type="feishu",
        session_key=f"{agent_id}:feishu:ou_colleague_2:dm",
        last_active=int(time.time()),
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:ou_owner_1:dm",
        agent_id=agent_id,
        user_id=owner_id,
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_owner_p2p",
        channel_subject_id="ou_owner_1",
        channel_chat_type="p2p",
        channel_metadata=dict(owner_meta),
        channel_id="ch_feishu_live",
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:oc_group_999:group",
        agent_id=agent_id,
        user_id=owner_id,
        channel_type="feishu",
        chat_type="group",
        thread_id="thr_group_999",
        channel_subject_id="oc_group_999",
        channel_chat_type="group",
        channel_metadata=dict(group_meta),
        channel_id="ch_feishu_live",
    )
    repos.session_repo.upsert(
        session_key=f"{agent_id}:feishu:ou_colleague_2:dm",
        agent_id=agent_id,
        user_id=owner_id,  # IM sessions are stored under agent owner
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_owner_owns_colleague_dm",
        channel_subject_id="ou_colleague_2",
        channel_chat_type="p2p",
        channel_metadata=dict(colleague_meta),
        channel_id="ch_feishu_live",
    )
    for idx in range(60):
        repos.session_repo.upsert(
            session_key=f"{agent_id}:dashboard:web_{idx}:dm",
            agent_id=agent_id,
            user_id=owner_id,
            channel_type="dashboard",
            chat_type="dm",
            thread_id=f"thr_web_{idx}",
        )

    gw = MagicMock()
    gw.push_text_from_session = AsyncMock()
    feishu_adapter = MagicMock()
    feishu_adapter.channel_type = "feishu"
    feishu_adapter._running = True
    feishu_adapter._acquire_rate_slot = AsyncMock()
    feishu_adapter._send_message = AsyncMock(return_value={"code": 0})
    gw._channel_manager.get_channel.return_value = feishu_adapter
    gw.channel_manager = gw._channel_manager
    gw._instance_id = "node-a"
    claimed = repos.channel_repo.claim_runtime_lease(
        "ch_feishu_live", owner="node-a", lease_seconds=120
    )
    assert claimed is not None
    gw._held_channels = {
        "ch_feishu_live": type(
            "Lease",
            (),
            {
                "token": claimed.runtime_lease_token,
                "generation": claimed.runtime_generation,
            },
        )()
    }

    async def gen_brief(uid: int, _aid: str, _p: str, _s: Any, _pref: Any) -> str:
        return f"[ALL_STABLE]\n## 平稳项\n### **质退率**\n本人的质退率为 {uid}%"

    svc = DailyBriefService(
        repos=repos, gateway=gw, timezone="Asia/Shanghai", brief_generator=gen_brief
    )
    mon_due = datetime(2026, 12, 28, 0, 35, tzinfo=UTC)

    # P0-R1 + P2-R1: Owner matches their real p2p DM with chat_id="oc_p2p_owner_123" despite 60 newer web sessions!
    resolved_owner = svc.resolve_target_session(
        user_id=owner_id, agent_id=agent_id, delivery_channel="feishu"
    )
    assert resolved_owner is not None
    assert resolved_owner.session_key == f"{agent_id}:feishu:ou_owner_1:dm"

    # P1-R1: Colleague's brief pushes to colleague's DM, and MUST NOT write into owner's thread_messages!
    res_colleague = await svc.run_for_user_agent(
        user_id=colleague_id, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_colleague.status == "pushed" and res_colleague.delivered is True
    assert res_colleague.session_key == f"{agent_id}:feishu:ou_colleague_2:dm"
    owner_thread_msgs, _ = repos.thread_message_repo.page("thr_owner_owns_colleague_dm", limit=10)
    assert owner_thread_msgs == []  # Zero leakage into owner's thread!

    # P0-R2: Direct union_id push for a third user who has NO prior Feishu DM session row at all!
    u3 = repos.user_repo.create(username="charlie", password_hash="h3", role="user")
    repos.settings_repo.set(
        f"enterprise.feishu.{u3}",
        json.dumps({"client_id": "cli_test", "subject": "on_charlie_3"}),
    )
    repos.user_brief_repo.upsert_preference(
        user_id=u3,
        agent_id=agent_id,
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    repos.user_brief_repo.create_manual_subscription(
        user_id=u3,
        agent_id=agent_id,
        template_key="tpl_charlie",
        template_title="质退率日报",
        canonical_prompt="查质退率",
    )

    # First: if node does NOT hold ch_feishu_live, skip with channel_not_held_locally (no slot, no send).
    gw._channel_manager.get_channel.return_value = None
    res_u3_skip = await svc.run_for_user_agent(
        user_id=u3, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_u3_skip.status == "channel_not_held_locally" and res_u3_skip.delivered is False
    assert repos.user_brief_repo.get_push_log(u3, agent_id, "2026-12-28") is None

    # Second: if Feishu API rejects (code != 0), release running slot so retry works.
    gw._channel_manager.get_channel.return_value = feishu_adapter
    feishu_adapter._send_message = AsyncMock(return_value={"code": 99991663, "msg": "rejected"})
    res_u3_err = await svc.run_for_user_agent(
        user_id=u3, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_u3_err.status == "error" and res_u3_err.delivered is False
    assert [call.kwargs["msg_type"] for call in feishu_adapter._send_message.await_args_list] == [
        "interactive",
        "text",
    ]
    assert repos.user_brief_repo.get_push_log(u3, agent_id, "2026-12-28") is None

    # Third: Feishu API accepts the card (code == 0) via direct union_id.
    feishu_adapter._send_message = AsyncMock(return_value={"code": 0})
    res_u3_ok = await svc.run_for_user_agent(
        user_id=u3, agent_id=agent_id, dry_run=False, now_utc=mon_due
    )
    assert res_u3_ok.status == "pushed" and res_u3_ok.delivered is True
    assert res_u3_ok.session_key == f"{agent_id}:feishu:on_charlie_3:dm"
    feishu_adapter._send_message.assert_awaited_once()
    call_kwargs = feishu_adapter._send_message.await_args.kwargs
    assert call_kwargs["receive_id"] == "on_charlie_3"
    assert call_kwargs["receive_id_type"] == "union_id"
    assert call_kwargs["msg_type"] == "interactive"
    card = json.loads(call_kwargs["content"])
    assert card["header"]["template"] == "turquoise"
    assert any(
        f"本人的质退率为 **{u3}%**" in element.get("text", {}).get("content", "")
        for element in iter_card_nodes(card["elements"])
    )
