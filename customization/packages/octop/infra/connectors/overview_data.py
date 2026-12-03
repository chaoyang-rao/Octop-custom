"""Bounded read plans and compact projections for existing business MCPs.

No credentials, model calls, business writes, or cross-source totals live here.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from octop.i18n import tr

OverviewKind = Literal[
    "production",
    "supplier",
    "aftersales",
    "inspection",
    "demands",
    "negative_profit",
    "projects",
    "usage",
]
Call = Callable[[str, dict[str, Any]], Awaitable[Any]]
_MAX_RESULT_CHARS = 1_000_000
_OVERVIEW_TOOL_CHARS = 7800


def overview_tool_json(payload: dict[str, Any], locale: str) -> str:
    """Keep complete JSON below the runtime's 8,000-character tool limit."""

    def encode() -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    encoded = encode()
    if payload.get("mode") != "realtime_team_overview":
        return encoded
    while len(encoded) > _OVERVIEW_TOOL_CHARS:
        available = [s for s in payload["sources"] if s.get("status") == "available"]
        if not available:
            raise ValueError("Overview envelope exceeds its bounded source profile")
        largest = max(available, key=lambda s: len(json.dumps(s, ensure_ascii=False)))
        replacement = {
            "agent_id": largest["agent_id"],
            "source": largest["source"],
            "status": "unavailable",
            "metrics": {},
            "warnings": [tr("teams.overview.output_limit", locale)],
        }
        payload["sources"][payload["sources"].index(largest)] = replacement
        payload["status"] = "partial"
        encoded = encode()
    return encoded


class OverviewSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent_id: str = Field(min_length=1, max_length=100)
    kind: OverviewKind
    subject: str = Field(default="", max_length=100)

    @model_validator(mode="after")
    def require_report_subject(self) -> OverviewSource:
        if self.kind == "projects" and not self.subject.strip():
            raise ValueError("A project-report subject must be configured explicitly")
        return self


class OverviewProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = False
    sources: list[OverviewSource] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_members(self) -> OverviewProfile:
        if len({source.agent_id for source in self.sources}) != len(self.sources):
            raise ValueError("Overview members must be unique")
        return self


def unwrap_result(value: Any) -> Any:
    """Accept standard structured MCP results and legacy JSON text wrappers."""
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    if not isinstance(value, dict) or value.get("isError"):
        raise ValueError("MCP query failed")
    result = value.get("structuredContent")
    if result is None:
        texts = [
            block.get("text", "")
            for block in value.get("content", [])
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        if len(texts) != 1 or len(texts[0]) > _MAX_RESULT_CHARS:
            raise ValueError("No bounded JSON result")
        result = json.loads(texts[0])
    for _ in range(4):
        if (
            isinstance(result, dict)
            and set(result) == {"result"}
            and isinstance(result["result"], str)
        ):
            if len(result["result"]) > _MAX_RESULT_CHARS:
                raise ValueError("Result too large")
            result = json.loads(result["result"])
        else:
            break
    if len(json.dumps(result, ensure_ascii=False)) > _MAX_RESULT_CHARS:
        raise ValueError("Result too large")
    if isinstance(result, dict):
        if result.get("ok") is False or result.get("status") in {"error", "unavailable"}:
            raise ValueError("Source returned unavailable data")
        if result.get("code") not in (None, 0, 200, "0", "200"):
            raise ValueError("Source query failed")
    return result


def complete_week(today: date) -> tuple[date, date]:
    end = today - timedelta(days=today.weekday() + 1)
    return end - timedelta(days=6), end


def previous_month(today: date) -> date:
    return today.replace(day=1) - timedelta(days=1)


async def collect_source(
    source: OverviewSource, call: Call, now: datetime, locale: str
) -> dict[str, Any]:
    """Run only this adapter's fixed read tools, then discard irrelevant fields."""
    start, end = complete_week(now.date())
    previous_start, previous_end = start - timedelta(days=7), end - timedelta(days=7)
    periods = [("current", start, end), ("previous", previous_start, previous_end)]
    result: dict[str, Any] = {"metrics": {}, "warnings": []}

    async def read(name: str, arguments: dict[str, Any]) -> Any:
        return unwrap_result(await call(name, arguments))

    def warn(key: str) -> None:
        result["warnings"].append(tr("teams.overview." + key, locale))

    if source.kind in {"production", "supplier", "negative_profit"}:
        result["period"] = {
            "current": [start.isoformat(), end.isoformat()],
            "previous": [previous_start.isoformat(), previous_end.isoformat()],
        }
    if source.kind == "production":
        wanted = {"整体通过率", "维修完成量", "维修成功率", "内部时效平均值", "整体时效平均值"}
        metrics: dict[str, Any] = {}
        for chart in ("overall", "repair", "timeliness"):
            for label, first, last in periods:
                data = await read(
                    "get_overview_kpi",
                    {
                        "chart_type": chart,
                        "start_date": first.isoformat(),
                        "end_date": last.isoformat(),
                        "date_type": "日",
                    },
                )
                for card in data["data"]["cards"]:
                    if card["label"] in wanted:
                        metrics.setdefault(card["label"], {"unit": card.get("unit")})[label] = card[
                            "value"
                        ]
        result["metrics"] = metrics
        warn("explicit_comparison")
    elif source.kind == "supplier":
        for label, first, last in periods:
            data = await read(
                "query_metrics", {"startDate": first.isoformat(), "endDate": last.isoformat()}
            )
            result["metrics"][label] = {
                key: data.get(key) for key in ("total", "successCount", "successRate")
            }
        missing_snapshot = False
        for label, _, last in periods:
            snapshot_date = last.isoformat()
            metrics = result["metrics"][label]
            metrics["backlogSnapshotDate"] = snapshot_date
            # SPMS adds the daily backlog across a range. Only a single date
            # represents the amount outstanding at the comparison cutoff.
            try:
                snapshot = await read(
                    "query_metrics", {"startDate": snapshot_date, "endDate": snapshot_date}
                )
            except ValueError:
                snapshot = {}
            if not isinstance(snapshot, dict) or snapshot.get("comboCount") == 0:
                snapshot = {}
            reported_dates = re.findall(r"\d{4}-\d{2}-\d{2}", str(snapshot.get("dateRange", "")))
            if any(day != snapshot_date for day in reported_dates):
                snapshot = {}
            for key in ("backlogCount", "backlogTimeoutCount"):
                value = snapshot.get(key)
                metrics[key] = value if type(value) is int and value >= 0 else None
                missing_snapshot |= metrics[key] is None
        warn("supplier_snapshot")
        if missing_snapshot:
            warn("supplier_snapshot_missing")
        warn("source_scope")
    elif source.kind == "aftersales":
        resolved = await read(
            "resolve_business_date",
            {
                "expression": "最近一周",
                "endType": "both",
                "period": "week",
            },
        )
        period = resolved["data"]
        first, last = date.fromisoformat(period["dateStart"]), date.fromisoformat(period["dateEnd"])
        if first > last or (last - first).days > 6:
            raise ValueError("Unsupported business-week range")
        result["period"] = dict(period)
        result["period"]["comparison"] = [
            (first - timedelta(days=7)).isoformat(),
            (last - timedelta(days=7)).isoformat(),
        ]
        data = await read(
            "get_metric_overview",
            {
                "endType": "both",
                "dateStart": first.isoformat(),
                "dateEnd": last.isoformat(),
                "metrics": ["sales", "qualityReturns", "qualityReturnRate"],
                "comparison": {
                    "dateStart": (first - timedelta(days=7)).isoformat(),
                    "dateEnd": (last - timedelta(days=7)).isoformat(),
                },
            },
        )
        result["metrics"] = [
            {
                "endType": group["metrics"][0]["endType"],
                **{
                    field: [
                        {
                            key: value
                            for key, value in metric.items()
                            if key not in {"precision", "endType"} and (key != "reason" or value)
                        }
                        for metric in group.get(field, [])
                    ]
                    for field in ("metrics", "comparisonMetrics")
                },
            }
            for group in data["data"]["groups"]
            if group.get("metrics") and group["metrics"][0].get("endType") in {"b", "c"}
        ]
        definitions = {
            metric.get("definitionId")
            for group in result["metrics"]
            for metric in group["metrics"]
            if metric.get("definitionId")
        }
        result["metricDefinitions"] = [
            {
                key: definition[key]
                for key in (
                    "definitionId",
                    "label",
                    "timeSemantics",
                    "countingBasis",
                    "dateFieldMeaning",
                    "scopeLimitations",
                )
                if key in definition
            }
            for definition in data.get("meta", {}).get("metricDefinitions", [])
            if definition.get("definitionId") in definitions
        ]
        result["warnings"].extend(w["message"] for w in data.get("meta", {}).get("warnings", []))
    elif source.kind == "inspection":
        data = await read("dj_overview", {})
        result["period"] = {"kind": "current_snapshot", "date": now.date().isoformat()}
        result["metrics"] = {
            key: data.get(key)
            for key in (
                "设备总数",
                "今日点检记录数",
                "点检已到期计划数",
                "保养已到期计划数",
                "设备状态分布",
            )
        }
        warn("snapshot_only")
    elif source.kind == "demands":
        records = await read("list_demands", {"kind": "demand"})
        if not isinstance(records, list):
            raise ValueError("Expected visible demand records")
        result["period"] = {"kind": "returned_visible_records", "date": now.date().isoformat()}
        result["metrics"] = {
            "returnedRecords": len(records),
            "statusCounts": dict(Counter(str(row.get("status", "unknown")) for row in records)),
        }
        warn("visible_list")
    elif source.kind == "negative_profit":
        for label, first, last in periods:
            data = await read(
                "get_overview_summary",
                {
                    "category": "both",
                    "startDate": first.isoformat(),
                    "endDate": last.isoformat(),
                },
            )
            result["metrics"][label] = {
                key: data["data"].get(key)
                for key in (
                    "negativeProfitCount",
                    "totalProfit",
                    "avgProfit",
                    "latestDate",
                )
            }
        warn("source_scope")
    elif source.kind == "projects":
        year, week, _ = end.isocalendar()
        data = await read(
            "get_report",
            {
                "type": "week",
                "period": f"{year}年第{week}周",
                "memberLabel": source.subject,
                "detail": False,
            },
        )
        if data.get("total") != 1 or len(data.get("items", [])) != 1:
            raise ValueError("No unique team report")
        item = data["items"][0]
        if item.get("memberLabel") != source.subject:
            raise ValueError("Report subject changed")
        total = next(row for row in item["categoryStats"] if row["key"] == "__all")
        result["period"] = {
            "kind": "archived_team_report",
            "start": item["startDate"],
            "end": item["endDate"],
            "subject": source.subject,
        }
        result["metrics"] = {
            "totalProjects": total["overall"]["total"],
            "active": total["overall"]["active"],
            "paused": total["overall"]["paused"],
            "completedLifetime": total["overall"]["completed"],
            "completedInPeriod": total["dynamic"]["completed"],
        }
        warn("archive_scope")
    elif source.kind == "usage":
        current = await read("ledger_reports_page", {})
        current_text = str(current.get("text", "")).replace("\\n", "\n")
        selected = re.search(r"(20\d{2}-\d{2}) 用量总览", current_text)
        if selected is None:
            raise ValueError("Source default report month unavailable")
        month = selected[1]
        previous = previous_month(date.fromisoformat(month + "-01")).strftime("%Y-%m")
        result["period"] = {
            "current": month,
            "previous": previous,
            "kind": "platform_monthly_report",
            "currentCalendarPeriodComplete": month < now.strftime("%Y-%m"),
        }
        for label, period in (("current", month), ("previous", previous)):
            data = (
                current
                if label == "current"
                else await read("ledger_reports_page", {"query": {"period": period}})
            )
            if data.get("http_status") != 200:
                raise ValueError("Monthly report unavailable")
            text = str(data.get("text", "")).replace("\\n", "\n")
            if f"{period} 用量总览" not in text:
                raise ValueError("Requested report month was not applied")
            amount = re.search(r"¥([\d,.]+)\s*消费金额([\d,]+)\s*点数", text)
            accounts = re.search(r"统计账号\s+(\d+)", text)
            active = re.search(r"有用量账号\s+(\d+)\s*个", text)
            snapshot = re.search(r"月报用量快照更新于\s*([^（\n]+)", text)
            if not (amount and accounts and active):
                raise ValueError("Monthly report fields changed")
            result["metrics"][label] = {
                "consumptionEquivalentCny": amount[1],
                "points": amount[2],
                "accounts": int(accounts[1]),
                "activeAccounts": int(active[1]),
                "snapshotAt": snapshot[1].strip() if snapshot else None,
            }
        warn("usage_scope")
        if not result["period"]["currentCalendarPeriodComplete"]:
            warn("month_incomplete")
    if not result["metrics"]:
        raise ValueError("No overview metrics")
    return result
