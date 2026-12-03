"""Synthetic source contracts; no production records or model calls."""

from datetime import date, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from octop.infra.connectors.overview_data import (
    OverviewProfile,
    OverviewSource,
    collect_source,
    complete_week,
    previous_month,
    unwrap_result,
)

NOW = datetime(2026, 11, 30, 9, tzinfo=ZoneInfo("Asia/Shanghai"))


def reply(value):
    return {"structuredContent": value, "isError": False}


def test_profile_cannot_supply_credentials_urls_or_arbitrary_tools():
    for extra in [
        {"url": "https://other.example"},
        {"tool": "delete"},
        {"headers": {"Authorization": "secret"}},
    ]:
        with pytest.raises(ValidationError):
            OverviewSource.model_validate({"agent_id": "a", "kind": "inspection", **extra})
    with pytest.raises(ValidationError):
        OverviewProfile.model_validate(
            {
                "enabled": True,
                "sources": [
                    {"agent_id": "a", "kind": "inspection"},
                    {"agent_id": "a", "kind": "demands"},
                ],
            }
        )
    with pytest.raises(ValidationError):
        OverviewSource(agent_id="a", kind="projects")


def test_complete_week_and_month_cross_year_boundaries():
    assert complete_week(date(2027, 1, 4)) == (date(2026, 12, 28), date(2027, 1, 3))
    assert previous_month(date(2027, 1, 1)).strftime("%Y-%m") == "2026-12"


@pytest.mark.parametrize(
    "value",
    [
        {"isError": True},
        {"content": [{"type": "text", "text": "not JSON"}]},
        {"structuredContent": {"ok": False}},
        {"structuredContent": {"code": 500}},
    ],
)
def test_failed_or_malformed_results_are_not_empty_success(value):
    with pytest.raises(ValueError):
        unwrap_result(value)


async def test_production_uses_explicit_period_values_not_ambiguous_card_trends():
    calls = []

    async def call(name, args):
        calls.append((name, args))
        return reply(
            {
                "code": 0,
                "data": {
                    "cards": [
                        {
                            "label": "整体通过率",
                            "value": 20 if args["start_date"] == "2026-11-23" else 10,
                            "unit": "%",
                            "trend": {"value": 999},
                        }
                    ]
                },
            }
        )

    result = await collect_source(OverviewSource(agent_id="a", kind="production"), call, NOW, "en")
    assert len(calls) == 6 and {c[0] for c in calls} == {"get_overview_kpi"}
    assert result["metrics"]["整体通过率"] == {"unit": "%", "current": 20, "previous": 10}
    assert "999" not in str(result)


async def test_supplier_uses_single_day_backlog_for_each_week_end():
    dates = ("2026-11-29", "2026-11-22")

    async def call(name, args):
        assert name == "query_metrics"
        first, last = args["startDate"], args["endDate"]
        if first != last:
            return reply({"total": 120, "backlogCount": 999, "backlogTimeoutCount": 999})
        return reply(
            {
                "dateRange": f"{last} 至 {last}",
                "comboCount": 3,
                "backlogCount": 12 if last == dates[0] else 19,
                "backlogTimeoutCount": 0 if last == dates[0] else 4,
            }
        )

    query = AsyncMock(side_effect=call)
    result = await collect_source(OverviewSource(agent_id="a", kind="supplier"), query, NOW, "zh")
    assert [entry.args[1] for entry in query.await_args_list] == [
        {"startDate": "2026-11-23", "endDate": dates[0]},
        {"startDate": "2026-11-16", "endDate": dates[1]},
        {"startDate": dates[0], "endDate": dates[0]},
        {"startDate": dates[1], "endDate": dates[1]},
    ]
    current = result["metrics"]["current"]
    previous = result["metrics"]["previous"]
    assert (current["total"], current["backlogCount"], current["backlogTimeoutCount"]) == (
        120,
        12,
        0,
    )
    assert (previous["backlogCount"], previous["backlogTimeoutCount"]) == (19, 4)
    assert (current["backlogSnapshotDate"], previous["backlogSnapshotDate"]) == dates


@pytest.mark.parametrize(
    "missing",
    [
        {"isError": True},
        reply({"comboCount": 0, "backlogCount": 0, "backlogTimeoutCount": 0}),
        reply({"dateRange": "2026-11-28 至 2026-11-28", "backlogCount": 90}),
    ],
)
async def test_supplier_does_not_substitute_weekly_totals_for_missing_backlog(missing):
    query = AsyncMock(
        side_effect=[
            reply({"total": 25, "backlogCount": 100, "backlogTimeoutCount": 35}),
            reply({"total": 40}),
            missing,
            reply({"backlogCount": 10, "backlogTimeoutCount": 3}),
        ]
    )
    result = await collect_source(OverviewSource(agent_id="a", kind="supplier"), query, NOW, "zh")
    current = result["metrics"]["current"]
    assert current["total"] == 25
    assert current["backlogCount"] is None
    assert current["backlogTimeoutCount"] is None
    assert result["metrics"]["previous"]["backlogCount"] == 10
    assert any("部分期末积压数据未取得" in message for message in result["warnings"])


async def test_aftersales_uses_source_business_dates_and_equal_observed_comparison():
    captured = []

    async def call(name, args):
        captured.append((name, args))
        if name == "resolve_business_date":
            return reply(
                {
                    "status": "ok",
                    "data": {
                        "dateStart": "2026-11-27",
                        "dateEnd": "2026-11-29",
                        "periodComplete": False,
                        "dataCompleteness": "unverified",
                    },
                }
            )
        return reply(
            {
                "status": "partial",
                "data": {
                    "groups": [
                        {"metrics": [{"endType": "b", "value": None, "state": "unavailable"}]},
                        {"metrics": [{"endType": "c", "value": 0, "state": "available"}]},
                        {"metrics": [{"endType": "both", "value": 999}]},
                    ]
                },
                "meta": {"warnings": [{"message": "Completeness unverified"}]},
            }
        )

    result = await collect_source(OverviewSource(agent_id="a", kind="aftersales"), call, NOW, "en")
    assert captured[1][1]["comparison"] == {"dateStart": "2026-11-20", "dateEnd": "2026-11-22"}
    assert result["period"]["periodComplete"] is False
    assert result["metrics"][0]["metrics"][0]["value"] is None
    assert result["metrics"][1]["metrics"][0]["value"] == 0
    assert len(result["metrics"]) == 2


async def test_demand_list_counts_are_scoped_and_details_are_discarded():
    call = AsyncMock(
        return_value=reply(
            [
                {"status": "launch", "title": "private description", "proposer": "private person"},
                {"status": "pool", "description": "private content"},
            ]
        )
    )
    result = await collect_source(OverviewSource(agent_id="a", kind="demands"), call, NOW, "en")
    call.assert_awaited_once_with("list_demands", {"kind": "demand"})
    assert result["metrics"] == {"returnedRecords": 2, "statusCounts": {"launch": 1, "pool": 1}}
    assert "private" not in str(result)
    assert result["warnings"]


async def test_project_subject_must_match_instead_of_broadening_to_other_reports():
    call = AsyncMock(return_value=reply({"total": 1, "items": [{"memberLabel": "Other team"}]}))
    with pytest.raises(ValueError, match="subject"):
        await collect_source(
            OverviewSource(agent_id="a", kind="projects", subject="Demo team"), call, NOW, "en"
        )


async def test_usage_report_must_honor_month_and_never_exposes_people_rows():
    async def call(name, args):
        month = args.get("query", {}).get("period", "2026-11")
        return reply(
            {
                "ok": True,
                "http_status": 200,
                "text": f"{month} 用量总览\n¥10.00 消费金额500 点数\n统计账号 3\n有用量账号\n2 个\n月报用量快照更新于 {month}-28 02:00:00（上海时间）\nprivate people and keys",
            }
        )

    result = await collect_source(OverviewSource(agent_id="a", kind="usage"), call, NOW, "en")
    assert result["period"]["previous"] == "2026-10"
    assert result["metrics"]["current"]["points"] == "500"
    assert "private people" not in str(result)
    december = await collect_source(
        OverviewSource(agent_id="a", kind="usage"), call, NOW.replace(month=12, day=1), "en"
    )
    assert december["period"]["current"] == "2026-11"
    assert december["period"]["currentCalendarPeriodComplete"] is True

    async def wrong_month(name, args):
        return await call(name, {})

    with pytest.raises(ValueError, match="month"):
        await collect_source(OverviewSource(agent_id="a", kind="usage"), wrong_month, NOW, "en")


async def test_oversized_result_is_explicitly_rejected():
    with pytest.raises(ValueError, match="large"):
        unwrap_result(reply({"records": "x" * 1_000_001}))
