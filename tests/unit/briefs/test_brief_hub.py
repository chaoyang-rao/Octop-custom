"""Hub-mode aggregated daily briefs and shared private Feishu suggestion delivery."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from octop.infra.briefs.runner import (
    DailyBriefService,
    agent_can_host_brief_hub,
    next_brief_schedule_label,
)
from octop.infra.briefs.suggestion import BRIEF_SUB_CONFIRM
from octop.infra.crypto.fernet import encrypt_json
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle

_DUE = datetime(2026, 12, 28, 0, 35, tzinfo=UTC)  # Monday 08:35 Asia/Shanghai
_DAYTIME = datetime(2026, 12, 28, 2, 0, tzinfo=UTC)
_INTERACTIVE_OK = {"code": 0, "data": {"msg_type": "interactive", "message_id": "om_hub"}}
_STABLE = (
    "[ALL_STABLE]\n## 平稳项\n### 质退率\n**0.8%**，环比持平。\n"
    "口径：12 月第 4 周。\n## 水位线与口径说明\n截至 12 月 27 日。"
)
_ANOMALY = (
    "[ANOMALY]\n## 异常项\n### 负利润\n**12 台**，环比上升。\n"
    "口径：12 月第 4 周。\n## 水位线与口径说明\n截至 12 月 27 日。"
)


@pytest.fixture
def repos(tmp_path: Path) -> RepoBundle:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    bundle = RepoBundle.from_pool(pool)
    yield bundle
    pool.close()


def _bind_feishu(repos: RepoBundle, user_id: int, union_id: str) -> None:
    repos.secret_repo.set(
        f"enterprise.board_sender.{user_id}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": union_id, "tenant_key": "t1"},
        ),
    )


def _gateway() -> MagicMock:
    gw = MagicMock()
    channel = MagicMock()
    channel.channel_type = "feishu"
    channel._running = True
    gw._channel_manager.get_channel.return_value = channel
    gw.channel_manager = gw._channel_manager
    gw._held_channels = {}
    gw._instance_id = "node-a"
    gw.push_text_from_session = AsyncMock()
    return gw


def _hold_channel(repos: RepoBundle, gw: MagicMock, channel_id: str) -> None:
    claimed = repos.channel_repo.claim_runtime_lease(channel_id, owner="node-a", lease_seconds=120)
    if claimed is None:
        claimed = repos.channel_repo.get(channel_id)
    assert claimed is not None
    held = dict(getattr(gw, "_held_channels", {}) or {})
    held[channel_id] = SimpleNamespace(
        token=str(claimed.runtime_lease_token or ""),
        generation=claimed.runtime_generation,
    )
    gw._held_channels = held


def _seed_hub(repos: RepoBundle) -> tuple[int, str, str, str]:
    user_id = repos.user_repo.create(username="alice", password_hash="hash1", role="user")
    repos.agent_repo.create(agent_id="hub_xiaotong", name="小通", user_id=user_id)
    repos.agent_repo.create(agent_id="exp_quality", name="售后质量专家 · 2a48f3dd", user_id=user_id)
    repos.agent_repo.create(agent_id="exp_profit", name="负利润专家-319cce93", user_id=user_id)
    repos.channel_repo.create(
        channel_id="ch_hub",
        agent_id="hub_xiaotong",
        user_id=user_id,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    _bind_feishu(repos, user_id, "on_alice")
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id="hub_xiaotong",
        preferences={"brief_hub_mode": True},
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id="exp_quality",
        template_key="tpl_quality",
        template_title="质退率追踪",
        canonical_prompt="查质退率",
    )
    repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id="exp_profit",
        template_key="tpl_profit",
        template_title="负利润追踪",
        canonical_prompt="查负利润",
    )
    return user_id, "hub_xiaotong", "exp_quality", "exp_profit"


async def _gen_by_agent(uid: int, agent_id: str, _prompt: str, _subs: Any, _pref: Any) -> str:
    if agent_id == "exp_profit":
        return _ANOMALY
    return _STABLE


@pytest.mark.asyncio
async def test_hub_aggregates_one_card_anomaly_first_and_isolates_failures(
    repos: RepoBundle,
) -> None:
    user_id, hub_id, _quality, profit = _seed_hub(repos)
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")

    async def gen(uid: int, agent_id: str, prompt: str, subs: Any, pref: Any) -> str:
        if agent_id == profit:
            raise RuntimeError("source timeout")
        return await _gen_by_agent(uid, agent_id, prompt, subs, pref)

    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai", brief_generator=gen)
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        result = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert result.status == "pushed" and result.delivered is True
    assert result.has_anomaly is True
    send.assert_awaited_once()
    card = send.await_args.args[2].card
    dumped = json.dumps(card, ensure_ascii=False)
    assert card["config"]["wide_screen_mode"] is True
    assert card["header"]["template"] == "orange"
    assert "异常关注" in dumped
    assert "▸ 负利润**\\n• <font color='red'>**来源暂不可用" in dumped
    assert "▸ 售后质量**\\n• **质退率" in dumped
    assert dumped.index("异常关注") < dumped.index("平稳追踪")
    assert send.await_args.args[2].receive_id == "on_alice"

    again = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert again.status == "already_pushed"


@pytest.mark.asyncio
async def test_hub_skips_revoked_expert_and_honors_only_on_anomaly_and_dry_run(
    repos: RepoBundle,
) -> None:
    user_id, hub_id, quality, profit = _seed_hub(repos)
    owner = repos.user_repo.create(username="owner", password_hash="hash2", role="user")
    repos.agent_repo.create(agent_id="exp_shared", name="共享专家", user_id=owner)
    repos.agent_repo.set_shared("exp_shared", True)
    repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id="exp_shared",
        template_key="tpl_shared",
        template_title="共享追踪",
        canonical_prompt="查共享",
    )
    repos.agent_repo.set_shared("exp_shared", False)

    async def gen_stable(uid: int, agent_id: str, prompt: str, subs: Any, pref: Any) -> str:
        assert agent_id != "exp_shared"
        return _STABLE

    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=gen_stable,
    )
    dry = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, dry_run=True, now_utc=_DUE)
    assert dry.status == "dry_run" and dry.delivered is False
    assert "tpl_shared" not in {item["template_key"] for item in dry.items}
    assert {item["template_key"] for item in dry.items} == {"tpl_quality", "tpl_profit"}

    repos.user_brief_repo.upsert_preference(user_id=user_id, agent_id=hub_id, only_on_anomaly=True)
    skipped = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert skipped.status == "skipped_no_anomaly" and skipped.delivered is False
    assert quality and profit


@pytest.mark.asyncio
async def test_hub_due_run_skips_child_expert_independent_push(repos: RepoBundle) -> None:
    user_id, hub_id, quality, _profit = _seed_hub(repos)
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=quality,
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen_by_agent,
    )
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        results = await svc.run_due_briefs(now_utc=_DUE, use_live_agent=False)
    assert [item.agent_id for item in results] == [hub_id]
    assert results[0].status == "pushed"
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_suggestion_falls_back_to_hub_channel_and_confirm_joins_hub(
    repos: RepoBundle,
) -> None:
    user_id, hub_id, _quality, profit = _seed_hub(repos)
    row = repos.user_brief_repo.upsert_observed_subscription(
        user_id=user_id,
        agent_id=profit,
        template_key="tpl_suggest",
        template_title="负利润建议",
        canonical_prompt="查负利润",
        tool_blueprint=[],
        hit_count=5,
        last_asked_at=1_800_000_000,
        promote_to_suggested=True,
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 1
    assert send.await_args.args[1] == "ch_hub"
    push = send.await_args.args[2]
    assert push.receive_id == "on_alice"
    suggestion_actions = next(
        elem["actions"] for elem in push.card["elements"] if elem.get("tag") == "action"
    )
    assert suggestion_actions[0]["value"]["agent_id"] == profit

    denied = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": row.subscription_id,
            "user_id": user_id,
            "agent_id": profit,
            "operator_union_id": "on_other",
        }
    )
    assert denied["toast"]["type"] == "error"

    ok = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": row.subscription_id,
            "user_id": user_id,
            "agent_id": profit,
            "operator_union_id": "on_alice",
        }
    )
    dumped = json.dumps(ok["card"]["data"], ensure_ascii=False)
    assert dumped.count("✅ 已生效 · 加入每日总早报") == 1
    assert "已添加：**负利润建议**（负利润）" in dumped
    assert "总早报共生效 **3 项**订阅" in dumped
    assert "下次推送：**" in dumped and "08:30**" in dumped
    assert "319cce93" not in dumped
    replay = svc.handle_feishu_card_action(
        suggestion_actions[0]["value"]
        | {
            "operator_union_id": "on_alice",
        }
    )
    assert replay["card"] == ok["card"]
    assert repos.user_brief_repo.get_subscription(user_id, profit, row.subscription_id).status == (
        "subscribed"
    )
    child_pref = repos.user_brief_repo.get_preference(user_id, profit)
    assert child_pref.daily_brief_enabled is False
    assert repos.user_brief_repo.get_preference(user_id, hub_id).daily_brief_enabled is True


@pytest.mark.asyncio
async def test_single_expert_mode_still_enables_own_brief(repos: RepoBundle) -> None:
    user_id = repos.user_repo.create(username="alice", password_hash="hash1", role="user")
    repos.agent_repo.create(agent_id="exp_quality", name="售后质量专家 · 2a48f3dd", user_id=user_id)
    repos.channel_repo.create(
        channel_id="ch_feishu_1",
        agent_id="exp_quality",
        user_id=user_id,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    _bind_feishu(repos, user_id, "on_alice")
    row = repos.user_brief_repo.upsert_observed_subscription(
        user_id=user_id,
        agent_id="exp_quality",
        template_key="tpl_a",
        template_title="质退率追踪",
        canonical_prompt="查质退率",
        tool_blueprint=[],
        hit_count=4,
        last_asked_at=int(time.time()),
        promote_to_suggested=True,
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    ok = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": row.subscription_id,
            "user_id": user_id,
            "agent_id": "exp_quality",
            "operator_union_id": "on_alice",
        }
    )
    assert "已加入每日早报" in json.dumps(ok["card"]["data"], ensure_ascii=False)
    assert repos.user_brief_repo.get_preference(user_id, "exp_quality").daily_brief_enabled is True


def test_inferred_and_partial_preference_updates_keep_hub_keys(repos: RepoBundle) -> None:
    user_id, hub_id, _quality, _profit = _seed_hub(repos)
    changed = repos.user_brief_repo.update_inferred_preferences(
        user_id=user_id,
        agent_id=hub_id,
        inferred={"style": "结论优先"},
    )
    assert changed is True
    prefs = repos.user_brief_repo.get_preference(user_id, hub_id).preferences
    assert prefs["brief_hub_mode"] is True
    assert prefs["style"] == "结论优先"


@pytest.mark.asyncio
async def test_hub_skips_source_disabled_during_previous_source(repos: RepoBundle) -> None:
    user_id, hub_id, quality, profit = _seed_hub(repos)
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    seen: list[str] = []

    async def gen(uid: int, agent_id: str, prompt: str, subs: Any, pref: Any) -> str:
        seen.append(agent_id)
        if len(seen) == 1:
            other = profit if agent_id == quality else quality
            repos.agent_repo.set_enabled(other, False)
        return _STABLE

    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai", brief_generator=gen)
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        result = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert result.status == "pushed"
    assert len(seen) == 1
    dumped = json.dumps(send.await_args.args[2].card, ensure_ascii=False)
    skipped_name = "负利润" if seen[0] == quality else "售后质量"
    assert skipped_name not in dumped
    assert "来源暂不可用" not in dumped


@pytest.mark.asyncio
async def test_hub_whitelist_does_not_claim_or_suppress_uncovered_expert(
    repos: RepoBundle,
) -> None:
    user_id, hub_id, quality, profit = _seed_hub(repos)
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=hub_id,
        preferences={"brief_hub_mode": True, "aggregate_agent_ids": [quality]},
    )
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=profit,
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    row = repos.user_brief_repo.upsert_observed_subscription(
        user_id=user_id,
        agent_id=profit,
        template_key="tpl_suggest_profit",
        template_title="负利润建议",
        canonical_prompt="查负利润",
        tool_blueprint=[],
        hit_count=5,
        last_asked_at=1_800_000_000,
        promote_to_suggested=True,
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen_by_agent,
    )
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        results = await svc.run_due_briefs(now_utc=_DUE, use_live_agent=False)
    ran = {item.agent_id for item in results}
    assert hub_id in ran
    assert profit in ran
    assert quality not in ran

    ok = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": row.subscription_id,
            "user_id": user_id,
            "agent_id": profit,
            "operator_union_id": "on_alice",
        }
    )
    dumped = json.dumps(ok["card"]["data"], ensure_ascii=False)
    assert "已加入每日早报" in dumped
    assert "总早报" not in dumped
    assert repos.user_brief_repo.get_preference(user_id, profit).daily_brief_enabled is True


@pytest.mark.asyncio
async def test_hub_source_timeout_isolates_and_still_builds_card(repos: RepoBundle) -> None:
    user_id, hub_id, _quality, profit = _seed_hub(repos)
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")

    async def gen(uid: int, agent_id: str, prompt: str, subs: Any, pref: Any) -> str:
        if agent_id == profit:
            await asyncio.sleep(0.2)
            return _ANOMALY
        return _STABLE

    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=gen,
        per_source_timeout_seconds=0.05,
    )
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        result = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert result.status == "pushed" and result.delivered is True
    dumped = json.dumps(send.await_args.args[2].card, ensure_ascii=False)
    assert "▸ 负利润**\\n• <font color='red'>**来源暂不可用" in dumped
    assert "▸ 售后质量**\\n• **质退率" in dumped


@pytest.mark.asyncio
async def test_hub_suggestion_card_uses_custom_hub_push_time(repos: RepoBundle) -> None:
    user_id, hub_id, _quality, profit = _seed_hub(repos)
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=hub_id,
        push_time="09:00",
        weekdays_only=True,
    )
    repos.user_brief_repo.upsert_observed_subscription(
        user_id=user_id,
        agent_id=profit,
        template_key="tpl_suggest",
        template_title="负利润建议",
        canonical_prompt="查负利润",
        tool_blueprint=[],
        hit_count=5,
        last_asked_at=1_800_000_000,
        promote_to_suggested=True,
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 1
    dumped = json.dumps(send.await_args.args[2].card, ensure_ascii=False)
    assert "工作日 09:00" in dumped
    assert "08:30" not in dumped


def test_enabling_new_hub_clears_previous_hub_flag(repos: RepoBundle) -> None:
    user_id, hub_id, quality, _profit = _seed_hub(repos)
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=quality,
        preferences={"brief_hub_mode": True},
        daily_brief_enabled=True,
    )
    assert (
        repos.user_brief_repo.get_preference(user_id, hub_id).preferences["brief_hub_mode"] is False
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    selected = svc._user_enabled_brief_hub(user_id)
    assert selected is not None and selected.agent_id == quality


@pytest.mark.asyncio
async def test_hub_drops_earlier_source_disabled_before_final_card(repos: RepoBundle) -> None:
    user_id, hub_id, quality, profit = _seed_hub(repos)
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    seen: list[str] = []

    async def gen(uid: int, agent_id: str, prompt: str, subs: Any, pref: Any) -> str:
        seen.append(agent_id)
        if len(seen) == 2:
            repos.agent_repo.set_enabled(seen[0], False)
        return _STABLE

    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai", brief_generator=gen)
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        result = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert result.status == "pushed"
    assert len(seen) == 2
    dumped = json.dumps(send.await_args.args[2].card, ensure_ascii=False)
    dropped_name = "售后质量" if seen[0] == quality else "负利润"
    kept_name = "负利润" if seen[0] == quality else "售后质量"
    assert dropped_name not in dumped
    assert kept_name in dumped
    assert quality and profit


@pytest.mark.asyncio
async def test_hub_capacity_overflow_does_not_suppress_child_dispatch(repos: RepoBundle) -> None:
    user_id, hub_id, quality, profit = _seed_hub(repos)
    repos.agent_repo.create(agent_id="exp_overflow", name="超容专家", user_id=user_id)
    repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id="exp_overflow",
        template_key="tpl_overflow",
        template_title="超容追踪",
        canonical_prompt="查超容",
    )
    for idx in range(8):
        repos.user_brief_repo.create_manual_subscription(
            user_id=user_id,
            agent_id=quality,
            template_key=f"tpl_fill_{idx}",
            template_title=f"填充{idx}",
            canonical_prompt=f"查填充{idx}",
        )
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id="exp_overflow",
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=profit,
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen_by_agent,
    )
    collected = svc._collect_hub_subscriptions(
        user_id=user_id,
        hub_agent_id=hub_id,
        pref=repos.user_brief_repo.get_preference(user_id, hub_id),
    )
    collected_agents = {item.agent_id for item in collected}
    assert "exp_overflow" not in collected_agents
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        results = await svc.run_due_briefs(now_utc=_DUE, use_live_agent=False)
    ran = {item.agent_id for item in results}
    assert hub_id in ran
    assert "exp_overflow" in ran


@pytest.mark.asyncio
async def test_direct_suggestion_card_shows_hub_0910_schedule(repos: RepoBundle) -> None:
    user_id, hub_id, _quality, profit = _seed_hub(repos)
    repos.channel_repo.create(
        channel_id="ch_profit",
        agent_id=profit,
        user_id=user_id,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=hub_id,
        push_time="09:10",
        weekdays_only=True,
    )
    repos.user_brief_repo.upsert_observed_subscription(
        user_id=user_id,
        agent_id=profit,
        template_key="tpl_suggest_direct",
        template_title="负利润建议",
        canonical_prompt="查负利润",
        tool_blueprint=[],
        hit_count=5,
        last_asked_at=1_800_000_000,
        promote_to_suggested=True,
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    _hold_channel(repos, gw, "ch_profit")
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 1
    assert send.await_args.args[1] == "ch_profit"
    dumped = json.dumps(send.await_args.args[2].card, ensure_ascii=False)
    assert "工作日 09:10" in dumped
    assert "总早报" in dumped
    assert "08:30" not in dumped


def test_shared_expert_cannot_host_private_hub(repos: RepoBundle) -> None:
    user_id, hub_id, _quality, _profit = _seed_hub(repos)
    repos.agent_repo.set_shared(hub_id, True)
    row = repos.agent_repo.get(hub_id)
    assert row is not None
    assert agent_can_host_brief_hub(row, user_id) is False
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    assert svc._user_enabled_brief_hub(user_id) is None


@pytest.mark.asyncio
async def test_hub_pre_send_check_rejects_source_revoked_during_rate_wait(
    repos: RepoBundle,
) -> None:
    user_id, hub_id, quality, _profit = _seed_hub(repos)
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen_by_agent,
    )

    async def send_after_revoke(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        repos.agent_repo.set_enabled(quality, False)
        check = kwargs.get("pre_send_check")
        assert callable(check)
        if not check():
            raise RuntimeError("feishu channel 'ch_hub' lease lost")
        return _INTERACTIVE_OK

    with patch("octop.infra.briefs.runner.send_feishu_card", send_after_revoke):
        result = await svc.run_for_user_agent(user_id=user_id, agent_id=hub_id, now_utc=_DUE)
    assert result.status == "error" and result.delivered is False
    assert repos.user_brief_repo.get_push_log(user_id, hub_id, "2026-12-28") is None


@pytest.mark.asyncio
async def test_hub_partial_capacity_keeps_overflow_child_dispatch(repos: RepoBundle) -> None:
    user_id, hub_id, quality, profit = _seed_hub(repos)
    older = repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id=quality,
        template_key="tpl_quality_old",
        template_title="旧质退率",
        canonical_prompt="查旧质退率",
    )
    for idx in range(7):
        repos.user_brief_repo.create_manual_subscription(
            user_id=user_id,
            agent_id=profit,
            template_key=f"tpl_profit_{idx}",
            template_title=f"负利润{idx}",
            canonical_prompt=f"查负利润{idx}",
        )
    newer = repos.user_brief_repo.create_manual_subscription(
        user_id=user_id,
        agent_id=quality,
        template_key="tpl_quality_new",
        template_title="新质退率",
        canonical_prompt="查新质退率",
    )
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=quality,
        daily_brief_enabled=True,
        push_time="08:30",
        delivery_channel="feishu",
    )
    gw = _gateway()
    _hold_channel(repos, gw, "ch_hub")
    svc = DailyBriefService(
        repos=repos,
        gateway=gw,
        timezone="Asia/Shanghai",
        brief_generator=_gen_by_agent,
    )
    collected_ids = {
        item.subscription_id
        for item in svc._collect_hub_subscriptions(
            user_id=user_id,
            hub_agent_id=hub_id,
            pref=repos.user_brief_repo.get_preference(user_id, hub_id),
        )
    }
    assert newer.subscription_id in collected_ids
    assert older.subscription_id not in collected_ids
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        results = await svc.run_due_briefs(now_utc=_DUE, use_live_agent=False)
    assert any(item.agent_id == quality for item in results)
    preview = await svc.run_for_user_agent(
        user_id=user_id, agent_id=quality, dry_run=True, now_utc=_DUE
    )
    overflow_ids = {item["subscription_id"] for item in preview.items}
    assert older.subscription_id in overflow_ids
    assert newer.subscription_id not in overflow_ids


def test_postgresql_hub_upsert_locks_user_row(
    repos: RepoBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, hub_id, _quality, _profit = _seed_hub(repos)
    executed: list[str] = []
    real_transaction = repos.user_brief_repo._db.transaction

    from contextlib import contextmanager

    class _ConnProxy:
        def __init__(self, conn: Any) -> None:
            self._conn = conn

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> Any:
            executed.append(sql)
            if "FOR UPDATE" in sql:
                return self._conn.execute("SELECT id FROM users WHERE id = ?", params)
            return self._conn.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

    @contextmanager
    def tracking_transaction():
        with real_transaction() as conn:
            yield _ConnProxy(conn)

    monkeypatch.setattr(repos.user_brief_repo._db, "dialect", "postgresql")
    monkeypatch.setattr(repos.user_brief_repo._db, "transaction", tracking_transaction)
    repos.user_brief_repo.upsert_preference(
        user_id=user_id,
        agent_id=hub_id,
        preferences={"brief_hub_mode": True},
    )
    assert any("FOR UPDATE" in sql for sql in executed)


def test_next_brief_schedule_uses_configured_timezone_and_weekdays(repos: RepoBundle) -> None:
    user_id, hub_id, _, _ = _seed_hub(repos)
    pref = repos.user_brief_repo.get_preference(user_id, hub_id)
    for now, expected in [
        (datetime(2026, 12, 25, 0, 10, tzinfo=UTC), "2026-12-25 周五 08:30"),
        (datetime(2026, 12, 25, 1, 10, tzinfo=UTC), "2026-12-28 周一 08:30"),
        (datetime(2026, 12, 27, 10, 10, tzinfo=UTC), "2026-12-28 周一 08:30"),
    ]:
        assert (
            next_brief_schedule_label(pref, now_utc=now, timezone_name="Asia/Shanghai") == expected
        )
