"""Expose the category operations queries through Octop's managed MCP gateway."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

TOOLS = frozenset(
    {
        "metric_catalog",
        "query_metrics",
        "board_metrics",
        "supply_metrics",
        "yxrepair_metrics",
        "yxrepair_series",
        "p1_ratio",
        "data_status",
        "query_drill",
        "quality_daily",
        "query_quality",
        "query_config",
        "query_strategies",
        "get_strategy",
        "daily_summary",
    }
)
SCOPES = {
    "query_drill": ("mode", ("agg",)),
    "query_quality": ("sub", ("status", "source-status", "by-dim")),
    "query_config": ("sub", ("dims", "thresholds", "repair-groups", "category-rules")),
}


def _catalog(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    listed = []
    for tool in tools:
        name = tool.get("name")
        if name not in TOOLS:
            continue
        tool["annotations"] = {"readOnlyHint": True}
        if name in SCOPES:
            field, choices = SCOPES[name]
            schema = tool["inputSchema"]
            schema["properties"][field] = {"type": "string", "enum": list(choices)}
            if name == "query_config":
                schema["required"] = sorted({*schema.get("required", []), field})
        listed.append(tool)
    return listed


def _error(request_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    )


async def mcp(request: Request) -> Response:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            return Response(status_code=413)
    try:
        payload = json.loads(body)
    except ValueError:
        return _error(None, -32700, "Invalid JSON")
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid request")
    request_id = payload.get("id")
    method = payload.get("method")
    if method in ("notifications/initialized", "notifications/cancelled") and "id" not in payload:
        return Response(status_code=202)
    if method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": {}})
    if method not in ("initialize", "tools/list", "tools/call"):
        return _error(request_id, -32601, "Method not available")
    if method == "tools/call":
        params = payload.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(request_id, -32602, "Invalid tool parameters")
        name = params["name"]
        if name not in TOOLS:
            return _error(request_id, -32602, "Tool not available in the enterprise catalog")
        arguments = params.setdefault("arguments", {})
        if not isinstance(arguments, dict):
            return _error(request_id, -32602, "Invalid tool arguments")
        if name in SCOPES:
            field, choices = SCOPES[name]
            default = None if name == "query_config" else choices[0]
            if arguments.setdefault(field, default) not in choices:
                return _error(request_id, -32602, "Only the listed query scopes are available")

    try:
        reply = await request.app.state.client.post(request.app.state.upstream, json=payload)
        reply.raise_for_status()
        result = reply.json()
        if method == "tools/list" and "result" in result:
            result["result"]["tools"] = _catalog(result["result"]["tools"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return _error(request_id, -32000, "Category operations service unavailable")
    return JSONResponse(result)


@asynccontextmanager
async def lifespan(app: Starlette):
    upstream = os.environ["OCTOP_CATEGORY_OPS_UPSTREAM"]
    address = urlsplit(upstream)
    if (
        address.scheme not in {"http", "https"}
        or not address.hostname
        or address.username is not None
        or address.query
        or address.fragment
    ):
        raise ValueError(
            "OCTOP_CATEGORY_OPS_UPSTREAM must be an HTTP(S) endpoint without credentials"
        )
    app.state.upstream = upstream
    async with httpx.AsyncClient(
        headers={"Accept": "application/json, text/event-stream"},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(80, connect=5),
    ) as client:
        app.state.client = client
        yield


app = Starlette(routes=[Route("/mcp", mcp, methods=["POST"])], lifespan=lifespan)
