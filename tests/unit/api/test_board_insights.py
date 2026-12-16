"""Selected board data, model boundaries and opt-in reads."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.connectors.board_plan import BoardPlanner

ASK = "/api/boards/ask"
WIDGET = "/api/boards/widget"
TABLE = {
    "title": "Weekly",
    "source": "Sample",
    "scope": "December 1–4",
    "columns": ["day", "count", "email"],
    "rows": [["Tue", 0, "person@example.org"], ["Thu", 7, None]],
    "fetchedAt": "2026-12-05T01:00:00Z",
    "warnings": ["Some dates missing"],
}
REQUEST = {"tables": [TABLE], "prompt": "What changed?"}


async def test_selected_evidence_only_and_no_extra_reads_by_default(api):
    api.invoke.side_effect = ["<think>hidden</think>Two days are shown."]
    point = {
        "field": "count",
        "value": 0,
        "row": {"day": "Tue", "count": 0, "email": "private@example.org"},
    }
    response = await api.http.post(
        ASK, json={**REQUEST, "point": point, "history": [{"role": "user", "text": "When?"}]}
    )
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["answer"] == "Two days are shown."
    assert "Some dates missing" in response.json()["warnings"]
    message = api.invoke.await_args.args[0]
    assert "example.org" not in message and "email" not in message
    context = json.loads(message)
    assert context["selected"]["value"] == 0 and context["selected"]["row"]["day"] == "Tue"
    assert context["data"][0]["rows"] == [["Tue", 0], ["Thu", 7]]
    assert context["history"][0]["text"] == "When?"
    assert not api.calls


async def test_authorized_lookup_uses_existing_read_and_reports_its_source(api):
    api.invoke.side_effect = [
        '{"sources":["quality"]}',
        json.dumps({"queries": [api.query]}),
        json.dumps({"cards": [api.view]}),
        "Additional results are available.",
    ]
    result = (await api.http.post(ASK, json={**REQUEST, "lookup": True})).json()
    assert len(api.calls) == 1 and any("read_scrap" in w for w in result["warnings"])
    assert any("93572" in warning for warning in result["warnings"])
    assert json.loads(api.invoke.await_args_list[0].args[0])["request"] == REQUEST["prompt"]
    payload = json.loads(api.invoke.await_args.args[0])
    assert payload["data"][1]["rows"] == [["Tuesday", 93572]]


async def test_large_analysis_summarizes_all_numeric_observations_and_discloses_sampling(api):
    api.invoke.side_effect = ["Done"]
    table = TABLE | {"rows": [[str(i), i, None] for i in range(6000)]}
    result = (await api.http.post(ASK, json=REQUEST | {"tables": [table]})).json()
    selected = json.loads(api.invoke.await_args.args[0])["data"][0]
    assert selected["rowCount"] == 6000 and selected["numericStats"][0]["max"] == 5999
    assert len(selected["firstRows"]) < 6000
    assert any("6000" in warning for warning in result["warnings"])


async def test_ask_rejects_invalid_shapes_and_private_only_data(api):
    for extra in (
        {"tables": []},
        {"lookup": "yes"},
        {"tables": [TABLE | {"rows": [[1]]}]},
        {"recipe": "opaque"},
    ):
        assert (await api.http.post(ASK, json=REQUEST | extra)).status_code == 422
    private = TABLE | {"columns": ["令牌"], "rows": [["should-not-send"]]}
    result = await api.http.post(ASK, json=REQUEST | {"tables": [private]})
    assert result.status_code == 200 and result.json()["warnings"]
    api.invoke.assert_not_called()


async def test_widget_accepts_schema_only_and_rejects_made_up_measures(api):
    spec = {
        "title": "Status",
        "layout": "stack",
        "blocks": [{"kind": "rank", "value": "count", "label": "day"}],
    }
    api.invoke.side_effect = [json.dumps(spec), json.dumps(spec)]
    body = {"columns": ["day", "count"], "numeric": ["count"], "prompt": "Rank daily volume"}
    result = await api.http.post(WIDGET, json=body)
    assert result.status_code == 200 and result.json()["blocks"][0]["value"] == "count"
    assert result.headers["cache-control"] == "no-store"
    assert (await api.http.post(WIDGET, json=body | {"rows": [[1]]})).status_code == 422
    assert not (
        await api.http.post(WIDGET, json=body | {"columns": ["day", "x"], "numeric": ["x"]})
    ).is_success
    assert not api.calls


async def test_unprivileged_member_cannot_trigger_model_or_lookup(api, monkeypatch):
    api.actor = replace(api.alice, permissions=[])
    plan = AsyncMock()
    monkeypatch.setattr(BoardPlanner, "plan", plan)
    assert (await api.http.post(ASK, json=REQUEST | {"lookup": True})).status_code == 403
    assert (
        await api.http.post(WIDGET, json={"columns": ["v"], "numeric": ["v"], "prompt": "Rank"})
    ).status_code == 403
    api.invoke.assert_not_called()
    plan.assert_not_called()
