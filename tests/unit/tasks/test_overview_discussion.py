"""Real task/room storage verifies shared data and genuine member dispatch."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware import ModelRequest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_from_dict
from tests.unit.tasks.test_task_manager import setup as setup

from octop.infra.agents.middleware.task_dispatch import TaskDispatchMiddleware
from octop.infra.agents.teams.dialogue import member_summary, public_host_message
from octop.infra.tasks.models import TaskOptions
from octop.infra.tasks.overview import reply_task, review_evidence, shared_scope
from octop.infra.tasks.parallelism import parallel_readonly_overview


@pytest.fixture
async def discussion(setup):
    e = setup
    e.repos.agent_repo.create(agent_id="team", user_id=e.uid, name="Team", kind="team")
    e.repos.agent_repo.create(agent_id="host", user_id=e.uid, name="Host")
    members = ["a", "b"]
    for i in range(6):
        aid = "expert-" + str(i)
        members.append(aid)
        e.repos.agent_repo.create(agent_id=aid, user_id=e.uid, name=aid)
    e.agents.teams = SimpleNamespace(
        visible_member_ids=lambda _: ["host", *members],
        primary_expert_for_user=lambda _: e.repos.agent_repo.get("host"),
    )
    e.agents.principal_agent_id = lambda aid: "host" if aid == "team" else aid
    e.origin = await e.gateway.thread_registry.get_or_create(
        agent_id="team", user_id=e.uid, channel_type="dashboard", channel_subject_id=str(e.uid)
    )
    e.coordination = {
        "scope_id": "shared-round",
        "source_message_id": "question",
        "goal_text": "Recent department overview",
        "initial_user_turn": True,
    }
    e.sources = [
        {
            "agent_id": aid,
            "source": aid,
            "status": "available",
            "period": {"current": ["2026-11-23", "2026-11-29"]},
            "metrics": {"count": i},
            "warnings": [],
        }
        for i, aid in enumerate(members)
    ]
    e.reader = SimpleNamespace(
        read=AsyncMock(
            return_value={"mode": "realtime_team_overview", "status": "ok", "sources": e.sources}
        )
    )
    e.manager.set_overview_reader(e.reader)
    e.kwargs = {
        "user_id": e.uid,
        "team_id": "team",
        "primary_id": "host",
        "thread_id": e.origin,
        "coordination": e.coordination,
        "locale": "en",
    }
    return e


async def test_shared_fetch_dispatches_every_real_member_with_own_evidence(discussion):
    e = discussion
    result = await e.manager.start_overview_discussion(**e.kwargs)
    assert result["mode"] == "interactive_team_overview" and len(result["tasks"]) == 8
    rows = [e.repos.task_repo.get(t["task_id"]) for t in result["tasks"]]
    assert {r.agent_id for r in rows} == {s["agent_id"] for s in e.sources}
    assert shared_scope(e.manager, result["scope_id"])
    for r in rows:
        data = review_evidence(r)
        assert data["source"]["agent_id"] == r.agent_id
        assert {p["agent_id"] for p in data["roster"]} == {s["agent_id"] for s in e.sources}
        o = TaskOptions.model_validate_json(r.options_json)
        assert o.mcp_servers == o.skills == o.knowledge_base_ids == []
        dispatch = e.repos.task_dispatch_repo.get(r.task_id)
        assert parallel_readonly_overview(r, dispatch, e.repos.agent_repo.get("team"))
    e.reader.read.assert_awaited_once_with(e.uid, "team", "en")


async def test_duplicate_turn_and_user_interruption_do_not_fetch_or_dispatch_again(discussion):
    e = discussion
    first = await e.manager.start_overview_discussion(**e.kwargs)
    second = await e.manager.start_overview_discussion(**e.kwargs)
    assert first["tasks"] == second["tasks"]
    e.repos.task_coordination_repo.bind_room(first["scope_id"], "team", e.origin)
    third = await e.manager.start_overview_discussion(
        **{
            **e.kwargs,
            "coordination": {
                **e.coordination,
                "scope_id": "interruption",
                "source_message_id": "user-followup",
            },
        }
    )
    assert third["scope_id"] == first["scope_id"] and len(third["tasks"]) == 8
    e.reader.read.assert_awaited_once()


async def test_new_round_does_not_inherit_an_old_closed_goal(discussion):
    e = discussion
    old = e.repos.task_coordination_repo.ensure(
        {
            **e.coordination,
            "scope_id": "old",
            "user_id": e.uid,
            "origin_agent_id": "team",
            "origin_thread_id": e.origin,
            "goal_text": "Old unrelated goal",
        }
    )
    e.repos.task_coordination_repo.bind_room(old["scope_id"], "team", e.origin)
    with e.db.transaction() as c:
        c.execute("UPDATE task_coordination_scopes SET state='idle' WHERE scope_id='old'")
    result = await e.manager.start_overview_discussion(**e.kwargs)
    assert result["scope_id"] == "shared-round"
    assert not e.repos.task_coordination_repo.members("old")
    assert all(
        e.repos.task_dispatch_repo.get(t["task_id"])["scope_id"] == "shared-round"
        for t in result["tasks"]
    )


async def test_approval_fallback_does_not_create_fake_member_tasks(discussion):
    e = discussion
    e.reader.read.return_value = {"status": "unavailable", "fallback_to_experts": True}
    result = await e.manager.start_overview_discussion(**e.kwargs)
    assert result["fallback_to_experts"] and not e.repos.task_coordination_repo.members(
        "shared-round"
    )


async def test_reply_reuses_real_target_evidence_and_names_questioner(discussion):
    e = discussion
    result = await e.manager.start_overview_discussion(**e.kwargs)
    prompt = json.dumps(
        {"kind": "overview_reply", "question": "Do our denominators align?", "reply_to": "a"}
    )
    reply = reply_task(e.manager, result["scope_id"], "b", prompt, "en")
    assert reply is not None
    text, options = reply
    assert "denominators align" in text and options.mcp_servers == []
    evidence = json.loads(json.loads(text)["materials"][0])
    assert evidence["source"]["agent_id"] == "b"
    assert reply_task(e.manager, result["scope_id"], "foreign", prompt, "en") is None
    assert (
        reply_task(e.manager, result["scope_id"], "b", "A normal deep investigation", "en") is None
    )


async def test_initial_review_is_one_tool_free_model_view_without_changing_history(
    discussion, monkeypatch
):
    e = discussion
    result = await e.manager.start_overview_discussion(**e.kwargs)
    row = e.repos.task_repo.get(result["tasks"][0]["task_id"])
    e.manager.bound_task = lambda *args: row
    monkeypatch.setattr(
        "octop.infra.agents.middleware.task_dispatch.runtime_config",
        lambda _: {
            "configurable": {
                "user": str(e.uid),
                "agent_id": row.agent_id,
                "thread_id": "execution",
                "locale": "en",
            }
        },
    )
    old = HumanMessage("Old unrelated context")
    current = HumanMessage(row.prompt)
    request = ModelRequest(
        model=FakeListChatModel(responses=["unused"]), messages=[old, AIMessage("old"), current]
    )
    projected = TaskDispatchMiddleware(e.agents.teams, lambda: e.manager)._with_briefing(request)
    assert projected.messages == [current] and projected.tools == [] and len(request.messages) == 3


def test_first_round_pending_result_cannot_prematurely_end_group():
    call = AIMessage("", tool_calls=[{"name": "team_overview", "args": {}, "id": "overview"}])
    output = ToolMessage(
        json.dumps(
            {
                "mode": "interactive_team_overview",
                "status": "pending",
                "scope_id": "scope",
                "tasks": [{"state": "queued"}],
            }
        ),
        tool_call_id="overview",
        name="team_overview",
    )
    message = public_host_message(
        [call, output, AIMessage("Do not publish this early final")],
        room=SimpleNamespace(primary_id="host"),
        inbox=None,
        config={},
        locale="en",
    )
    assert message is not None and message.additional_kwargs["team_final"] is False
    assert "early final" not in message.content


def test_explicit_public_summary_keeps_a_real_question_to_another_expert():
    public = "维修量下降。供应商专家，成功率是否使用相同分母？"
    assert (
        member_summary(
            json.dumps({"public_summary": public, "summary": "private"}, ensure_ascii=False)
        )
        == public
    )
    assert member_summary("结论。Internal evidence must stay private.") == "结论。"


@pytest.mark.parametrize("text", ["[]", '"plain JSON text"', "{}", "null"])
def test_ordinary_task_payload_is_never_mistaken_for_shared_review(text):
    assert review_evidence(SimpleNamespace(prompt=text, agent_id="a")) is None


async def test_simultaneous_calls_share_one_fetch_and_member_tasks(discussion):
    import asyncio

    e = discussion
    one, two = await asyncio.gather(
        e.manager.start_overview_discussion(**e.kwargs),
        e.manager.start_overview_discussion(**e.kwargs),
    )
    assert one["tasks"] == two["tasks"]
    e.reader.read.assert_awaited_once()


async def test_closed_same_turn_reuses_finished_results_without_another_fetch(discussion):
    e = discussion
    first = await e.manager.start_overview_discussion(**e.kwargs)
    with e.db.transaction() as c:
        c.execute(
            "UPDATE task_coordination_scopes SET state='idle',summary='Already discussed' WHERE scope_id=?",
            (first["scope_id"],),
        )
    again = await e.manager.start_overview_discussion(**e.kwargs)
    assert again["status"] == "complete" and again["summary"] == "Already discussed"
    e.reader.read.assert_awaited_once()


async def test_foreign_room_denied_before_shared_data_fetch(discussion):
    from octop.infra.errors import OctopError

    e = discussion
    with pytest.raises(OctopError):
        await e.manager.start_overview_discussion(**{**e.kwargs, "user_id": e.other})
    e.reader.read.assert_not_awaited()


async def test_peer_reply_quotes_stored_statement_instead_of_a_model_invented_quote(discussion):
    e = discussion
    first = await e.manager.start_overview_discussion(**e.kwargs)
    task = next(t for t in first["tasks"] if t["agent_id"] == "a")
    public = "Current denominator is 120. Supplier expert, does yours align?"
    assert e.repos.task_repo.transition(
        task["task_id"],
        expected={"queued"},
        state="completed",
        action="test-finished",
        fields={"result": json.dumps({"public_summary": public, "summary": public})},
    )
    raw = json.dumps(
        {
            "kind": "overview_reply",
            "reply_to": "a",
            "question": "Are the denominators comparable?",
            "evidence": "INVENTED peer statement",
        }
    )
    prompt, options = reply_task(e.manager, first["scope_id"], "b", raw, "en")
    packet = json.loads(prompt)
    quote = json.loads(packet["materials"][1])
    assert quote["reply_to"]["public_statement"] == public
    assert "INVENTED" not in prompt and options.mcp_servers == []
    assert json.loads(packet["materials"][0])["stage"] == "reply"


def test_coordinator_projection_retains_all_current_user_interruptions_and_tool_chain():
    import hashlib

    from langchain_core.messages import SystemMessage

    from octop.infra.agents.middleware.task_dispatch import _discussion_round_messages

    context = SimpleNamespace(
        scope_id="scope",
        active_signature="signature",
        system_prompt="Current real reports and latest user question",
    )
    digest = hashlib.sha256(
        json.dumps(
            [context.scope_id, context.active_signature, context.system_prompt], ensure_ascii=False
        ).encode()
    ).hexdigest()
    old = HumanMessage("An unrelated old goal", id="old")
    original = HumanMessage("Current overview", id="current")
    first = HumanMessage("Please compare the denominators", id="one")
    second = HumanMessage("Do not query again", id="two")
    event = SystemMessage(
        "Current reports",
        id="coordinator-system:" + digest,
        additional_kwargs={"octop_coordinator_scope_id": "scope"},
    )
    decision = AIMessage(
        "", tool_calls=[{"name": "expert_tasks", "id": "reply", "args": {"action": "create"}}]
    )
    tool = ToolMessage("Reply queued", tool_call_id="reply", name="expert_tasks")
    messages = [
        old,
        AIMessage("An old report"),
        original,
        AIMessage("First views"),
        first,
        second,
        event,
        decision,
        tool,
    ]
    assert _discussion_round_messages(messages, context, "current") == [
        original,
        first,
        second,
        event,
        decision,
        tool,
    ]
    assert len(messages) == 9 and messages[0] is old
    forged = HumanMessage("Not a trusted continuation", id=event.id)
    assert _discussion_round_messages([old, forged], context, "current") == [old, forged]


async def test_user_followup_during_first_views_is_deferred_without_requery_or_redispatch(
    discussion, monkeypatch
):
    from octop.infra.agents.teams.primary import PrimaryRoom, primary_room_scope
    from octop.infra.tasks.tools import build_expert_task_tools

    e = discussion
    initial = await e.manager.start_overview_discussion(**e.kwargs)
    e.repos.task_coordination_repo.bind_room(initial["scope_id"], "team", e.origin)
    monkeypatch.setattr(
        "octop.infra.tasks.tools.get_config",
        lambda: {
            "configurable": {
                "agent_id": "host",
                "user": str(e.uid),
                "thread_id": e.origin,
                "locale": "en",
            }
        },
    )
    tools = build_expert_task_tools(lambda: e.manager, e.repos, e.agents.teams)
    state = {
        "messages": [
            HumanMessage("Please clarify the denominator after everyone speaks", id="interruption")
        ]
    }
    with primary_room_scope(PrimaryRoom("team", "host", e.origin, e.uid)):
        output = await tools[0].ainvoke(
            {
                "type": "tool_call",
                "id": "followup",
                "name": "expert_tasks",
                "args": {
                    "action": "create",
                    "agent_id": "b",
                    "title": "Clarify denominator",
                    "prompt": json.dumps(
                        {
                            "kind": "overview_reply",
                            "question": "Are denominators comparable?",
                            "reply_to": "a",
                        }
                    ),
                    "state": state,
                },
            }
        )
    result = json.loads(output.content)
    assert result["discussion_question_deferred"] is True
    assert len(e.repos.task_coordination_repo.members(initial["scope_id"])) == 8
    e.reader.read.assert_awaited_once()


def test_host_acknowledges_user_without_ending_pending_discussion():
    message = public_host_message(
        [AIMessage("I recorded your question; the members are still forming independent views.")],
        room=SimpleNamespace(primary_id="host"),
        inbox=None,
        config={},
        locale="en",
        discussion_pending=True,
    )
    assert message.additional_kwargs["team_final"] is False
    assert "recorded your question" in message.content


def test_authorized_ready_decision_still_closes_shared_discussion():
    call = AIMessage(
        "",
        tool_calls=[
            {
                "name": "expert_tasks",
                "id": "ready",
                "args": {"action": "decide", "decision": "ready"},
            }
        ],
    )
    result = ToolMessage(
        json.dumps(
            {
                "recorded": True,
                "decision": "ready",
                "scope_id": "scope",
                "review_signature": "sig",
                "summary": "All actual views have been reconciled.",
            }
        ),
        tool_call_id="ready",
        name="expert_tasks",
    )
    public = public_host_message(
        [call, result],
        room=SimpleNamespace(primary_id="host"),
        inbox=None,
        config={},
        locale="en",
        discussion_pending=True,
    )
    assert public.additional_kwargs["team_final"] is True
    assert public.content == "All actual views have been reconciled."


async def test_live_discussion_check_occurs_after_host_generation():
    from octop.infra.agents.teams.dialogue import public_host_frames

    finished = []

    async def chunks():
        yield {"type": "token", "content": "Your question is recorded."}
        finished.append(True)

    async def pending():
        assert finished
        return True

    frames = [
        x
        async for x in public_host_frames(
            chunks(),
            room=SimpleNamespace(primary_id="host"),
            inbox=None,
            config={},
            locale="en",
            discussion_pending=pending,
        )
    ]
    assert frames[-1]["messages"][0].additional_kwargs["team_final"] is False


async def test_host_file_is_attached_to_the_public_answer_and_history():
    from octop.api.routers.chat.serialize import _serialize_history_message
    from octop.infra.agents.teams.dialogue import public_host_frames
    from octop.infra.history.projection import TurnHistoryTracker
    from octop.infra.tasks.scope import CoordinatorContext, coordinator_scope

    def file_result(call_id, name, path, *, status="success"):
        return ToolMessage(
            json.dumps({"type": "file", "path": path, "media_type": "text/html"}),
            name=name,
            tool_call_id=call_id,
            status=status,
        )

    async def chunks():
        yield {
            "type": "state_snapshot",
            "data": {"messages": [file_result("old", "send_file_to_user", "generated/old.html")]},
        }
        for call_id, name, path, status in (
            ("sent", "send_file_to_user", "generated/生产概览.html", "success"),
            ("duplicate", "send_file_to_user", "generated/生产概览.html", "success"),
            ("draft", "write_file", "generated/private.html", "success"),
            ("failed", "send_file_to_user", "generated/failed.html", "error"),
        ):
            yield {"type": "tool_call_chunk", "id": call_id, "name": name}
            yield {
                "type": "tool_result",
                "messages": [
                    file_result("old", "send_file_to_user", "generated/old.html"),
                    file_result(call_id, name, path, status=status),
                ],
            }
        yield {"type": "state_update", "data": {"messages": [AIMessage("Production summary")]}}

    with coordinator_scope(CoordinatorContext("scope", 1, "team", "thread")):
        frames = [
            frame
            async for frame in public_host_frames(
                chunks(),
                room=SimpleNamespace(primary_id="host"),
                inbox=None,
                config={},
                locale="en",
            )
        ]
    assert [frame["type"] for frame in frames] == ["token", "attachment", "state_update", "done"]
    assert frames[0]["content"] == "Production summary"
    attachment = frames[1]
    assert attachment["filename"] == "生产概览.html"
    assert attachment["url"].startswith("/api/agents/host/workspace/download?")
    assert attachment["team_wrapup"] is True
    tracker = TurnHistoryTracker.from_request({})
    for frame in frames:
        tracker.observe(frame)
    (stored,) = tracker.inputs
    (message,) = messages_from_dict([json.loads(stored.message_json)])
    history = _serialize_history_message(message)
    assert history is not None
    assert history["agent_id"] == "host"
    assert history["team_wrapup"] is True
    assert history["content"] == [
        {"type": "text", "text": "Production summary"},
        {
            "type": "file",
            "workspace_path": "generated/生产概览.html",
            "filename": "生产概览.html",
            "media_type": "text/html",
            "url": attachment["url"],
        },
    ]


def test_oversized_member_evidence_becomes_explicit_missing_instead_of_broken_json():
    from octop.infra.tasks.handoff import brief
    from octop.infra.tasks.overview import review_prompt

    evidence = {
        "stage": "review",
        "source": {
            "agent_id": "a",
            "source": "A",
            "status": "available",
            "metrics": {"notes": "x" * 20000},
        },
        "roster": [{"agent_id": "a", "name": "A"}],
        "question": "A recent overview",
    }
    prompt = review_prompt(evidence, goal="[Business overview] Independent view", locale="en")
    packet = json.loads(brief(prompt, source={"task_id": "test"}))
    assert packet["source_required"] is False
    source = json.loads(packet["brief"]["materials"][0])["source"]
    assert source["status"] == "unavailable" and source["metrics"] == {}
    assert source["warnings"]


async def test_live_pending_status_is_owner_scoped_and_respects_ready(discussion):
    from octop.infra.agents.manager import AgentManager

    e = discussion
    first = await e.manager.start_overview_discussion(**e.kwargs)
    e.repos.task_coordination_repo.bind_room(first["scope_id"], "team", e.origin)
    owner = SimpleNamespace(user_id=e.uid, thread_id=e.origin)
    agent_manager = SimpleNamespace(_task_manager=e.manager)
    assert await AgentManager._shared_discussion_pending(agent_manager, owner)
    assert not await AgentManager._shared_discussion_pending(
        agent_manager, SimpleNamespace(user_id=e.other, thread_id=e.origin)
    )
    with e.db.transaction() as c:
        c.execute(
            "UPDATE task_coordination_scopes SET state='idle' WHERE scope_id=?",
            (first["scope_id"],),
        )
    assert not await AgentManager._shared_discussion_pending(agent_manager, owner)


@pytest.mark.parametrize("new_state", ["queued", "failed"])
async def test_unfinished_new_reply_does_not_erase_the_peers_published_first_view(
    discussion, new_state
):
    from octop.infra.tasks.models import TaskCreate

    e = discussion
    first = await e.manager.start_overview_discussion(**e.kwargs)
    statement = "Actual first expert view. Are the supplier denominators comparable?"
    for t in first["tasks"]:
        e.repos.task_repo.transition(
            t["task_id"],
            expected={"queued"},
            state="completed",
            action="test-finish",
            fields={
                "result": json.dumps(
                    {"public_summary": statement if t["agent_id"] == "a" else "A real other view."}
                )
            },
        )
    raw = json.dumps(
        {"kind": "overview_reply", "question": "Please clarify the first view", "reply_to": "b"}
    )
    text, options = reply_task(e.manager, first["scope_id"], "a", raw, "en")
    pending = await e.manager.enqueue(
        e.uid,
        TaskCreate(
            agent_id="a",
            title="A reply in progress",
            prompt=text,
            origin_thread_id=e.origin,
            options=options,
        ),
        request_key="unfinished-reply",
        coordination=e.coordination,
    )
    if new_state == "failed":
        e.repos.task_repo.transition(
            pending.task_id,
            expected={"queued"},
            state="failed",
            action="test-failed",
            fields={"result": "Model service failed."},
        )
    text, _ = reply_task(
        e.manager,
        first["scope_id"],
        "b",
        json.dumps({"kind": "overview_reply", "question": "Respond to A", "reply_to": "a"}),
        "en",
    )
    quoted = json.loads(json.loads(text)["materials"][1])["reply_to"]
    assert quoted["public_statement"] == statement
