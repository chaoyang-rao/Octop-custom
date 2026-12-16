"""Board checks run without a browser and can only notify the signed-in owner."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.unit.api.test_board_plan import PLAN, PROMPT
from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import node as node
from tests.unit.connectors.test_enterprise_mcp_sync import snapshot

from octop.infra.connectors import board_delivery
from octop.infra.connectors.board_formula import BoardMonitor, Reading, evaluate
from octop.infra.connectors.board_monitors import BoardMonitors, monitors_for

BASE = "/api/boards/monitors"


def rule(recipe="placeholder", **options):
    return dict(
        {
            "boardId": "b",
            "boardName": "Line",
            "cardId": "c",
            "cardTitle": "Daily",
            "metrics": [],
            "recipe": recipe,
            "name": "Scrap target",
            "unit": " pcs",
            "left": {"field": "Scrap", "agg": "sum"},
            "op": "value",
            "comparison": "gt",
            "threshold": 10,
            "consecutive": 1,
            "intervalMinutes": 15,
            "enabled": True,
            "notifyRecovery": True,
        },
        **options,
    )


async def definition(api, **options):
    recipe = (await api.http.post(PLAN, json=PROMPT)).json()["cards"][0]["recipe"]
    return rule(recipe, **options)


def bot(api, monkeypatch, *, connected=True, result=0, owner=True):
    user = api.alice if owner else api.bob
    api.services.repos.channel_repo.create(
        channel_id="bot",
        agent_id=user.username + "-expert",
        user_id=user.id,
        kind="feishu",
        name="chat",
        config_json="{}",
    )
    api.registry.teams = SimpleNamespace(primary_expert_for_user=lambda _: None)
    client = SimpleNamespace(board_recipient=AsyncMock(return_value="on_verified"))
    monkeypatch.setattr(board_delivery, "client_for", lambda _: client)
    channel = SimpleNamespace(
        channel_type="feishu", _send_message=AsyncMock(return_value={"code": result})
    )
    ws = AsyncMock()
    api.server.app_runtime.gateway = SimpleNamespace(
        channel_manager=SimpleNamespace(get_channel=lambda _: channel),
        ws_hub=ws,
        get_runtime_status=lambda _: SimpleNamespace(connected=connected),
    )
    return client, channel, ws


async def test_preview_never_delivers_and_recurring_is_private(api, monkeypatch):
    client, channel, ws = bot(api, monkeypatch)
    body = await definition(api)
    api.rows = [{"day": "Monday", "scrap": 12}, {"day": "Tuesday", "scrap": 14}]
    r = await api.http.post(BASE + "/preview", json=body)
    assert r.json() == {"value": 26, "error": ""}
    assert (await api.http.get(BASE)).json() == []
    channel._send_message.assert_not_called()
    saved = (await api.http.post(BASE, json=body)).json()
    mid = saved["id"]
    assert saved["status"] == "pending"
    service = BoardMonitors(api.server)
    await service.tick()
    client.board_recipient.assert_awaited_once_with(api.alice.id, "member-" + str(api.alice.id))
    kwargs = channel._send_message.await_args.kwargs
    assert kwargs["receive_id_type"] == "union_id" and kwargs["receive_id"] == "on_verified"
    assert "26" in kwargs["content"]
    assert "Monday" not in kwargs["content"]
    assert (await api.http.get(BASE + "/inbox")).json()["count"] == 0
    refreshed = await api.http.post(BASE + "/" + mid + "/check")
    assert refreshed.json()["events"][0]["channel"] == "feishu"
    channel._send_message.assert_awaited_once()
    ws.push_to_user.assert_not_called()
    raw = api.services.settings_repo.get(f"boards.monitors.{api.alice.id}")
    assert "Scrap" not in raw and body["recipe"] not in raw
    api.actor = api.bob
    assert (await api.http.get(BASE)).json() == []
    assert (await api.http.delete(BASE + "/" + mid)).status_code == 404
    assert (await api.http.post(BASE, json=body)).status_code == 403


@pytest.mark.parametrize("case", ["unbound", "other_owner", "rejected", "unverified", "timeout"])
async def test_fallback_delivers_app_only_and_recovers(api, monkeypatch, case):
    client, channel, ws = bot(
        api, monkeypatch, connected=case != "unbound", owner=case != "other_owner", result=1
    )
    if case == "unverified":
        client.board_recipient.return_value = None
    elif case == "timeout":
        channel._send_message.side_effect = TimeoutError
    body = await definition(api)
    mid = (await api.http.post(BASE, json=body)).json()["id"]
    url = BASE + "/" + mid
    await monitors_for(api.server).tick()
    assert channel._send_message.await_count == int(case in {"rejected", "timeout"})
    ws.push_to_user.assert_awaited_once_with(api.alice.id, {"type": "board_notice"})
    assert (await api.http.get(BASE + "/inbox")).json()["count"] == 1
    assert (await api.http.post(url + "/read")).status_code == 204
    assert (await api.http.get(BASE + "/inbox")).json()["count"] == 0
    api.rows = []
    failed = (await api.http.post(url + "/check")).json()
    assert failed["status"] == "unavailable" and len(failed["events"]) == 1
    api.rows = [{"day": "Friday", "scrap": 0}]
    restored = (await api.http.post(url + "/check")).json()
    assert restored["value"] == 0 and restored["events"][0]["kind"] == "recovery"
    assert (await api.http.post(url + "/toggle", json={"enabled": False})).json()[
        "enabled"
    ] is False
    before = len(api.calls)
    await BoardMonitors(api.server).tick()
    assert len(api.calls) == before
    assert (await api.http.delete(url)).status_code == 204
    assert (await api.http.get(BASE)).json() == []


async def test_revoke_hides_reading_and_no_foreign_recipients_or_recipes(api):
    body = await definition(api)
    for bad in [
        {"recipient": "someone"},
        {"threshold": None},
        {"recipe": "tampered"},
        {"metrics": ["b_sales"]},
    ]:
        assert (await api.http.post(BASE, json={**body, **bad})).status_code in (403, 422)
    mid = (await api.http.post(BASE, json=body)).json()["id"]
    await monitors_for(api.server).tick()
    api.remote[api.alice.id] = snapshot([], revision=2)
    r = await api.http.post(BASE + "/" + mid + "/check")
    assert r.json()["value"] is None and not r.json()["events"]
    assert (await api.http.get(BASE + "/inbox")).json()["latest"] is None


async def test_same_source_read_once_and_inflight_pause_wins(api, monkeypatch):
    body = await definition(api)
    mid = (await api.http.post(BASE, json=body)).json()["id"]
    await api.http.post(BASE, json={**body, "name": "Another"})
    svc = monitors_for(api.server)
    orig = svc._sample
    gate = asyncio.Event()
    release = asyncio.Event()

    async def slow(user, rule):
        gate.set()
        await release.wait()
        return await orig(user, rule)

    monkeypatch.setattr(svc, "_sample", slow)
    before = len(api.calls)
    task = asyncio.create_task(svc.tick())
    await asyncio.wait_for(gate.wait(), 2)
    await api.http.post(BASE + "/" + mid + "/toggle", json={"enabled": False})
    release.set()
    await task
    assert len(api.calls) == before + 1
    first, second = (await api.http.get(BASE)).json()
    assert first["enabled"] is False and first["events"] == []
    assert second["status"] == "alert"


def test_calculation_dimensions_and_period_debounce():
    m = BoardMonitor(
        **rule(
            consecutive=2,
            filter={"field": "Day", "value": "2"},
            op="percent",
            right={"field": "Refund", "agg": "sum"},
        )
    )
    rows = [{"Day": 2.0, "Scrap": "1,200", "Refund": 2400}, {"Day": 1, "Scrap": 97}]
    reading = evaluate(m, rows, "zh")
    assert reading.value == 50
    now = datetime.now(UTC)
    assert not m.observe(reading, now, "zh")
    assert not m.observe(reading, now + timedelta(seconds=40), "zh") and m.streak == 1
    assert m.observe(reading, now + timedelta(minutes=15), "zh").kind == "alert"
    assert not m.observe(Reading(error="offline"), now, "zh")
    assert not m.observe(reading, now + timedelta(minutes=30), "zh")
    assert m.observe(Reading(value=8), now + timedelta(minutes=45), "zh").kind == "recovery"
    rows[0]["Refund"] = 0
    assert evaluate(m, rows, "zh").value is None
    assert evaluate(m, [], "zh").value is None


async def test_reconnect_during_feishu_receipt_does_not_duplicate_notice(api, monkeypatch):
    _, channel, ws = bot(api, monkeypatch)
    service = monitors_for(api.server)
    inspected = []

    async def acknowledge(**kwargs):
        inspected.append((await service.inbox(api.alice)).count)
        return {"code": 0}

    channel._send_message.side_effect = acknowledge
    body = await definition(api)
    mid = (await api.http.post(BASE, json=body)).json()["id"]
    await service.tick()
    assert inspected == [0]
    assert (await service.inbox(api.alice)).count == 0
    ws.push_to_user.assert_not_called()
    revised = {**body, "name": "New label"}
    updated = (await api.http.put(BASE + "/" + mid, json=revised)).json()
    assert len(updated["events"]) == 1 and updated["status"] == "alert"
    revised["left"] = {"field": "Scrap", "agg": "max"}
    updated = (await api.http.put(BASE + "/" + mid, json=revised)).json()
    assert not updated["events"] and updated["status"] == "pending"
