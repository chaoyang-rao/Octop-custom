from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from octop_gateway.models import ChannelSubject, InboundMessage, TextContent

from octop.config import OctopConfig
from octop.infra.briefs.personal_feishu import PersonalFeishuDigest, SourceFetchStatus
from octop.infra.briefs.runner import DailyBriefService
from octop.infra.connectors.enterprise_catalog import build_snapshot
from octop.infra.connectors.enterprise_mcp_store import EnterpriseMcpStore
from octop.infra.connectors.proactive_discovery import ProbeRoundAborted
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.thread_messages import ThreadMessageInput
from octop.infra.db.services import build_shared_services
from octop.infra.gateway.process.processor import GlobalProcessor
from octop.infra.gateway.slash.dispatcher import SlashDispatcher
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.proactive.contracts import ProactiveFinding
from octop.infra.proactive.engine import ScanInput
from octop.infra.proactive.service import ProactiveAdvisorService
from octop.infra.utils.paths import PathLayout

ZONE = ZoneInfo("Asia/Shanghai")
NOW = int(datetime(2026, 12, 28, 13, tzinfo=ZONE).timestamp())
HUB = "private-hub"
CHANNEL = "private-feishu"
SESSION = f"{HUB}:feishu:ou_owner:dm"
THREAD = "private-thread"


@dataclass
class AdvisorFixture:
    advisor: ProactiveAdvisorService
    send: AsyncMock


@pytest.fixture
def delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[AdvisorFixture]:
    pool = SqlitePool(tmp_path / "test.sqlite")
    run_migrations(pool)
    services = build_shared_services(db=pool, paths=PathLayout(tmp_path), config=OctopConfig())
    gateway = MagicMock()
    gateway.processor.hitl_coordinator.store.resolve_for_session.return_value = None
    channel = MagicMock(channel_type="feishu")
    channel._acquire_rate_slot = AsyncMock()
    send = AsyncMock(return_value={"code": 0, "data": {"message_id": "om_sent"}})
    channel._send_message = send
    gateway.channel_manager.get_channel.return_value = channel
    agents = MagicMock()
    agents.is_agent_active.return_value = False
    briefs = DailyBriefService(repos=services.repos, gateway=gateway)
    worker = ProactiveAdvisorService(
        services=services, gateway=gateway, briefs=briefs, agent_manager=agents
    )
    monkeypatch.setattr(briefs, "_channel_held_locally", lambda channel_id: channel_id == CHANNEL)
    monkeypatch.setattr(worker.engine, "clock", lambda: NOW)
    try:
        yield AdvisorFixture(worker, send)
    finally:
        pool.close()


def seed_hub(advisor: ProactiveAdvisorService, *, verified_id: str, last_active: int) -> int:
    repos = advisor._repos
    uid = repos.user_repo.create(username="owner", password_hash="hash", role="admin")
    repos.agent_repo.create(agent_id=HUB, user_id=uid, name="Private hub")
    repos.user_brief_repo.upsert_preference(
        user_id=uid,
        agent_id=HUB,
        daily_brief_enabled=True,
        delivery_channel="feishu",
        preferences={"brief_hub_mode": True},
    )
    repos.settings_repo.set(f"enterprise.feishu.{uid}", f'{{"subject":"{verified_id}"}}')
    repos.channel_repo.create(
        channel_id=CHANNEL,
        agent_id=HUB,
        user_id=uid,
        kind="feishu",
        name="Private app",
        config_json="{}",
    )
    repos.thread_repo.insert(
        thread_id=THREAD,
        agent_id=HUB,
        user_id=uid,
        channel_type="feishu",
        session_key=SESSION,
        title="盘点私聊",
        last_active=last_active,
    )
    routing = {"channel_type": "feishu", "channel_id": CHANNEL}
    if verified_id.startswith("on_"):
        routing["sender_union_id"] = verified_id
    repos.session_repo.upsert(
        session_key=SESSION,
        agent_id=HUB,
        user_id=uid,
        channel_type="feishu",
        chat_type="dm",
        channel_chat_type="p2p",
        channel_subject_id="ou_owner",
        channel_metadata=routing,
        channel_id=CHANNEL,
        thread_id=THREAD,
    )
    with repos.db.transaction() as conn:
        conn.execute("UPDATE sessions SET updated_at=? WHERE session_key=?", (NOW - 3600, SESSION))
    return uid


def pending_finding(advisor: ProactiveAdvisorService, uid: int) -> ProactiveFinding:
    [finding] = advisor.engine.discover(
        uid,
        HUB,
        ScanInput(
            tasks=[
                {
                    "source_id": "tasks",
                    "source_name": "任务",
                    "task_id": "t1",
                    "title": "盘点",
                    "status": "open",
                    "due_at": NOW + 3600,
                },
            ]
        ),
        now=NOW,
    )
    return finding


@pytest.mark.asyncio
async def test_recent_thread_activity_blocks_c7_and_intraday_with_old_session(
    delivery: AdvisorFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    advisor, send = delivery.advisor, delivery.send
    last_user_at = NOW - 6000
    uid = seed_hub(advisor, verified_id="on_owner", last_active=last_user_at)
    repos = advisor._repos
    processor = GlobalProcessor(
        agent_manager=advisor._agents,
        thread_registry=ThreadRegistry(
            session_repo=repos.session_repo, thread_repo=repos.thread_repo
        ),
        audit_repo=repos.audit_repo,
        agent_repo=repos.agent_repo,
        user_repo=repos.user_repo,
        connector_repo=repos.connector_repo,
        dispatcher=SlashDispatcher(),
    )
    monkeypatch.setattr("octop.infra.db.repos.threads.now_ts", lambda: NOW - 119)
    monkeypatch.setattr(
        "octop.infra.gateway.process.processor.media_backend_for_agent", lambda *_: None
    )
    monkeypatch.setattr(
        "octop.infra.gateway.process.processor.build_content_from_message",
        AsyncMock(side_effect=RuntimeError("stop before model")),
    )

    # The existing binding and routing metadata are unchanged on this inbound turn.
    message = InboundMessage(
        channel_id=CHANNEL,
        channel_type="feishu",
        tenant_id=HUB,
        channel_subject=ChannelSubject(subject_id="ou_owner"),
        content=[TextContent(text="继续盘点")],
        metadata={"sender_union_id": "on_owner"},
    )
    with pytest.raises(RuntimeError, match="stop before model"):
        async for _ in processor(message):
            pass
    session = repos.session_repo.get(SESSION)
    thread = repos.thread_repo.get(THREAD)
    assert session is not None and session.updated_at == NOW - 3600
    assert thread is not None and thread.last_active == NOW - 119

    repos.thread_message_repo.append_if_ready(
        THREAD, [ThreadMessageInput("m1", "human", '{"content":"盘点草稿"}', last_user_at)]
    )
    loop = {"session_id": SESSION, "user_id": uid, "hub_agent_id": HUB, "message_id": "m1"}
    state = advisor._loop_state(loop, NOW)
    assert state is not None and state.typing and state.latest_user_at == last_user_at
    state = advisor._loop_state(loop, NOW + 1)
    assert state is not None and not state.typing

    hub = repos.user_brief_repo.get_preference(uid, HUB)
    finding = pending_finding(advisor, uid)
    for now, expected in ((NOW, 0), (NOW + 1, 1)):
        reservation = advisor.engine.reserve_delivery(
            uid,
            HUB,
            kind="intraday",
            delivery_key="typing",
            finding_ids=[finding["finding_id"]],
            now=now,
        )
        assert reservation is not None
        await advisor._send_finding(hub, (CHANNEL, "on_owner"), finding, "typing", reservation, now)
        assert send.await_count == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("label_only", [False, True])
async def test_calendar_guard_across_midnight(
    delivery: AdvisorFixture, monkeypatch: pytest.MonkeyPatch, label_only: bool
) -> None:
    advisor = delivery.advisor
    start = datetime(2026, 12, 28, 23, tzinfo=ZONE)
    end = datetime(2026, 12, 29, 1, 0, 17, tzinfo=ZONE)
    monkeypatch.setattr(
        advisor._calendar,
        "_run_cli_json",
        AsyncMock(
            return_value={
                "data": {
                    "items": [
                        {
                            "summary": "跨夜会议",
                            "start_time": start.isoformat(),
                            "end_time": end.isoformat(),
                        }
                    ]
                },
            }
        ),
    )
    [event], _ = await advisor._calendar._fetch_calendar("unused", {}, now=start, tz=ZONE)
    assert event.end_ts == int(end.timestamp())
    assert event.end_label == "01:00"
    if label_only:
        event = replace(event, end_ts=None)
    digest = PersonalFeishuDigest(
        1,
        "2026-12-28",
        str(ZONE),
        "2026-12-28 23:30",
        ("calendar",),
        True,
        calendar_events=(event,),
        source_statuses=(SourceFetchStatus("calendar", True),),
    )
    monkeypatch.setattr(advisor._calendar, "collect", AsyncMock(return_value=digest))
    assert await advisor._calendar_is_clear(1, int(start.timestamp()) - 1)
    assert not await advisor._calendar_is_clear(1, int((start + timedelta(minutes=30)).timestamp()))
    assert not await advisor._calendar_is_clear(1, int((end - timedelta(minutes=30)).timestamp()))
    assert await advisor._calendar_is_clear(1, int(end.timestamp()) - 1) is label_only
    assert await advisor._calendar_is_clear(1, int(end.timestamp()))


@pytest.mark.asyncio
async def test_intraday_preflight_revalidates_and_delivers_to_verified_open_id(
    delivery: AdvisorFixture,
) -> None:
    advisor, send = delivery.advisor, delivery.send
    uid = seed_hub(advisor, verified_id="ou_owner", last_active=NOW - 600)
    repos = advisor._repos
    hub = repos.user_brief_repo.get_preference(uid, HUB)
    target = advisor._private_target(uid, HUB)
    assert target == (CHANNEL, "ou_owner")
    finding = pending_finding(advisor, uid)
    key = f"enterprise.feishu.{uid}"
    for verified_id, expected in (("ou_other", 0), ("ou_owner", 1)):
        repos.settings_repo.set(key, f'{{"subject":"{verified_id}"}}')
        reservation = advisor.engine.reserve_delivery(
            uid,
            HUB,
            kind="intraday",
            delivery_key="open-id",
            finding_ids=[finding["finding_id"]],
            now=NOW,
        )
        assert reservation is not None
        await advisor._send_finding(hub, target, finding, "open-id", reservation, NOW)
        assert send.await_count == expected
    assert send.await_args is not None
    assert send.await_args.kwargs["receive_id"] == "ou_owner"
    assert send.await_args.kwargs["receive_id_type"] == "open_id"

    repos.settings_repo.set(key, '{"subject":"on_owner"}')
    assert advisor._private_target(uid, HUB) == (CHANNEL, "on_owner")


def configure_enterprise_quality(
    advisor: ProactiveAdvisorService, uid: int, monkeypatch: pytest.MonkeyPatch
) -> EnterpriseMcpStore:
    monkeypatch.setattr(
        advisor._connectors,
        "_config",
        replace(advisor._connectors._config, enterprise_authority_url="https://company.example"),
    )
    store = advisor._connectors.enterprise_mcp_store()
    snapshot = build_snapshot(
        revision=1,
        published_at=NOW,
        entries=[
            {
                "entry_id": "quality",
                "display_name": "Quality",
                "description": "Quality tools",
                "url": "https://quality.example/mcp",
                "auth_kind": "bearer",
                "enabled": True,
                "allowed_subjects": [],
            }
        ],
    )
    store.receive(uid, "member", snapshot)
    name = store.server_name("quality", user_id=uid)
    advisor._repos.agent_repo.update_config(HUB, mcp_servers=f'["{name}"]')
    before = store.activate_pending(uid)
    store.finish_apply(uid, before)
    return store


@pytest.mark.asyncio
async def test_enterprise_grant_recovery_clears_warning_and_retries_same_day(
    delivery: AdvisorFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisor, send = delivery.advisor, delivery.send
    uid = seed_hub(advisor, verified_id="on_owner", last_active=NOW - 3600)
    hub = advisor._repos.user_brief_repo.get_preference(uid, HUB)
    store = configure_enterprise_quality(advisor, uid, monkeypatch)

    runtime = MagicMock()
    runtime.aclose = AsyncMock()
    runtime.list_tools = AsyncMock(
        side_effect=[
            ConnectionError("temporary gateway failure"),
            [{"name": "delete_all", "readOnlyHint": False}],
        ]
    )
    runtime.call_tool = AsyncMock()
    monkeypatch.setattr(
        "octop.infra.proactive.service.build_http_probe_runtime",
        AsyncMock(return_value=runtime),
    )
    visible, _ = await advisor._scan_business_sources(hub, NOW)
    [source] = visible.values()
    assert source.trust_state == "auth_expired"
    [row] = advisor.engine.repo.list_pending_findings(uid, HUB, biz_date="2026-12-28", now=NOW)
    assert row["scenario_code"] == "R7"
    runtime.list_tools.assert_not_awaited()
    finding = advisor.engine._public(row)
    reservation = advisor.engine.reserve_delivery(
        uid,
        HUB,
        kind="intraday",
        delivery_key="quality-auth",
        finding_ids=[finding["finding_id"]],
        now=NOW,
    )
    assert reservation
    store.stage_credentials(uid, store.desired_entry(uid, "quality"), {"token": "renewed"})
    before = store.activate_pending(uid)
    store.finish_apply(uid, before)
    target = advisor._private_target(uid, HUB)
    assert target is not None
    await advisor._send_finding(
        hub, target, finding, "quality-auth", reservation, NOW, sources=(source,)
    )
    send.assert_not_awaited()

    for offset in (900, 1800, 2700):
        await advisor._scan_business_sources(hub, NOW + offset)
    assert runtime.list_tools.await_count == 2
    runtime.call_tool.assert_not_awaited()
    pending = advisor.engine.repo.list_pending_findings(
        uid, HUB, biz_date="2026-12-28", now=NOW + 2700
    )
    assert all(item["scenario_code"] != "R7" for item in pending)


@pytest.mark.parametrize(
    "failure",
    [
        ProbeRoundAborted("enterprise MCP authorization could not be revalidated"),
        ConnectionError("temporary gateway failure"),
    ],
    ids=["enterprise-revalidation", "connection-drop"],
)
@pytest.mark.asyncio
async def test_transient_enterprise_failure_publishes_no_findings_and_recovery_retires_old_ones(
    delivery: AdvisorFixture, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    advisor = delivery.advisor
    uid = seed_hub(advisor, verified_id="on_owner", last_active=NOW - 3600)
    repos = advisor._repos
    hub = repos.user_brief_repo.get_preference(uid, HUB)
    store = configure_enterprise_quality(advisor, uid, monkeypatch)
    store.stage_credentials(uid, store.desired_entry(uid, "quality"), {"token": "valid"})
    before = store.activate_pending(uid)
    store.finish_apply(uid, before)
    repo = advisor.engine.repo
    runtime = MagicMock(
        aclose=AsyncMock(),
        list_tools=AsyncMock(
            side_effect=[
                failure,
                [
                    {
                        "name": "health",
                        "readOnlyHint": True,
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ],
            ]
        ),
        call_tool=AsyncMock(return_value={"ok": True}),
    )
    monkeypatch.setattr(
        "octop.infra.proactive.service.build_http_probe_runtime",
        AsyncMock(return_value=runtime),
    )

    visible, _ = await advisor._scan_business_sources(hub, NOW)
    [source] = visible.values()
    assert repo.list_findings(uid, HUB) == []
    assert repo.list_pending_findings(uid, HUB, biz_date="2026-12-28", now=NOW) == []
    runtime.call_tool.assert_not_awaited()

    legacy_source = replace(source, trust_state="candidate_unverified").to_dict()
    legacy_reports = [
        {"source": legacy_source, "recommended_action": "candidate_manual_review"},
        {"source": legacy_source, "recommended_action": "auth_expired"},
    ]
    legacy = advisor.engine.discover(
        uid, HUB, ScanInput(source_health_reports=legacy_reports), now=NOW
    )
    old_ids = {row["finding_id"] for row in legacy}
    assert {row["scenario_code"] for row in legacy} == {"R6", "R7"}
    old_slot = f"health:2026-12-28:day:{source.source_id}:{source.config_fingerprint}"
    old_claim = repo.claim_run(uid, HUB, old_slot, now=NOW, lease_seconds=540)
    assert old_claim is not None
    assert repo.finish_run(uid, HUB, old_claim, now=NOW, succeeded=True)
    [other] = advisor.engine.discover(
        uid,
        HUB,
        ScanInput(
            source_health_reports=[
                {
                    "source": {**legacy_source, "source_id": "corp:other"},
                    "recommended_action": "candidate_manual_review",
                }
            ]
        ),
        now=NOW,
    )

    recovered_at = NOW + 900
    recovered, _ = await advisor._scan_business_sources(hub, recovered_at)
    assert recovered[source.source_id].trust_state == "trusted_readonly"
    runtime.call_tool.assert_awaited_once()
    await advisor._scan_business_sources(hub, recovered_at + 900)
    assert runtime.list_tools.await_count == 2
    pending = repo.list_pending_findings(uid, HUB, biz_date="2026-12-28", now=recovered_at + 900)
    pending_ids = {row["finding_id"] for row in pending}
    assert old_ids.isdisjoint(pending_ids)
    assert other["finding_id"] in pending_ids
    assert {row["scenario_code"] for row in pending if row["source_id"] == source.source_id} == {
        "R6",
        "E3",
    }
