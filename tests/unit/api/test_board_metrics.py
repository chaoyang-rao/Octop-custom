"""Board reads use existing member grants, never team membership or arbitrary MCP input."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, definition, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.api.deps import current_user, get_server
from octop.api.routers.boards import router
from octop.infra.agents.security.policy_store import SecuritySettingsStore
from octop.infra.connectors import board_metrics
from octop.infra.connectors.accounts.actor import current_vault_actor
from octop.infra.errors import OctopError

URL = "/api/boards/metrics"


@pytest.fixture
async def board(node, monkeypatch):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    node.actor = node.alice
    app.dependency_overrides[current_user] = lambda: node.actor
    app.dependency_overrides[get_server] = lambda: node.server

    @app.exception_handler(OctopError)
    async def error_handler(request, error):
        return JSONResponse(status_code=error.status, content=error.to_envelope())

    entries = [
        definition(service, url=f"https://corp.example/{service}")
        for service in ("production-dashboard", "aftersales-quality", "negative-profit")
    ]
    node.remote[node.alice.id] = snapshot(entries)
    for entry in entries:
        await authorize(node, entry=entry)
    node.calls = []
    node.block = set()
    node.revoke = False

    @asynccontextmanager
    async def fake_mcp(spec):
        assert current_vault_actor() == (True, node.alice.id)
        assert spec["headers"] == {"Authorization": "Bearer alice-private-token"}
        service = spec["url"].rsplit("/", 1)[1]

        async def call(name, args):
            node.calls.append((service, name))
            if service in node.block:
                await asyncio.Event().wait()
            if node.revoke:
                node.remote[node.alice.id] = snapshot([], revision=2)
            if service == "production-dashboard":
                assert name == "get_overview_kpi"
                assert args["date_type"] == "日"
                data = {
                    "cards": [
                        {"label": "维修成功率", "value": 94.01, "unit": "%"},
                        {"label": "内部时效平均值", "value": "16.70", "unit": "h"},
                        {"label": "整体时效平均值", "value": "NaN", "unit": "h"},
                    ]
                }
            elif service == "negative-profit":
                assert name == "get_overview_summary"
                data = {"negativeProfitCount": 22, "totalProfit": -77, "avgProfit": -3.5}
            elif name == "resolve_business_date":
                data = {"dateStart": "2026-12-11", "dateEnd": "2026-12-13", "periodComplete": False}
            else:
                assert service == "aftersales-quality" and name == "get_metric_overview"
                assert args["comparison"] == {"dateStart": "2026-12-04", "dateEnd": "2026-12-06"}
                data = {
                    "groups": [
                        {
                            "metrics": [
                                {
                                    "endType": "b",
                                    "metric": "qualityReturnRate",
                                    "state": "available",
                                    "value": 2.45,
                                },
                                {
                                    "endType": "b",
                                    "metric": "sales",
                                    "state": "available",
                                    "value": 0,
                                },
                                {
                                    "endType": "b",
                                    "metric": "qualityReturns",
                                    "state": "unavailable",
                                    "value": 999,
                                },
                            ],
                            "comparisonMetrics": [
                                {
                                    "endType": "b",
                                    "metric": "qualityReturnRate",
                                    "state": "available",
                                    "value": 1.18,
                                }
                            ],
                        }
                    ]
                }
            return {"structuredContent": {"data": data, "detail": "no-records-in-output"}}

        yield call

    monkeypatch.setattr(board_metrics, "open_mcp", fake_mcp)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://member.example"
    ) as client:
        node.http = client
        yield node


async def test_personal_board_reads_fixed_tools_and_projects_actual_dates(board):
    response = await board.http.get(URL)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert len(board.calls) == 10
    assert (
        "alice-private-token" not in response.text and "no-records-in-output" not in response.text
    )
    assert current_vault_actor() == (False, None)
    aftersales, production, profit = response.json()["sources"]
    assert aftersales["period"] == "2026-12-11 – 2026-12-13"
    assert aftersales["comparison"] == "2026-12-04 – 2026-12-06"
    assert aftersales["status"] == "partial" and aftersales["warnings"]
    assert profit["status"] == "available" and profit["fetched_at"]
    by_id = {m["id"]: m for s in (aftersales, production, profit) for m in s["metrics"]}
    assert len(by_id) == 14
    assert by_id["b_rate"] == {"id": "b_rate", "value": 2.45, "unit": "%", "previous": 1.18}
    assert by_id["b_sales"]["value"] == 0 and by_id["b_returns"]["value"] is None
    assert by_id["c_rate"]["value"] is None
    assert by_id["repair_rate"]["value"] == 94.01 and by_id["internal_time"]["value"] == 16.7
    assert by_id["total_time"]["value"] is None
    assert by_id["negative_count"]["value"] == 22 and by_id["total_profit"]["value"] == -77


async def test_board_only_allows_known_sources_and_refetches_once_per_source(board):
    for invalid in ("", "https://evil.example", "delete", "production,delete"):
        assert (await board.http.get(URL, params={"sources": invalid})).status_code == 422
    assert not board.calls
    for _ in range(2):
        result = await board.http.get(URL, params={"sources": "negative_profit,negative_profit"})
        assert len(result.json()["sources"]) == 1
    assert len(board.calls) == 4


async def test_other_members_and_unprivileged_users_cannot_reuse_grants(board):
    board.actor = board.bob
    response = await board.http.get(URL)
    assert all(s["status"] == "unavailable" for s in response.json()["sources"])
    board.actor = replace(board.alice, permissions=[])
    assert (await board.http.get(URL)).status_code == 403
    assert not board.calls


async def test_interactive_approval_blocks_unattended_mcp_reads(board):
    SecuritySettingsStore(settings_repo=board.services.settings_repo).save(
        {"hitl": {"enabled": True}}
    )
    response = await board.http.get(URL)
    assert all(s["status"] == "unavailable" for s in response.json()["sources"])
    assert not board.calls


async def test_revocation_between_mcp_calls_discards_metrics(board):
    board.revoke = True
    response = await board.http.get(URL + "?sources=negative_profit")
    source = response.json()["sources"][0]
    assert source["status"] == "unavailable" and not source["metrics"]
    assert len(board.calls) == 1


async def test_timeout_does_not_hide_other_sources(board, monkeypatch):
    board.block.add("production-dashboard")
    monkeypatch.setattr(board_metrics, "_SOURCE_TIMEOUT", 1)
    response = await board.http.get(URL + "?sources=production,negative_profit")
    failed, success = response.json()["sources"]
    assert failed["status"] == "unavailable" and failed["metrics"] == []
    assert success["status"] == "available"
