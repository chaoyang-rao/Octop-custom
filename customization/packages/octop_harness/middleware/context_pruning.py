"""Project large old tool results to native offload pointers before summarizing."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from octop_harness.middleware.query_compaction import result_note
from octop_harness.middleware.runtime import runtime_config

logger = logging.getLogger(__name__)


def _offload_text(message: ToolMessage, *, query: bool) -> str | None:
    """Flatten text-only MCP results without discarding any images or file blocks."""
    text = message.content
    if isinstance(text, str):
        return None if query and text.startswith("Tool result too large,") else text
    if not query:
        return None
    parts = []
    for block in text:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        else:
            return None
    return "\n".join(parts)


def _candidates(mw: Any, request: Any) -> Iterator[tuple[int, ToolMessage, str, str]]:
    profile = getattr(request.model, "profile", None)
    cap = profile.get("max_input_tokens", 0) if isinstance(profile, dict) else 0
    query = getattr(mw, "_query_budget", None)
    if not isinstance(cap, int) or cap <= 0:
        if not query:
            return
        cap = query.maximum
    if query:
        if mw._query_source_tokens < query.prune:
            return
    else:
        effective = mw._get_effective_messages(request)
        if mw._count_tokens(effective, request.system_message, request.tools) < int(cap * 0.75):
            return
    cfg = runtime_config(request).get("configurable") or {}
    event = (request.state or {}).get("_summarization_event")
    start = event.get("cutoff_index", 0) if isinstance(event, dict) else 0
    start = start if isinstance(start, int) and start >= 0 else 0
    calls: set[str] = set()
    threshold = min(1024 if query else 4000, max(512, cap // 16))
    for index, message in enumerate(request.messages):
        if isinstance(message, AIMessage):
            calls.update(str(call["id"]) for call in message.tool_calls if call.get("id"))
        if index < start or index >= len(request.messages) - 8:
            continue
        if not isinstance(message, ToolMessage) or message.tool_call_id not in calls:
            continue
        if mw.token_counter([message]) < threshold:
            continue
        text = _offload_text(message, query=bool(query))
        if not text:
            continue
        # Reused provider call ids in different rooms or revisions must not
        # overwrite an unrelated result in the shared expert workspace.
        digest = hashlib.sha256((str(cfg.get("thread_id") or "") + text).encode()).hexdigest()[:24]
        yield index, message, f"{mw._large_tool_results_prefix}/{digest}", text


def _project(mw: Any, replacement: ToolMessage, text: str) -> ToolMessage:
    if not getattr(mw, "_query_budget", None):
        return replacement
    # Keep the native, verified file pointer but avoid replaying sample rows.
    pointer = replacement.text.split("\n", 1)[0]
    if mw._large_tool_results_prefix not in pointer:
        return replacement
    return replacement.model_copy(update={"content": f"{pointer}\n{result_note(text)}"})


def prune_context_tools(mw: Any, request: Any) -> Any:
    from deepagents.middleware._message_eviction import _offload_tool_message_content

    messages = list(request.messages)
    changed = False
    for index, message, prefix, text in _candidates(mw, request):
        try:
            replacement = _offload_tool_message_content(message, text, mw._backend, prefix)
        except Exception as exc:
            logger.debug("Old tool offload unavailable (%s)", type(exc).__name__)
            continue
        if replacement is not None:
            messages[index] = _project(mw, replacement, text)
            changed = True
    # Keep the raw checkpoint and tool call/result pairing unchanged.
    return request.override(messages=messages) if changed else request


async def aprune_context_tools(mw: Any, request: Any) -> Any:
    from deepagents.middleware._message_eviction import _aoffload_tool_message_content

    messages = list(request.messages)
    changed = False
    for index, message, prefix, text in _candidates(mw, request):
        try:
            replacement = await _aoffload_tool_message_content(message, text, mw._backend, prefix)
        except Exception as exc:
            logger.debug("Old tool offload unavailable (%s)", type(exc).__name__)
            continue
        if replacement is not None:
            messages[index] = _project(mw, replacement, text)
            changed = True
    return request.override(messages=messages) if changed else request
