"""The group sees conversation; private evidence reaches one final host callback."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from octop_harness.teams.inbox import InboxMessage

from octop.infra.agents.teams.dialogue import (
    DEFERRED_KEY,
    ROUND_KEY,
    TeamReports,
    pending_members,
    public_host_frames,
)
from octop.infra.agents.teams.team_manager import _patch_inbox_wrapup


def job(identity: str, *, user: int = 1, room: str = "room", turn: str = "turn"):
    return InboxMessage(
        id=identity,
        target_agent_id=identity,
        source_agent_id="host",
        source_thread_id=room,
        user_id=user,
        message=f"private assignment for {identity}",
        metadata={ROUND_KEY: turn, "octop_peer_thread_id": f"execution-{identity}"},
    )


def test_pending_siblings_are_scoped_to_user_room_and_original_turn():
    current = job("current")
    sibling = job("sibling")
    other = [
        job("foreign-user", user=2),
        job("foreign-room", room="other"),
        job("other-turn", turn="other"),
    ]
    done = job("done")
    done.status = "done"
    inbox = NS(list=lambda **_: [current, sibling, done, *other])
    assert pending_members(inbox, current) == [sibling]


def test_private_reports_keep_complete_evidence_and_replace_same_job_on_retry():
    reports = TeamReports()
    current = job("a")
    evidence = "important evidence " * 2000
    reports.collect(current, None, "rate limited")
    reports.collect(current, evidence, None)
    assert reports.read(current) == [
        {
            "job_id": "a",
            "agent_id": "a",
            "task": current.message,
            "result": evidence,
            "error": None,
            "execution_thread_id": "execution-a",
        }
    ]
    assert reports.read(job("other", user=2)) == []
    reports.finish(current)
    assert reports.read(current) == []


def test_final_uses_validated_current_task_decision_and_stable_identity():
    from octop.infra.agents.teams.dialogue import public_host_message

    room = NS(team_id="host", primary_id="lead", user_id=1, thread_id="room")
    inbox = NS(list=lambda **_: [])
    decision = AIMessage(
        "private plan",
        tool_calls=[
            {
                "id": "decide",
                "name": "expert_tasks",
                "args": {"action": "decide"},
            }
        ],
    )
    result = ToolMessage(
        json.dumps(
            {
                "recorded": True,
                "decision": "ready",
                "scope_id": "scope",
                "review_signature": "verified",
                "summary": "One conclusion",
            }
        ),
        tool_call_id="decide",
    )
    messages = [HumanMessage("question"), decision, result, AIMessage("extra working text")]
    first = public_host_message(messages, room=room, inbox=inbox, config={}, locale="en")
    second = public_host_message(messages, room=room, inbox=inbox, config={}, locale="en")
    assert first.content == "One conclusion"
    assert first.id == second.id == "task-summary:scope:verified"
    assert first.additional_kwargs["team_final"] is True
    # An old turn's decision cannot override the current ordinary answer.
    latest = public_host_message(
        [*messages, HumanMessage("next"), AIMessage("New answer")],
        room=room,
        inbox=inbox,
        config={},
        locale="en",
    )
    assert latest.content == "New answer"
    # A new queued task in this turn invalidates an earlier ready decision.
    create = AIMessage(
        "private next task",
        tool_calls=[{"id": "create", "name": "expert_tasks", "args": {"action": "create"}}],
    )
    queued = ToolMessage('{"state":"queued"}', tool_call_id="create")
    waiting = public_host_message(
        [*messages, create, queued], room=room, inbox=inbox, config={}, locale="en"
    )
    assert waiting.additional_kwargs["team_final"] is False
    assert "private" not in waiting.content


@pytest.mark.asyncio
async def test_public_projection_preserves_deliverables_and_closes_source_on_cancel():
    closed = []

    async def source():
        try:
            yield {"type": "attachment", "url": "artifact.xlsx"}
            yield {"type": "token", "content": "working"}
        finally:
            closed.append(True)

    stream = public_host_frames(source(), room=NS(), inbox=None, config={}, locale="en")
    assert await anext(stream) == {"type": "attachment", "url": "artifact.xlsx"}
    await stream.aclose()
    assert closed == [True]


@pytest.mark.asyncio
async def test_incremental_stream_keeps_task_decision_until_final_projection():
    async def source():
        yield {"type": "state_snapshot", "data": {"messages": [HumanMessage("question", id="u")]}}
        yield {
            "type": "state_update",
            "data": {
                "messages": [
                    AIMessage(
                        "private assignment",
                        id="c",
                        tool_calls=[
                            {"id": "new", "name": "expert_tasks", "args": {"action": "create"}}
                        ],
                    )
                ]
            },
        }
        yield {
            "type": "tool_result",
            "messages": [ToolMessage('{"state":"queued"}', id="t", tool_call_id="new")],
        }
        yield {
            "type": "state_update",
            "data": {"messages": [AIMessage("private detailed handoff", id="a")]},
        }
        yield {"type": "done", "messages": []}

    frames = [
        item
        async for item in public_host_frames(
            source(),
            room=NS(team_id="host", primary_id="lead", user_id=1, thread_id="room"),
            inbox=NS(list=lambda **_: []),
            config={},
            locale="en",
        )
    ]
    assert "private" not in json.dumps(frames, default=str)
    assert frames[-1]["messages"][0].additional_kwargs["team_final"] is False


@pytest.mark.asyncio
async def test_background_review_opens_a_separate_host_bubble():
    from octop.infra.tasks.scope import CoordinatorContext, coordinator_scope

    async def source():
        yield {"type": "state_snapshot", "data": {"messages": [AIMessage("One final answer")]}}

    with coordinator_scope(
        CoordinatorContext(
            scope_id="scope", user_id=1, origin_agent_id="host", origin_thread_id="room"
        )
    ):
        frames = [
            item
            async for item in public_host_frames(
                source(),
                room=NS(team_id="host", primary_id="lead", user_id=1, thread_id="room"),
                inbox=NS(list=lambda **_: []),
                config={},
                locale="en",
            )
        ]
    assert [item["type"] for item in frames] == ["token", "state_update", "done"]
    assert all(item.get("team_wrapup") is True for item in frames)


@pytest.mark.asyncio
async def test_two_members_wake_host_once_with_both_full_reports():
    first, second = job("first"), job("second")
    first.status = "replying"
    received = []

    async def original(*_):
        raise AssertionError("Team callbacks must use the private batch")

    async def stream(request, **_):
        received.append(request)
        return {"messages": [AIMessage(content="final structured conclusion")]}

    def compose(message, **_):
        return json.dumps(message.metadata["octop_team_private_reports"])

    inbox = NS(
        _synthesize_reply=original,
        _is_cancelled=lambda _: False,
        _processor=NS(compose_followup=compose),
        list=lambda **_: [first, second],
    )
    _patch_inbox_wrapup(inbox, stream_followup=stream, is_team=lambda _: True)
    assert await inbox._synthesize_reply(first, "private first result", None) == ""
    assert first.metadata[DEFERRED_KEY] is True
    assert received == []
    first.status, second.status = "done", "replying"
    assert (
        await inbox._synthesize_reply(second, "private second result", None)
        == "final structured conclusion"
    )
    assert len(received) == 1
    assert "private first result" in str(received[0].messages)
    assert "private second result" in str(received[0].messages)
    assert received[0].configurable[ROUND_KEY] == "turn"


@pytest.mark.asyncio
async def test_deferred_callback_does_not_publish_empty_placeholder():
    from octop.infra.agents.teams.team_manager import TeamManager

    team = TeamManager.__new__(TeamManager)
    team._peer_calls = {}
    team._end_job_from_reply = lambda _: None
    event = NS(inbox_id="a", metadata={DEFERRED_KEY: True})
    # No gateway, session or publisher is present: deferred completions must
    # return before touching public transport (including IM).
    await team.on_reply(event)


@pytest.mark.asyncio
async def test_public_host_stream_hides_task_arguments_reports_and_reasoning():
    pending = job("member")
    private = "PRIVATE assignment and full handoff"

    async def chunks():
        yield {"type": "token", "content": private}
        yield {"type": "reasoning", "content": private}
        yield {"type": "tool_call_chunk", "args": private, "name": "ask_agent"}
        yield {"type": "tool_result", "messages": [ToolMessage(private, tool_call_id="x")]}
        yield {
            "type": "state_snapshot",
            "data": {"messages": [HumanMessage(private), AIMessage(private)]},
        }
        yield {"type": "done", "messages": [AIMessage(private)]}

    room = NS(team_id="host", primary_id="lead", user_id=1, thread_id="room")
    events = [
        event
        async for event in public_host_frames(
            chunks(),
            room=room,
            inbox=NS(list=lambda **_: [pending]),
            config={ROUND_KEY: "turn"},
            locale="en",
        )
    ]
    assert private not in json.dumps(events, default=str)
    assert [event["type"] for event in events] == ["token", "state_update", "done"]
    public = events[-1]["messages"][0]
    assert public.additional_kwargs["speaker_agent_id"] == "lead"
    assert "experts" in public.content


@pytest.mark.asyncio
async def test_public_final_uses_final_checkpoint_answer_without_partial_retry_prefix():
    final = AIMessage(
        "Final conclusion\n- evidence", additional_kwargs={"reasoning_content": "private reasoning"}
    )

    async def chunks():
        yield {"type": "token", "content": "partial failed model prefix"}
        yield {"type": "state_update", "data": {"messages": [final]}}

    room = NS(team_id="host", primary_id="lead", user_id=1, thread_id="room")
    events = [
        event
        async for event in public_host_frames(
            chunks(), room=room, inbox=None, config={}, locale="en"
        )
    ]
    assert events[0]["content"] == final.content
    assert "private reasoning" not in json.dumps(events, default=str)
    assert final.additional_kwargs["reasoning_content"] == "private reasoning"


@pytest.mark.asyncio
async def test_public_approval_survives_without_a_premature_final_answer():
    approval = {"type": "hitl_required", "request": {"pending_id": "approval"}}

    async def chunks():
        yield {"type": "token", "content": "private plan"}
        yield approval

    room = NS(team_id="host", primary_id="lead", user_id=1, thread_id="room")
    events = [
        event
        async for event in public_host_frames(
            chunks(), room=room, inbox=None, config={}, locale="en"
        )
    ]
    assert events == [approval]
