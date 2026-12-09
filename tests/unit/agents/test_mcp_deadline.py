"""A lost MCP response must finish as a failed tool call, without retrying it."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from langchain_core.tools import StructuredTool
from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
from langgraph.prebuilt.tool_node import ToolCallRequest
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData, Tool
from octop_harness import mcp
from octop_harness.middleware.mcp_tool_error import McpToolErrorMiddleware


def _request() -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": "production_overview", "args": {}, "id": "call-1"},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )


async def test_lost_response_times_out_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp, "_MCP_TOOL_TIMEOUT_SECONDS", 0.02, raising=False)
    cleaned = asyncio.Event()
    calls = 0

    async def lost_response() -> str:
        nonlocal calls
        calls += 1
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return "unreachable"

    tool = StructuredTool.from_function(
        coroutine=lost_response, name="production_overview", description="Read KPIs"
    )
    mcp._postprocess_mcp_tools([tool], server_name="production", tool_arg_aliases={})

    async def handler(_request: ToolCallRequest) -> Any:
        return await tool.ainvoke({})

    async with asyncio.timeout(0.5):
        result = await McpToolErrorMiddleware().awrap_tool_call(_request(), handler)

    assert result.status == "error"
    assert result.tool_call_id == "call-1"
    assert "timed out" in str(result.content).lower()
    assert "already obtained" in str(result.content)
    assert "Fix the tool arguments" not in str(result.content)
    assert calls == 1
    assert cleaned.is_set()


@pytest.mark.parametrize(
    "error",
    [
        McpError(ErrorData(code=408, message="Timed out waiting for CallToolRequest")),
        McpError(ErrorData(code=-32000, message="Connection closed")),
        httpx.ReadError("connection ended"),
        ExceptionGroup("transport", [httpx.ReadTimeout("read timed out")]),
    ],
)
async def test_transport_failure_reports_missing_data_without_argument_retry(
    error: Exception,
) -> None:
    async def handler(_request: ToolCallRequest) -> Any:
        raise error

    result = await McpToolErrorMiddleware().awrap_tool_call(_request(), handler)

    assert result.status == "error"
    assert "already obtained" in str(result.content)
    assert "Do not retry" in str(result.content)
    assert "Fix the tool arguments" not in str(result.content)


async def test_user_cancellation_propagates_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp, "_MCP_TOOL_TIMEOUT_SECONDS", 1, raising=False)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def pending() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return "unreachable"

    tool = StructuredTool.from_function(
        coroutine=pending, name="production_overview", description="Read KPIs"
    )
    mcp._postprocess_mcp_tools([tool], server_name="production", tool_arg_aliases={})
    task = asyncio.create_task(tool.ainvoke({}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()


async def test_success_preserves_result_and_argument_preparation() -> None:
    async def read_kpi(period: str, warehouse: str = "all") -> dict[str, str]:
        return {"period": period, "warehouse": warehouse}

    tool = StructuredTool.from_function(
        coroutine=read_kpi, name="production_overview", description="Read KPIs"
    )
    mcp._postprocess_mcp_tools([tool], server_name="production", tool_arg_aliases={})
    assert tool.coroutine is not None
    assert await tool.coroutine(period="week", warehouse=None) == {
        "period": "week",
        "warehouse": "all",
    }


async def test_empty_sse_response_finishes_and_closes_the_actual_sdk_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "_MCP_TOOL_TIMEOUT_SECONDS", 0.05)
    clients: list[httpx.AsyncClient] = []
    tool_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        if request.method == "GET":
            return httpx.Response(405)
        if request.method == "DELETE":
            return httpx.Response(200)
        payload = json.loads(request.content)
        if payload["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "diagnostic-session"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "serverInfo": {"name": "fixture", "version": "1"},
                    },
                },
            )
        if payload["method"] == "tools/call":
            tool_calls += 1
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"")
        return httpx.Response(202)

    def client_factory(**kwargs: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    tool = convert_mcp_tool_to_langchain_tool(
        None,
        Tool(
            name="production_overview",
            description="Read KPIs",
            inputSchema={"type": "object", "properties": {}},
        ),
        connection={
            "transport": "streamable_http",
            "url": "https://mcp.invalid/mcp",
            "httpx_client_factory": client_factory,
        },
    )
    mcp._postprocess_mcp_tools([tool], server_name="production", tool_arg_aliases={})

    async def handler(_request: ToolCallRequest) -> Any:
        return await tool.ainvoke({})

    async with asyncio.timeout(1):
        result = await McpToolErrorMiddleware().awrap_tool_call(_request(), handler)
    assert result.status == "error"
    assert "timed out" in str(result.content)
    assert tool_calls == 1
    assert clients and all(client.is_closed for client in clients)
