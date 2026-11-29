"""Exercise real model/tool middleware and the live inbox cancellation path."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool, ToolException
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from octop_harness import background
from octop_harness.middleware.mcp_tool_error import McpToolErrorMiddleware
from octop_harness.middleware.tool_failbreak import ToolFailbreakMiddleware, tool_failbreak_scope
from octop_harness.middleware.tool_queue import ToolQueueMiddleware
from octop_harness.teams.inbox import HarnessAgentInboxManager
from tests.support.fault_graph import FaultModel


@pytest.mark.asyncio
async def test_real_tool_graph_queues_and_retries_without_duplicate_tool_results(monkeypatch):
    release = asyncio.Event()
    started = asyncio.Event()
    attempts: dict[int, int] = {}
    active = 0
    maximum = 0

    async def inspect(slot: int) -> str:
        nonlocal active, maximum
        attempts[slot] = attempts.get(slot, 0) + 1
        if slot == 0 and attempts[slot] <= 3:
            raise ToolException("HTTP 429: rate limit exceeded")
        active += 1
        maximum = max(maximum, active)
        if active == 2:
            started.set()
        try:
            await release.wait()
            return f"verified synthetic slot {slot}"
        finally:
            active -= 1

    tool = StructuredTool.from_function(
        coroutine=inspect,
        name="fixture_inspect",
        description="Synthetic read for queue verification",
        metadata={"readOnlyHint": True},
    )
    model = FaultModel(
        mode="ok",
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "fixture_inspect", "args": {"slot": slot}, "id": f"read-{slot}"}
                    for slot in range(5)
                ],
            ),
            AIMessage(content="Synthetic verification complete"),
        ],
    )
    graph = create_agent(
        model,
        tools=[tool],
        middleware=[
            ToolFailbreakMiddleware(),
            McpToolErrorMiddleware(),
            ToolQueueMiddleware(),
        ],
        checkpointer=InMemorySaver(),
    )
    sleeper = AsyncMock()
    monkeypatch.setattr(background.asyncio, "sleep", sleeper)
    with tool_failbreak_scope():
        running = asyncio.create_task(
            graph.ainvoke(
                {"messages": [HumanMessage(content="Synthetic queue test only")]},
                {
                    "configurable": {
                        "thread_id": "tool-queue",
                        "user": "one",
                        "tool_concurrency_group": "real-graph",
                    }
                },
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert maximum == 2
        finally:
            release.set()
            result = await running
    assert attempts == {0: 4, 1: 1, 2: 1, 3: 1, 4: 1}
    assert [call.args[0] for call in sleeper.await_args_list] == [30, 60, 120]
    returned = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert len(returned) == 5 and all(message.status == "success" for message in returned)
    assert result["messages"][-1].content == "Synthetic verification complete"


@pytest.mark.asyncio
async def test_inbox_cancel_stops_delayed_resume_and_never_wakes_the_host():
    waiting = asyncio.Event()
    replies = []

    async def state(_):
        waiting.set()
        return NS(next=("model",), tasks=[])

    async def failed(*_, **__):
        raise GraphRecursionError("synthetic step budget")
        yield

    protocol = NS(stream=failed, continue_stream=AsyncMock())

    async def invoke(_):
        return {
            "messages": [
                event
                async for event in background.stream_with_recovery(
                    NS(aget_state=state), protocol, [], {}
                )
            ]
        }

    async def on_reply(event):
        replies.append(event)

    host = AsyncMock()
    inbox = HarnessAgentInboxManager(
        call_agent=host,
        processor=NS(on_reply=on_reply),
        invoke_target=invoke,
    )
    identity = inbox.enqueue(
        target_agent_id="member",
        source_agent_id="host",
        source_thread_id="room",
        message="test",
        user_id=1,
    )
    inbox.start()
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        handle = inbox._tasks[identity]
        assert inbox.cancel(identity)
        await asyncio.wait_for(handle, timeout=5)
        assert identity not in inbox._tasks
        assert len(replies) == 1 and replies[0].status == "cancelled"
        host.assert_not_awaited()
        protocol.continue_stream.assert_not_called()
    finally:
        await inbox.shutdown()
