"""Request-local budgets and compact evidence for business data queries."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

_QUERY_TOOL = re.compile(
    r"corp_[a-f0-9]{16}_(?:(?:get|query|resolve|list)_[a-z0-9_]+|[a-z0-9_]+_(?:metrics|series|overview|summary)"
    r"|p1_ratio|quality_daily|data_status)"
)
TARGET_TOKENS = 30_000
_SUMMARY_ALLOWANCE = 4096 + 512
QUERY_SUMMARY_GUIDANCE = (
    "For business queries, preserve the exact user objective, date range and timezone, filters and exclusions, "
    "metric definitions, units, denominators, signed totals, comparison baselines and source references. "
    "Keep verified conclusions separate from estimates. Record unfinished work and corrections. "
    "Do not treat sample rows as totals or invent missing figures. Avoid copying raw table rows.\n"
)


@dataclass(frozen=True)
class QueryBudget:
    prune: int
    summarize: int
    keep: int
    maximum: int

    @classmethod
    def for_window(cls, capacity: int, overhead: int) -> QueryBudget:
        """Respect smaller model thresholds and target 30k including the prompt, tools and summary."""
        keep = max(1, TARGET_TOKENS - overhead - _SUMMARY_ALLOWANCE)
        if capacity <= 0:
            return cls(60_000, 100_000, keep, 150_000)
        return cls(
            min(60_000, max(1, int(capacity * 0.75))),
            min(100_000, max(1, int(capacity * 0.85))),
            min(keep, max(1, capacity // 10)),
            min(150_000, max(1, int(capacity * 0.95))),
        )


def is_query_history(messages: Sequence[Any]) -> bool:
    """Follow active query history across text follow-ups, stopping at edits or attachments."""
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            if isinstance(message.content, list) and any(
                isinstance(block, dict) and block.get("type") != "text" for block in message.content
            ):
                return False
            continue
        if isinstance(message, AIMessage):
            names = [call["name"] for call in message.tool_calls]
        elif isinstance(message, ToolMessage) and message.name:
            names = [message.name]
        else:
            continue
        if any(name in {"write_file", "edit_file"} for name in names):
            return False
        if any(name == "team_overview" or _QUERY_TOOL.fullmatch(name) for name in names):
            return True
    return False


def result_note(text: str) -> str:
    """Report explicit metrics and returned row counts without aggregating a possibly partial page."""
    if "中间内容已截断" in text:
        return "This tool result was already truncated. Re-query before computing totals."
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return "Read the saved result for details."
    facts: dict[str, int | float | str] = {}
    containers = [("", payload)]
    while containers and len(facts) < 12:
        prefix, value = containers.pop()
        if isinstance(value, list):
            facts[prefix + "returned_rows"] = len(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if len(facts) >= 12:
                    break
                if len(key) > 48:
                    continue
                if (
                    key in {"data", "metrics", "summary", "totals", "rows", "records", "list", "items"}
                    and isinstance(item, (list, dict))
                    and prefix.count(".") < 2
                ):
                    containers.append((prefix + key + ".", item))
                elif (type(item) in (int, float) and not key.lower().endswith("id") and len(str(item)) <= 32) or (
                    key in {"date", "start_date", "end_date", "unit", "period"}
                    and isinstance(item, str)
                    and len(item) <= 40
                ):
                    facts[prefix + key] = item
    if not facts:
        return "Read the saved result for details."
    return "Reported fields (page sizes are not totals): " + json.dumps(facts, ensure_ascii=False)
