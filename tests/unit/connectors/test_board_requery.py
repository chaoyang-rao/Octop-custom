"""Editing one saved query must not replace unrelated filters or reuse old values."""

import json
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import Tool
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, definition, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.connectors import board_tools
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.connectors.board_plan import BoardPlanner
from octop.infra.errors import OctopError

TREND = "get_trend_chart"
QUERY = {
    "source": "negative-profit",
    "tool": TREND,
    "arguments": {
        "startDate": "@today-6",
        "endDate": "@today",
        "category": "phone",
        "filters": {"warehouse": "东莞", "brands": ["苹果"]},
    },
}
VIEW = {
    "index": 0,
    "title": "负利润趋势",
    "path": "data",
    "fields": {"day": "日期", "amount": "金额"},
    "type": "bar",
}
LAST_WEEK = {
    "tool": TREND,
    "arguments": {"startDate": "@week-7", "endDate": "@week-1"},
    "title": "上周负利润趋势",
}


def models(*replies):
    invoke = AsyncMock(side_effect=[json.dumps(r) for r in replies])
    return SimpleNamespace(get=lambda _: SimpleNamespace(ainvoke_text=invoke), invoke=invoke)


@pytest.fixture
async def saved(node, monkeypatch):
    entries = [
        definition(k, url=f"https://test.example/{k}") for k in ("negative-profit", "dianjian")
    ]
    node.remote[node.alice.id] = snapshot(entries)
    for entry in entries:
        await authorize(node, entry=entry)
    schema = {
        "type": "object",
        "properties": {
            "startDate": {"type": "string"},
            "endDate": {"type": "string"},
            "category": {"type": "string"},
            "filters": {"type": "object"},
            "dimension": {"type": "string"},
        },
    }
    node.trend = Tool(name=TREND, inputSchema=schema)
    node.calls = []
    node.revoke = False

    @asynccontextmanager
    async def session(spec):
        async def listed(cursor):
            if spec["url"].endswith("dianjian"):
                return SimpleNamespace(
                    tools=[
                        Tool(name="dj_overview", inputSchema={"type": "object", "properties": {}})
                    ],
                    nextCursor=None,
                )
            return SimpleNamespace(
                tools=[node.trend, Tool(name="get_attribution_chart", inputSchema=schema)],
                nextCursor=None,
            )

        async def call(name, args):
            node.calls.append((name, args))
            if node.revoke:
                node.remote[node.alice.id] = snapshot([], revision=2)
            if name == "dj_overview":
                return {"structuredContent": {"equipmentCount": 1234}}
            rows = [
                {
                    "day": "sample-day",
                    "amount": 2000 + len(node.calls),
                    "units": 5,
                    "brand": "example-brand",
                }
            ] * 69
            return {"structuredContent": {"data": rows}}

        yield SimpleNamespace(list_tools=listed, call_tool=call)

    monkeypatch.setattr(board_tools, "_open_session", session)
    with authenticated_vault_actor(node.alice.id):
        node.planner = BoardPlanner(node.sync, node.alice.id, "zh")
        node.planner.today = date(2026, 12, 15)
        response = await node.planner.plan(
            "近七天负利润",
            models({"sources": ["negative-profit"]}, {"queries": [QUERY]}, {"cards": [VIEW]}),
        )
        node.recipe = response.cards[0].recipe
        yield node


async def test_same_daily_trend_edits_only_time_and_refresh_rolls_with_week(saved):
    planner = saved.planner
    model = models(LAST_WEEK)
    card = await planner.requery(saved.recipe, "把趋势统计期改为上个自然周", model)
    assert card.title == "上周负利润趋势" and card.type == "bar"
    assert card.recipe != saved.recipe
    assert saved.calls[-1] == (
        TREND,
        QUERY["arguments"] | {"startDate": "2026-12-07", "endDate": "2026-12-13"},
    )
    assert len(card.rows) == 69 and not card.truncated and card.rows[0][1] == 2002
    assert await planner.describe_recipe(saved.recipe) == QUERY | {
        "path": "data",
        "fields": VIEW["fields"],
        "limit": None,
    }
    definition = await planner.describe_recipe(card.recipe)
    assert definition["arguments"]["startDate"] == "@week-7"
    planner.today = date(2026, 12, 22)
    assert (await planner.refresh(card.recipe)).rows[0][1] == 2003
    assert saved.calls[-1][1]["startDate"] == "2026-12-14"
    assert model.invoke.await_count == 1
    for sensitive in [saved.recipe, "sample-day", "example-brand", "alice-private-token"]:
        assert sensitive not in str(model.invoke.await_args_list)


async def test_nested_filter_patch_preserves_other_keys_and_limit_can_be_removed(saved):
    preview = await saved.planner.requery(
        saved.recipe,
        "改为成都仓只看前60条",
        models({"tool": TREND, "arguments": {"filters": {"warehouse": "成都"}}, "limit": 60}),
    )
    assert saved.calls[-1][1]["filters"] == {"warehouse": "成都", "brands": ["苹果"]}
    assert len(preview.rows) == 60 and preview.truncated
    expanded = await saved.planner.requery(
        preview.recipe, "展示全部行", models({"tool": TREND, "limit": None})
    )
    assert len(expanded.rows) == 69 and not expanded.truncated


async def test_grouping_and_fields_use_live_schema_and_update_chart_recommendation(saved):
    model = models(
        {"tool": "get_attribution_chart", "arguments": {"dimension": "brand"}},
        {
            "cards": [
                VIEW
                | {
                    "title": "各品牌负利润单量",
                    "fields": {"brand": "品牌", "units": "单量"},
                    "type": "table",
                }
            ]
        },
    )
    card = await saved.planner.requery(saved.recipe, "按品牌看单量", model)
    assert card.title == "各品牌负利润单量" and card.type == "table"
    assert card.rows[0] == ["example-brand", 5] and card.columns == ["品牌", "单量"]
    assert saved.calls[-1][1]["filters"] == QUERY["arguments"]["filters"]
    assert "example-brand" not in str(model.invoke.await_args_list)


async def test_new_source_gets_no_filters_or_context_from_the_previous_source(saved):
    model = models(
        {"switchSource": "dianjian"},
        {"tool": "dj_overview", "arguments": {}},
        {
            "cards": [
                VIEW
                | {
                    "title": "设备总数",
                    "type": "kpi",
                    "path": "",
                    "fields": {"equipmentCount": "数量"},
                }
            ]
        },
    )
    card = await saved.planner.requery(saved.recipe, "改看点检设备总数", model)
    assert (card.source, card.title, card.rows) == ("dianjian", "设备总数", [[1234]])
    assert saved.calls[-1] == ("dj_overview", {})
    assert "东莞" not in str(model.invoke.await_args_list[1:])
    assert "苹果" not in str(model.invoke.await_args_list[1:])
    assert (await saved.planner.describe_recipe(card.recipe))["source"] == "dianjian"


async def test_layout_metadata_only_needs_a_valid_local_member_recipe(saved):
    saved.client.fetch_mcp_catalog.reset_mock()
    saved.remote[saved.alice.id] = snapshot([], revision=2)
    description = await saved.planner.describe_recipe(saved.recipe)
    assert description["arguments"] == QUERY["arguments"]
    saved.client.fetch_mcp_catalog.assert_not_called()
    with pytest.raises(OctopError):
        await saved.planner.requery(saved.recipe, "修改时间", models(LAST_WEEK))


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"tool": TREND, "title": "改名假装修改口径"},
        {"switchSource": "disallowed"},
        {"tool": "write_data"},
        {"tool": TREND, "arguments": {"as_user": "bob"}},
        {"tool": TREND, "arguments": {"startDate": "@unknown"}},
    ],
)
async def test_unsupported_noop_and_untrusted_edits_fail_before_dispatch(saved, payload):
    with pytest.raises(ValueError):
        await saved.planner.requery(saved.recipe, "改动数据", models(payload))
    assert len(saved.calls) == 1


async def test_relabeling_only_or_hallucinated_fields_cannot_fake_requery(saved):
    for fields in [{"day": "日期", "amount": "单量"}, {"missing": "单量"}]:
        with pytest.raises(ValueError):
            await saved.planner.requery(
                saved.recipe,
                "改看单量",
                models({"tool": TREND, "project": True}, {"cards": [VIEW | {"fields": fields}]}),
            )


async def test_cross_member_tamper_contract_change_and_revocation_fail_closed(saved):
    model = models(LAST_WEEK)
    with authenticated_vault_actor(saved.bob.id), pytest.raises(OctopError):
        await BoardPlanner(saved.sync, saved.bob.id, "zh").describe_recipe(saved.recipe)
    with pytest.raises(OctopError):
        await saved.planner.requery("tampered" + saved.recipe, "改为上周", model)
    saved.trend.description = "new contract"
    with pytest.raises(ValueError):
        await saved.planner.requery(saved.recipe, "改为上周", model)
    model.invoke.assert_not_called()
    saved.trend.description = None
    saved.revoke = True
    with pytest.raises(OctopError):
        await saved.planner.requery(saved.recipe, "改为上周", model)
