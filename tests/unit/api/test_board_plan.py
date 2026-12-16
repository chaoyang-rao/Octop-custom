"""Exercise the complete preview/refresh pipeline with a newly discovered tool."""

import json
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.types import Tool, ToolAnnotations
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.api.deps import current_user, get_server
from octop.api.routers.boards import router
from octop.infra.connectors import board_tools
from octop.infra.connectors.board_plan import _resolve
from octop.infra.errors import OctopError

PLAN = "/api/boards/plan"
REFRESH = "/api/boards/refresh"
PROMPT = {"prompt": "Show daily scrap counts from last week."}


@pytest.fixture
async def api(node, monkeypatch):
    await authorize(node)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    node.actor = node.alice
    app.dependency_overrides[current_user] = lambda: node.actor
    app.dependency_overrides[get_server] = lambda: node.server

    @app.exception_handler(OctopError)
    async def handler(request, error):
        return JSONResponse(status_code=error.status, content=error.to_envelope())

    node.calls = []
    node.rows = None
    node.read = Tool(
        name="read_scrap",
        description="Daily scrap counts",
        annotations=ToolAnnotations(readOnlyHint=True),
        inputSchema={
            "type": "object",
            "properties": {"since": {"type": "string"}},
            "required": ["since"],
        },
    )
    node.query = {"source": "quality", "tool": "read_scrap", "arguments": {"since": "@week-7"}}
    node.view = {
        "index": 0,
        "title": "Scrap",
        "type": "bar",
        "path": "summary",
        "fields": {"day": "Day", "scrap": "Scrap"},
    }
    node.revoke = False

    async def listed(cursor):
        return SimpleNamespace(tools=[node.read], nextCursor=None)

    async def call(name, args):
        node.calls.append((name, args))
        if node.rows is not None:
            return {"structuredContent": {"summary": node.rows}}
        return {
            "structuredContent": {
                "summary": [
                    {
                        "day": "Tuesday",
                        "scrap": 93571 + len(node.calls),
                        "email": "personal@example.org",
                        "extra": "NOT_FOR_MODEL",
                    }
                ]
            }
        }

    @asynccontextmanager
    async def session(spec):
        yield SimpleNamespace(list_tools=listed, call_tool=call)

    monkeypatch.setattr(board_tools, "_open_session", session)

    async def reply(message, **kwargs):
        context = json.loads(message)["context"]
        if isinstance(context, list):
            if node.revoke:
                node.remote[node.alice.id] = snapshot([], revision=2)
            return json.dumps({"cards": [node.view]})
        if "tools" in context:
            return json.dumps({"queries": [node.query], "refreshMinutes": 30, "name": "Last week"})
        return '{"sources":["quality"]}'

    node.invoke = AsyncMock(side_effect=reply)
    node.registry.host_models = SimpleNamespace(
        get=lambda _: SimpleNamespace(ainvoke_text=node.invoke)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://member.example"
    ) as client:
        node.http = client
        yield node


async def test_personal_dynamic_plan_and_refresh_do_not_save_or_send_rows_to_model(api):
    response = await api.http.post(PLAN, json=PROMPT)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["refreshMinutes"] == 30
    (card,) = response.json()["cards"]
    assert card["columns"] == ["Day", "Scrap"] and card["rows"] == [["Tuesday", 93572]]
    assert card["tool"] == "read_scrap"
    assert not api.calls[0][1]["since"].startswith("@")
    for word in (
        "93572",
        "Tuesday",
        "NOT_FOR_MODEL",
        "personal@example.org",
        "alice-private-token",
    ):
        assert word not in str(api.invoke.await_args_list)
    assert "NOT_FOR_MODEL" not in response.text
    refresh = await api.http.post(REFRESH, json={"recipe": card["recipe"]})
    assert refresh.status_code == 200 and refresh.json()["rows"] == [["Tuesday", 93573]]
    assert api.invoke.await_count == 3
    assert api.calls[0] == api.calls[1]


async def test_recipe_cannot_cross_users_or_override_tool(api):
    recipe = (await api.http.post(PLAN, json=PROMPT)).json()["cards"][0]["recipe"]
    assert (await api.http.post(REFRESH, json={"recipe": "tampered" + recipe})).status_code == 403
    assert (
        await api.http.post(REFRESH, json={"recipe": recipe, "tool": "other"})
    ).status_code == 422
    api.actor = api.bob
    assert (await api.http.post(REFRESH, json={"recipe": recipe})).status_code == 403
    assert len(api.calls) == 1


async def test_contract_drift_requires_a_new_preview(api):
    recipe = (await api.http.post(PLAN, json=PROMPT)).json()["cards"][0]["recipe"]
    api.read.description = "A new definition"
    assert (await api.http.post(REFRESH, json={"recipe": recipe})).status_code == 502
    assert len(api.calls) == 1


async def test_revoked_during_model_projection_never_shows_data(api):
    api.revoke = True
    result = (await api.http.post(PLAN, json=PROMPT)).json()
    assert not result["cards"] and result["warnings"]


async def test_model_cannot_select_undeclared_action_or_swap_in_values(api):
    api.query["tool"] = "undeclared"
    result = (await api.http.post(PLAN, json=PROMPT)).json()
    assert not result["cards"] and result["warnings"] and not api.calls
    api.query["tool"] = "read_scrap"
    api.view["fields"] = {"invented": "100%"}
    result = (await api.http.post(PLAN, json=PROMPT)).json()
    assert not result["cards"] and result["warnings"]


def test_relative_dates_cross_week_month_and_year():
    assert _resolve(
        ["@week-7", "@week-1", "@lastMonth", "@month-1", "@today-6", "2025-02-01"], date(2026, 1, 1)
    ) == ["2025-12-22", "2025-12-28", "2025-12-01", "2025-12-31", "2025-12-26", "2025-02-01"]


async def test_many_cards_share_one_read_and_persist_the_requested_scope(api):
    api.rows = [{"day": str(i), "scrap": i} for i in range(123)]
    cards = [dict(api.view, title=f"View {i}", type="table") for i in range(6)]
    cards[1]["limit"] = 100
    cards[2]["limit"] = 50
    api.invoke.side_effect = [
        '{"sources":["quality"]}',
        json.dumps({"queries": [api.query, api.query]}),
        json.dumps({"cards": cards}),
    ]
    result = (await api.http.post(PLAN, json=PROMPT)).json()
    assert not result["warnings"]
    actual = result["cards"]
    assert len(api.calls) == 1
    assert [len(c["rows"]) for c in actual] == [123, 100, 50, 123, 123, 123]
    assert [c["truncated"] for c in actual] == [False, True, True, False, False, False]
    assert actual[0]["rows"][-1] == ["122", 122]
    old = actual[2]["recipe"]
    still_limited = (await api.http.post(REFRESH, json={"recipe": old})).json()
    assert len(still_limited["rows"]) == 50
    expanded = (await api.http.post(REFRESH, json={"recipe": old, "all_rows": True})).json()
    assert expanded["recipe"] != old and expanded["rows"] == actual[0]["rows"]
    loaded = (await api.http.post(REFRESH, json={"recipe": expanded["recipe"]})).json()
    assert loaded["rows"] == actual[0]["rows"] and not loaded["truncated"]
    assert all(call == api.calls[0] for call in api.calls)
    assert api.invoke.await_count == 3
    api.actor = api.bob
    assert (await api.http.post(REFRESH, json={"recipe": old, "all_rows": True})).status_code == 403
    assert len(api.calls) == 4


async def test_more_than_four_sources_contracts_and_queries_survive_batching(api, monkeypatch):
    from tests.unit.connectors.test_enterprise_mcp_sync import definition

    from octop.infra.connectors.board_tools import BoardTool, BoardTools

    ids = [f"source{i}" for i in range(6)]
    entries = [definition(k, url=f"https://corp.example/{k}") for k in ids]
    api.remote[api.alice.id] = snapshot(entries, revision=2)
    for entry in entries:
        await authorize(api, entry=entry)
    original = BoardTools.tools

    async def large_contract(self, entry_id):
        (tool,) = await original(self, entry_id)
        return [
            BoardTool(
                tool.name,
                tool.description,
                dict(tool.schema, description="x" * 18000),
                tool.fingerprint,
            )
        ]

    monkeypatch.setattr(BoardTools, "tools", large_contract)

    async def generate(message, **kwargs):
        context = json.loads(message)["context"]
        if isinstance(context, list):
            if "description" in context[0]:
                return json.dumps({"indices": [row["index"] for row in context]})
            return json.dumps(
                {"cards": [dict(api.view, index=x["index"], title=x["source"]) for x in context]}
            )
        if "tools" in context:
            return json.dumps(
                {"queries": [dict(api.query, source=t["source"]) for t in context["tools"]]}
            )
        return json.dumps({"sources": ids})

    api.invoke.side_effect = generate
    result = (await api.http.post(PLAN, json=PROMPT)).json()
    assert result["warnings"] == []
    assert [c["source"] for c in result["cards"]] == ids
    assert len(api.calls) == len(ids)
    assert all(len(c.args[0]) <= 90000 for c in api.invoke.await_args_list)


async def test_production_source_name_is_not_a_product_filter(api, monkeypatch):
    from octop.infra.connectors.board_plan import BoardPlanner, _normalize_pending_scope, _Query

    query = _Query(
        source="production-dashboard",
        tool="get_pending_summary",
        arguments={"categories": "一线生产", "with_tree": 0, "warehouses": "华南"},
    )
    _normalize_pending_scope(query)
    assert query.arguments == {"with_tree": 0, "warehouses": "华南"}
    query.arguments["categories"] = "手机"
    _normalize_pending_scope(query)
    assert query.arguments["categories"] == "手机"
    planner = BoardPlanner(api.sync, api.alice.id, "zh")
    call = AsyncMock(return_value={"matched_rows": 0, "total": 0})
    monkeypatch.setattr(planner.tools, "call", call)
    with pytest.raises(ValueError, match="No rows matched"):
        await planner._run(query, "bound")
    assert call.await_args.args[2]["categories"] == "手机"
    call.return_value = {"matched_rows": 5, "total": 0}
    data, _ = await planner._run(query, "bound")
    assert data["total"] == 0
