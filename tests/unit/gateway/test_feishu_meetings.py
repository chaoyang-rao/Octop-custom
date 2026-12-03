"""Meeting invitations use the channel's application identity without an LLM turn."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.models import MessageEvent


async def _noop_processor(msg):
    yield MessageEvent.completed()


def _channel():
    channel = FeishuChannel(
        _noop_processor, FeishuConfig(app_id="test-app", app_secret="test-secret")
    )
    channel._running = True
    channel._main_loop = asyncio.get_running_loop()
    channel._get_auth_headers = AsyncMock(
        return_value={"Authorization": "Bearer application-token"}
    )
    channel._send_message = AsyncMock(return_value={"code": 0})
    channel._meetings.open_session = MagicMock()
    channel._meetings.attach_if_present = AsyncMock(return_value=False)
    return channel


def _invite(*, call_id="call-1", meeting_no="123456789", inviter="ou_inviter", event_id="event-1"):
    # Same shape as lark-oapi CustomizedEvent, including the real VC inviter.id field.
    return SimpleNamespace(
        header=SimpleNamespace(event_id=event_id),
        event={
            "meeting": {
                "id": 7654321000000000000,
                "meeting_no": meeting_no,
                "topic": "Test meeting",
            },
            "inviter": {"id": inviter, "user_type": 1},
            "call_id": call_id,
        },
    )


def _http(channel, body, *, status=200):
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value=body)
    response.headers = {"x-tt-logid": "test-log-id"}
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    http = MagicMock()
    http.post.return_value = context
    channel._ensure_http = AsyncMock(return_value=http)
    return http


async def _drain(channel):
    # Let the SDK's thread-safe dispatch callback create its task, then await it.
    await asyncio.sleep(0)
    tasks = list(channel._meeting_invite_tasks)
    if tasks:
        await asyncio.gather(*tasks)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_sdk_dispatcher_registers_invitation_alongside_chat():
    channel = _channel()
    with patch("lark_oapi.ws.Client") as client, patch("threading.Thread"):
        await channel._start_ws_client()
    handler = client.call_args.kwargs["event_handler"]
    assert "p2.im.message.receive_v1" in handler._processorMap
    processor = handler._processorMap["p2.vc.bot.meeting_invited_v1"]
    event = _invite()
    # The registered callback accepts the SDK's real custom-event representation.
    http = _http(channel, {"code": 0, "data": {"meeting": {"id": "7654321000000000000"}}})
    processor.do(processor.type()({"header": {"event_id": "sdk-event"}, "event": event.event}))
    await _drain(channel)
    assert http.post.call_count == 1


@pytest.mark.asyncio
async def test_invitation_joins_with_application_token_and_original_call_id():
    channel = _channel()
    http = _http(channel, {"code": 0, "data": {"meeting": {"id": "7654321000000000000"}}})
    # Feishu's dispatcher runs on a different thread from the async channel.
    await asyncio.to_thread(channel._on_meeting_invited_event, _invite())
    await _drain(channel)
    http.post.assert_called_once_with(
        "https://open.feishu.cn/open-apis/vc/v1/bots/join",
        headers={"Authorization": "Bearer application-token"},
        json={"join_type": 1, "join_identify": {"meeting_no": "123456789"}, "call_id": "call-1"},
    )
    notice = channel._send_message.call_args.kwargs
    assert notice["receive_id"] == "ou_inviter"
    assert notice["receive_id_type"] == "open_id"
    assert "入会请求" in json.loads(notice["content"])["text"]
    assert not channel._meeting_invite_tasks


@pytest.mark.asyncio
async def test_nested_inviter_open_id_is_used_for_receipt_and_meeting_session():
    channel = _channel()
    _http(channel, {"code": 0, "data": {"meeting": {"id": "7654321000000000000"}}})
    channel._on_meeting_invited_event(
        _invite(inviter={"open_id": "ou_inviter", "union_id": "on_inviter", "user_id": None})
    )
    await _drain(channel)
    assert channel._send_message.call_args.kwargs["receive_id"] == "ou_inviter"
    channel._meetings.open_session.assert_called_once_with("7654321000000000000", "ou_inviter")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inviter", [{"union_id": "on_inviter"}, {"open_id": None}, {"open_id": 123}]
)
async def test_nested_inviter_without_open_id_is_rejected(inviter):
    channel = _channel()
    http = _http(channel, {"code": 0})
    channel._on_meeting_invited_event(_invite(inviter=inviter))
    await _drain(channel)
    http.post.assert_not_called()


@pytest.mark.asyncio
async def test_redelivered_invitation_is_accepted_once_but_new_call_can_retry():
    channel = _channel()
    http = _http(channel, {"code": 0, "data": {}})
    channel._on_meeting_invited_event(_invite())
    channel._on_meeting_invited_event(_invite(event_id="redelivery"))
    await _drain(channel)
    assert http.post.call_count == 1
    channel._on_meeting_invited_event(_invite(call_id="call-2", event_id="event-2"))
    await _drain(channel)
    assert http.post.call_count == 2


@pytest.mark.asyncio
async def test_missing_call_id_uses_event_id_for_dedup_without_inventing_call_id():
    channel = _channel()
    http = _http(channel, {"code": 0, "data": {}})
    event = _invite(call_id="")
    channel._on_meeting_invited_event(event)
    channel._on_meeting_invited_event(event)
    await _drain(channel)
    assert http.post.call_count == 1
    assert "call_id" not in http.post.call_args.kwargs["json"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meeting_no,inviter",
    [("7654321000000000000", "ou_user"), ("１２３４５６７８９", "ou_user"), ("123456789", "")],
)
async def test_invalid_invitation_never_calls_join(meeting_no, inviter):
    channel = _channel()
    http = _http(channel, {"code": 0})
    channel._on_meeting_invited_event(_invite(meeting_no=meeting_no, inviter=inviter))
    await _drain(channel)
    http.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,status",
    [
        ({"code": 99991672, "msg": "missing scope"}, 403),
        ({"code": 121003, "msg": "no permission"}, 200),
        ({"code": 0}, 503),
    ],
)
async def test_join_failure_notifies_inviter_without_claiming_success(body, status, caplog):
    channel = _channel()
    _http(channel, body, status=status)
    channel._on_meeting_invited_event(_invite())
    await _drain(channel)
    notice = json.loads(channel._send_message.call_args.kwargs["content"])["text"]
    assert "失败" in notice
    assert "vc:meeting.bot.join:write" in notice
    assert "test-log-id" in caplog.text


@pytest.mark.asyncio
async def test_transport_failure_is_reported_and_task_is_cleaned_up():
    channel = _channel()
    channel._ensure_http = AsyncMock(side_effect=aiohttp.ClientConnectionError("offline"))
    channel._on_meeting_invited_event(_invite())
    await _drain(channel)
    notice = json.loads(channel._send_message.call_args.kwargs["content"])["text"]
    assert "网络" in notice
    assert not channel._meeting_invite_tasks


@pytest.mark.asyncio
async def test_stop_cancels_pending_join_before_closing_http():
    channel = _channel()
    channel._cancel_watchdog = AsyncMock()
    channel._stop_ws_client = AsyncMock()
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def pending():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def close_http():
        assert cancelled.is_set()

    channel._ensure_http = pending
    channel._close_http = close_http
    channel._on_meeting_invited_event(_invite())
    await entered.wait()
    await channel.stop()
    assert not channel._meeting_invite_tasks
    channel._on_meeting_invited_event(_invite(call_id="after-stop"))
    await _drain(channel)
    channel._send_message.assert_not_called()
