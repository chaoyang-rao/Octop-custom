"""Edits are preview-only deltas against the supplied personal board."""

import json
from dataclasses import replace

import pytest
from tests.unit.api.test_board_plan import PLAN, PROMPT, REFRESH
from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

URL = "/api/boards/edit"
CARD = {
    "id": "local-one",
    "title": "Discounts",
    "type": "table",
    "width": 2,
    "metrics": ["Total discounts"],
}
BODY = {
    "name": "Ops",
    "cards": [CARD, dict(CARD, id="local-two", title="Sales")],
    "refreshMinutes": 15,
    "prompt": "Move the last card to first, make it full width, use a line chart.",
}


async def test_layout_only_handles_follow_up_by_current_slot_without_reading_mcp(api):
    api.invoke.side_effect = [
        json.dumps(
            {
                "updates": [{"card": 2, "position": 1, "type": "line", "width": 3}],
                "refreshMinutes": 30,
            }
        )
    ]
    result = await api.http.post(
        URL, json=BODY | {"focusId": "local-two", "history": ["Show me sales"]}
    )
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json() == {
        "updates": [
            {"id": "local-two", "type": "line", "width": 3, "position": 1, "remove": False}
        ],
        "refreshMinutes": 30,
    }
    context = json.loads(api.invoke.await_args.args[0])["context"]
    assert context["focus"] == 2 and context["history"] == ["Show me sales"]
    assert "local-one" not in str(context) and not api.calls


async def test_data_edit_returns_live_preview_without_mutating_original_recipe(api):
    original = (await api.http.post(PLAN, json=PROMPT)).json()["cards"][0]
    start = api.calls[0]
    assert len(api.calls) == 1
    api.invoke.reset_mock()
    api.invoke.side_effect = [
        json.dumps({"updates": [{"card": 1, "type": "line", "query": "Only yesterday"}]}),
        json.dumps(
            {
                "tool": "read_scrap",
                "arguments": {"since": "@today-1"},
                "project": False,
                "title": "Yesterday",
            }
        ),
    ]
    body = BODY | {
        "prompt": "Only yesterday for the first chart",
        "cards": [CARD | {"recipe": original["recipe"], "metrics": []}],
    }
    response = await api.http.post(URL, json=body)
    data = response.json()["updates"][0]["data"]
    assert (
        data["recipe"] != original["recipe"]
        and data["type"] == "line"
        and data["rows"] == [["Tuesday", 93573]]
    )
    assert api.calls[1] != start
    assert original["recipe"] not in str(api.invoke.await_args_list)
    assert "NOT_FOR_MODEL" not in str(api.invoke.await_args_list)
    assert (await api.http.post(REFRESH, json={"recipe": original["recipe"]})).is_success
    assert api.calls[-1] == start


async def test_preset_is_upgraded_only_after_successful_dynamic_read(api):
    api.invoke.side_effect = [
        '{"updates":[{"card":1,"query":"Daily scrap this month","type":"bar"}]}',
        '{"sources":["quality"]}',
        json.dumps({"queries": [api.query]}),
        json.dumps({"cards": [api.view]}),
    ]
    updated = (await api.http.post(URL, json=BODY)).json()["updates"]
    assert len(updated) == 1 and updated[0]["id"] == "local-one"
    assert updated[0]["data"]["recipe"] and updated[0]["data"]["rows"] == [["Tuesday", 93572]]


@pytest.mark.parametrize(
    "updates",
    [
        [{"card": 3, "width": 1}],
        [{"card": 1, "type": "html"}],
        [{"card": 2, "width": 4}],
        [{"card": 1, "recipe": "spoof"}],
        [{"card": 1, "position": 2}, {"card": 2, "position": 2}],
        [{"card": 1, "position": 2}, {"card": 1, "query": "custom"}],
        [{"card": 1, "remove": True, "type": "kpi"}],
    ],
)
async def test_invalid_edits_do_not_change_other_cards_or_run_tools(api, updates):
    api.invoke.side_effect = [json.dumps({"updates": updates})]
    response = (await api.http.post(URL, json=BODY)).json()
    assert response["question"] and response["updates"] == [] and not api.calls


async def test_no_partial_edit_if_query_fails_or_access_denied(api):
    api.actor = replace(api.alice, permissions=[])
    api.invoke.side_effect = [
        '{"updates":[{"card":1,"width":1},{"card":2,"query":"change source"}]}'
    ]
    result = (await api.http.post(URL, json=BODY)).json()
    assert result["question"] and result["updates"] == [] and not api.calls


async def test_reject_invalid_context_before_model_and_do_not_send_private_note_body(api):
    for bad in [
        {"cards": [CARD, CARD]},
        {"focusId": "unknown"},
        {"cards": [CARD | {"note": "private"}]},
    ]:
        assert (await api.http.post(URL, json=BODY | bad)).status_code == 422
    api.invoke.assert_not_called()
