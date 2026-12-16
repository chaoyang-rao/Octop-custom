"""Widget code uses the model as a text generator, never as a data or execution gateway."""

import json
from dataclasses import replace

import pytest
from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

URL = "/api/boards/widget-code"
BODY = {"prompt": "Show the timeline", "columns": ["Date", "Score"], "numeric": ["Score"]}
SOURCE = """function render({columns, rows, state, event}) {
    if (event) state.expanded = !state.expanded;
    return `<button data-action="flip">${escapeHtml(rows[0][0])}</button>`;
}"""


@pytest.mark.parametrize(
    "reply",
    [
        f"<think>hidden</think>Title: Trend\n```javascript\n{SOURCE}\n```",
        f"**Trend**\r\n```JS\r\n{SOURCE}\r\n```\r\n",
        json.dumps({"title": "Trend", "code": SOURCE}),
        "```json\n" + json.dumps({"title": "Trend", "code": SOURCE}) + "\n```",
    ],
)
async def test_schema_only_and_literal_javascript_preserved(api, reply):
    api.invoke.side_effect = [reply]
    response = await api.http.post(URL, json=BODY)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"title": "Trend", "code": SOURCE}
    call = api.invoke.await_args
    assert json.loads(call.args[0]) == BODY
    assert "data-row" in call.kwargs["system"] and "escapeHtml" in call.kwargs["system"]
    assert not api.calls


async def test_explicit_revision_may_include_current_source_and_safe_diagnostic(api):
    api.invoke.side_effect = [SOURCE]
    body = BODY | {
        "prompt": "Fix the undefined state",
        "previous": "function render() { return missing; }",
        "error": "runtime:ReferenceError:1",
    }
    response = await api.http.post(URL, json=body)
    assert response.status_code == 200
    assert response.json()["code"] == SOURCE
    assert response.json()["title"]
    assert json.loads(api.invoke.await_args.args[0]) == body
    assert not api.calls


@pytest.mark.parametrize(
    "invalid",
    [
        {"rows": [[1, 2]]},
        {"recipe": "not-allowed"},
        {"error": "runtime:Sensitive row value", "previous": SOURCE},
        {"error": "syntax:2"},
        {"previous": "x" * 65537},
        {"columns": []},
        {"columns": ["Score", "Score"]},
        {"numeric": ["Unknown"]},
        {"prompt": " "},
        {"prompt": "x" * 2401},
        {"prompt": "Bearer fake-private-value"},
        {"previous": 'const apiKey = "fake-client-credential";'},
        {"columns": ["Score", "access_token"]},
    ],
)
async def test_invalid_schema_and_private_material_never_reach_model(api, invalid):
    response = await api.http.post(URL, json=BODY | invalid)
    assert response.status_code == 422
    api.invoke.assert_not_called()
    assert not api.calls


@pytest.mark.parametrize(
    "reply",
    [
        "The requested output is too complex.",
        "A card\n```javascript\nfunction render() {",
        "function render() {" + " ".join(["x"] * 34000) + "}",
        "function render() { return 'Bearer fake-private-value' }",
        json.dumps({"title": "Oops", "code": {}}),
    ],
)
async def test_unusable_response_returns_safe_error(api, reply):
    api.invoke.side_effect = [reply]
    response = await api.http.post(URL, json=BODY)
    assert response.status_code == 422
    assert "fake-private-value" not in response.text
    assert "javascript" not in response.text


async def test_unprivileged_member_cannot_generate_widget_source(api):
    api.actor = replace(api.alice, permissions=[])
    response = await api.http.post(URL, json=BODY)
    assert response.status_code == 403
    api.invoke.assert_not_called()


async def test_provider_failure_is_not_echoed(api):
    api.invoke.side_effect = RuntimeError("internal provider metadata")
    response = await api.http.post(URL, json=BODY)
    assert response.status_code == 503
    assert "internal provider metadata" not in response.text


async def test_timeout_is_distinct_from_enterprise_auth_failure(api):
    api.invoke.side_effect = TimeoutError()
    response = await api.http.post(URL, json=BODY)
    assert response.status_code == 504
    assert response.json()["detail"]
    assert "credential" not in response.text


def test_code_follows_only_available_allowed_member_preferences():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from octop.infra.connectors.board_code import widget_model
    from octop.infra.errors import OctopError

    registry = SimpleNamespace(
        providers=SimpleNamespace(is_model_ref_usable=Mock(return_value=True)),
        model_ref_allowed_for_user=Mock(return_value=True),
    )
    row = SimpleNamespace(preferences_json='{"preferred_model":"team/fast"}')
    server = SimpleNamespace(
        app_runtime=SimpleNamespace(agent_registry=registry),
        services=SimpleNamespace(user_repo=SimpleNamespace(get=Mock(return_value=row))),
    )
    models = SimpleNamespace(get=Mock(return_value=SimpleNamespace(model_ref="team/fallback")))
    widget_model(server, models, 7)
    models.get.assert_called_once_with("team/fast")
    registry.model_ref_allowed_for_user.assert_called_with(7, "team/fast")
    registry.providers.is_model_ref_usable.return_value = False
    widget_model(server, models, 7)
    models.get.assert_called_with(None)
    registry.model_ref_allowed_for_user.return_value = False
    with pytest.raises(OctopError):
        widget_model(server, models, 7)


PAGE = "/api/boards/page-code"
SCHEMA = {"key": "t1", "title": "Daily scores", "columns": ["Date", "Score"], "numeric": ["Score"]}
PAGE_BODY = {"prompt": "Show score trends", "tables": [SCHEMA]}
PAGE_SOURCE = """function render({tables, width, dark, state, event, title}) {
    const v = tables.t1.rows[0]?.[1];
    return `<main><button data-table="t1" data-row="0" data-col="1">${escapeHtml(v ?? '—')}</button></main>`;
}"""


@pytest.mark.parametrize(
    "tables", [[], [SCHEMA], [SCHEMA, SCHEMA | {"key": "t7", "title": "Offers"}]]
)
async def test_whole_page_uses_named_schemas_without_querying_or_persisting(api, tables):
    body = PAGE_BODY | {"tables": tables}
    source = PAGE_SOURCE if tables else "function render({state}) { return '<div>Ready</div>'; }"
    api.invoke.side_effect = [f"Dashboard\n```js\n{source}\n```"]
    response = await api.http.post(PAGE, json=body)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"title": "Dashboard", "code": source}
    invocation = api.invoke.await_args
    assert json.loads(invocation.args[0]) == body
    system = invocation.kwargs["system"]
    assert "function render({tables, width, dark, state, event, title})" in system
    assert "data-table" in system and "empty rows" in system and "data-action" in system
    assert ("explicitly empty" in system) == (not tables)
    assert not api.calls


async def test_full_page_repair_uses_safe_error_type_and_source(api):
    api.invoke.side_effect = [PAGE_SOURCE]
    body = PAGE_BODY | {
        "previous": PAGE_SOURCE,
        "error": "syntax:SyntaxError:3",
        "prompt": "Fix this page",
    }
    response = await api.http.post(PAGE, json=body)
    assert response.status_code == 200
    assert response.json()["code"] == PAGE_SOURCE and response.json()["title"]
    assert json.loads(api.invoke.await_args.args[0]) == body


@pytest.mark.parametrize(
    "extra",
    [
        {"tables": [SCHEMA, SCHEMA]},
        {"tables": [SCHEMA | {"key": "__proto__"}]},
        {"tables": [SCHEMA | {"key": "t0"}]},
        {"tables": [SCHEMA | {"columns": []}]},
        {"tables": [SCHEMA | {"numeric": ["Unknown"]}]},
        {"tables": [SCHEMA | {"columns": ["Score", "Score"]}]},
        {"tables": [SCHEMA | {"title": "Bearer fake-data"}]},
        {"tables": [SCHEMA | {"rows": [["Monday", 99]]}]},
        {"tables": [SCHEMA | {"recipe": "opaque"}]},
        {"tables": [SCHEMA | {"columns": ["Score", "password"]}]},
        {"previous": "const accessToken = 'fake-test-token'"},
        {"prompt": "Bearer do-not-send"},
        {"error": "runtime:private-record", "previous": PAGE_SOURCE},
        {"error": "syntax:3"},
        {"previous": "x" * 65537},
        {"rows": [[99]]},
    ],
)
async def test_page_refuses_untrusted_tables_credentials_and_raw_errors(api, extra):
    response = await api.http.post(PAGE, json=PAGE_BODY | extra)
    assert response.status_code == 422
    api.invoke.assert_not_called()
    assert not api.calls


async def test_page_requires_explicit_input_and_authorized_actor(api):
    assert (await api.http.post(PAGE, json={"prompt": "hello"})).status_code == 422
    api.actor = replace(api.alice, permissions=[])
    assert (await api.http.post(PAGE, json=PAGE_BODY)).status_code == 403
    api.invoke.assert_not_called()


async def test_page_reports_timeout_and_malformed_responses(api):
    api.invoke.side_effect = [TimeoutError(), "incomplete"]
    assert (await api.http.post(PAGE, json=PAGE_BODY)).status_code == 504
    response = await api.http.post(PAGE, json=PAGE_BODY)
    assert response.status_code == 422
    assert "incomplete" not in response.text
