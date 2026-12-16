"""Table projections of structured, already-authorized MCP results."""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from typing import Any

from octop.infra.connectors.overview_data import _MAX_RESULT_CHARS

type Cell = str | float | int | None
type Row = dict[str, Cell]

_MAX_SCHEMA = 4000
# Only keys are addressable, never expressions, indices, or entire result objects.
_NAME = re.compile(r"[a-zA-Z_\u4e00-\u9fff][\w %()（）/+\-]{0,63}")
_PRIVATE = re.compile(
    r"password|passphrase|passwd|secret|cookie|session|authorization|authkey|credential|"
    r"^auth$|apikey|accesskey|privatekey|bearer|signature|headers?|token(?!s$|count|usage)|^tokens$|"
    r"phone|mobile|tel(?:ephone)?$|email|address|idcard|identity|nationalid|"
    r"userid|username|realname|fullname|employee|staffid|openid|unionid|login|users?$|members?$|"
    r"imei|serialnumber|deviceid|deviceno|rawdata|payload|^raw$|^html$|^url$|^metadata$|^meta$|"
    r"密码|密钥|令牌|凭证|手机号|手机号码|电话|邮箱|身份证|住址|地址|姓名|"
    r"用户名|用户编号|工号|联系人|序列号|设备编号|设备编码|串号|用户$|员工$|人员$|成员$",
    re.I,
)
_PRIVATE_VALUE = re.compile(
    r"@|https?://|bearer\s|(?:token|password|secret|api[_-]?key)\s*[:=]|"
    r"(?<!\d)1[3-9]\d{9}(?!\d)|\d{17}[\dx]|[a-zA-Z0-9_\-]{32,}",
    re.I,
)
_DIMENSIONS = {
    "date",
    "day",
    "week",
    "month",
    "period",
    "endType",
    "日期",
    "月份",
    "周期",
    "dateStart",
    "dateEnd",
    "startDate",
    "endDate",
}
_METRIC = re.compile(
    r"率|量|额|数|均|时长|时效|成本|金额|占比|费用|利润|价格|"
    r"count|rate|total|sales|returns|profit|average|duration|amount|ratio",
    re.I,
)


def _public(key: str) -> bool:
    return bool(
        _NAME.fullmatch(key)
        and not key.startswith("__")
        and not _PRIVATE.search(re.sub(r"[\s_-]", "", key))
        and not re.search(r"\d{5}", key)
        and not _PRIVATE_VALUE.search(key)
    )


def _cell(value: Any) -> Cell:
    if isinstance(value, str):
        if (
            len(value) > 240
            or _PRIVATE_VALUE.search(value)
            or value.lstrip().startswith(("{", "["))
        ):
            return None
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, int) and not _PRIVATE_VALUE.search(str(value)):
        return value
    return None


def _tables(data: Any, target: str | None = None) -> dict[str, list[Row]]:
    """Project only the requested path on replay; discover all paths for schema generation."""
    # Validate repeated column names once per result. Never cache business data across requests.
    public = lru_cache()(_public)
    tables: dict[str, list[Row]] = {}

    def walk(value: Any, path: str, dimensions: Row, depth: int) -> None:
        if depth > 10:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, path, dimensions, depth + 1)
            return
        if not isinstance(value, dict):
            return
        selected = target is None or target == path
        row: Row = {}
        children: dict[str, Any] = {}
        for key, item in value.items():
            if not public(key):
                continue
            if isinstance(item, (list, dict)):
                child = f"{path}.{key}" if path else key
                if target is None or target == child or target.startswith(child + "."):
                    children[child] = item
            elif selected or key in _DIMENSIONS:
                row[key] = _cell(item)
        if selected and row:
            tables.setdefault(path, []).append(dimensions | row if dimensions else row)
        if children:
            context = dimensions | {key: item for key, item in row.items() if key in _DIMENSIONS}
            for child, item in children.items():
                walk(item, child, context, depth + 1)

    walk(data, "", {}, 0)
    return tables


def _kpis(rows: list[Row], requested: set[str] | None = None) -> dict[str, tuple[Cell, str]]:
    """Support named KPI cards only when the source label identifies a unique row."""
    budget = _MAX_SCHEMA
    result: dict[str, tuple[Cell, str]] = {}
    seen: set[str] = set()
    for row in rows:
        key = row.get("label") or row.get("metric")
        if (
            not isinstance(key, str)
            or "value" not in row
            or (requested is not None and key not in requested)
        ):
            continue
        if key in seen:
            result.pop(key, None)
            continue
        # Continue checking for duplicate labels even beyond the planner's metadata budget.
        if requested is None and budget <= 0:
            continue
        if not _public(key) or not _METRIC.search(key):
            continue
        budget -= len(key) + 6
        seen.add(key)
        unit = row.get("unit")
        if not isinstance(unit, str) or not re.fullmatch(
            r"[a-zA-Z%‰元件单台人次天时小时分钟秒个笔/]{1,12}", unit
        ):
            unit = ""
        result[key] = row["value"], unit
    return result


def _columns(rows: list[Row]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for row in rows:
        for key, value in row.items():
            if fields.get(key) in (None, "null"):
                if value is None:
                    fields[key] = "null"
                elif isinstance(value, str):
                    fields[key] = "string"
                elif isinstance(value, bool):
                    fields[key] = "boolean"
                else:
                    fields[key] = "number"
    return fields


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _schema(tables: dict[str, list[Row]]) -> list[dict[str, Any]]:
    """Budget schema metadata independently of the number of displayable rows."""
    descriptions: list[dict[str, Any]] = []
    for path, rows in tables.items():
        entry: dict[str, Any] = {"path": path, "fields": {}}
        descriptions.append(entry)
        for key, kind in _columns(rows).items():
            entry["fields"][key] = kind
            if len(_json(descriptions)) > _MAX_SCHEMA:
                del entry["fields"][key]
                if not entry["fields"]:
                    descriptions.pop()
                return descriptions
        for label, (_, unit) in _kpis(rows).items():
            entry.setdefault("kpis", {})[label] = unit
            if len(_json(descriptions)) > _MAX_SCHEMA:
                del entry["kpis"][label]
                if not entry["kpis"]:
                    del entry["kpis"]
                return descriptions
    return descriptions


def describe_result(data: Any) -> str:
    """Only send addressable field names, types and named KPI units to the planner."""
    return _json(_schema(_tables(data)))


def project_result(
    data: Any, path: str, fields: dict[str, str], limit: int | None = None
) -> tuple[list[str], list[list[Cell]], bool]:
    """Return all matching MCP rows unless the user requested a positive Top N."""
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("Invalid board limit")
    tables = _tables(data, path if fields else None)
    rows = tables.get(path)
    if not rows:
        raise ValueError("Invalid board projection")
    columns = _columns(rows)
    if not fields:
        declared: dict[str, str] = next(
            (x["fields"] for x in _schema(tables) if x["path"] == path), {}
        )
        if declared.keys() != columns.keys():
            raise ValueError("Specify columns for a table beyond the schema budget")
    names = list(fields) or list(columns)
    headers = [fields.get(key, "").strip() or key for key in names]
    if not all(key in columns for key in names):
        kpis = _kpis(rows, set(names))
        if not all(key in kpis for key in names):
            raise ValueError("Unknown board field")
        values, units = zip(*(kpis[key] for key in names), strict=True)
        headers = [f"{h} ({u})" if u else h for h, u in zip(headers, units, strict=True)]
        return headers, [list(values)], False
    count = min(len(rows), limit) if limit is not None else len(rows)
    # A sparse array with a distinct key per row can expand quadratically. Fail explicitly
    # if just the invented null placeholders would exceed the source JSON budget.
    included = set(names)
    padding = 0
    result = []
    for i in range(count):
        row = rows[i]
        padding += len(names) - len(row.keys() & included)
        if padding * len("null,") > _MAX_RESULT_CHARS:
            raise ValueError("Sparse board result requires a narrower selection")
        result.append([row.get(key) for key in names])
    return headers, result, count < len(rows)
