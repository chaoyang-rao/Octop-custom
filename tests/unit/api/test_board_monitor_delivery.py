"""Optional summary delivery, quiet hours, restart dedup and trigger snapshots."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from tests.unit.api.test_board_monitors import BASE, bot, definition
from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import node as node
from tests.unit.connectors.test_enterprise_mcp_sync import snapshot

from octop.infra.connectors import board_monitors
from octop.infra.connectors.board_formula import BoardMonitor, evaluate
from octop.infra.connectors.board_monitors import BoardMonitors, monitors_for


def _quiet_now():
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    start = (now - timedelta(minutes=10)).strftime("%H:%M")
    end = (now + timedelta(hours=2)).strftime("%H:%M")
    if start == end:
        end = (now + timedelta(hours=3)).strftime("%H:%M")
    return start, end


async def test_event_keeps_trigger_snapshot(api, monkeypatch):
    bot(api, monkeypatch)
    body = await definition(api)
    api.rows = [{"day": "Monday", "scrap": 12}, {"day": "Tuesday", "scrap": 14}]
    saved = (await api.http.post(BASE, json=body)).json()
    await monitors_for(api.server).tick()
    event = (await api.http.get(BASE)).json()[0]["events"][0]
    assert event["value"] == 26
    assert event["threshold"] == 10
    assert event["comparison"] == "gt"
    assert event["unit"] == " pcs"
    assert event["at"]
    assert saved["deliveryMode"] == "immediate"


async def test_summary_merges_same_board_period_and_filter(api, monkeypatch):
    _, channel, ws = bot(api, monkeypatch)
    body = await definition(api, deliveryMode="summary", filter={"field": "Day", "value": "Monday"})
    api.rows = [{"day": "Monday", "scrap": 12}, {"day": "Tuesday", "scrap": 40}]
    first = (await api.http.post(BASE, json=body)).json()["id"]
    second = (await api.http.post(BASE, json={**body, "name": "Second scrap"})).json()["id"]
    other = (
        await api.http.post(
            BASE,
            json={
                **body,
                "name": "Other day",
                "filter": {"field": "Day", "value": "Tuesday"},
            },
        )
    ).json()["id"]
    service = monitors_for(api.server)
    await service.tick()
    channel._send_message.assert_not_called()
    ws.push_to_user.assert_not_called()
    assert (await api.http.get(BASE + "/inbox")).json()["count"] == 0
    monkeypatch.setattr(board_monitors, "SUMMARY_WINDOW_SECONDS", 0)
    await service._flush(api.alice)
    assert channel._send_message.await_count == 2
    texts = [call.kwargs["content"] for call in channel._send_message.await_args_list]
    merged = next(text for text in texts if "Second scrap" in text and "Scrap target" in text)
    assert "Monday" not in merged and body["recipe"] not in merged
    listed = {item["id"]: item for item in (await api.http.get(BASE)).json()}
    assert listed[first]["events"][0]["delivered"] is True
    assert listed[second]["events"]
    assert listed[other]["events"]


async def test_urgent_summary_still_sends_immediately(api, monkeypatch):
    _, channel, _ = bot(api, monkeypatch)
    body = await definition(api, deliveryMode="summary", severity="urgent")
    api.rows = [{"day": "Monday", "scrap": 12}]
    await api.http.post(BASE, json=body)
    await monitors_for(api.server).tick()
    channel._send_message.assert_awaited_once()


async def test_quiet_hours_hold_then_flush_without_duplicate(api, monkeypatch):
    _, channel, ws = bot(api, monkeypatch, connected=False)
    start, end = _quiet_now()
    saved = await api.http.put(BASE + "/settings", json={"quietStart": start, "quietEnd": end})
    assert saved.status_code == 200
    body = await definition(api)
    api.rows = [{"day": "Monday", "scrap": 12}]
    mid = (await api.http.post(BASE, json=body)).json()["id"]
    service = monitors_for(api.server)
    await service.tick()
    channel._send_message.assert_not_called()
    ws.push_to_user.assert_not_called()
    assert (await api.http.get(BASE)).json()[0]["events"] == []
    await api.http.put(BASE + "/settings", json={"quietStart": None, "quietEnd": None})
    restarted = BoardMonitors(api.server)
    await restarted._flush(api.alice)
    ws.push_to_user.assert_awaited_once()
    await restarted._flush(api.alice)
    ws.push_to_user.assert_awaited_once()
    events = (await api.http.get(BASE)).json()[0]["events"]
    assert events[0]["kind"] == "alert" and events[0]["id"]
    assert (await api.http.post(BASE + "/" + mid + "/read")).status_code == 204


async def test_recovery_before_flush_does_not_send_stale_alert(api, monkeypatch):
    _, channel, ws = bot(api, monkeypatch)
    body = await definition(api, deliveryMode="summary")
    api.rows = [{"day": "Monday", "scrap": 12}]
    mid = (await api.http.post(BASE, json=body)).json()["id"]
    service = monitors_for(api.server)
    await service.tick()
    channel._send_message.assert_not_called()
    api.rows = [{"day": "Monday", "scrap": 0}]
    recovered = (await api.http.post(BASE + "/" + mid + "/check")).json()
    monkeypatch.setattr(board_monitors, "SUMMARY_WINDOW_SECONDS", 0)
    await service._flush(api.alice)
    channel._send_message.assert_not_called()
    ws.push_to_user.assert_not_called()
    assert recovered["status"] == "normal"


async def test_revoked_grant_blocks_pending_delivery(api, monkeypatch):
    _, channel, ws = bot(api, monkeypatch)
    body = await definition(api, deliveryMode="summary")
    api.rows = [{"day": "Monday", "scrap": 12}]
    await api.http.post(BASE, json=body)
    service = monitors_for(api.server)
    await service.tick()
    api.remote[api.alice.id] = snapshot([], revision=2)
    monkeypatch.setattr(board_monitors, "SUMMARY_WINDOW_SECONDS", 0)
    await service._flush(api.alice)
    channel._send_message.assert_not_called()
    ws.push_to_user.assert_not_called()


def test_observe_records_threshold_and_value():
    monitor = BoardMonitor(
        boardId="b",
        boardName="Line",
        cardId="c",
        cardTitle="Daily",
        metrics=[],
        recipe="placeholder",
        name="Scrap",
        unit=" pcs",
        left={"field": "Scrap", "agg": "sum"},
        op="value",
        comparison="gt",
        threshold=10,
        consecutive=1,
        intervalMinutes=15,
        enabled=True,
        notifyRecovery=True,
    )
    reading = evaluate(monitor, [{"Scrap": 12}], "zh")
    event = monitor.observe(reading, datetime.now(ZoneInfo("Asia/Shanghai")), "zh")
    assert event is not None
    assert event.value == 12 and event.threshold == 10 and event.delivered is False
