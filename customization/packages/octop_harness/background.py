"""Opt-in background recovery from committed graph checkpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import httpx
from langgraph.errors import GraphRecursionError


def retryable_model_error(error: Exception) -> bool:
    status = getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    status = status or getattr(response, "status_code", None)
    return status in {408, 429, 502, 503, 504} or isinstance(
        error, (httpx.TimeoutException, httpx.ConnectError, TimeoutError, ConnectionError)
    )


def recovery_delay(error: Exception, attempt: int) -> float:
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) or {}
    try:
        requested = float(headers.get("retry-after", 0))
    except (TypeError, ValueError):
        requested = 0
    return min(300.0, max(1.0, requested, 30.0 * 2**attempt))


async def _recover(graph: Any, config: dict[str, Any], error: Exception, attempt: int) -> None:
    budget_limit = isinstance(error, GraphRecursionError)
    if attempt == 3 or not (budget_limit or retryable_model_error(error)):
        raise error
    state = await graph.aget_state(config)
    if (
        not state
        or not state.next
        or any(getattr(task, "interrupts", ()) for task in getattr(state, "tasks", ()))
    ):
        raise error
    if not budget_limit and tuple(state.next) != ("model",):
        # Tool nodes can have completed sibling writes with uncertain outcomes.
        raise error
    await asyncio.sleep(recovery_delay(error, attempt))


async def call_with_recovery(
    graph: Any, protocol: Any, messages: list[Any], config: dict[str, Any]
) -> dict[str, Any]:
    for attempt in range(4):
        try:
            if attempt == 0:
                return await protocol.call(messages, config)
            return await protocol.continue_call(config)
        except Exception as error:
            await _recover(graph, config, error, attempt)
    raise AssertionError("unreachable recovery state")


async def stream_with_recovery(
    graph: Any,
    protocol: Any,
    messages: list[Any],
    config: dict[str, Any],
    **kwargs: Any,
) -> AsyncIterator[Any]:
    """Resume future nodes after delay; never replay the original user input.

    Only step-boundary budget exhaustion and failed model nodes qualify.
    Tool exceptions, approval interrupts, cancellation and unknown errors do not.
    """
    chunks = protocol.stream(messages, config, **kwargs)
    for attempt in range(4):
        try:
            async with aclosing(chunks):
                async for chunk in chunks:
                    yield chunk
            return
        except Exception as error:
            await _recover(graph, config, error, attempt)
            chunks = protocol.continue_stream(config, **kwargs)
