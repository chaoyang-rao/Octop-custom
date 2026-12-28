"""Feishu one-tap daily brief suggestion cards: push guards and click handling."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from octop.infra.briefs.runner import DailyBriefService
from octop.infra.briefs.suggestion import (
    BRIEF_SUB_CONFIRM,
    BRIEF_SUB_DISMISS,
    build_suggestion_card,
    build_suggestion_result_card,
)
from octop.infra.crypto.fernet import encrypt_json
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle
from octop.infra.gateway.feishu_delivery import FeishuCardPush, send_feishu_card

_DAYTIME = datetime(2026, 12, 28, 2, 0, tzinfo=UTC)  # 10:00 Asia/Shanghai
_NIGHT = datetime(2026, 12, 28, 15, 30, tzinfo=UTC)  # 23:30 Asia/Shanghai
_INTERACTIVE_OK = {"code": 0, "data": {"msg_type": "interactive", "message_id": "om_1"}}


@pytest.fixture
def repos(tmp_path: Path) -> RepoBundle:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    bundle = RepoBundle.from_pool(pool)
    yield bundle
    pool.close()


def _seed(repos: RepoBundle) -> tuple[int, int, str]:
    u1 = repos.user_repo.create(username="alice", password_hash="hash1", role="user")
    u2 = repos.user_repo.create(username="bob", password_hash="hash2", role="user")
    repos.agent_repo.create(agent_id="exp_quality", name="售后质量专家", user_id=u1)
    repos.channel_repo.create(
        channel_id="ch_feishu_1",
        agent_id="exp_quality",
        user_id=u1,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    return u1, u2, "exp_quality"


def _bind_feishu(repos: RepoBundle, user_id: int, union_id: str) -> None:
    repos.secret_repo.set(
        f"enterprise.board_sender.{user_id}",
        encrypt_json(
            repos.secret_repo,
            "enterprise_identity_fernet",
            {"union_id": union_id, "tenant_key": "t1"},
        ),
    )


def _suggest(
    repos: RepoBundle,
    *,
    user_id: int,
    agent_id: str,
    template_key: str,
    title: str,
    hit_count: int = 4,
) -> str:
    row = repos.user_brief_repo.upsert_observed_subscription(
        user_id=user_id,
        agent_id=agent_id,
        template_key=template_key,
        template_title=title,
        canonical_prompt=title,
        tool_blueprint=[],
        hit_count=hit_count,
        last_asked_at=1_800_000_000,
        promote_to_suggested=True,
    )
    assert row.status == "suggested"
    return row.subscription_id


def _gateway() -> MagicMock:
    gw = MagicMock()
    channel = MagicMock()
    channel.channel_type = "feishu"
    channel._running = True
    gw._channel_manager.get_channel.return_value = channel
    gw._held_channels = {}
    gw._instance_id = "node-a"
    return gw


def _hold_channel(repos: RepoBundle, gw: MagicMock, channel_id: str = "ch_feishu_1") -> None:
    claimed = repos.channel_repo.claim_runtime_lease(channel_id, owner="node-a", lease_seconds=120)
    if claimed is None:
        claimed = repos.channel_repo.get(channel_id)
    assert claimed is not None
    assert claimed.runtime_lease_owner == "node-a"
    assert claimed.runtime_lease_token
    held = dict(getattr(gw, "_held_channels", {}) or {})
    held[channel_id] = SimpleNamespace(
        token=str(claimed.runtime_lease_token or ""),
        generation=claimed.runtime_generation,
    )
    gw._held_channels = held


def test_suggestion_card_json_has_confirm_and_dismiss_actions() -> None:
    card = build_suggestion_card(
        expert_name="售后质量专家",
        template_title="B/C端质退率",
        hit_count=5,
        subscription_id="sub_1",
        user_id=7,
        agent_id="exp_quality",
    )
    assert card["config"]["wide_screen_mode"] is True
    assert card["config"]["update_multi"] is True
    assert card["header"]["template"] == "turquoise"
    assert card["elements"][0]["tag"] == "column_set"
    assert card["elements"][0]["background_style"] == "yellow-50"
    assert card["header"]["title"]["content"] == "💡 发现你最近常关注这个问题"
    assert "近 14 天已问 5 次" in card["header"]["subtitle"]["content"]
    dumped = json.dumps(card, ensure_ascii=False)
    assert "B/C端质退率" in dumped
    assert "✅ 加入每日早报（工作日 08:30）" in dumped
    assert "暂不需要" in dumped
    actions = next(elem["actions"] for elem in card["elements"] if elem.get("tag") == "action")
    assert actions[0]["value"]["action"] == BRIEF_SUB_CONFIRM
    assert actions[1]["value"]["action"] == BRIEF_SUB_DISMISS
    confirmed = build_suggestion_result_card(confirmed=True, template_title="B/C端质退率")
    assert confirmed["header"]["template"] == "green"
    assert confirmed["config"]["update_multi"] is True
    assert "action" not in json.dumps(confirmed)
    dismissed = build_suggestion_result_card(confirmed=False, template_title="B/C端质退率")
    assert dismissed["header"]["template"] == "grey"
    assert dismissed["config"]["update_multi"] is True


def test_migration_036_adds_suggestion_card_column(repos: RepoBundle) -> None:
    with repos.db.connect() as conn:
        version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(user_brief_subscriptions)")}
    assert version == 38
    assert "suggestion_card_sent_at" in cols
    run_migrations(repos.db)
    with repos.db.connect() as conn:
        assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 38
        conn.execute("DROP INDEX IF EXISTS idx_user_brief_subscriptions_suggested_card")
    run_migrations(repos.db)
    with repos.db.connect() as conn:
        indexes = {r["name"] for r in conn.execute("PRAGMA index_list(user_brief_subscriptions)")}
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(user_brief_subscriptions)")}
    assert "idx_user_brief_subscriptions_suggested_card" in indexes
    assert "suggestion_card_sent_at" in cols


@pytest.mark.asyncio
async def test_push_suggestion_card_daytime_once_per_user(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_b", title="库存周转")
    gw = _gateway()
    _hold_channel(repos, gw)
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_NIGHT) == 0
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 1
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_awaited_once()
    push = send.await_args.args[2]
    assert push.receive_id == "on_alice"
    assert push.allow_text_fallback is False
    assert push.delivery_key == f"brief_sug:{sub_id}:2026-12-28"
    assert push.card["config"]["update_multi"] is True
    suggestion_actions = next(
        elem["actions"] for elem in push.card["elements"] if elem.get("tag") == "action"
    )
    assert suggestion_actions[0]["value"]["subscription_id"] == sub_id
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.suggestion_card_sent_at is not None
    other = repos.user_brief_repo.get_subscription_by_template(u1, agent_id, "tpl_b")
    assert other is not None and other.suggestion_card_sent_at is None


@pytest.mark.asyncio
async def test_push_skips_dismissed_and_subscription_cap(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    dismissed_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_d", title="已忽略项"
    )
    repos.user_brief_repo.set_subscription_status(
        user_id=u1, agent_id=agent_id, subscription_id=dismissed_id, status="dismissed"
    )
    for idx in range(5):
        repos.user_brief_repo.create_manual_subscription(
            user_id=u1,
            agent_id=agent_id,
            template_key=f"tpl_sub_{idx}",
            template_title=f"已订阅{idx}",
            canonical_prompt="查数据",
        )
    _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_new", title="新建议")
    gw = _gateway()
    _hold_channel(repos, gw)
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()


def test_confirm_enables_daily_brief_and_is_idempotent(repos: RepoBundle) -> None:
    u1, u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    _bind_feishu(repos, u2, "on_bob")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    denied = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_bob",
            "operator_open_id": "",
        }
    )
    assert denied["toast"]["type"] == "error"
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "suggested"

    ok = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_alice",
            "operator_open_id": "ou_alice",
        }
    )
    assert ok["toast"]["type"] == "success"
    assert ok["card"]["data"]["header"]["template"] == "green"
    assert "action" not in json.dumps(ok["card"]["data"])
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.status == "subscribed" and row.confirmed_at is not None
    pref = repos.user_brief_repo.get_preference(u1, agent_id)
    assert pref.daily_brief_enabled is True
    assert pref.push_time == "08:30"
    assert pref.weekdays_only is True
    assert pref.delivery_channel == "feishu"

    again = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_DISMISS,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_alice",
        }
    )
    assert again["card"]["data"]["header"]["template"] == "green"
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "subscribed"


def test_dismiss_is_permanent_and_updates_card(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    result = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_DISMISS,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_open_id": "ou_alice",
            "operator_union_id": "on_alice",
        }
    )
    assert result["toast"]["type"] == "success"
    assert result["card"]["data"]["header"]["template"] == "grey"
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.status == "dismissed"
    again = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_alice",
        }
    )
    assert again["card"]["data"]["header"]["template"] == "grey"
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "dismissed"
    assert repos.user_brief_repo.get_preference(u1, agent_id).daily_brief_enabled is False


def test_disabled_or_revoked_actor_cannot_use_old_card(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    payload = {
        "action": BRIEF_SUB_CONFIRM,
        "subscription_id": sub_id,
        "user_id": u1,
        "agent_id": agent_id,
        "operator_union_id": "on_alice",
    }
    repos.user_repo.set_disabled(u1, True)
    denied = svc.handle_feishu_card_action(payload)
    assert denied["toast"]["type"] == "error"
    assert "无权限" in denied["toast"]["content"]
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "suggested"

    repos.user_repo.set_disabled(u1, False)
    repos.agent_repo.set_enabled(agent_id, False)
    denied_agent = svc.handle_feishu_card_action(payload)
    assert "无权限" in denied_agent["toast"]["content"]
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "suggested"

    repos.agent_repo.set_enabled(agent_id, True)
    owner = repos.user_repo.create(username="owner", password_hash="hash3", role="user")
    repos.agent_repo.create(agent_id="exp_shared", name="共享专家", user_id=owner)
    repos.agent_repo.set_shared("exp_shared", True)
    repos.channel_repo.create(
        channel_id="ch_feishu_shared",
        agent_id="exp_shared",
        user_id=owner,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    shared_sub = _suggest(
        repos, user_id=u1, agent_id="exp_shared", template_key="tpl_s", title="共享建议"
    )
    repos.agent_repo.set_shared("exp_shared", False)
    revoked = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": shared_sub,
            "user_id": u1,
            "agent_id": "exp_shared",
            "operator_union_id": "on_alice",
        }
    )
    assert "无权限" in revoked["toast"]["content"]
    assert (
        repos.user_brief_repo.get_subscription(u1, "exp_shared", shared_sub).status == "suggested"
    )


@pytest.mark.asyncio
async def test_push_skips_disabled_user_and_revoked_expert(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪")
    gw = _gateway()
    _hold_channel(repos, gw)
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    repos.user_repo.set_disabled(u1, True)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()

    repos.user_repo.set_disabled(u1, False)
    owner = repos.user_repo.create(username="owner", password_hash="hash3", role="user")
    peer = repos.user_repo.create(username="peer", password_hash="hash4", role="user")
    _bind_feishu(repos, peer, "on_peer")
    repos.agent_repo.create(agent_id="exp_shared", name="共享专家", user_id=owner)
    repos.agent_repo.set_shared("exp_shared", True)
    repos.channel_repo.create(
        channel_id="ch_feishu_shared",
        agent_id="exp_shared",
        user_id=owner,
        kind="feishu",
        name="feishu",
        config_json="{}",
    )
    _suggest(repos, user_id=peer, agent_id="exp_shared", template_key="tpl_s", title="共享建议")
    repos.agent_repo.set_shared("exp_shared", False)
    gw = _gateway()
    _hold_channel(repos, gw, "ch_feishu_1")
    _hold_channel(repos, gw, "ch_feishu_shared")
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send.reset_mock()
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        sent = await svc.push_suggestion_cards(now_utc=_DAYTIME)
    assert sent == 1
    assert send.await_args.args[2].receive_id == "on_alice"


def test_confirm_preserves_custom_push_time_and_self_heals(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    repos.user_brief_repo.upsert_preference(
        user_id=u1,
        agent_id=agent_id,
        daily_brief_enabled=False,
        push_time="09:00",
        weekdays_only=False,
        only_on_anomaly=True,
        delivery_channel="web",
    )
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    ok = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_alice",
        }
    )
    pref = repos.user_brief_repo.get_preference(u1, agent_id)
    assert pref.daily_brief_enabled is True
    assert pref.push_time == "09:00"
    assert pref.weekdays_only is False
    assert pref.only_on_anomaly is True
    assert pref.delivery_channel == "web"
    dumped = json.dumps(ok["card"]["data"], ensure_ascii=False)
    assert "每天 09:00" in dumped
    assert "08:30" not in dumped

    repos.user_brief_repo.upsert_preference(
        user_id=u1, agent_id=agent_id, daily_brief_enabled=False
    )
    replay_confirm = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_alice",
        }
    )
    replay_dismiss = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_DISMISS,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_union_id": "on_alice",
        }
    )
    paused = "已订阅此主题（当前每日早报已暂停推送）"
    assert replay_confirm["card"]["data"]["header"]["template"] == "green"
    assert replay_dismiss["card"]["data"]["header"]["template"] == "green"
    assert paused in json.dumps(replay_confirm["card"]["data"], ensure_ascii=False)
    assert paused in json.dumps(replay_dismiss["card"]["data"], ensure_ascii=False)
    assert "自动推送" not in json.dumps(replay_confirm["card"]["data"], ensure_ascii=False)
    restored = repos.user_brief_repo.get_preference(u1, agent_id)
    assert restored.daily_brief_enabled is False
    assert restored.push_time == "09:00"
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "subscribed"


def test_claim_suggestion_card_is_exclusive_per_user(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    sub_a = _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="A")
    sub_b = _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_b", title="B")
    day_start = 1_800_000_000
    won: list[int | None] = []

    def _claim(subscription_id: str) -> None:
        won.append(
            repos.user_brief_repo.claim_suggestion_card_send(
                subscription_id=subscription_id,
                user_id=u1,
                day_start_ts=day_start,
                claimed_at=day_start + 10,
            )
        )

    threads = [
        threading.Thread(target=_claim, args=(sub_a,)),
        threading.Thread(target=_claim, args=(sub_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(1 for item in won if item is not None) == 1


@pytest.mark.asyncio
async def test_failed_or_noninteractive_send_releases_claim(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    gw = _gateway()
    _hold_channel(repos, gw)
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(side_effect=RuntimeError("feishu card delivery unconfirmed (code=-1)"))
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.suggestion_card_sent_at is not None
    assert send.await_args.args[2].delivery_key == f"brief_sug:{sub_id}:2026-12-28"

    send_reject = AsyncMock(side_effect=RuntimeError("feishu card rejected (code=230001)"))
    repos.user_brief_repo.release_suggestion_card_claim(
        subscription_id=sub_id, claimed_at=int(row.suggestion_card_sent_at)
    )
    with patch("octop.infra.briefs.runner.send_feishu_card", send_reject):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.suggestion_card_sent_at is None

    send_ok = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send_ok):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 1
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.suggestion_card_sent_at is not None
    assert send_ok.await_args.args[2].allow_text_fallback is False


@pytest.mark.asyncio
async def test_suggestion_card_delivery_does_not_fall_back_to_text() -> None:
    manager = MagicMock()
    channel = manager.get_channel.return_value
    channel.channel_type = "feishu"
    channel._acquire_rate_slot = AsyncMock()
    channel._send_message = AsyncMock(return_value={"code": 230001})
    push = FeishuCardPush(
        "on_verified",
        {"header": {"template": "turquoise"}},
        "请在飞书卡片中选择",
        allow_text_fallback=False,
    )
    with pytest.raises(RuntimeError, match="card rejected"):
        await send_feishu_card(manager, "ch1", push)
    channel._send_message.assert_awaited_once()
    assert channel._send_message.await_args.kwargs["msg_type"] == "interactive"


@pytest.mark.asyncio
async def test_push_skips_stopped_or_unleased_channel(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪")
    gw = _gateway()
    _hold_channel(repos, gw)
    gw._channel_manager.get_channel.return_value._running = False
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()

    gw = _gateway()
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()

    gw = _gateway()
    gw._held_channels = {
        "ch_feishu_1": SimpleNamespace(token="stale-token", generation=1),
    }
    with repos.db.transaction() as conn:
        conn.execute(
            "UPDATE channels SET runtime_lease_owner = NULL, runtime_lease_token = NULL, "
            "runtime_lease_until = NULL WHERE channel_id = ?",
            ("ch_feishu_1",),
        )
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()

    gw = _gateway()
    _hold_channel(repos, gw)
    with repos.db.transaction() as conn:
        conn.execute(
            "UPDATE channels SET runtime_lease_owner = ?, runtime_lease_until = ? "
            "WHERE channel_id = ?",
            ("node-b", int(time.time()) + 60, "ch_feishu_1"),
        )
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_skips_deleted_channel(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    _suggest(repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪")
    gw = _gateway()
    _hold_channel(repos, gw)
    with repos.db.transaction() as conn:
        conn.execute("DELETE FROM channels WHERE channel_id = ?", ("ch_feishu_1",))
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_skips_generation_mismatch_and_releases_presend_abort(
    repos: RepoBundle,
) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    gw = _gateway()
    _hold_channel(repos, gw)
    with repos.db.transaction() as conn:
        conn.execute(
            "UPDATE channels SET runtime_generation = runtime_generation + 1 WHERE channel_id = ?",
            ("ch_feishu_1",),
        )
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    send = AsyncMock(return_value=_INTERACTIVE_OK)
    with patch("octop.infra.briefs.runner.send_feishu_card", send):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    send.assert_not_awaited()

    gw = _gateway()
    _hold_channel(repos, gw)
    send_abort = AsyncMock(side_effect=RuntimeError("feishu channel 'ch_feishu_1' lease lost"))
    with patch("octop.infra.briefs.runner.send_feishu_card", send_abort):
        assert await svc.push_suggestion_cards(now_utc=_DAYTIME) == 0
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.suggestion_card_sent_at is None


@pytest.mark.asyncio
async def test_cancel_during_send_keeps_suggestion_claim(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    _bind_feishu(repos, u1, "on_alice")
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    gw = _gateway()
    _hold_channel(repos, gw)
    adapter = gw._channel_manager.get_channel.return_value
    adapter._acquire_rate_slot = AsyncMock()
    adapter._send_message = AsyncMock(side_effect=asyncio.CancelledError)
    svc = DailyBriefService(repos=repos, gateway=gw, timezone="Asia/Shanghai")
    with pytest.raises(asyncio.CancelledError):
        await svc.push_suggestion_cards(now_utc=_DAYTIME)
    row = repos.user_brief_repo.get_subscription(u1, agent_id, sub_id)
    assert row is not None and row.suggestion_card_sent_at is not None
    adapter._send_message.assert_awaited_once()


def test_open_id_compat_matches_verified_sso_subject(repos: RepoBundle) -> None:
    u1, _u2, agent_id = _seed(repos)
    repos.user_repo.set_sso(u1, sso_provider_id=None, sso_subject="ou_alice_sso")
    # Directly stash a verified open_id the same way SSO identities are stored.
    repos.settings_repo.set(
        f"enterprise.feishu.{u1}",
        json.dumps({"subject": "ou_alice_sso"}),
    )
    sub_id = _suggest(
        repos, user_id=u1, agent_id=agent_id, template_key="tpl_a", title="质退率追踪"
    )
    svc = DailyBriefService(repos=repos, gateway=_gateway(), timezone="Asia/Shanghai")
    result = svc.handle_feishu_card_action(
        {
            "action": BRIEF_SUB_CONFIRM,
            "subscription_id": sub_id,
            "user_id": u1,
            "agent_id": agent_id,
            "operator_open_id": "ou_alice_sso",
        }
    )
    assert result["toast"]["type"] == "success"
    assert repos.user_brief_repo.get_subscription(u1, agent_id, sub_id).status == "subscribed"
