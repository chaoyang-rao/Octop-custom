"""Production-origin repairs preserve SQL rules and keep MCP responsive."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import threading
from pathlib import Path
from typing import Any

import pytest

_PATH = (
    Path(__file__).resolve().parents[3] / "scripts/enterprise_mcp/repair_production_dashboard.py"
)
_SPEC = importlib.util.spec_from_file_location("production_dashboard_repair", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
repair = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(repair)

_QC = """def get_qc_section(date_type):
        if date_type == "日":
            select_sql, group_sql = "daily select", "daily group"
        elif date_type == "周":
            select_sql = "YEARWEEK(`维修后质检时间`) as period_sort, CONCAT('W', WEEK(`维修后质检时间`)) as period_label"
            group_sql = "YEARWEEK(`维修后质检时间`)"
        return select_sql, group_sql
"""


def test_qc_week_uses_the_shared_business_period() -> None:
    patched = repair.patch_qc_sql(_QC)
    namespace: dict[str, Any] = {
        "get_period_sql": lambda period, field: (f"select {period} {field}", "complete group")
    }
    exec(patched, namespace)
    assert namespace["get_qc_section"]("周") == ("select 周 维修后质检时间", "complete group")
    assert namespace["get_qc_section"]("日") == ("daily select", "daily group")
    assert repair.patch_qc_sql(patched) == patched


def test_qc_repair_refuses_independent_sql_changes() -> None:
    with pytest.raises(ValueError, match="refusing"):
        repair.patch_qc_sql(
            _QC.replace("YEARWEEK(`维修后质检时间`)", "YEARWEEK(`维修后质检时间`, 3)")
        )


async def test_slow_dashboard_read_does_not_block_other_mcp_work() -> None:
    source = "import os\n"
    for index in range(7):
        source += (
            f"@mcp.tool()\ndef get_metric_{index}():\n"
            '    data = _api_get("/overview")\n    return data\n'
        )
    patched = repair.patch_mcp_async(source)
    assert repair.patch_mcp_async(patched) == patched
    namespace: dict[str, Any] = {"mcp": type("Mcp", (), {"tool": lambda self: lambda fn: fn})()}
    exec(patched, namespace)
    assert inspect.iscoroutinefunction(namespace["get_metric_0"])
    entered, release = threading.Event(), threading.Event()

    def slow_read(_path: str) -> str:
        entered.set()
        assert release.wait(timeout=2)
        return "actual result"

    namespace["_api_get"] = slow_read
    task = asyncio.create_task(namespace["get_metric_0"]())
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(0.001)
        assert not task.done()
    finally:
        release.set()
    assert await task == "actual result"


def test_mcp_repair_refuses_a_changed_tool_catalog() -> None:
    with pytest.raises(ValueError, match="catalog changed"):
        repair.patch_mcp_async("import os\n")
