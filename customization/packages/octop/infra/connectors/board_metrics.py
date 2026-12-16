"""Member-only board reads through fixed, read-only enterprise MCP adapters."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from octop.i18n import tr
from octop.infra.agents.security.policy_store import SecuritySettingsStore, tool_execution_may_pause
from octop.infra.connectors.enterprise_catalog import entry_fingerprint
from octop.infra.connectors.enterprise_mcp_sync import EnterpriseMcpSync
from octop.infra.connectors.overview_data import OverviewSource, collect_source
from octop.infra.connectors.team_overview import open_mcp
from octop.infra.errors import ErrorCode, OctopError

logger = logging.getLogger(__name__)
BoardSource = Literal["aftersales", "production", "negative_profit"]
_ENTRIES: dict[BoardSource, str] = {
    "aftersales": "aftersales-quality",
    "production": "production-dashboard",
    "negative_profit": "negative-profit",
}
METRIC_SOURCES: dict[str, BoardSource] = {
    "b_rate": "aftersales",
    "c_rate": "aftersales",
    "b_sales": "aftersales",
    "c_sales": "aftersales",
    "b_returns": "aftersales",
    "c_returns": "aftersales",
    "pass_rate": "production",
    "repair_count": "production",
    "repair_rate": "production",
    "internal_time": "production",
    "total_time": "production",
    "negative_count": "negative_profit",
    "total_profit": "negative_profit",
    "avg_profit": "negative_profit",
}
_SOURCE_TIMEOUT = 55


class BoardMetric(BaseModel):
    id: str
    value: float | None = Field(description="Current value in the displayed unit, null if missing.")
    previous: float | None = Field(description="Value for the explicit comparison period.")
    unit: str


class SourceMetrics(BaseModel):
    source: BoardSource
    status: Literal["available", "partial", "unavailable"]
    period: str = Field(default="", description="Actual dates covered, not the refresh date.")
    comparison: str = ""
    fetched_at: datetime | None = None
    warnings: list[str] = Field(default_factory=list)
    metrics: list[BoardMetric] = Field(default_factory=list)


class BoardMetrics(BaseModel):
    sources: list[SourceMetrics]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _dates(bounds: list[str]) -> str:
    first, last = bounds
    return f"{date.fromisoformat(first)} – {date.fromisoformat(last)}"


def _aftersales(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # The MCP already returns percentages in percentage points.
    return {
        row["metric"]: row.get("value")
        for row in rows
        if row.get("state") == "available" and row.get("metric")
    }


def _project(
    kind: BoardSource, data: dict[str, Any], fetched_at: datetime, locale: str
) -> SourceMetrics:
    period, values = data["period"], data["metrics"]
    metrics: list[BoardMetric] = []
    warnings: list[str] = []

    def add(key: str, value: Any, previous: Any, unit: str) -> None:
        metrics.append(
            BoardMetric(id=key, value=_number(value), previous=_number(previous), unit=unit)
        )

    if kind == "aftersales":
        current = [period["dateStart"], period["dateEnd"]]
        previous = period["comparison"]
        groups = {group["endType"]: group for group in values}
        for end in ("b", "c"):
            group = groups.get(end, {})
            observed = _aftersales(group.get("metrics", []))
            baseline = _aftersales(group.get("comparisonMetrics", []))
            for field, suffix, unit in (
                ("qualityReturnRate", "rate", "%"),
                ("sales", "sales", "台"),
                ("qualityReturns", "returns", "台"),
            ):
                add(f"{end}_{suffix}", observed.get(field), baseline.get(field), unit)
        if (
            period.get("periodComplete") is False
            or period.get("dataCompleteness") == "unverified"
            or data.get("warnings")
        ):
            warnings.append(tr("boards.incomplete", locale))
    else:
        current, previous = period["current"], period["previous"]
        if kind == "production":
            for label, key in (
                ("整体通过率", "pass_rate"),
                ("维修完成量", "repair_count"),
                ("维修成功率", "repair_rate"),
                ("内部时效平均值", "internal_time"),
                ("整体时效平均值", "total_time"),
            ):
                item = values.get(label, {})
                add(key, item.get("current"), item.get("previous"), item.get("unit") or "")
        else:
            for field, key, unit in (
                ("negativeProfitCount", "negative_count", "单"),
                ("totalProfit", "total_profit", "元"),
                ("avgProfit", "avg_profit", "元"),
            ):
                add(key, values["current"].get(field), values["previous"].get(field), unit)
    if not any(m.value is not None for m in metrics):
        return _failure(kind, "source_error", locale)
    if any(m.value is None or m.previous is None for m in metrics):
        warnings.append(tr("boards.missing", locale))
    return SourceMetrics(
        source=kind,
        status="partial" if warnings else "available",
        period=_dates(current),
        comparison=_dates(previous),
        fetched_at=fetched_at,
        warnings=warnings,
        metrics=metrics,
    )


def _failure(kind: BoardSource, key: str, locale: str) -> SourceMetrics:
    return SourceMetrics(
        source=kind, status="unavailable", warnings=[tr("teams.overview." + key, locale)]
    )


async def read_board_metrics(
    sync: EnterpriseMcpSync, user_id: int, sources: list[BoardSource], locale: str
) -> BoardMetrics:
    """Keep one authenticated binding per source. Never persist responses or call a model."""
    policy = SecuritySettingsStore(settings_repo=sync.services.settings_repo)
    if tool_execution_may_pause(await asyncio.to_thread(policy.load)):
        return BoardMetrics(sources=[_failure(k, "approval_required", locale) for k in sources])

    now = datetime.now(ZoneInfo(sync.services.config.default_timezone))
    store = sync.store
    bindings: dict[BoardSource, tuple[str, str]] = {}

    def verify(kind: BoardSource) -> None:
        name, fingerprint = bindings[kind]
        user = sync.services.user_repo.get(user_id)
        active = store.callable_entry(user_id, name, fingerprint)
        desired = store.desired_entry(user_id, _ENTRIES[kind])
        if (
            not user
            or user.disabled
            or not active
            or entry_fingerprint(active) != entry_fingerprint(desired)
        ):
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)

    def bind(kind: BoardSource) -> tuple[str, str, dict[str, Any]]:
        name = store.server_name(_ENTRIES[kind], user_id=user_id)
        spec = store.harness_configs(user_id).get(name)
        if not spec or not (fingerprint := store.binding_for_spec(user_id, name, spec)):
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        return name, fingerprint, spec

    async def one(kind: BoardSource) -> SourceMetrics:
        try:
            async with asyncio.timeout(_SOURCE_TIMEOUT):
                name, fingerprint, spec = await asyncio.to_thread(bind, kind)
                bindings[kind] = name, fingerprint

                async def authorize() -> None:
                    await sync.check_call(user_id, name, fingerprint)
                    await asyncio.to_thread(verify, kind)

                await authorize()
                async with open_mcp(spec) as call:

                    async def checked(tool: str, args: dict[str, Any]) -> Any:
                        await authorize()
                        return await call(tool, args)

                    data = await collect_source(
                        OverviewSource(agent_id=_ENTRIES[kind], kind=kind), checked, now, locale
                    )
                await authorize()
                return _project(kind, data, datetime.now(now.tzinfo), locale)
        except TimeoutError:
            return _failure(kind, "timeout", locale)
        except OctopError:
            return _failure(kind, "access_unavailable", locale)
        except Exception as exc:
            logger.warning("Board read failed for %s (%s)", kind, type(exc).__name__)
            return _failure(kind, "source_error", locale)

    results = await asyncio.gather(*(one(k) for k in sources))
    # A slower read can refresh the entire catalogue and invalidate an earlier result.
    for i, result in enumerate(results):
        if result.status != "unavailable":
            try:
                await asyncio.to_thread(verify, result.source)
            except OctopError:
                results[i] = _failure(result.source, "access_unavailable", locale)
    return BoardMetrics(sources=results)
