"""Permission, cancellation and parallel-read boundaries for quick overviews."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.unit.tasks.test_task_manager import setup as setup

from octop.config import OctopConfig
from octop.infra.agents.security.policy_store import SecuritySettingsStore
from octop.infra.connectors.team_overview import TeamOverviewReader
from octop.infra.errors import ErrorCode, OctopError


@pytest.fixture
def overview(setup):
    e = setup
    members = [f"member-{i}" for i in range(8)]
    profile = {
        "enabled": True,
        "sources": [{"agent_id": aid, "kind": "inspection"} for aid in members],
    }
    e.repos.agent_repo.create(
        agent_id="team",
        user_id=e.uid,
        name="Team",
        kind="team",
        config_json=json.dumps({"quick_overview": profile}),
    )
    for aid in members:
        e.repos.agent_repo.create(
            agent_id=aid, user_id=e.uid, name=aid, mcp_servers=json.dumps(["corp_" + aid])
        )
    teams = SimpleNamespace(visible_member_ids=lambda _: list(members))
    gate = asyncio.Event()
    entered = asyncio.Event()
    state = SimpleNamespace(
        active=0, peak=0, calls=0, closed=0, revoked=False, fingerprint="binding-1"
    )

    class Store:
        def harness_configs(self, user_id):
            assert user_id == e.uid
            return {
                "corp_" + aid: {
                    "url": "https://mcp.example.test/" + aid,
                    "headers": {"Authorization": "private-grant"},
                }
                for aid in members
            }

        def binding_for_spec(self, user_id, name, spec):
            return state.fingerprint

    @asynccontextmanager
    async def session_factory(spec):
        try:

            async def call(name, arguments):
                assert name == "dj_overview" and arguments == {}
                state.calls += 1
                state.active += 1
                state.peak = max(state.peak, state.active)
                if state.active == 4:
                    entered.set()
                try:
                    await gate.wait()
                    return {
                        "structuredContent": {
                            "设备总数": state.calls,
                            "今日点检记录数": 0,
                            "点检已到期计划数": 2,
                            "保养已到期计划数": 1,
                            "设备状态分布": {},
                            "privateRecords": ["not-for-summary"],
                        }
                    }
                finally:
                    state.active -= 1

            yield call
        finally:
            state.closed += 1

    async def authorize(user_id, name, fingerprint):
        assert user_id == e.uid and name.startswith("corp_member-")
        if state.revoked:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)

    reader = TeamOverviewReader(
        e.repos,
        teams,
        OctopConfig(
            enterprise_authority_url="https://company.example.test",
            default_timezone="Asia/Shanghai",
        ),
        authorize,
        session_factory=session_factory,
    )
    reader.store = Store()
    return SimpleNamespace(
        env=e, reader=reader, state=state, gate=gate, entered=entered, members=members, teams=teams
    )


async def test_reads_each_time_with_four_parallel_sources_and_compact_output(overview):
    o = overview
    job = asyncio.create_task(o.reader.read(o.env.uid, "team", "en"))
    await asyncio.wait_for(o.entered.wait(), 2)
    assert o.state.active == 4 and o.state.calls == 4
    o.gate.set()
    first = await job
    second = await o.reader.read(o.env.uid, "team", "en")
    assert first["status"] == second["status"] == "ok"
    assert len(first["sources"]) == 8
    assert o.state.calls == 16 and o.state.peak == 4
    assert first["cached_business_data"] is False
    text = json.dumps(first)
    assert "private-grant" not in text and "privateRecords" not in text
    assert "not-for-summary" not in text
    assert all(s["fetched_at"] for s in first["sources"])


async def test_foreign_owner_cannot_read_team(overview):
    o = overview
    with pytest.raises(OctopError):
        await o.reader.read(o.env.other, "team", "en")
    assert o.state.calls == 0


async def test_profile_member_removed_from_roster_denies_before_fetch(overview):
    o = overview
    o.members.pop()
    with pytest.raises(OctopError):
        await o.reader.read(o.env.uid, "team", "en")
    assert o.state.calls == 0


async def test_revocation_during_query_discards_already_fetched_metrics(overview):
    o = overview
    job = asyncio.create_task(o.reader.read(o.env.uid, "team", "en"))
    await asyncio.wait_for(o.entered.wait(), 2)
    o.state.revoked = True
    o.gate.set()
    result = await job
    assert result["status"] == "partial"
    assert all(s["metrics"] == {} for s in result["sources"])
    assert "设备总数" not in json.dumps(result, ensure_ascii=False)


async def test_changed_credential_binding_discards_old_source_output(overview):
    o = overview
    job = asyncio.create_task(o.reader.read(o.env.uid, "team", "en"))
    await asyncio.wait_for(o.entered.wait(), 2)
    o.state.fingerprint = "binding-2"
    o.gate.set()
    result = await job
    assert all(s["status"] == "unavailable" for s in result["sources"][:4])


async def test_user_cancel_closes_in_flight_sessions(overview):
    o = overview
    job = asyncio.create_task(o.reader.read(o.env.uid, "team", "en"))
    await asyncio.wait_for(o.entered.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert o.state.active == 0 and o.state.closed == 4


async def test_source_deadline_returns_missing_fields_instead_of_zero(overview, monkeypatch):
    o = overview
    monkeypatch.setattr("octop.infra.connectors.team_overview._SOURCE_TIMEOUT", 0.02)
    result = await o.reader.read(o.env.uid, "team", "en")
    assert all(s["status"] == "unavailable" and s["metrics"] == {} for s in result["sources"])
    assert o.state.active == 0


async def test_interactive_approval_policy_keeps_normal_execution_path(overview):
    o = overview
    SecuritySettingsStore(settings_repo=o.env.repos.settings_repo).save({"hitl": {"enabled": True}})
    result = await o.reader.read(o.env.uid, "team", "en")
    assert result["fallback_to_experts"] is True
    assert o.state.calls == 0


@pytest.mark.parametrize("change", ["unassigned", "disabled", "shared", "foreign"])
async def test_invalid_member_is_not_an_aggregation_identity(overview, change):
    o = overview
    o.gate.set()
    if change == "unassigned":
        o.env.repos.agent_repo.update_config(o.members[0], mcp_servers="[]")
    elif change == "disabled":
        o.env.repos.agent_repo.set_enabled(o.members[0], False)
    else:
        with o.env.db.transaction() as connection:
            if change == "shared":
                connection.execute(
                    "UPDATE agents SET is_shared=1 WHERE agent_id=?", (o.members[0],)
                )
            else:
                connection.execute(
                    "UPDATE agents SET user_id=? WHERE agent_id=?", (o.env.other, o.members[0])
                )
    result = await o.reader.read(o.env.uid, "team", "en")
    assert result["sources"][0]["status"] == "unavailable"
    assert o.state.calls == 7


async def test_disabled_owner_is_denied_before_source_queries(overview):
    o = overview
    o.env.repos.user_repo.set_disabled(o.env.uid, True)
    with pytest.raises(OctopError):
        await o.reader.read(o.env.uid, "team", "en")
    assert o.state.calls == 0


async def test_quick_tool_requires_authenticated_primary_room(setup, monkeypatch):
    from langchain_core.messages import HumanMessage

    from octop.infra.agents.teams.primary import PrimaryRoom, primary_room_scope
    from octop.infra.tasks.tools import build_expert_task_tools

    e = setup
    reader = SimpleNamespace(read=AsyncMock(return_value={"status": "ok", "sources": []}))
    e.manager.set_overview_reader(reader)
    e.manager.start_overview_discussion = AsyncMock(return_value={"status": "pending"})
    teams = SimpleNamespace(primary_expert_for_user=lambda _: e.repos.agent_repo.get("a"))
    cfg = {"agent_id": "a", "user": str(e.uid), "thread_id": "room", "locale": "en"}
    monkeypatch.setattr("octop.infra.tasks.tools.get_config", lambda: {"configurable": cfg})
    tool = build_expert_task_tools(lambda: e.manager, e.repos, teams)[1]
    assert tool.name == "team_overview" and not tool.tool_call_schema.model_fields

    async def invoke():
        response = await tool.ainvoke(
            {
                "type": "tool_call",
                "id": "overview",
                "name": "team_overview",
                "args": {"state": {"messages": [HumanMessage("Recent overview", id="question")]}},
            }
        )
        return json.loads(response.content)

    denied = await invoke()
    assert "error" in denied
    with primary_room_scope(PrimaryRoom("team", "a", "room", e.uid)):
        allowed = await invoke()
        assert allowed["status"] == "pending"
        for mode in ["ask", "plan"]:
            cfg["conversation_mode"] = mode
            assert "error" in await invoke()
        cfg["conversation_mode"] = "craft"
        cfg["user"] = str(e.other)
        denied = await invoke()
        assert "error" in denied
    e.manager.start_overview_discussion.assert_awaited_once()
    assert e.manager.start_overview_discussion.call_args.kwargs["user_id"] == e.uid
    e.manager.replace_repos(e.repos)
    cfg["user"] = str(e.uid)
    unavailable = await e.manager.read_team_overview(e.uid, "team", "en")
    assert unavailable["status"] == "unavailable"
    reader.read.assert_not_awaited()
