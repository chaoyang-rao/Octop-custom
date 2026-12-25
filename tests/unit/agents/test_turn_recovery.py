"""Exercise recovery boundaries and per-turn metrics with no live model calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from octop.infra.agents.middleware import model_failover
from octop.infra.agents.providers.health import ModelHealthRegistry
from octop.infra.agents.recovery import checkpoint_context
from octop.infra.errors import OctopError
from octop.infra.gateway.process.turn_status import TurnStatus, classify_failure


def test_outcomes_separate_partial_calls_stop_limit_and_approval():
    meter = TurnStatus()
    for key in ("a", "b"):
        meter.observe(
            {"type": "tool_call_chunk", "id": key, "index": 0, "name": "read", "args": "{"}
        )
        meter.observe({"type": "tool_call_chunk", "index": 0, "args": "}"})
        reply = {"type": "tool_result", "messages": [{"tool_call_id": key, "status": "error"}]}
        meter.observe(reply)
        meter.observe(reply)
    assert len(meter.calls) == 2 and meter.duplicates == 1
    assert meter.outcome(True) == "partial"
    assert meter.outcome(False) == "stopped"
    meter.observe({"type": "hitl_required"})
    assert meter.outcome(False) == "approval"
    assert classify_failure("HTTP 429 too many requests") == "limited"
    assert classify_failure("recursion_limit") == "limit"


def test_recovery_excludes_previous_turn_and_refuses_any_pending_tool():
    state = SimpleNamespace(
        tasks=[],
        next=("model",),
        values={
            "messages": [
                AIMessage(content="old"),
                HumanMessage(content="new"),
                ToolMessage(content="saved result", tool_call_id="abc"),
            ]
        },
    )
    assert checkpoint_context(state) == [{"role": "tool", "text": "saved result"}]
    state.next = ("tools",)
    with pytest.raises(OctopError):
        checkpoint_context(state)
    state.next = ("model",)
    state.tasks = [SimpleNamespace(interrupts=[object()])]
    with pytest.raises(OctopError):
        checkpoint_context(state)


async def test_retry_after_is_reported_and_permission_failures_do_not_retry(monkeypatch):
    note = MagicMock()
    middleware = model_failover.SafeModelFailoverMiddleware(
        health=ModelHealthRegistry(),
        candidates=lambda *_: [],
        model_for_ref=lambda _: None,
        max_retries=2,
        initial_delay=0,
        max_delay=5,
        note_retry=note,
        on_failure="error",
    )
    wait = AsyncMock()
    monkeypatch.setattr(model_failover.asyncio, "sleep", wait)
    monkeypatch.setattr(
        model_failover, "_configurable", lambda _: {"model": "p/a", "octop_run_id": "r1"}
    )
    error = RuntimeError("HTTP 429 too many requests")
    error.status_code = 429
    error.response = SimpleNamespace(headers={"retry-after": "3"})
    request = ModelRequest(model=MagicMock(), messages=[HumanMessage(content="hi")])
    handler = AsyncMock(side_effect=[error, ModelResponse(result=[AIMessage(content="done")])])
    await middleware.awrap_model_call(request, handler)
    assert handler.await_count == 2
    wait.assert_awaited_once_with(3)
    note.assert_called_once_with("r1", 3)
    denied = RuntimeError("forbidden")
    denied.status_code = 403
    handler = AsyncMock(side_effect=denied)
    with pytest.raises(RuntimeError, match="forbidden"):
        await middleware.awrap_model_call(request, handler)
    handler.assert_awaited_once()
