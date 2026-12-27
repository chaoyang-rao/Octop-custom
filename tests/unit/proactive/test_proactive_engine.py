from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from test_proactive_repo import HUB, Stored
from test_proactive_repo import stored as stored

from octop.infra.proactive.contracts import DeliveryKind, ProactiveFinding
from octop.infra.proactive.engine import ProactiveEngine, ScanInput

ZONE = ZoneInfo("Asia/Shanghai")
MONDAY = datetime(2026, 12, 28, 13, tzinfo=ZONE)
NOW = int(MONDAY.timestamp())
SOURCE = {"source_id": "ops", "source_name": "业务运营"}


def metric(key: str = "orders", **extra: object) -> dict[str, object]:
    return {
        **SOURCE,
        "metric_id": key,
        "metric_name": "单量",
        "value": 110,
        "unit": "单",
        "comparison_period": "上周同日",
        "baseline": 90,
        "threshold": 100,
        "critical_threshold": 120,
        "_time_meta": {"watermark": "2026-12-28 12:30"},
        **extra,
    }


def health(
    uid: int,
    action: str = "ready_for_onboarding",
    *,
    agent: str | None = HUB,
    fingerprint: str = "schema-1",
    trust: str = "trusted_readonly",
) -> dict[str, object]:
    return {
        "source": {
            "source_id": "new-mcp",
            "source_kind": "custom_mcp",
            "display_name": "运营 MCP",
            "user_id": uid,
            "visible_agent_ids": [] if agent is None else [agent],
            "schema_fingerprint": fingerprint,
            "trust_state": trust,
        },
        "recommended_action": action,
        "has_valid_time_meta": False,
        "evidences": [{"tool_name": "read_report", "ok": True, "payload_excerpt": "PRIVATE_RAW"}],
    }


@dataclass
class HealthReport:
    payload: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return self.payload


def test_g4_requires_evidence_and_r4_reports_missing(stored: Stored) -> None:
    _, repos, uid = stored
    engine = ProactiveEngine(repos.proactive_repo)
    rows = engine.discover(
        uid,
        HUB,
        ScanInput(
            metrics=[
                metric("valid"),
                metric("naked", unit=""),
                metric("fake_unit", unit="12"),
                metric("no_baseline", comparison_period=""),
                metric("missing_time", _time_meta={}),
                metric("missing_value", value=None),
                metric("nan", value=float("nan")),
                metric(
                    "external", value=500, _time_meta={}, watermark_status="unknown_external_mcp"
                ),
            ],
            sources=[{**SOURCE, "source_id": "different", "watermark_status": "missing"}],
        ),
        now=NOW,
    )
    metric_rows = [row for row in rows if row["scenario_code"] == "R1"]
    assert [(r["priority"], r["evidence_meta"]["watermark_status"]) for r in metric_rows] == [
        ("P1", "verified"),
        ("P2", "unknown_external_mcp"),
    ]
    assert "110单" in metric_rows[0]["summary"]
    silent = next(row for row in rows if row["scenario_code"] == "R4")
    assert "缺失" in silent["summary"] and "0" not in silent["summary"]
    (halted,) = engine.discover(
        uid,
        HUB,
        ScanInput(
            sources=[{**SOURCE, "watermark_status": "missing"}],
            metrics=[metric("valid", value=130)],
        ),
        now=NOW + 1,
    )
    assert halted["scenario_code"] == "R4"
    assert all(
        row["scenario_code"] != "R1"
        for row in engine.select_morning_brief_findings(uid, HUB, now=NOW + 1)
    )


def test_source_health_protocol_and_ownership(stored: Stored) -> None:
    _, repos, uid = stored
    engine = ProactiveEngine(repos.proactive_repo)
    results = engine.discover(
        uid,
        HUB,
        ScanInput(
            source_health_reports=[
                HealthReport(health(uid)),
                health(uid + 1),
                health(uid, agent="another-hub"),
            ]
        ),
        now=NOW,
    )
    assert [(row["scenario_code"], row["priority"]) for row in results] == [
        ("R6", "P2"),
        ("E3", "P3"),
    ]
    assert all(
        row["evidence_meta"]["watermark_status"] == "unknown_external_mcp" for row in results
    )
    assert "PRIVATE_RAW" not in repr(results)


@pytest.mark.parametrize(
    "stale_report",
    [
        {"watermark_status": "stale"},
        {"watermark_status": "missing"},
        {"watermark_status": "discontinued"},
        {"watermark_status": "断更"},
        {"expected_by": NOW, "last_available_at": NOW - 1},
    ],
)
def test_stale_source_blocks_r1_without_enough_fields_for_r4(
    stored: Stored, stale_report: dict[str, object]
) -> None:
    _, repos, uid = stored
    engine = ProactiveEngine(repos.proactive_repo)
    assert len(engine.discover(uid, HUB, ScanInput(metrics=[metric()]), now=NOW)) == 1
    (unrelated,) = engine.discover(
        uid,
        HUB,
        ScanInput(
            sources=[{"source_id": "ops", **stale_report}],
            metrics=[metric(value=130), metric(source_id="warehouse")],
        ),
        now=NOW + 1,
    )
    assert unrelated["source_id"] == "warehouse"
    assert engine.select_morning_brief_findings(uid, HUB, now=NOW + 1) == [unrelated]


def test_unbound_health_report_is_limited_to_its_user_and_owned_hub(stored: Stored) -> None:
    _, repos, uid = stored
    other = repos.user_repo.create(username="other", password_hash="hash", role="admin")
    repos.agent_repo.create(agent_id="other-hub", user_id=other, name="其他用户总助手")
    engine = ProactiveEngine(repos.proactive_repo)
    assert not engine.discover(
        uid, "other-hub", ScanInput(source_health_reports=[health(uid, agent=None)]), now=NOW
    )
    assert not engine.discover(
        uid,
        HUB,
        ScanInput(
            source_health_reports=[
                health(other, agent=None),
                health(uid, "auth_expired", agent=None, trust="auth_expired"),
            ],
        ),
        now=NOW,
    )
    rows = engine.discover(
        uid, HUB, ScanInput(source_health_reports=[health(uid, agent=None)]), now=NOW
    )
    assert {row["scenario_code"] for row in rows} == {"R6", "E3"}
    assert {(row["user_id"], row["hub_agent_id"]) for row in rows} == {(uid, HUB)}


def test_accept_source_only_suppresses_the_accepted_schema(stored: Stored) -> None:
    _, repos, uid = stored
    repo = repos.proactive_repo
    engine = ProactiveEngine(repo)
    original = ScanInput(source_health_reports=[health(uid, agent=None)])
    original_rows = engine.discover(uid, HUB, original, now=NOW)
    accepted = next(row for row in original_rows if row["scenario_code"] == "E3")
    action_id = repo.issue_card_actions(
        uid, HUB, accepted["finding_id"], "channel", message_id="original", expires_at=NOW + 60
    )["proactive_accept_source"]
    assert (
        engine.handle_card_action(action_id, uid, "original", "channel", now=NOW)["status"]
        == "applied"
    )
    assert repo.get_rule_values(uid, HUB) == {("accept_source", accepted["fingerprint"]): True}
    assert [row["scenario_code"] for row in engine.discover(uid, HUB, original, now=NOW + 1)] == [
        "R6"
    ]
    assert (
        engine.reserve_delivery(
            uid,
            HUB,
            kind="morning",
            delivery_key="accepted",
            finding_ids=[accepted["finding_id"]],
            now=NOW + 1,
        )
        is None
    )

    updated = ScanInput(source_health_reports=[health(uid, agent=None, fingerprint="schema-2")])
    new_rows = engine.discover(uid, HUB, updated, now=NOW + 2)
    assert {row["scenario_code"] for row in new_rows} == {"R6", "E3"}
    assert {row["fingerprint"] for row in new_rows}.isdisjoint(
        row["fingerprint"] for row in original_rows
    )
    offered = next(row for row in new_rows if row["scenario_code"] == "E3")
    assert engine.reserve_delivery(
        uid,
        HUB,
        kind="morning",
        delivery_key="changed",
        finding_ids=[offered["finding_id"]],
        now=NOW + 2,
    )


def test_personal_scenarios_and_top_three(stored: Stored) -> None:
    _, repos, uid = stored
    engine = ProactiveEngine(repos.proactive_repo)
    tomorrow = int((MONDAY + timedelta(days=1)).timestamp())

    def calendar(key: str, start: int, end: int) -> dict[str, object]:
        return {
            **SOURCE,
            "event_id": key,
            "title": key,
            "start_at": tomorrow + start,
            "end_at": tomorrow + end,
        }

    inputs = ScanInput(
        authorizations=[{**SOURCE, "status": "auth_expired"}],
        messages=[
            {
                **SOURCE,
                "message_id": "past",
                "sent_at": NOW - 14401,
                "flagged": True,
                "replied": False,
            },
            {
                **SOURCE,
                "message_id": "exact",
                "sent_at": NOW - 14400,
                "urgent": True,
                "replied": False,
            },
            {
                **SOURCE,
                "message_id": "done",
                "sent_at": NOW - 14401,
                "mentions_me": True,
                "replied": True,
            },
        ],
        tasks=[
            {
                **SOURCE,
                "task_id": str(i),
                "title": f"任务{i}",
                "due_at": NOW + i * 86400,
                "status": "open",
            }
            for i in range(-1, 4)
        ],
        calendar=[calendar("甲", 0, 3600), calendar("乙", 1800, 5400), calendar("丙", 5400, 5500)],
        evening_items=[
            {**SOURCE, "item_id": str(i), "title": str(i), "status": "open"} for i in range(4)
        ],
    )
    rows = engine.discover(uid, HUB, inputs, now=NOW)
    codes = [row["scenario_code"] for row in rows]
    assert codes.count("R7") == codes.count("C2") == codes.count("E1") == 1
    assert codes.count("C3") == 3
    assert codes.count("E2") == 0
    evening = int(MONDAY.replace(hour=18, minute=30).timestamp())
    rows = engine.discover(uid, HUB, inputs, now=evening)
    assert sum(row["scenario_code"] == "E2" for row in rows) == 3
    assert len(engine.select_morning_brief_findings(uid, HUB, limit=8, now=evening)) == 3


def test_g2_shared_fingerprints_and_p0_budget(stored: Stored) -> None:
    _, repos, uid = stored
    engine = ProactiveEngine(repos.proactive_repo)

    def reserve(
        key: str, row: ProactiveFinding, now: int, kind: DeliveryKind = "intraday"
    ) -> str | None:
        return engine.reserve_delivery(
            uid, HUB, kind=kind, delivery_key=key, finding_ids=[row["finding_id"]], now=now
        )

    (original,) = engine.discover(uid, HUB, ScanInput(metrics=[metric()]), now=NOW)
    assert reserve("morning", original, NOW, "morning")
    assert reserve("same-weekly", original, NOW + 1, "weekly") is None
    critical = engine.discover(
        uid,
        HUB,
        ScanInput(
            metrics=[metric("orders", value=130), *(metric(str(i), value=130) for i in range(3))]
        ),
        now=NOW + 2,
    )
    assert all(row["priority"] == "P0" for row in critical)
    assert (
        engine.reserve_delivery(
            uid,
            HUB,
            kind="intraday",
            delivery_key="oversized",
            now=NOW + 2,
            finding_ids=[row["finding_id"] for row in critical],
        )
        is None
    )
    upgrade = next(row for row in critical if row["finding_id"] == original["finding_id"])
    assert reserve("upgrade", upgrade, NOW + 2)
    others = [row for row in critical if row != upgrade]
    assert reserve("p0-1", others[0], NOW + 2)
    assert reserve("p0-2", others[1], NOW + 2)
    assert reserve("p0-3", others[2], NOW + 2) is None
    next_week = NOW + 7 * 86400 + 2
    (updated,) = engine.discover(uid, HUB, ScanInput(metrics=[metric(value=125)]), now=next_week)
    assert reserve("new-week", updated, next_week, "weekly")


def test_p0_quota_counts_every_delivery_kind_and_releases_failed_reservations(
    stored: Stored,
) -> None:
    _, repos, uid = stored
    engine = ProactiveEngine(repos.proactive_repo)
    rows = engine.discover(
        uid, HUB, ScanInput(metrics=[metric(f"critical-{i}", value=130) for i in range(4)]), now=NOW
    )
    ids = [row["finding_id"] for row in rows]

    def reserve(kind: DeliveryKind, key: str, findings: list[str]) -> str | None:
        return engine.reserve_delivery(
            uid, HUB, kind=kind, delivery_key=key, finding_ids=findings, now=NOW
        )

    assert reserve("weekly", "four", ids) is None
    morning = reserve("morning", "morning", ids[:2])
    assert morning and repos.proactive_repo.settle_delivery(uid, HUB, morning, sent=True)
    tentative = reserve("weekly", "weekly", ids[2:3])
    assert tentative
    for kind in ("afternoon", "intraday", "weekly"):
        assert reserve(kind, f"over-{kind}", ids[3:]) is None
    assert repos.proactive_repo.settle_delivery(uid, HUB, tentative, sent=False)
    assert reserve("afternoon", "released-slot", ids[3:])
    assert reserve("intraday", "full-again", ids[2:3]) is None


@pytest.mark.parametrize(
    "action,expected_status",
    [
        ("proactive_expand", "expanded"),
        ("proactive_done", "done"),
        ("proactive_mute_category", "muted_category"),
        ("proactive_mute_source", "muted_source"),
        ("proactive_accept_source", "active"),
    ],
)
def test_card_actions_authorize_bind_and_repeat(
    stored: Stored, action: str, expected_status: str
) -> None:
    _, repos, uid = stored
    repo = repos.proactive_repo
    engine = ProactiveEngine(repo)
    engine.discover(uid, HUB, ScanInput(source_health_reports=[health(uid)]), now=NOW)
    e3 = next(
        row
        for row in engine.select_morning_brief_findings(uid, HUB, now=NOW)
        if row["scenario_code"] == "E3"
    )
    tokens = repo.issue_card_actions(uid, HUB, e3["finding_id"], "channel", expires_at=NOW + 10)
    other = repo.issue_card_actions(
        uid, HUB, e3["finding_id"], "channel", message_id="old", expires_at=NOW + 10
    )
    assert (
        engine.handle_card_action(tokens[action], uid, "message", "channel", now=NOW)["status"]
        == "invalid"
    )
    assert repo.bind_card_actions(uid, HUB, list(tokens.values()), "channel", "message")
    assert not repo.bind_card_actions(uid, HUB, list(tokens.values()), "channel", "changed")
    for actor, message, channel, now in [
        (uid + 1, "message", "channel", NOW),
        (uid, "old", "channel", NOW),
        (uid, "message", "other", NOW),
        (uid, "message", "channel", NOW + 10),
    ]:
        assert (
            engine.handle_card_action(tokens[action], actor, message, channel, now=now)["status"]
            == "invalid"
        )
    first = engine.handle_card_action(tokens[action], uid, "message", "channel", now=NOW)
    assert first["status"] == "applied" and first["finding"] is not None
    assert first["finding"]["status"] == expected_status
    replay = engine.handle_card_action(tokens[action], uid, "message", "channel", now=NOW + 1)
    assert replay["repeated"] and replay["finding"] is not None
    assert replay["finding"]["updated_at"] == NOW
    if action != "proactive_expand":
        assert (
            engine.handle_card_action(
                other["proactive_expand"], uid, "old", "channel", now=NOW + 1
            )["status"]
            == "stale"
        )
        assert all(
            row["scenario_code"] != "E3"
            for row in engine.select_morning_brief_findings(uid, HUB, now=NOW + 1)
        )


def test_old_rule_action_cannot_override_new_rule(stored: Stored) -> None:
    _, repos, uid = stored
    repo = repos.proactive_repo
    engine = ProactiveEngine(repo)
    (row,) = engine.discover(uid, HUB, ScanInput(metrics=[metric()]), now=NOW)
    token = repo.issue_card_actions(
        uid, HUB, row["finding_id"], "channel", message_id="old", expires_at=NOW + 300
    )["proactive_mute_source"]
    repo.set_rule(uid, HUB, "mute_source", "ops", False, now=NOW + 1)
    assert engine.handle_card_action(token, uid, "old", "channel", now=NOW + 2)["status"] == "stale"
    assert repo.get_rule_values(uid, HUB)[("mute_source", "ops")] is False
    assert repo.list_rules(uid, HUB) == []
    (rule,) = repo.list_rules(uid, HUB, active_only=False)
    assert not repo.restore_rule(uid + 1, HUB, rule["rule_id"])
    assert repo.restore_rule(uid, HUB, rule["rule_id"])
    (matching,) = repo.list_findings(uid, HUB, status="active")
    assert matching["finding_id"] == row["finding_id"] and isinstance(
        matching["evidence_meta"], dict
    )
    assert repo.list_findings(uid + 1, HUB) == []
    repo.set_rule(uid, HUB, "mute_category", "risk", True, now=NOW + 3)
    assert engine.select_morning_brief_findings(uid, HUB, now=NOW + 3) == []
    assert engine.discover(uid, HUB, ScanInput(metrics=[metric()]), now=NOW + 3) == []


def test_same_user_hubs_isolate_finding_rule_lists_and_card_feedback(stored: Stored) -> None:
    _, repos, uid = stored
    repo = repos.proactive_repo
    engine = ProactiveEngine(repo)
    other_hub = "owner-second-hub"
    repos.agent_repo.create(agent_id=other_hub, user_id=uid, name="第二总助手")
    inputs = ScanInput(metrics=[metric()])
    (first,) = engine.discover(uid, HUB, inputs, now=NOW)
    (second,) = engine.discover(uid, other_hub, inputs, now=NOW)
    assert first["fingerprint"] == second["fingerprint"]
    assert repo.list_findings(uid, HUB) == [first]
    assert repo.list_findings(uid, other_hub) == [second]
    token = repo.issue_card_actions(
        uid, other_hub, second["finding_id"], "channel", message_id="card", expires_at=NOW + 30
    )["proactive_mute_source"]
    assert (
        engine.handle_card_action(token, uid, "card", "channel", now=NOW + 1)["status"] == "applied"
    )
    assert repo.list_findings(uid, HUB, status="active") == [first]
    (muted,) = repo.list_findings(uid, other_hub, status="muted_source")
    assert muted["finding_id"] == second["finding_id"]
    assert repo.list_rules(uid, HUB, active_only=False) == []
    (rule,) = repo.list_rules(uid, other_hub)
    assert rule["target"] == "ops" and rule["hub_agent_id"] == other_hub
