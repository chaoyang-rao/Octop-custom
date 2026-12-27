"""Unit tests for Feishu card.action.trigger proactive advisor routing."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from octop_gateway.channels.feishu import (
    PROACTIVE_CARD_ACTION_KIND,
    PROACTIVE_CARD_ACTIONS,
    FeishuChannel,
    FeishuConfig,
)
from octop_gateway.models import MessageEvent


def _channel(channel_id: str = "ch_feishu_proactive_1") -> FeishuChannel:
    async def processor(msg: object):
        yield MessageEvent.completed()

    channel = FeishuChannel(
        processor,
        FeishuConfig(app_id="cli_test_app", app_secret="synthetic-secret"),
        channel_id=channel_id,
    )
    channel._running = True
    return channel


def _proactive_event(
    *,
    action: str = "proactive_done",
    kind: Any = PROACTIVE_CARD_ACTION_KIND,
    action_id: Any = "act_opaque_1",
    finding_id: Any = "pf_1001",
    card_version: Any = 1,
    union_id: str = "on_alice",
    open_id: str = "ou_alice",
    open_message_id: str = "om_proactive_1",
    app_id: str = "cli_test_app",
    event_id: str = "evt_proactive_1",
    tag: str = "button",
    extra_value: dict[str, Any] | None = None,
) -> SimpleNamespace:
    value: dict[str, Any] = {
        "kind": kind,
        "action": action,
        "action_id": action_id,
        "finding_id": finding_id,
        "card_version": card_version,
    }
    if extra_value:
        value.update(extra_value)
    return SimpleNamespace(
        header=SimpleNamespace(app_id=app_id, event_id=event_id),
        event=SimpleNamespace(
            operator=SimpleNamespace(union_id=union_id, open_id=open_id, tenant_key="t1"),
            context=SimpleNamespace(open_message_id=open_message_id),
            action=SimpleNamespace(tag=tag, value=value),
        ),
    )


@pytest.mark.parametrize("action", sorted(PROACTIVE_CARD_ACTIONS))
def test_all_five_proactive_actions_ack_immediately_and_patch_async(action: str) -> None:
    channel = _channel()
    release = threading.Event()
    captured: dict[str, Any] = {}
    patched: dict[str, Any] = {}

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        captured.update(payload)
        release.wait(5)
        return {
            "toast": {"type": "success", "content": "已处理"},
            "card": {
                "type": "raw",
                "data": {
                    "config": {"wide_screen_mode": True, "update_multi": True},
                    "header": {
                        "template": "green",
                        "title": {"tag": "plain_text", "content": "ok"},
                    },
                    "elements": [],
                },
            },
        }

    def fake_patch(message_id: str, card: dict[str, Any]) -> None:
        patched["message_id"] = message_id
        patched["card"] = card

    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = fake_patch  # type: ignore[method-assign]

    started = time.monotonic()
    resp = channel._card_action_response(_proactive_event(action=action, event_id=f"evt_{action}"))
    elapsed = time.monotonic() - started
    assert elapsed < 0.05
    assert resp["toast"]["type"] == "info"
    assert resp["toast"]["content"] == "处理中，请稍候…"

    release.set()
    deadline = time.time() + 2
    while "message_id" not in patched and time.time() < deadline:
        time.sleep(0.01)

    assert captured["kind"] == PROACTIVE_CARD_ACTION_KIND
    assert captured["action"] == action
    assert captured["action_id"] == "act_opaque_1"
    assert captured["finding_id"] == "pf_1001"
    assert captured["card_version"] == 1
    assert captured["operator_union_id"] == "on_alice"
    assert captured["operator_open_id"] == "ou_alice"
    assert captured["open_message_id"] == "om_proactive_1"
    assert captured["channel_id"] == "ch_feishu_proactive_1"

    assert patched["message_id"] == "om_proactive_1"
    assert patched["card"]["config"]["update_multi"] is True
    assert patched["card"]["config"]["enable_forward"] is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "proactive_unknown"},
        {"kind": "other_kind"},
        {"action_id": ""},
        {"action_id": "   "},
        {"finding_id": ""},
        {"union_id": "", "open_id": ""},
        {"open_message_id": ""},
        {"app_id": "cli_other_app"},
        {"card_version": 0},
        {"card_version": True},
        {"card_version": "1"},
        {"tag": "select_static"},
        {"extra_value": {"channel_id": "ch_wrong"}},
    ],
)
def test_strict_validation_rejects_malformed_proactive_payloads(kwargs: dict[str, Any]) -> None:
    channel = _channel()
    handler = Mock(return_value={"toast": {"type": "success"}})
    patcher = Mock()
    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = patcher  # type: ignore[method-assign]

    resp = channel._card_action_response(_proactive_event(**kwargs))
    assert resp["toast"]["type"] == "error"
    handler.assert_not_called()
    patcher.assert_not_called()


def test_cross_person_and_cross_message_clicks_are_rejected_without_patching() -> None:
    channel = _channel()
    handler = Mock(return_value={"toast": {"type": "success"}, "card": {"elements": []}})
    patcher = Mock()
    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = patcher  # type: ignore[method-assign]
    channel.register_proactive_card_context(
        action_ids=["act_opaque_1"],
        finding_id="pf_1001",
        open_message_id="om_proactive_1",
        owner_ids=["on_alice", "ou_alice"],
    )

    # Non-owner Bob clicks Alice's card -> rejected immediately, no patch.
    wrong_person = channel._card_action_response(
        _proactive_event(union_id="on_bob", open_id="ou_bob", event_id="evt_bob")
    )
    assert wrong_person["toast"]["type"] == "error"
    assert "本人" in wrong_person["toast"]["content"]

    # Cross-message replay using another open_message_id -> rejected immediately, no patch.
    wrong_msg = channel._card_action_response(
        _proactive_event(open_message_id="om_other_msg", event_id="evt_cross_msg")
    )
    assert wrong_msg["toast"]["type"] == "error"
    assert "不匹配" in wrong_msg["toast"]["content"]

    handler.assert_not_called()
    patcher.assert_not_called()


def test_handler_error_rejection_never_patches_original_card() -> None:
    channel = _channel()
    done = threading.Event()
    patcher = Mock()

    def rejecting_handler(payload: dict[str, Any]) -> dict[str, Any]:
        done.set()
        return {
            "toast": {"type": "error", "content": "只能由本人操作这张卡片"},
            # Even if a buggy caller included a card alongside an error toast, channel must not patch.
            "card": {"header": {"template": "green"}, "elements": []},
        }

    channel.bind_proactive_card_handler(rejecting_handler)
    channel._schedule_interactive_card_patch = patcher  # type: ignore[method-assign]
    resp = channel._card_action_response(_proactive_event(event_id="evt_handler_reject"))
    assert resp["toast"]["type"] == "info"
    assert done.wait(2)
    time.sleep(0.05)
    patcher.assert_not_called()


def test_duplicate_event_replay_is_idempotent() -> None:
    channel = _channel()
    calls: list[dict[str, Any]] = []
    patches: list[str] = []

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return {
            "toast": {"type": "success", "content": "已完成"},
            "card": {"header": {"template": "green"}, "elements": []},
        }

    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = lambda mid, _card: patches.append(mid)  # type: ignore[method-assign]

    first = channel._card_action_response(_proactive_event(event_id="evt_replay_1"))
    second = channel._card_action_response(_proactive_event(event_id="evt_replay_1"))

    assert first["toast"]["type"] == "info"
    assert second["toast"]["type"] == "info"
    assert second["toast"]["content"] == "该操作已处理"

    deadline = time.time() + 2
    while len(patches) < 1 and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    assert len(calls) == 1
    assert len(patches) == 1


def test_async_handler_supported_and_legacy_routes_remain_isolated() -> None:
    channel = _channel()
    patched: list[str] = []

    async def async_handler(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "toast": {"type": "success", "content": "ok"},
            "card": {"header": {"template": "grey"}, "elements": []},
        }

    brief_handler = Mock(return_value={"toast": {"type": "success"}})
    channel.bind_proactive_card_handler(async_handler)
    channel.set_card_action_handler(brief_handler)
    channel._shared_meeting_card_response = Mock(return_value={"toast": {"type": "info"}})
    channel._schedule_interactive_card_patch = lambda mid, _card: patched.append(mid)  # type: ignore[method-assign]

    resp = channel._card_action_response(_proactive_event(event_id="evt_async_1"))
    assert resp["toast"]["type"] == "info"
    deadline = time.time() + 2
    while not patched and time.time() < deadline:
        time.sleep(0.01)
    assert patched == ["om_proactive_1"]
    brief_handler.assert_not_called()

    # Legacy brief suggestion card still goes to brief handler.
    legacy_brief_evt = SimpleNamespace(
        header=SimpleNamespace(app_id="cli_test_app", event_id="evt_brief_1"),
        event=SimpleNamespace(
            operator=SimpleNamespace(union_id="on_alice", open_id="ou_alice", tenant_key="t1"),
            context=SimpleNamespace(open_message_id="om_brief_1"),
            action=SimpleNamespace(
                tag="button",
                value={
                    "action": "brief_sub_confirm",
                    "subscription_id": "sub_1",
                    "user_id": 7,
                    "agent_id": "exp_q",
                },
            ),
        ),
    )
    channel._card_action_response(legacy_brief_evt)
    deadline = time.time() + 2
    while not brief_handler.called and time.time() < deadline:
        time.sleep(0.01)
    brief_handler.assert_called_once()

    # Shared meeting card still routes to meeting handler.
    meeting_evt = SimpleNamespace(
        header=SimpleNamespace(app_id="cli_test_app", event_id="evt_mtg_1"),
        event=SimpleNamespace(
            operator=SimpleNamespace(union_id="on_alice", open_id="ou_alice", tenant_key="t1"),
            context=SimpleNamespace(open_message_id="om_mtg_1"),
            action=SimpleNamespace(
                tag="button",
                value={"action": "get_shared_meeting_minutes", "meeting_id": "12345"},
            ),
        ),
    )
    channel._card_action_response(meeting_evt)
    channel._shared_meeting_card_response.assert_called_once()
