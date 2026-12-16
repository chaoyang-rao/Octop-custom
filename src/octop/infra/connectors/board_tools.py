"""Discover and execute read-only dashboard queries on an authenticated member's MCPs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import Tool

from octop.infra.agents.security.policy_store import SecuritySettingsStore, tool_execution_may_pause
from octop.infra.connectors.accounts.actor import current_vault_actor
from octop.infra.connectors.enterprise_catalog import entry_fingerprint
from octop.infra.connectors.enterprise_mcp_sync import EnterpriseMcpSync
from octop.infra.connectors.overview_data import unwrap_result
from octop.infra.errors import ErrorCode, OctopError

# Older enterprise bridges do not publish MCP annotations. Only their reviewed
# business reads get this exception, never a global prefix such as "get_*".
_LEGACY = {
    "dianjian": "dj_overview dj_list_assets dj_get_asset dj_get_inspections dj_get_inspect_plan "
    "dj_list_due_inspections dj_get_maint_plans dj_get_maint_logs dj_get_tickets dj_get_stats",
    "production-dashboard": "get_overview_kpi get_monitor_analysis get_pending_summary "
    "get_pending_trend get_filter_options get_bigscreen_data get_specialty_analysis",
    "negative-profit": "get_overview_summary get_trend_chart get_attribution_chart "
    "get_attribution_trend get_cross_chart get_cost_detail get_turnover_detail "
    "get_grade_decline_detail get_disassembly_detail get_brand_options get_warehouse_options "
    "get_channel_options get_source_options get_repair_items query_negative_orders "
    "get_filter_distinct_values",
    "promanage": "list_projects get_project get_project_stats list_overdue_projects "
    "list_reports get_report list_issue_logs",
    "demand-system": "list_demands get_demand get_weekly_progress get_weekly_progress_detail "
    "list_platform_versions get_stage_plans list_develop_functions",
    "spms": "query_metrics query_daily_data query_suppliers query_daily_reports "
    "query_timeout_records query_trend query_ranking query_comparison query_target_comparison "
    "query_supplier_profile query_prediction",
    "weekly-dashboard": "transfer_meta transfer_plan weekly_report_weeks weekly_report "
    "battery_split metric_split price_policy metric_trend history_trend history_sku "
    "purchase_trend review_monthly slow_moving lead_time_window rectifications rect_tasks "
    "metric_notes metric_notes_history rect_topics",
    "shuchao": "table.search table.describe table.query",
}

_UNSAFE_TOOL = re.compile(
    r"(?:^|[_.-])(?:admin|write|create|add|edit|update|insert|upsert|delete|remove|drop|"
    r"upload|send|publish|post|submit|run|exec\w*|eval|shell|sql|http|fetch|url|proxy|export|csv|"
    r"password|secret|keys?|token|login|auth|credential\w*)(?:$|[_.-])",
    re.I,
)
_UNSAFE_KEY = re.compile(
    r"sql|url|uri$|script$|command|exec|password|secret|authorization|cookie|headers?|"
    r"(?:api|access|private)key|token$|credential|impersonat|^behalf|^asuser|^actor|"
    r"^(?:code|shell|python|javascript|eval|function|tool|toolname|path|file|refresh|key|role|"
    r"user|userid|uid|tenantid|accountid|memberid|ownerid|agentid|subject|auth|session|"
    r"sessionid|endpoint|host|server|serverid)$"
)
_UNSAFE_TEXT = re.compile(
    r"://|\b(?:javascript|file|data):|\b(?:select\b.+?\bfrom|insert\s+into|update\s+\S+\s+set|"
    r"delete\s+from|drop\s+table|union\s+select)\b|\bbearer\s+\S+|[\x00-\x08]",
    re.I | re.S,
)


@dataclass(frozen=True)
class BoardTool:
    name: str
    description: str
    schema: dict[str, Any]
    fingerprint: str = ""


def _unsafe_key(name: str) -> bool:
    return bool(_UNSAFE_KEY.search(re.sub(r"[^a-z0-9]", "", name.lower())))


def _clean(text: str) -> str:
    return re.sub(
        r"\S+://\S+|(?:bearer|token|password|secret)[:=\s]+\S+", "", text, flags=re.I
    ).strip()


def _safe_schema(value: Any) -> Any:
    if isinstance(value, list):
        return [_safe_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key in {"$ref", "$dynamicRef", "$recursiveRef"} and not str(item).startswith("#/"):
            raise ValueError("Non-local schema reference")
        if key in {"$id", "$schema", "examples", "example"}:
            continue
        if key == "properties":
            item = {k: v for k, v in item.items() if not _unsafe_key(k)}
        if key == "description" and isinstance(item, str):
            item = _clean(item)
        result[key] = _safe_schema(item)
    return result


def _read_tool(entry_id: str, source: str, tool: Tool) -> BoardTool | None:
    flags = tool.annotations
    read_only = flags.readOnlyHint if flags else None
    name = tool.name
    if (
        read_only is False
        or (flags and flags.destructiveHint)
        or (read_only is not True and name not in _LEGACY.get(entry_id, "").split())
        or not re.fullmatch(r"[\w.-]{1,128}", name)
        or _UNSAFE_TOOL.search(re.sub(r"([a-z])([A-Z])", r"\1_\2", name))
        or (
            entry_id == "quota-workbench"
            and name
            not in {
                "ledger_usage_summary",
                "ledger_usage_people",
                "ledger_usage_online",
                "ledger_api_report_activity",
                "ledger_api_report_engagement",
                "ledger_api_usage",
                "ledger_api_personal_activity",
            }
        )
    ):
        return None
    try:
        schema = _safe_schema(tool.inputSchema)
        if schema.get("type") != "object" or any(
            _unsafe_key(k) for k in schema.get("required", [])
        ):
            return None
        # MCP permits extra properties by default. Never forward invented arguments.
        schema["additionalProperties"] = False
        Draft202012Validator.check_schema(schema)
    except Exception:
        return None
    description = _clean(tool.description or "")
    digest = hashlib.sha256(
        json.dumps([source, name, description, schema], sort_keys=True).encode()
    )
    return BoardTool(name, description, schema, digest.hexdigest())


def _validate_args(schema: dict[str, Any], args: dict[str, Any]) -> None:
    def check(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if _unsafe_key(key) or (key == "query" and isinstance(item, str)):
                    raise ValueError("Unsupported board argument")
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif isinstance(value, str) and _UNSAFE_TEXT.search(value):
            raise ValueError("Unsupported board value")

    if len(json.dumps(args, allow_nan=False)) > 32_768:
        raise ValueError("Board arguments too large")
    check(args)
    if not Draft202012Validator(schema).is_valid(args):
        raise ValueError("Invalid board arguments")


@asynccontextmanager
async def _open_session(spec: dict[str, Any]) -> AsyncIterator[ClientSession]:
    # Avoid exposing HTTP headers and nested transport exceptions to callers.
    failure = None
    try:
        async with (
            streamablehttp_client(
                spec["url"], headers=spec["headers"], timeout=15, sse_read_timeout=30
            ) as (r, w, _),
            ClientSession(r, w) as session,
        ):
            await session.initialize()
            try:
                yield session
            except (OctopError, ValueError) as exc:
                failure = exc
    except TimeoutError:
        raise
    except Exception:
        raise RuntimeError("MCP unavailable") from None
    if failure is not None:
        raise failure


def _denied() -> OctopError:
    return OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)


class BoardTools:
    """One per request. Never keep client sessions or business results between turns."""

    def __init__(self, sync: EnterpriseMcpSync, user_id: int) -> None:
        self.sync = sync
        self.uid = user_id
        self.store = sync.store
        self.policy = SecuritySettingsStore(settings_repo=sync.services.settings_repo)
        self._seen: dict[tuple[str, str], str] = {}
        self._bindings: dict[str, tuple[str, str]] = {}

    def _guard(self) -> None:
        row = self.sync.services.user_repo.get(self.uid)
        if (
            current_vault_actor() != (True, self.uid)
            or not row
            or row.disabled
            or tool_execution_may_pause(self.policy.load())
        ):
            raise _denied()

    def _active(self, name: str, binding: str) -> str:
        self._guard()
        entry = self.store.callable_entry(self.uid, name, binding)
        if not entry or entry_fingerprint(entry) != entry_fingerprint(
            self.store.desired_entry(self.uid, entry.entry_id)
        ):
            raise _denied()
        return entry_fingerprint(entry)

    def _entries(self) -> dict[str, str]:
        self._guard()
        available = {}
        for name, binding in self.store.runtime_bindings(self.uid).items():
            entry = self.store.callable_entry(self.uid, name, binding)
            if entry and entry_fingerprint(entry) == entry_fingerprint(
                self.store.desired_entry(self.uid, entry.entry_id)
            ):
                available[entry.entry_id] = _clean(f"{entry.display_name} {entry.description}")[
                    :280
                ]
        return available

    async def entries(self) -> dict[str, str]:
        await asyncio.to_thread(self._guard)
        user = await asyncio.to_thread(self.sync.server.user_manager.get_by_id, self.uid)
        if not user:
            raise _denied()
        # Refresh visibility once for the entire catalog without requesting any new grants.
        async with self.sync._lock(self.uid):
            await self.sync._fetch(user)
        return await asyncio.to_thread(self._entries)

    def _binding(self, entry_id: str) -> tuple[str, str, dict[str, Any]]:
        self._guard()
        name = self.store.server_name(entry_id, user_id=self.uid)
        spec = self.store.harness_configs(self.uid).get(name)
        if not spec or not (binding := self.store.binding_for_spec(self.uid, name, spec)):
            raise _denied()
        return name, binding, spec

    async def _authorize(self, entry_id: str) -> str:
        if entry_id not in self._bindings:
            raise _denied()
        name, binding = self._bindings[entry_id]
        await self.sync.check_call(self.uid, name, binding)
        return await asyncio.to_thread(self._active, name, binding)

    async def recheck(self, entry_id: str) -> None:
        """Do not release a preview if grants changed during model inference."""
        await self._authorize(entry_id)

    @asynccontextmanager
    async def _catalog(
        self, entry_id: str
    ) -> AsyncIterator[tuple[ClientSession, dict[str, BoardTool]]]:
        name, binding, spec = await asyncio.to_thread(self._binding, entry_id)
        if self._bindings.setdefault(entry_id, (name, binding)) != (name, binding):
            raise _denied()
        async with asyncio.timeout(55):
            source = await self._authorize(entry_id)
            async with _open_session(spec) as session:
                listed: dict[str, BoardTool] = {}
                seen: set[str] = set()
                cursor = None
                for _ in range(8):
                    page = await session.list_tools(cursor=cursor)
                    for tool in page.tools:
                        if tool.name in seen:
                            raise ValueError("Ambiguous board tool")
                        seen.add(tool.name)
                        item = _read_tool(entry_id, source, tool)
                        if item:
                            listed[item.name] = item
                    cursor = page.nextCursor
                    if not cursor:
                        break
                else:
                    raise ValueError("MCP tool catalog too large")
                yield session, listed
            await self.recheck(entry_id)

    async def tools(self, entry_id: str) -> list[BoardTool]:
        async with self._catalog(entry_id) as (_, listed):
            items = list(listed.values())
        for item in items:
            self._seen[entry_id, item.name] = item.fingerprint
        return items

    async def call(
        self, entry_id: str, tool: str, arguments: dict[str, Any], *, expected: str | None = None
    ) -> Any:
        async with self._catalog(entry_id) as (session, listed):
            item = listed.get(tool)
            prior = expected if expected is not None else self._seen.get((entry_id, tool))
            if not item or (prior is not None and item.fingerprint != prior):
                raise ValueError("Board tool unavailable or changed")
            _validate_args(item.schema, arguments)
            await self.recheck(entry_id)
            result = await session.call_tool(tool, arguments)
        return unwrap_result(result)
