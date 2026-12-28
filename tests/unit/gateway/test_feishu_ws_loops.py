"""The pinned lark SDK must never share WS task ownership between applications."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlparse

import pytest
from lark_oapi.ws import client as sdk
from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.models import MessageEvent


class Socket:
    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.incoming: asyncio.Queue[bytes | Exception] = asyncio.Queue()
        self.writes: list[int] = []
        self.closed = False

    async def recv(self) -> bytes:
        assert asyncio.get_running_loop() is self.loop
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def send(self, data: bytes) -> None:
        assert asyncio.get_running_loop() is self.loop
        frame = sdk.Frame()
        frame.ParseFromString(data)
        self.writes.append(frame.method)

    async def close(self) -> None:
        assert asyncio.get_running_loop() is self.loop
        self.closed = True

    def receive(self, item: bytes | Exception) -> None:
        self.loop.call_soon_threadsafe(self.incoming.put_nowait, item)


def message(app: str, message_id: str) -> bytes:
    frame = sdk.Frame(method=sdk.FrameType.DATA.value, SeqID=1, LogID=1, service=1)
    for key, value in (
        (sdk.HEADER_MESSAGE_ID, message_id),
        (sdk.HEADER_TRACE_ID, message_id),
        (sdk.HEADER_SUM, "1"),
        (sdk.HEADER_SEQ, "0"),
        (sdk.HEADER_TYPE, sdk.MessageType.EVENT.value),
    ):
        header = frame.headers.add()
        header.key = key
        header.value = value
    frame.payload = json.dumps(
        {
            "schema": "2.0",
            "header": {
                "app_id": app,
                "event_id": message_id,
                "event_type": "im.message.receive_v1",
                "create_time": "1780000000000",
            },
            "event": {
                "sender": {"sender_id": {"open_id": "ou_listener"}, "sender_type": "user"},
                "message": {
                    "message_id": message_id,
                    "message_type": "text",
                    "content": json.dumps({"text": app}),
                    "chat_id": f"oc_{app}",
                    "chat_type": "p2p",
                },
            },
        }
    ).encode()
    return frame.SerializeToString()


async def processor(_msg: Any):
    yield MessageEvent.completed()


@pytest.mark.asyncio
async def test_three_feishu_apps_use_isolated_ws_loops_and_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    main_loop = asyncio.get_running_loop()
    sdk_global = sdk.loop
    sockets = asyncio.Queue[tuple[str, Socket]]()
    messages = asyncio.Queue[tuple[str, str]]()
    errors: list[dict[str, Any]] = []

    def discover(client: Any) -> str:
        client._reconnect_nonce = 0
        client._ping_interval = 0.05
        return f"wss://feishu.test/ws?device_id={client._app_id}&service_id=1"

    async def connect(url: str, **_kwargs: Any) -> Socket:
        app = parse_qs(urlparse(url).query)["device_id"][0]
        socket = Socket()
        socket.loop.set_exception_handler(lambda _loop, context: errors.append(context))
        main_loop.call_soon_threadsafe(sockets.put_nowait, (app, socket))
        return socket

    monkeypatch.setattr(sdk.Client, "_get_conn_url", discover)
    monkeypatch.setattr(sdk.websockets, "connect", connect)
    channels = {
        name: FeishuChannel(
            processor, FeishuConfig(app_id=name, app_secret="test"), channel_id=name
        )
        for name in ("app_a", "app_b", "app_c")
    }
    for name, channel in channels.items():
        monkeypatch.setattr(channel, "_refresh_token", AsyncMock())
        monkeypatch.setattr(channel, "_ensure_bot_open_id", AsyncMock())
        monkeypatch.setattr(channel, "_add_reaction_async", Mock())

        def enqueue(payload: dict[str, Any], app: str = name) -> None:
            main_loop.call_soon_threadsafe(messages.put_nowait, (app, payload["message_id"]))

        channel._enqueue_callback = enqueue

    connected = {}
    reconnected = None
    with caplog.at_level(logging.ERROR):
        try:
            await asyncio.gather(*(channel.start() for channel in channels.values()))
            for _ in channels:
                app, socket = await asyncio.wait_for(sockets.get(), timeout=5)
                connected[app] = socket
            assert connected.keys() == channels.keys()
            assert len({socket.loop for socket in connected.values()}) == 3
            assert all(socket.loop is not main_loop for socket in connected.values())
            assert sdk.loop is sdk_global

            for app, socket in connected.items():
                socket.receive(message(app, f"msg_{app}"))
            assert {await asyncio.wait_for(messages.get(), timeout=5) for _ in channels} == {
                (app, f"msg_{app}") for app in channels
            }

            session_before = channels["app_b"]._ws_session_id
            connected["app_b"].receive(sdk.ConnectionClosedException("test reconnect"))
            app, reconnected = await asyncio.wait_for(sockets.get(), timeout=5)
            assert app == "app_b"
            assert connected[app].closed and reconnected.loop is connected[app].loop
            reconnected.receive(message(app, "msg_reconnected"))
            assert await asyncio.wait_for(messages.get(), timeout=5) == (app, "msg_reconnected")
            assert channels[app]._ws_session_id != session_before

            async with asyncio.timeout(5):
                while not all(
                    sdk.FrameType.CONTROL.value in socket.writes
                    and sdk.FrameType.DATA.value in socket.writes
                    for socket in (*connected.values(), reconnected)
                ):
                    await asyncio.sleep(0.01)
            threads = [channel._ws_thread for channel in channels.values()]
            await channels["app_b"].stop()
            assert reconnected.closed and reconnected.loop.is_closed()
            for peer in ("app_a", "app_c"):
                connected[peer].receive(message(peer, f"msg_after_stop_{peer}"))
            assert {await asyncio.wait_for(messages.get(), timeout=5) for _ in range(2)} == {
                (peer, f"msg_after_stop_{peer}") for peer in ("app_a", "app_c")
            }
        finally:
            await asyncio.gather(*(channel.stop() for channel in channels.values()))

    assert all(thread is not None and not thread.is_alive() for thread in threads)
    assert all(socket.closed and socket.loop.is_closed() for socket in connected.values())
    assert reconnected is not None and reconnected.closed
    assert all(not channel._ws_orphan_threads for channel in channels.values())
    assert sdk.loop is sdk_global
    assert not errors
    assert not [
        record
        for record in caplog.records
        if record.exc_info or "event loop" in record.getMessage() or "Future" in record.getMessage()
    ]
