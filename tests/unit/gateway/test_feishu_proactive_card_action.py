"""Unit tests for Feishu card.action.trigger proactive advisor routing."""

from __future__ import annotations

import asyncio
import queue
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
def test_all_seven_proactive_actions_ack_immediately_and_patch_async(action: str) -> None:
    channel = _channel()
    release = threading.Event()
    captured: dict[str, Any] = {}
    patched: dict[str, Any] = {}

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        captured.update(payload)
        release.wait(5)
        return {
            "status": "applied",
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

    def fake_patch(message_id: str, card: dict[str, Any], generation: int | None = None) -> None:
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


def test_out_of_order_expand_then_done_never_overwrites_done_card() -> None:
    channel = _channel()
    expand_started = threading.Event()
    release_expand = threading.Event()
    expand_finished = threading.Event()
    patched_templates: list[str] = []

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["action"] == "proactive_expand":
            expand_started.set()
            release_expand.wait(5)
            expand_finished.set()
            return {
                "toast": {"type": "success", "content": "已展开"},
                "status": "expanded",
                "card": {"header": {"template": "orange"}, "elements": []},
            }
        return {
            "toast": {"type": "success", "content": "已搞定"},
            "status": "done",
            "card": {"header": {"template": "green"}, "elements": []},
        }

    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = (  # type: ignore[method-assign]
        lambda _mid, card, generation=None: patched_templates.append(card["header"]["template"])
    )

    # Click 1: expand (slow)
    r1 = channel._card_action_response(
        _proactive_event(action="proactive_expand", action_id="tok_exp", event_id="evt_exp_1")
    )
    assert r1["toast"]["type"] == "info"
    assert expand_started.wait(2)

    # Click 2: done (fast) on the SAME open_message_id
    r2 = channel._card_action_response(
        _proactive_event(action="proactive_done", action_id="tok_done", event_id="evt_done_2")
    )
    assert r2["toast"]["type"] == "info"
    deadline = time.time() + 2
    while not patched_templates and time.time() < deadline:
        time.sleep(0.01)
    assert patched_templates == ["green"]

    # Now let slow expand finish -> stale expand MUST NOT overwrite green done card!
    release_expand.set()
    assert expand_finished.wait(2)
    time.sleep(0.05)
    assert patched_templates == ["green"]


def test_server_revision_and_stale_repeated_outcomes_never_overwrite_newer_state() -> None:
    channel = _channel()
    rev1_started = threading.Event()
    release_rev1 = threading.Event()
    rev1_done = threading.Event()
    patched: list[str] = []

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        aid = payload["action_id"]
        if aid == "tok_rev1":
            rev1_started.set()
            release_rev1.wait(5)
            rev1_done.set()
            return {
                "revision": 1,
                "status": "expanded",
                "card": {"header": {"template": "blue"}, "elements": []},
            }
        if aid == "tok_rev2":
            return {
                "revision": 2,
                "status": "done",
                "card": {"header": {"template": "green"}, "elements": []},
            }
        if aid == "tok_rev2_repeat":
            return {
                "revision": 2,
                "status": "done",
                "card": {"header": {"template": "grey"}, "elements": []},
            }
        return {
            "outcome": "stale",
            "revision": 99,
            "card": {"header": {"template": "red"}, "elements": []},
        }

    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = (  # type: ignore[method-assign]
        lambda _mid, card, generation=None: patched.append(card["header"]["template"])
    )

    channel._card_action_response(
        _proactive_event(action="proactive_expand", action_id="tok_rev1", event_id="evt_r1")
    )
    assert rev1_started.wait(2)
    channel._card_action_response(
        _proactive_event(action="proactive_done", action_id="tok_rev2", event_id="evt_r2")
    )
    deadline = time.time() + 2
    while len(patched) < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert patched == ["green"]

    # Late revision=1 is dropped.
    release_rev1.set()
    assert rev1_done.wait(2)
    # Repeated revision=2 is dropped.
    channel._card_action_response(
        _proactive_event(action="proactive_done", action_id="tok_rev2_repeat", event_id="evt_r2b")
    )
    # Explicit stale outcome is dropped even with high revision.
    channel._card_action_response(
        _proactive_event(action="proactive_done", action_id="tok_stale", event_id="evt_stale")
    )
    time.sleep(0.08)
    assert patched == ["green"]


def test_repeated_true_with_applied_status_skips_patch_without_local_cache() -> None:
    channel = _channel()
    done = threading.Event()
    patcher = Mock()

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        done.set()
        return {
            "status": "applied",
            "repeated": True,
            "revision": 5,
            "card": {"header": {"template": "green"}, "elements": []},
        }

    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = patcher  # type: ignore[method-assign]
    resp = channel._card_action_response(_proactive_event(event_id="evt_repeated_flag"))
    assert resp["toast"]["type"] == "info"
    assert done.wait(2)
    time.sleep(0.05)
    patcher.assert_not_called()


def test_atomic_gate_and_coalesce_by_revision_closes_enqueue_race_window() -> None:
    channel = _channel()
    first_patch_entered = threading.Event()
    release_first_patch = threading.Event()
    patched_revs: list[str] = []

    def slow_patch(_mid: str, card: dict[str, Any], generation: int | None = None) -> None:
        tag = card["header"]["template"]
        patched_revs.append(tag)
        if tag == "rev1":
            first_patch_entered.set()
            release_first_patch.wait(5)

    channel._schedule_interactive_card_patch = slow_patch  # type: ignore[method-assign]

    # Start draining rev1 so subsequent results coalesce in _proactive_pending_patches.
    t1 = threading.Thread(
        target=channel._apply_proactive_patch_result,
        kwargs={
            "open_message_id": "om_race",
            "action_name": "proactive_expand",
            "seq": 1,
            "result": {"revision": 1, "card": {"header": {"template": "rev1"}, "elements": []}},
        },
        daemon=True,
    )
    t1.start()
    assert first_patch_entered.wait(2)

    # While rev1 is patching, rev3 enters first then rev2 enters -> rev2 MUST NOT overwrite rev3!
    channel._apply_proactive_patch_result(
        open_message_id="om_race",
        action_name="proactive_done",
        seq=3,
        result={
            "revision": 3,
            "status": "done",
            "card": {"header": {"template": "rev3"}, "elements": []},
        },
    )
    channel._apply_proactive_patch_result(
        open_message_id="om_race",
        action_name="proactive_expand",
        seq=2,
        result={
            "revision": 2,
            "status": "expanded",
            "card": {"header": {"template": "rev2"}, "elements": []},
        },
    )
    release_first_patch.set()
    t1.join(timeout=2)
    assert patched_revs == ["rev1", "rev3"]


def test_old_generation_drain_exit_never_clears_new_generation_drainer_or_reorders() -> None:
    channel = _channel()
    rev1_entered = threading.Event()
    release_rev1 = threading.Event()
    rev2_entered = threading.Event()
    release_rev2 = threading.Event()
    new_gen_patched_order: list[str] = []

    def staged_patch(_mid: str, card: dict[str, Any], generation: int | None = None) -> None:
        tag = card["header"]["template"]
        if tag == "rev1":
            rev1_entered.set()
            release_rev1.wait(5)
            return
        if tag == "rev2":
            rev2_entered.set()
            release_rev2.wait(5)
            new_gen_patched_order.append("rev2")
            return
        new_gen_patched_order.append(tag)

    channel._schedule_interactive_card_patch = staged_patch  # type: ignore[method-assign]
    gen0 = channel._proactive_generation
    stop_event0 = channel._proactive_workers_stop

    # Old-generation drainer starts patching rev1 and blocks outside _proactive_card_lock.
    t_old = threading.Thread(
        target=channel._apply_proactive_patch_result,
        kwargs={
            "open_message_id": "om_reordered",
            "action_name": "proactive_expand",
            "seq": 1,
            "result": {"revision": 1, "card": {"header": {"template": "rev1"}, "elements": []}},
            "generation": gen0,
            "stop_event": stop_event0,
        },
        daemon=True,
    )
    t_old.start()
    assert rev1_entered.wait(2)

    # Stop and restart into a new generation while t_old is still in flight.
    channel._stop_proactive_card_workers()
    gen1 = channel._proactive_generation
    stop_event1 = channel._proactive_workers_stop

    # New-generation drainer acquires om_reordered for rev2 and blocks in patch.
    t_new = threading.Thread(
        target=channel._apply_proactive_patch_result,
        kwargs={
            "open_message_id": "om_reordered",
            "action_name": "proactive_expand",
            "seq": 2,
            "result": {"revision": 2, "card": {"header": {"template": "rev2"}, "elements": []}},
            "generation": gen1,
            "stop_event": stop_event1,
        },
        daemon=True,
    )
    t_new.start()
    assert rev2_entered.wait(2)

    # Old-generation drainer exits now -> MUST NOT clear t_new's drainer ownership!
    release_rev1.set()
    t_old.join(timeout=2)
    assert not t_old.is_alive()

    # Same-message rev3 arrives while t_new is still sending rev2 -> must queue, never overtake rev2.
    channel._apply_proactive_patch_result(
        open_message_id="om_reordered",
        action_name="proactive_done",
        seq=3,
        result={
            "revision": 3,
            "status": "done",
            "card": {"header": {"template": "rev3"}, "elements": []},
        },
        generation=gen1,
        stop_event=stop_event1,
    )
    assert new_gen_patched_order == []

    release_rev2.set()
    t_new.join(timeout=2)
    assert not t_new.is_alive()
    assert new_gen_patched_order == ["rev2", "rev3"]
    assert "om_reordered" not in channel._proactive_patching_msgs


def test_bounded_queue_full_returns_busy_toast_and_allows_retry_same_event_id() -> None:
    channel = _channel()
    channel._proactive_card_queue = queue.Queue(maxsize=1)
    # Pre-fill the bounded queue without active workers to simulate saturation.
    channel._proactive_card_workers = [Mock(is_alive=Mock(return_value=True)) for _ in range(4)]
    channel._proactive_card_queue.put_nowait(lambda: None)
    handled: list[str] = []
    done = threading.Event()

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        handled.append(str(payload["event_id"]))
        done.set()
        return {"toast": {"type": "success"}}

    channel.bind_proactive_card_handler(handler)

    started = time.monotonic()
    resp = channel._card_action_response(_proactive_event(event_id="evt_q_full"))
    elapsed = time.monotonic() - started
    assert elapsed < 0.05
    assert resp["toast"]["type"] == "info"
    assert "稍后重试" in resp["toast"]["content"]
    assert "evt_q_full" not in channel._seen_proactive_events

    # Once queue clears and real workers run, retrying the SAME event_id MUST succeed (not deduped).
    channel._proactive_card_queue.get_nowait()
    channel._proactive_card_workers = []
    retry_resp = channel._card_action_response(_proactive_event(event_id="evt_q_full"))
    assert retry_resp["toast"]["content"] == "处理中，请稍候…"
    assert done.wait(2)
    assert handled == ["evt_q_full"]
    channel._stop_proactive_card_workers()


def test_stop_and_restart_on_full_64_queue_drains_backlog_without_leaking_workers() -> None:
    channel = _channel()
    release_busy = threading.Event()
    busy_entered = threading.Event()
    busy_count = 0
    busy_lock = threading.Lock()
    backlog_ran: list[int] = []

    def busy_task() -> None:
        nonlocal busy_count
        with busy_lock:
            busy_count += 1
            if busy_count == 4:
                busy_entered.set()
        release_busy.wait(5)

    channel._ensure_proactive_card_workers()
    old_workers = list(channel._proactive_card_workers)
    assert len(old_workers) == 4

    # Occupy all 4 workers, then fill all 64 slots of the bounded queue with backlog tasks.
    for _ in range(4):
        channel._proactive_card_queue.put_nowait(busy_task)
    assert busy_entered.wait(2)
    for idx in range(64):
        channel._proactive_card_queue.put_nowait(lambda i=idx: backlog_ran.append(i))
    assert channel._proactive_card_queue.full()

    # Stop is non-blocking even while queue is full & workers are busy; backlog never runs.
    started_stop = time.monotonic()
    channel._stop_proactive_card_workers()
    assert time.monotonic() - started_stop < 0.05
    release_busy.set()
    for worker in old_workers:
        worker.join(timeout=1)
    assert all(not w.is_alive() for w in old_workers)
    assert backlog_ran == []

    # Restarting spawns exactly 4 workers (never 8) and processes fresh work normally.
    channel._ensure_proactive_card_workers()
    new_workers = list(channel._proactive_card_workers)
    assert len(new_workers) == 4
    assert sum(1 for w in (*old_workers, *new_workers) if w.is_alive()) == 4
    channel._stop_proactive_card_workers()
    for worker in new_workers:
        worker.join(timeout=1)
    assert all(not w.is_alive() for w in new_workers)


def test_in_flight_callback_finishing_after_stop_and_restart_never_patches() -> None:
    channel = _channel()
    in_flight_entered = threading.Event()
    release_in_flight = threading.Event()
    in_flight_returned = threading.Event()
    patcher = Mock()

    def slow_handler(payload: dict[str, Any]) -> dict[str, Any]:
        in_flight_entered.set()
        release_in_flight.wait(5)
        in_flight_returned.set()
        return {
            "revision": 10,
            "status": "done",
            "card": {"header": {"template": "green"}, "elements": []},
        }

    channel.bind_proactive_card_handler(slow_handler)
    channel._schedule_interactive_card_patch = patcher  # type: ignore[method-assign]

    resp = channel._card_action_response(_proactive_event(event_id="evt_cross_gen"))
    assert resp["toast"]["type"] == "info"
    assert in_flight_entered.wait(2)

    # Stop (non-blocking) and restart channel while old-generation callback is still running.
    channel._running = False
    started_stop = time.monotonic()
    channel._stop_proactive_card_workers()
    assert time.monotonic() - started_stop < 0.05
    channel._running = True
    channel._ensure_proactive_card_workers()

    # Now let the stale in-flight callback finish -> MUST NOT emit any PATCH in the new generation!
    release_in_flight.set()
    assert in_flight_returned.wait(2)
    time.sleep(0.05)
    patcher.assert_not_called()
    channel._stop_proactive_card_workers()


@pytest.mark.asyncio
async def test_async_card_patch_serializes_and_coalesces_per_message() -> None:
    channel = _channel()
    channel._main_loop = asyncio.get_running_loop()
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    in_flight = 0
    max_in_flight = 0
    patched_ids: list[str] = []

    async def fake_patch_http(
        message_id: str, card: dict[str, Any], generation: int | None = None
    ) -> None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        tag = card["tag"]
        patched_ids.append(tag)
        if tag == "v1":
            first_entered.set()
            await release_first.wait()
        in_flight -= 1

    channel._patch_interactive_card = fake_patch_http  # type: ignore[method-assign]
    channel._queue_async_card_patch("om_coalesce", {"tag": "v1"})
    await asyncio.wait_for(first_entered.wait(), timeout=2)
    # v2 and v3 arrive while v1 is in flight -> v2 is coalesced away and only v3 runs next.
    channel._queue_async_card_patch("om_coalesce", {"tag": "v2"})
    channel._queue_async_card_patch("om_coalesce", {"tag": "v3"})
    release_first.set()
    task = channel._async_patch_tasks.get("om_coalesce")
    if task is not None:
        await asyncio.wait_for(task, timeout=2)
    assert max_in_flight == 1
    assert patched_ids == ["v1", "v3"]


@pytest.mark.asyncio
async def test_queued_event_loop_patches_never_send_http_patch_after_stop() -> None:
    channel = _channel()
    channel._main_loop = asyncio.get_running_loop()
    fake_http = SimpleNamespace(patch=Mock())
    stop_mid_refresh = False

    async def fake_refresh_token() -> str:
        if stop_mid_refresh:
            channel._stop_proactive_card_workers()
        return "tenant_tok"

    async def fake_ensure_http() -> Any:
        return fake_http

    channel._refresh_token = fake_refresh_token  # type: ignore[method-assign]
    channel._ensure_http = fake_ensure_http  # type: ignore[method-assign]
    gen = channel._proactive_generation

    # 1) Scheduled on event loop via call_soon_threadsafe, callback not yet executed.
    channel._schedule_interactive_card_patch(
        "om_loop_cb", {"header": {"template": "green"}}, generation=gen
    )
    # 2) Queued in _async_patch_pending with drain task created, not yet sent.
    channel._queue_async_card_patch(
        "om_pending_task", {"header": {"template": "blue"}}, generation=gen
    )

    await channel.stop()
    assert channel._async_patch_pending == {}
    assert channel._async_patch_tasks == {}

    # Even after yielding and restarting in a newer generation, stale patches never issue HTTP PATCH.
    await asyncio.sleep(0)
    channel._running = True
    await asyncio.sleep(0)

    # 3) If generation advances mid-token-refresh right before HTTP PATCH, re-check still aborts.
    new_gen = channel._proactive_generation
    stop_mid_refresh = True
    await channel._patch_interactive_card(
        "om_mid_refresh", {"header": {"template": "red"}}, generation=new_gen
    )
    fake_http.patch.assert_not_called()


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

    wrong_person = channel._card_action_response(
        _proactive_event(union_id="on_bob", open_id="ou_bob", event_id="evt_bob")
    )
    assert wrong_person["toast"]["type"] == "error"
    assert "本人" in wrong_person["toast"]["content"]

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
    channel._schedule_interactive_card_patch = (  # type: ignore[method-assign]
        lambda mid, _card, generation=None: patches.append(mid)
    )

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
    channel._schedule_interactive_card_patch = (  # type: ignore[method-assign]
        lambda mid, _card, generation=None: patched.append(mid)
    )

    resp = channel._card_action_response(_proactive_event(event_id="evt_async_1"))
    assert resp["toast"]["type"] == "info"
    deadline = time.time() + 2
    while not patched and time.time() < deadline:
        time.sleep(0.01)
    assert patched == ["om_proactive_1"]
    brief_handler.assert_not_called()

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


@pytest.mark.parametrize(
    "action,terminal_status,template",
    [
        ("proactive_memory_keep", "memory_kept", "green"),
        ("proactive_memory_disable", "memory_disabled", "grey"),
    ],
)
def test_memory_keep_and_disable_actions_are_whitelisted_and_terminal(
    action: str, terminal_status: str, template: str
) -> None:
    assert "proactive_memory_keep" in PROACTIVE_CARD_ACTIONS
    assert "proactive_memory_disable" in PROACTIVE_CARD_ACTIONS

    channel = _channel()
    expand_started = threading.Event()
    release_expand = threading.Event()
    expand_finished = threading.Event()
    patched_templates: list[str] = []

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["action"] == "proactive_expand":
            expand_started.set()
            release_expand.wait(5)
            expand_finished.set()
            return {
                "status": "expanded",
                "card": {"header": {"template": "indigo"}, "elements": []},
            }
        return {
            "status": terminal_status,
            "card": {"header": {"template": template}, "elements": []},
        }

    channel.bind_proactive_card_handler(handler)
    channel._schedule_interactive_card_patch = (  # type: ignore[method-assign]
        lambda _mid, card, generation=None: patched_templates.append(card["header"]["template"])
    )

    r_exp = channel._card_action_response(
        _proactive_event(
            action="proactive_expand",
            action_id="tok_e5_exp",
            event_id=f"evt_e5_exp_{action}",
        )
    )
    assert r_exp["toast"]["type"] == "info"
    assert expand_started.wait(2)

    r_mem = channel._card_action_response(
        _proactive_event(
            action=action,
            action_id=f"tok_{action}",
            event_id=f"evt_e5_{action}",
        )
    )
    assert r_mem["toast"]["type"] == "info"
    deadline = time.time() + 2
    while not patched_templates and time.time() < deadline:
        time.sleep(0.01)
    assert patched_templates == [template]

    release_expand.set()
    assert expand_finished.wait(2)
    time.sleep(0.05)
    assert patched_templates == [template]
    channel._stop_proactive_card_workers()
