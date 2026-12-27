"""Feishu card.action.trigger dispatch for daily-brief suggestion buttons."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.models import MessageEvent


def _channel() -> FeishuChannel:
    async def processor(msg: object):
        yield MessageEvent.completed()

    channel = FeishuChannel(
        processor, FeishuConfig(app_id="cli_test_app", app_secret="synthetic-secret")
    )
    channel._running = True
    return channel


def _event(
    *, action: str, union_id: str = "on_alice", open_id: str = "ou_alice"
) -> SimpleNamespace:
    return SimpleNamespace(
        header=SimpleNamespace(app_id="cli_test_app", event_id="evt_1"),
        event=SimpleNamespace(
            operator=SimpleNamespace(union_id=union_id, open_id=open_id, tenant_key="t1"),
            context=SimpleNamespace(open_message_id="om_brief_1"),
            action=SimpleNamespace(
                tag="button",
                value={
                    "action": action,
                    "subscription_id": "sub_1",
                    "user_id": 7,
                    "agent_id": "exp_quality",
                },
            ),
        ),
    )


def test_card_action_registers_independently_of_meeting_buttons() -> None:
    channel = _channel()
    assert hasattr(channel, "_on_card_action_trigger")
    assert channel._card_action_handler is None


def test_brief_confirm_dispatches_operator_ids_to_handler() -> None:
    channel = _channel()
    captured: dict[str, object] = {}

    def handler(payload: dict[str, object]) -> dict[str, object]:
        captured.update(payload)
        return {
            "toast": {"type": "success", "content": "已加入每日早报"},
            "card": {"type": "raw", "data": {"header": {"template": "green"}}},
        }

    patched: dict[str, object] = {}

    def fake_patch(message_id: str, card: dict[str, object]) -> None:
        patched["message_id"] = message_id
        patched["card"] = card

    channel.set_card_action_handler(handler)
    channel._schedule_interactive_card_patch = fake_patch  # type: ignore[method-assign]
    started = time.monotonic()
    result = channel._card_action_response(_event(action="brief_sub_confirm"))
    elapsed = time.monotonic() - started
    assert elapsed < 0.05
    assert result["toast"]["content"] == "处理中，请稍候…"
    deadline = time.time() + 2
    while "action" not in captured and time.time() < deadline:
        time.sleep(0.01)
    assert captured["action"] == "brief_sub_confirm"
    assert captured["subscription_id"] == "sub_1"
    assert captured["operator_union_id"] == "on_alice"
    assert captured["operator_open_id"] == "ou_alice"
    while "message_id" not in patched and time.time() < deadline:
        time.sleep(0.01)
    assert patched["message_id"] == "om_brief_1"
    assert patched["card"] == {"header": {"template": "green"}}


def test_unknown_card_action_still_uses_meeting_handler() -> None:
    channel = _channel()
    channel._shared_meeting_card_response = Mock(return_value={"toast": {"type": "info"}})
    result = channel._card_action_response(_event(action="get_shared_meeting_minutes"))
    channel._shared_meeting_card_response.assert_called_once()
    assert result["toast"]["type"] == "info"


def test_brief_action_without_handler_returns_error_toast() -> None:
    channel = _channel()
    result = channel._card_action_response(_event(action="brief_sub_dismiss"))
    assert result["toast"]["type"] == "error"


def test_brief_action_without_message_id_waits_briefly() -> None:
    channel = _channel()

    def handler(payload: dict[str, object]) -> dict[str, object]:
        return {
            "toast": {"type": "success", "content": "已加入每日早报"},
            "card": {"type": "raw", "data": {"header": {"template": "green"}}},
        }

    channel.set_card_action_handler(handler)
    event = _event(action="brief_sub_confirm")
    event.event.context = SimpleNamespace(open_message_id="")
    started = time.monotonic()
    result = channel._card_action_response(event)
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert result["toast"]["type"] == "success"


def test_brief_action_times_out_then_patches_original_card() -> None:
    channel = _channel()
    release = threading.Event()
    patched: dict[str, object] = {}

    def handler(payload: dict[str, object]) -> dict[str, object]:
        release.wait(5)
        return {
            "toast": {"type": "success", "content": "已加入每日早报"},
            "card": {"type": "raw", "data": {"header": {"template": "green"}}},
        }

    def fake_patch(message_id: str, card: dict[str, object]) -> None:
        patched["message_id"] = message_id
        patched["card"] = card

    channel.set_card_action_handler(handler)
    channel._schedule_interactive_card_patch = fake_patch  # type: ignore[method-assign]
    started = time.monotonic()
    result = channel._card_action_response(_event(action="brief_sub_confirm"))
    elapsed = time.monotonic() - started
    assert elapsed < 0.05
    assert result["toast"]["content"] == "处理中，请稍候…"
    release.set()
    deadline = time.time() + 2
    while "message_id" not in patched and time.time() < deadline:
        time.sleep(0.05)
    assert patched["message_id"] == "om_brief_1"
    assert patched["card"] == {"header": {"template": "green"}}
