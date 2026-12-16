"""Conversational metric plans use current grants and cannot activate rules themselves."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.unit.api.test_board_metrics import board as board
from tests.unit.api.test_board_monitors import BASE, bot, definition
from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import authorize
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

PLAN = BASE + "/plan"
CHANGES = {
    "name": "Scrap total",
    "left": {"field": "Scrap", "agg": "sum"},
    "comparison": "gt",
    "threshold": 10,
    "intervalMinutes": 15,
    "consecutive": 2,
}


def request_for(rule):
    return {
        "boardId": rule["boardId"],
        "boardName": rule["boardName"],
        "cards": [
            {
                "id": rule["cardId"],
                "title": rule["cardTitle"],
                "position": 1,
                "metrics": [],
                "recipe": rule["recipe"],
            }
        ],
        "prompt": "Check scrap totals every 15 minutes. Alert after two readings over 10.",
        "history": [],
    }


async def test_dynamic_monitor_clarifies_then_previews_live_data_without_saving(api, monkeypatch):
    _, channel, ws = bot(api, monkeypatch)
    body = request_for(await definition(api))
    body["cards"][0]["position"] = 3  # Notes in slots 1 and 2 were not sent.
    api.calls.clear()
    api.rows = [{"day": "private-shift", "scrap": 87561}, {"day": "Monday", "scrap": 3}]
    api.invoke.reset_mock()
    api.invoke.side_effect = [
        '{"question":"Which card?"}',
        json.dumps({"card": 3, "changes": CHANGES}),
        '{"changes":{"threshold":20,"notifyRecovery":false}}',
    ]
    answer = (await api.http.post(PLAN, json=body)).json()
    assert answer["question"] == "Which card?" and not answer.get("input") and not api.calls
    followup = body | {
        "prompt": "Card 3",
        "history": [body["prompt"], answer["question"]],
        "focusId": body["cards"][0]["id"],
    }
    response = await api.http.post(PLAN, json=followup)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    proposal = response.json()
    draft = proposal["input"]
    assert draft["recipe"] == body["cards"][0]["recipe"] and draft["cardId"] == "c"
    assert all(draft[key] == value for key, value in CHANGES.items())
    assert proposal["reading"]["value"] == 87564
    assert body["prompt"] in str(api.invoke.await_args)
    api.rows = [{"day": "Tuesday", "scrap": 0}]
    updated = (
        await api.http.post(
            PLAN,
            json=followup
            | {"draft": draft, "prompt": "Make it 20, with no recovery notification."},
        )
    ).json()
    assert updated["input"] == draft | {"threshold": 20, "notifyRecovery": False}
    assert updated["reading"]["value"] == 0 and len(api.calls) == 2
    for private in (draft["recipe"], "alice-private-token", "private-shift", "87561", "87564"):
        assert private not in str(api.invoke.await_args_list)
    assert (await api.http.get(BASE)).json() == []
    channel._send_message.assert_not_called()
    ws.push_to_user.assert_not_called()


async def test_preset_metric_supports_previous_period_calculations_without_alerts(board):
    changes = {
        "name": "Profit change",
        "left": {"field": "negative_count", "agg": "first"},
        "right": {"field": "negative_count.previous", "agg": "first"},
        "op": "change",
        "comparison": "none",
        "target": 0,
    }
    invoke = AsyncMock(return_value=json.dumps({"card": 1, "changes": changes}))
    board.registry.host_models = SimpleNamespace(get=lambda _: SimpleNamespace(ainvoke_text=invoke))
    body = {
        "boardId": "overview",
        "boardName": "Operations",
        "prompt": "Monitor the weekly change in negative-profit count. Target 0, no alerts.",
        "cards": [
            {"id": "orders", "title": "Orders", "position": 1, "metrics": ["negative_count"]}
        ],
        "history": [],
    }
    result = (await board.http.post(PLAN, json=body)).json()
    assert result["reading"]["value"] == 0
    assert result["input"]["comparison"] == "none" and result["input"]["target"] == 0
    assert result["input"]["right"] == changes["right"]
    assert not (await board.http.get(BASE)).json()


async def test_edit_uses_saved_configuration_and_apply_rejects_concurrent_changes(api, monkeypatch):
    _, _, ws = bot(api, monkeypatch, connected=False)
    original = await definition(
        api, filter={"field": "Day", "value": "Private shift"}, definition="Private notes"
    )
    body = request_for(original)
    mid = (await api.http.post(BASE, json=original)).json()["id"]
    url = BASE + "/" + mid
    api.rows = [{"day": "Private shift", "scrap": 87215}]
    event = (await api.http.post(url + "/check")).json()["events"][0]
    ws.push_to_user.assert_awaited_once()
    api.invoke.reset_mock()
    api.invoke.side_effect = [
        '{"monitor":1,"changes":{"threshold":30}}',
        '{"changes":{"enabled":false}}',
    ]
    change = (
        await api.http.post(
            PLAN, json=body | {"prompt": "Raise the Scrap target alert threshold to 30."}
        )
    ).json()
    assert change["monitorId"] == mid and change["previous"]["threshold"] == 10
    assert change["input"] == change["previous"] | {"threshold": 30}
    assert "events" not in change["previous"] and "value" not in change["previous"]
    api.rows = [{"day": "Private shift", "scrap": 4}]
    paused = (
        await api.http.post(
            PLAN,
            json=body | {"prompt": "Also pause it.", "monitorId": mid, "draft": change["input"]},
        )
    ).json()
    assert paused["input"] == change["input"] | {"enabled": False}
    assert paused["previous"] == change["previous"] and paused["monitorId"] == mid
    for private in (
        original["recipe"],
        mid,
        event["id"],
        "87215",
        "87,215",
        "Private shift",
        "Private notes",
    ):
        assert private not in str(api.invoke.await_args_list)
    (untouched,) = (await api.http.get(BASE)).json()
    assert untouched["threshold"] == 10 and untouched["enabled"] and untouched["events"] == [event]
    ws.push_to_user.assert_awaited_once()
    apply = {"previous": paused["previous"], "input": paused["input"]}
    # Acknowledging an event does not alter the definition being confirmed.
    assert (await api.http.post(url + "/read")).status_code == 204
    saved = await api.http.post(url + "/apply", json=apply)
    assert (
        saved.status_code == 200 and saved.json()["threshold"] == 30 and not saved.json()["enabled"]
    )
    assert saved.json()["events"][0]["read"]
    stale = await api.http.post(url + "/apply", json={**apply, "input": change["input"]})
    assert stale.status_code == 409
    assert (await api.http.get(BASE)).json() == [saved.json()]


@pytest.mark.parametrize(
    "bad",
    [
        {"card": 2, "changes": CHANGES},
        {"card": 1, "changes": CHANGES | {"recipient": "someone-else"}},
        {"card": 1, "changes": CHANGES | {"recipe": "replacement"}},
        {"card": 1, "changes": CHANGES | {"left": {"field": "Invented", "agg": "sum"}}},
        {"card": 1, "changes": CHANGES | {"threshold": None}},
        {"card": 1, "changes": CHANGES | {"intervalMinutes": 0}},
    ],
)
async def test_invalid_model_selection_never_runs_a_query_or_creates_a_rule(api, bad):
    body = request_for(await definition(api))
    api.invoke.side_effect = [json.dumps(bad)]
    api.calls.clear()
    proposal = (await api.http.post(PLAN, json=body)).json()
    assert proposal["question"] and not proposal.get("input") and not api.calls
    assert (await api.http.get(BASE)).json() == []


async def test_member_and_card_scope_are_checked_before_inference(api):
    original = await definition(api)
    mid = (await api.http.post(BASE, json=original)).json()["id"]
    body = request_for(original)
    api.calls.clear()
    api.invoke.reset_mock()
    api.actor = replace(api.alice, permissions=[])
    assert (await api.http.post(PLAN, json=body)).status_code == 403
    api.actor = api.bob
    await authorize(api, api.bob)
    assert (await api.http.post(PLAN, json=body)).status_code == 403
    api.actor = api.alice
    other = body | {"boardId": "unrelated", "monitorId": mid}
    assert (await api.http.post(PLAN, json=other)).status_code == 404
    api.invoke.assert_not_called()
    assert not api.calls


async def test_skipped_obsolete_recipe_does_not_change_card_numbers(api):
    original = await definition(api)
    body = request_for(original)
    card = body["cards"][0]
    body["cards"] = [
        card | {"id": "obsolete", "title": "Old", "recipe": "no-longer-valid"},
        card | {"position": 2},
    ]
    api.invoke.side_effect = [json.dumps({"card": 2, "changes": CHANGES})]
    api.calls.clear()
    result = (await api.http.post(PLAN, json=body)).json()
    assert result["input"]["recipe"] == original["recipe"]
    assert result["input"]["cardId"] == original["cardId"]
    assert result["reading"]["value"] == 93572
    assert len(api.calls) == 1 and "no-longer-valid" not in str(api.invoke.await_args)


async def test_named_kpi_preserves_its_column_when_projection_adds_unit(api):
    api.rows = [{"label": "维修成功率", "value": 91.35, "unit": "%"}]
    api.view["fields"] = {"维修成功率": "Repair rate"}
    body = request_for(await definition(api))
    changes = {
        "name": "Repair rate",
        "left": {"field": "Repair rate", "agg": "first"},
        "comparison": "lt",
        "threshold": 95,
    }
    api.invoke.side_effect = [
        json.dumps({"card": 1, "changes": changes}),
        '{"changes":{"threshold":93}}',
    ]
    result = (
        await api.http.post(
            PLAN, json=body | {"prompt": "Alert when the repair rate falls below 95%."}
        )
    ).json()
    assert result["reading"]["value"] == 91.35
    assert result["input"]["threshold"] == 95
    assert result["input"]["unit"] == "%"
    assert result["input"]["left"]["field"] == "Repair rate (%)"
    api.rows[0]["value"] = 92.5
    revised = (
        await api.http.post(PLAN, json=body | {"draft": result["input"], "prompt": "Make it 93%."})
    ).json()
    assert revised["input"] == result["input"] | {"threshold": 93}
    assert revised["reading"]["value"] == 92.5
    assert (await api.http.post(BASE + "/preview", json=revised["input"])).json()["value"] == 92.5
