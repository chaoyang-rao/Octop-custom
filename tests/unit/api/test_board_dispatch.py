from tests.unit.api.test_board_monitors import bot
from tests.unit.api.test_board_plan import api as api
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.connectors.board_dispatch import dispatch_for

URL = "/api/boards/reports"


async def test_one_time_private_receipt(api, monkeypatch):
    _, channel, _ = bot(api, monkeypatch)
    body = {"owner": api.alice.id, "text": "sensitive test sample"}
    assert (await api.http.post(URL, json=body | {"owner": api.bob.id})).status_code >= 400
    for decision in ("cancel", "send"):
        preview = (await api.http.post(URL, json=body)).json()
        assert preview["status"] == "pending"
        channel._send_message.assert_not_awaited()
        url = f"{URL}/{preview['ticket']}/{decision}"
        result = (await api.http.post(url)).json()
        assert result["status"] == ("cancelled" if decision == "cancel" else "accepted")
        assert (await api.http.post(url)).status_code == 404
    channel._send_message.assert_awaited_once()
    assert channel._send_message.await_args.kwargs["receive_id"] == "on_verified"
    history = await api.http.get(URL)
    assert "sensitive test sample" not in history.text and len(history.json()) == 2
    assert {r["status"] for r in history.json()} == {"accepted", "cancelled"}


async def test_never_replay_on_restart_or_timeout(api, monkeypatch):
    _, channel, _ = bot(api, monkeypatch)
    channel._send_message.side_effect = TimeoutError
    body = {"owner": api.alice.id, "text": "example"}
    for restart in (True, False):
        ticket = (await api.http.post(URL, json=body)).json()["ticket"]
        if restart:
            api.server._report_dispatch = None
            assert not dispatch_for(api.server).pending
        r = await api.http.post(f"{URL}/{ticket}/send")
        if restart:
            assert r.status_code == 404
        else:
            assert r.json()["status"] == "unknown"
    channel._send_message.assert_awaited_once()
