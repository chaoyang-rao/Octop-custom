"""Real checkpoint continuation and queued tools, without live business actions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from typing import Annotated, TypedDict
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import ToolException
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from octop_harness import background
from octop_harness.middleware import tool_queue
from octop_harness.protocols.langgraph import LangGraphProtocol


class State(TypedDict):
    messages: Annotated[list, add_messages]
    count: int


@pytest.mark.asyncio
async def test_budget_continuation_never_replays_committed_work(monkeypatch):
    completed = []

    async def work(state):
        number = state.get("count", 0) + 1
        completed.append(number)
        return {"count": number, "messages": [AIMessage(content=f"step {number}")]}

    builder = StateGraph(State)
    builder.add_node("work", work)
    builder.add_edge(START, "work")
    builder.add_conditional_edges("work", lambda state: END if state["count"] == 7 else "work")
    graph = builder.compile(checkpointer=InMemorySaver())
    sleeper = AsyncMock()
    monkeypatch.setattr(background.asyncio, "sleep", sleeper)
    config = {"configurable": {"thread_id": "bounded-task"}, "recursion_limit": 2}
    events = [
        event
        async for event in background.stream_with_recovery(
            graph, LangGraphProtocol(graph=graph), [HumanMessage(content="task")], config
        )
    ]
    assert completed == list(range(1, 8))
    assert sleeper.await_count == 2
    assert events
    state = await graph.aget_state(config)
    assert state.values["count"] == 7 and not state.next
    assert len([m for m in state.values["messages"] if isinstance(m, HumanMessage)]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending,interrupt", [("tools", False), ("model", True)])
async def test_tool_failure_or_approval_is_not_automatically_replayed(
    monkeypatch, pending, interrupt
):
    error = httpx.HTTPStatusError(
        "busy", request=httpx.Request("POST", "https://example.test"), response=httpx.Response(429)
    )

    async def failed(*_, **__):
        raise error
        yield

    protocol = NS(stream=failed, continue_stream=AsyncMock())
    graph = NS(
        aget_state=AsyncMock(
            return_value=NS(next=(pending,), tasks=[NS(interrupts=(1,) if interrupt else ())])
        )
    )
    sleeper = AsyncMock()
    monkeypatch.setattr(background.asyncio, "sleep", sleeper)
    with pytest.raises(httpx.HTTPStatusError):
        _ = [event async for event in background.stream_with_recovery(graph, protocol, [], {})]
    protocol.continue_stream.assert_not_called()
    sleeper.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_429_waits_and_resumes_without_repeating_input(monkeypatch):
    request = httpx.Request("POST", "https://example.test")
    error = httpx.HTTPStatusError(
        "busy", request=request, response=httpx.Response(429, headers={"retry-after": "75"})
    )

    async def failed(*_, **__):
        raise error
        yield

    calls = []

    async def continued(config, **_):
        calls.append(config)
        yield {"type": "token", "content": "ready"}

    graph = NS(aget_state=AsyncMock(return_value=NS(next=("model",), tasks=[])))
    protocol = NS(stream=failed, continue_stream=continued)
    sleeper = AsyncMock()
    monkeypatch.setattr(background.asyncio, "sleep", sleeper)
    assert [
        event
        async for event in background.stream_with_recovery(
            graph, protocol, [HumanMessage(content="original")], {}
        )
    ] == [{"type": "token", "content": "ready"}]
    sleeper.assert_awaited_once_with(75)
    assert calls == [{}]


@pytest.mark.asyncio
async def test_cancellation_during_backoff_does_not_resume():
    waiting = asyncio.Event()

    class Graph:
        async def aget_state(self, _):
            waiting.set()
            return NS(next=("model",), tasks=[])

    async def failed(*_, **__):
        raise GraphRecursionError("step budget")
        yield

    protocol = NS(stream=failed, continue_stream=AsyncMock())

    async def run():
        return [event async for event in background.stream_with_recovery(Graph(), protocol, [], {})]

    task = asyncio.create_task(run())
    await asyncio.wait_for(waiting.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    protocol.continue_stream.assert_not_called()


@pytest.mark.asyncio
async def test_tools_queue_quietly_and_coordination_cannot_deadlock(monkeypatch):
    monkeypatch.setattr(
        tool_queue,
        "runtime_config",
        lambda _: {"configurable": {"user": "one", "tool_concurrency_group": "room"}},
    )
    middleware = tool_queue.ToolQueueMiddleware()
    release = asyncio.Event()
    active = 0
    maximum = 0
    two_started = asyncio.Event()

    async def work(_):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 2:
            two_started.set()
        await release.wait()
        active -= 1
        return "result"

    jobs = [
        asyncio.create_task(middleware.awrap_tool_call(NS(tool_call={"name": "query"}), work))
        for _ in range(6)
    ]
    await asyncio.wait_for(two_started.wait(), timeout=1)
    assert maximum == 2
    coordination = AsyncMock(return_value="dispatched")
    assert (
        await asyncio.wait_for(
            middleware.awrap_tool_call(NS(tool_call={"name": "ask_agent"}), coordination), timeout=1
        )
        == "dispatched"
    )
    release.set()
    assert await asyncio.gather(*jobs) == ["result"] * 6
    assert maximum == 2


@pytest.mark.asyncio
async def test_read_only_tool_rate_limit_retries_later_and_releases_capacity(monkeypatch):
    monkeypatch.setattr(
        tool_queue,
        "runtime_config",
        lambda _: {"configurable": {"user": "one", "tool_concurrency_group": "limited-room"}},
    )
    sleeper = AsyncMock()
    monkeypatch.setattr(tool_queue.asyncio, "sleep", sleeper)
    handler = AsyncMock(
        side_effect=[ToolException("HTTP 429: rate limit exceeded"), "actual result"]
    )
    request = NS(tool_call={"name": "query"}, tool=NS(metadata={"readOnlyHint": True}))
    assert (
        await tool_queue.ToolQueueMiddleware().awrap_tool_call(request, handler) == "actual result"
    )
    assert handler.await_count == 2
    sleeper.assert_awaited_once_with(30)


@pytest.mark.asyncio
async def test_write_tool_or_non_rate_validation_error_is_not_replayed(monkeypatch):
    monkeypatch.setattr(
        tool_queue,
        "runtime_config",
        lambda _: {"configurable": {"user": "one", "tool_concurrency_group": "write-room"}},
    )
    for read_only, error in [
        (False, ToolException("HTTP 429")),
        (True, ValueError("invalid argument")),
    ]:
        handler = AsyncMock(side_effect=error)
        request = NS(tool_call={"name": "operation"}, tool=NS(metadata={"readOnlyHint": read_only}))
        with pytest.raises(type(error)):
            await tool_queue.ToolQueueMiddleware().awrap_tool_call(request, handler)
        assert handler.await_count == 1


@pytest.mark.asyncio
async def test_text_mentioning_a_rate_limit_is_not_treated_as_a_tool_error(monkeypatch):
    monkeypatch.setattr(
        tool_queue,
        "runtime_config",
        lambda _: {"configurable": {"user": "one", "tool_concurrency_group": "ordinary-text"}},
    )
    handler = AsyncMock(return_value="The document describes an HTTP 429 response")
    request = NS(tool_call={"name": "read"}, tool=NS(metadata={"readOnlyHint": True}))
    assert (
        await tool_queue.ToolQueueMiddleware().awrap_tool_call(request, handler)
        == handler.return_value
    )
    assert handler.await_count == 1
