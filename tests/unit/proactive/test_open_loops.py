from dataclasses import replace
from typing import Any

import pytest
from test_proactive_engine import NOW, metric
from test_proactive_repo import HUB, Stored
from test_proactive_repo import stored as stored

from octop.infra.db.repos._base import DbRow
from octop.infra.proactive.engine import ProactiveEngine, ScanInput
from octop.infra.proactive.open_loops import LoopObservation, LoopState, OpenLoopTracker

MORNING = NOW - 2 * 3600


@pytest.fixture
def observation() -> LoopObservation:
    return LoopObservation(
        session_id="feishu-dm",
        message_id="original-12",
        topic_key="weekly-repair",
        domain="维修",
        intent_summary="维修周报已有待确认稿",
        last_user_at=MORNING,
        intent_kind="write",
        hub_private_chat=True,
        pending_work=True,
        draft_markdown="## 草稿\n已有摘要，等待确认范围。",
        evidence_ref="receipt-12",
        artifact_kind="draft",
    )


@pytest.fixture
def tracker(stored: Stored) -> tuple[OpenLoopTracker, int]:
    _, repos, uid = stored
    return OpenLoopTracker(ProactiveEngine(repos.proactive_repo)), uid


def ready(row: DbRow) -> LoopState:
    return LoopState(checked=True, latest_user_at=row["last_user_at"])


def test_gold_completed_morning_question_sends_zero(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation
) -> None:
    service, uid = tracker
    assert (
        service.observe(
            uid,
            HUB,
            replace(observation, intent_kind="qa", assistant_completed=True, pending_work=False),
            now=MORNING,
        )
        is None
    )
    assert service.collect_due(uid, HUB, ready, now=NOW) == []


def test_gold_pending_draft_sends_exactly_one_after_90_minutes(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation
) -> None:
    service, uid = tracker
    loop_id = service.observe(uid, HUB, observation, now=MORNING)
    assert loop_id
    assert service.collect_due(uid, HUB, ready, now=MORNING + 89 * 60) == []
    (delivery,) = service.collect_due(uid, HUB, ready, now=MORNING + 90 * 60)
    assert delivery.loop_id == loop_id
    assert delivery.finding["scenario_code"] == "C7"
    assert delivery.finding["summary"].startswith("上午这件事停在这里")
    assert "已有摘要" in delivery.finding["draft_markdown"]
    assert delivery.finding["evidence_meta"]["source_refs"] == [
        "feishu-dm",
        "original-12",
        "receipt-12",
    ]
    assert service.collect_due(uid, HUB, ready, now=NOW + 2) == []


@pytest.mark.parametrize(
    "signal",
    [
        {"task_completed": True},
        {"mention_replied": True},
        {"approval_processed": True},
        {"same_topic_conclusion": True},
        {"same_topic_user_reply": "好了，发过了"},
        {"same_topic_user_reply": "不用了"},
        {"same_topic_user_reply": "已处理"},
    ],
)
def test_closure_immediately_removes_pending_loop(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation, signal: dict[str, Any]
) -> None:
    service, uid = tracker
    service.observe(uid, HUB, observation, now=MORNING)
    assert (
        service.collect_due(uid, HUB, lambda row: replace(ready(row), **signal), now=MORNING + 60)
        == []
    )
    assert service.repo.list_open_loops(uid, HUB, biz_date="2026-12-28") == []
    assert service.collect_due(uid, HUB, ready, now=NOW) == []


@pytest.mark.parametrize(
    "signal",
    [
        {"running_turn": True},
        {"waiting_hitl": True},
        {"in_meeting": True},
        {"typing": True},
        {"checked": False},
        {"latest_user_at": MORNING + 5},
    ],
)
def test_busy_or_unverified_presence_delays_card(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation, signal: dict[str, Any]
) -> None:
    service, uid = tracker
    service.observe(uid, HUB, observation, now=MORNING)
    assert service.collect_due(uid, HUB, lambda row: replace(ready(row), **signal), now=NOW) == []
    assert len(service.collect_due(uid, HUB, ready, now=NOW + 120)) == 1


def test_card_done_and_ignore_stop_followups(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation
) -> None:
    service, uid = tracker
    first = service.observe(uid, HUB, observation, now=MORNING)
    second = service.observe(uid, HUB, replace(observation, topic_key="other"), now=MORNING)
    assert first and second
    deliveries = service.collect_due(uid, HUB, ready, now=NOW)
    assert len(deliveries) == 2
    card = next(delivery for delivery in deliveries if delivery.loop_id == first)
    tokens = service.repo.issue_card_actions(
        uid, HUB, card.finding["finding_id"], "private", expires_at=NOW + 100, message_id="sent"
    )
    result = service.engine.handle_card_action(
        tokens["proactive_done"], uid, "sent", "private", now=NOW + 1
    )
    assert result["status"] == "applied"
    assert (
        service.collect_due(uid, HUB, lambda row: replace(ready(row), ignored=True), now=NOW + 2)
        == []
    )
    assert service.repo.list_open_loops(uid, HUB, biz_date="2026-12-28") == []


def test_expired_business_draft_rechecks_and_daily_cap_is_two(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation
) -> None:
    service, uid = tracker
    assert service.observe(
        uid,
        HUB,
        replace(
            observation,
            draft_markdown="上午业务量 428件",
            draft_valid_until=NOW - 10,
        ),
        now=MORNING,
    )
    for n in range(2):
        service.observe(uid, HUB, replace(observation, topic_key=f"more-{n}"), now=MORNING + n + 1)
    deliveries = service.collect_due(uid, HUB, ready, now=NOW)
    assert len(deliveries) == 2
    stale = next(
        item.finding
        for item in deliveries
        if item.finding["evidence_meta"]["watermark_status"] == "needs_recheck"
    )
    assert "重新读取" in stale["draft_markdown"]
    assert "428" not in stale["draft_markdown"]
    assert "428" not in stale["summary"]
    assert service.collect_due(uid, HUB, ready, now=NOW + 5) == []


def test_c7_yields_last_daily_slot_to_waiting_p0(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation
) -> None:
    service, uid = tracker
    service.observe(uid, HUB, observation, now=MORNING)
    for n in range(7):
        assert service.engine.reserve_delivery(
            uid,
            HUB,
            kind="morning" if n == 0 else "afternoon",
            delivery_key=str(n),
            standalone_fingerprint=f"brief:{n}",
            now=NOW,
        )
    (p0,) = service.engine.discover(uid, HUB, ScanInput(metrics=[metric(value=150)]), now=NOW)
    assert service.collect_due(uid, HUB, ready, now=NOW) == []
    assert service.engine.reserve_delivery(
        uid,
        HUB,
        kind="intraday",
        delivery_key="critical",
        finding_ids=[p0["finding_id"]],
        now=NOW,
    )


def test_waits_for_afternoon_and_requires_original_artifact(
    tracker: tuple[OpenLoopTracker, int], observation: LoopObservation
) -> None:
    service, uid = tracker
    hour_9 = MORNING - 7200
    assert service.observe(uid, HUB, replace(observation, evidence_ref=""), now=MORNING) is None
    assert (
        service.observe(uid, HUB, replace(observation, hub_private_chat=False), now=MORNING) is None
    )
    service.observe(uid, HUB, replace(observation, last_user_at=hour_9), now=hour_9)
    assert service.collect_due(uid, HUB, ready, now=hour_9 + 7200) == []
    assert len(service.collect_due(uid, HUB, ready, now=NOW)) == 1
