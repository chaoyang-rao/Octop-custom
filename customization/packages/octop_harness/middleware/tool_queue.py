"""Quiet, opt-in tool concurrency shared by a background collaboration group."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakValueDictionary

from langchain.agents.middleware import AgentMiddleware
from langchain_core.tools import ToolException

from octop_harness.background import recovery_delay, retryable_model_error
from octop_harness.middleware.runtime import runtime_config

_QUEUES: WeakValueDictionary[tuple[int, str, str], asyncio.Semaphore] = WeakValueDictionary()
_COORDINATION = frozenset({"ask_agent", "task", "ask_user_question", "expert_tasks"})
_RATE_LIMIT = re.compile(
    r"\b(?:HTTP(?: error)?\s*429|rate[ _-]*limit(?:ed)?|too many requests)\b", re.IGNORECASE
)


def _recoverable_tool_error(error: Exception) -> bool:
    return retryable_model_error(error) or (
        isinstance(error, ToolException) and _RATE_LIMIT.search(str(error)) is not None
    )


class ToolQueueMiddleware(AgentMiddleware):
    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        config = runtime_config(request).get("configurable") or {}
        group = str(config.get("tool_concurrency_group") or "")
        call = getattr(request, "tool_call", None) or {}
        if not group or call.get("name") in _COORDINATION:
            return await handler(request)
        key = (id(asyncio.get_running_loop()), str(config.get("user") or ""), group)
        semaphore = _QUEUES.get(key)
        if semaphore is None:
            semaphore = asyncio.Semaphore(2)
            _QUEUES[key] = semaphore
        metadata = getattr(getattr(request, "tool", None), "metadata", None) or {}
        read_only = metadata.get("readOnlyHint") is True
        for attempt in range(4):
            try:
                async with semaphore:
                    result = await handler(request)
            except Exception as error:
                if not read_only or attempt == 3 or not _recoverable_tool_error(error):
                    raise
                await asyncio.sleep(recovery_delay(error, attempt))
                continue
            if read_only and getattr(result, "status", None) == "error" and attempt < 3:
                error = ToolException(str(result.content))
                if _recoverable_tool_error(error):
                    await asyncio.sleep(recovery_delay(error, attempt))
                    continue
            return result
        raise AssertionError("unreachable queued tool state")
