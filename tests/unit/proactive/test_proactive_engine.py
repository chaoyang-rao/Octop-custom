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
    uid: int, action: str = "ready_for_onboarding", *, agent: str = HUB
) -> dict[str, object]:
    return {
        "source": {
            "source_id": "new-mcp",
            "display_name": "运营 MCP",
            "user_id": uid,
            "visible_agent_ids": [agent],
            "schema_fingerprint": "schema-1",
            "trust_state": "trusted_readonly",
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
    assert repo.list_rules(uid) == []
    (rule,) = repo.list_rules(uid, active_only=False)
    assert not repo.restore_rule(uid + 1, rule["rule_id"])
    assert repo.restore_rule(uid, rule["rule_id"])
    (matching,) = repo.list_findings(uid, status="active")
    assert matching["finding_id"] == row["finding_id"] and isinstance(
        matching["evidence_meta"], dict
    )
    assert repo.list_findings(uid + 1) == []
    repo.set_rule(uid, HUB, "mute_category", "risk", True, now=NOW + 3)
    assert engine.select_morning_brief_findings(uid, HUB, now=NOW + 3) == []
    assert engine.discover(uid, HUB, ScanInput(metrics=[metric()]), now=NOW + 3) == []
