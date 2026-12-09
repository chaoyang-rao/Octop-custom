"""Surgical, idempotent source repairs for the production dashboard MCP origin."""

from __future__ import annotations

import ast


def patch_qc_sql(source: str) -> str:
    """Reuse the dashboard's existing week expressions for QC aggregation."""
    node = next(
        item
        for item in ast.parse(source).body
        if isinstance(item, ast.FunctionDef) and item.name == "get_qc_section"
    )
    lines = source.splitlines(keepends=True)
    section = "".join(lines[node.lineno - 1 : node.end_lineno])
    old = (
        '            select_sql = "YEARWEEK(`维修后质检时间`) as period_sort, '
        "CONCAT('W', WEEK(`维修后质检时间`)) as period_label\"\n"
        '            group_sql = "YEARWEEK(`维修后质检时间`)"'
    )
    new = '            select_sql, group_sql = get_period_sql(date_type, "维修后质检时间")'
    if new in section:
        return source
    if section.count(old) != 1:
        raise ValueError("QC week SQL changed; refusing an unreviewed replacement")
    lines[node.lineno - 1 : node.end_lineno] = [section.replace(old, new, 1)]
    result = "".join(lines)
    ast.parse(result)
    return result


def patch_mcp_async(source: str) -> str:
    """Keep blocking urllib calls off FastMCP's event loop."""
    nodes = [
        node
        for node in ast.parse(source).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(ast.unparse(decorator).startswith("mcp.tool(") for decorator in node.decorator_list)
    ]
    if len(nodes) != 7:
        raise ValueError("MCP tool catalog changed; refusing an unreviewed replacement")
    lines = source.splitlines(keepends=True)
    for node in reversed(nodes):
        section = "".join(lines[node.lineno - 1 : node.end_lineno])
        if isinstance(node, ast.AsyncFunctionDef):
            if "await asyncio.to_thread(_api_get," not in section:
                raise ValueError("MCP tool has independent async changes")
            continue
        if section.count("data = _api_get(") != 1:
            raise ValueError("MCP HTTP helper usage changed")
        section = section.replace("def ", "async def ", 1).replace(
            "data = _api_get(", "data = await asyncio.to_thread(_api_get, ", 1
        )
        lines[node.lineno - 1 : node.end_lineno] = [section]
    result = "".join(lines)
    if "import asyncio\n" not in result:
        result = result.replace("import os\n", "import asyncio\nimport os\n", 1)
    ast.parse(result)
    return result
