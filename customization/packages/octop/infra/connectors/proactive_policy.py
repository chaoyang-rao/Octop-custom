"""Read-only safety locks for proactive MCP scans.

Active scans must never invoke write tools. Missing annotations stay
``candidate_unverified``; only ``board_tools`` reviewed legacy names are
exempt, never a global ``get_*`` wildcard.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from octop.infra.connectors.board_tools import _LEGACY

PAYLOAD_LIMIT_BYTES = 32 * 1024
PROBE_CONCURRENCY = 2
PROBE_TIMEOUT_SECONDS = 15.0
EXTERNAL_MCP_LABEL = "外部新 MCP（口径待核）"
_CST = timezone(timedelta(hours=8))

ProbeTemplate = Literal["no_args_health", "small_page_overview"]
WatermarkStatus = Literal["verified", "unknown_external_mcp", "stale"]
Completeness = Literal["verified", "partial", "unverified", "unknown"]

_HEALTH_NAMES = frozenset(
    {
        "health",
        "status",
        "overview",
        "summary",
        "ping",
        "healthcheck",
        "health_check",
        "get_health",
        "get_status",
        "get_overview",
        "get_summary",
    }
)
_PAGE_KEYS = frozenset({"page", "page_size", "pagesize", "limit", "offset", "cursor", "size"})
_UNSAFE_NAME = re.compile(
    r"(?:^|[_.-])(?:admin|write|create|add|edit|update|insert|upsert|delete|remove|drop|"
    r"upload|send|publish|post|submit|put|patch|run|exec\w*|eval|shell|sql|http|fetch|url|"
    r"proxy|export|csv|sync|trigger|approve|approval|command|"
    r"password|secret|keys?|token|login|auth|credential\w*)(?:$|[_.-])",
    re.I,
)
_UNSAFE_ZH = ("提交", "审批", "删除", "修改", "发送", "写入", "创建", "更新", "执行")
_UNSAFE_KEY = re.compile(
    r"sql|queryraw|url|uri$|script$|command|exec|shell|password|secret|authorization|"
    r"cookie|headers?|(?:api|access|private)key|token$|credential|impersonat|^behalf|"
    r"^asuser|^actor|openid|userid|uid$|"
    r"^(?:code|python|javascript|eval|function|tool|toolname|path|file|refresh|key|role|"
    r"user|tenantid|accountid|memberid|ownerid|agentid|subject|auth|session|"
    r"sessionid|endpoint|host|server|serverid)$"
)
_TRACEBACK = re.compile(
    r"(?:Traceback \(most recent call last\):|^\s*File \".+\", line \d+|^\s*at .+\(.+:\d+:\d+\))",
    re.M,
)
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")


@dataclass(frozen=True)
class ProbeToolDecision:
    tool_name: str
    allowed: bool
    reason: str
    read_only_hint: bool | None
    destructive_hint: bool | None
    matched_template: str | None


@dataclass
class ProbeEvidence:
    source_id: str
    source_name: str
    tool_name: str
    collected_at: str
    watermark: str | None
    completeness: str
    watermark_status: WatermarkStatus
    label: str
    payload_excerpt: str
    ok: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def collected_at_now() -> str:
    return datetime.now(_CST).isoformat(timespec="seconds")


def normalize_tool_name(name: str) -> str:
    text = _CAMEL.sub(r"\1_\2", str(name or "").strip())
    text = text.replace("-", "_").replace(".", "_")
    return text.casefold()


def _unsafe_key(name: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    return bool(_UNSAFE_KEY.search(compact) or _UNSAFE_KEY.search(name.casefold()))


def _hints(tool: dict[str, Any]) -> tuple[bool | None, bool | None]:
    annotations = tool.get("annotations")
    read_only = tool.get("readOnlyHint")
    destructive = tool.get("destructiveHint")
    if isinstance(annotations, dict):
        if read_only is None:
            read_only = annotations.get("readOnlyHint")
        if destructive is None:
            destructive = annotations.get("destructiveHint")
    read_flag = read_only if isinstance(read_only, bool) else None
    destructive_flag = destructive if isinstance(destructive, bool) else None
    return read_flag, destructive_flag


def _legacy_allowed(entry_id: str, tool_name: str) -> bool:
    return tool_name in _LEGACY.get(entry_id, "").split()


def _schema_keys(schema: Any) -> list[str]:
    keys: list[str] = []
    if not isinstance(schema, dict):
        return keys
    properties = schema.get("properties")
    if isinstance(properties, dict):
        keys.extend(str(key) for key in properties)
    required = schema.get("required")
    if isinstance(required, list):
        keys.extend(str(key) for key in required)
    return keys


def _matched_template(tool: dict[str, Any]) -> str | None:
    name = normalize_tool_name(str(tool.get("name") or ""))
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    required = schema.get("required") if isinstance(schema, dict) else None
    required_keys = [str(item) for item in required] if isinstance(required, list) else []
    properties = schema.get("properties") if isinstance(schema, dict) else None
    property_keys = (
        {normalize_tool_name(str(key)) for key in properties}
        if isinstance(properties, dict)
        else set()
    )
    healthish = (
        name in _HEALTH_NAMES
        or name.endswith("_health")
        or name.endswith("_status")
        or "overview" in name
        or "summary" in name
        or name.endswith("_ping")
    )
    if healthish and not required_keys:
        if property_keys and property_keys <= _PAGE_KEYS:
            return "small_page_overview"
        return "no_args_health"
    if (
        healthish
        and required_keys
        and all(normalize_tool_name(key) in _PAGE_KEYS for key in required_keys)
    ):
        return "small_page_overview"
    return None


def decide_probe_tool(
    tool: dict[str, Any],
    *,
    entry_id: str = "",
) -> ProbeToolDecision:
    """Apply annotation + name/schema locks. Does not invoke the tool."""
    name = str(tool.get("name") or "").strip()
    read_only, destructive = _hints(tool)
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    normalized = normalize_tool_name(name)

    if destructive is True:
        return ProbeToolDecision(
            name, False, "destructiveHint is true", read_only, destructive, None
        )
    if read_only is False:
        return ProbeToolDecision(name, False, "readOnlyHint is false", read_only, destructive, None)
    if read_only is not True and not _legacy_allowed(entry_id, name):
        return ProbeToolDecision(
            name,
            False,
            "readOnlyHint missing; candidate_unverified",
            read_only,
            destructive,
            None,
        )
    if (
        _UNSAFE_NAME.search(normalized)
        or _UNSAFE_NAME.search(name)
        or any(token in name for token in _UNSAFE_ZH)
    ):
        return ProbeToolDecision(
            name, False, "tool name matches write/command blacklist", read_only, destructive, None
        )
    for key in _schema_keys(schema):
        if _unsafe_key(key):
            return ProbeToolDecision(
                name,
                False,
                f"parameter {key!r} is a write/SQL/URL/identity override",
                read_only,
                destructive,
                None,
            )
    template = _matched_template(tool)
    if template is None:
        return ProbeToolDecision(
            name,
            False,
            "not a whitelist readonly probe template",
            read_only,
            destructive,
            None,
        )
    return ProbeToolDecision(name, True, "readonly probe allowed", read_only, destructive, template)


def stdio_auto_launch_allowed(*, transport: str, known_builtin: bool) -> bool:
    if transport != "stdio":
        return True
    return known_builtin


def sanitize_payload(payload: Any, *, limit: int = PAYLOAD_LIMIT_BYTES) -> str:
    if payload is None:
        text = ""
    elif isinstance(payload, str):
        text = payload
    else:
        try:
            text = json.dumps(payload, ensure_ascii=False, default=str)
        except TypeError:
            text = str(payload)
    text = _TRACEBACK.sub("[traceback stripped]", text)
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    clipped = encoded[:limit]
    while clipped:
        try:
            return clipped.decode("utf-8") + "…[truncated]"
        except UnicodeDecodeError:
            clipped = clipped[:-1]
    return "…[truncated]"


def parse_time_meta(payload: Any) -> dict[str, Any] | None:
    data = payload
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    meta = data.get("_time_meta")
    if not isinstance(meta, dict):
        nested = data.get("result")
        if isinstance(nested, dict):
            meta = nested.get("_time_meta")
        structured = data.get("structuredContent")
        if meta is None and isinstance(structured, dict):
            meta = structured.get("_time_meta")
            result = structured.get("result")
            if meta is None and isinstance(result, dict):
                meta = result.get("_time_meta")
            elif meta is None and isinstance(result, str):
                try:
                    parsed = json.loads(result)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    meta = parsed.get("_time_meta")
    if not isinstance(meta, dict):
        return None
    watermark = (
        meta.get("watermark")
        or meta.get("as_of")
        or meta.get("data_as_of")
        or meta.get("cutoff")
        or meta.get("until")
    )
    if watermark is None or str(watermark).strip() == "":
        return None
    completeness = str(meta.get("completeness") or meta.get("complete") or "verified")
    if completeness in {"true", "1", "complete"}:
        completeness = "verified"
    if completeness not in {"verified", "partial", "unverified", "unknown"}:
        completeness = "verified"
    stale = bool(meta.get("stale") is True or str(meta.get("status") or "") == "stale")
    return {
        "watermark": str(watermark),
        "completeness": completeness,
        "stale": stale,
    }


def evidence_from_payload(
    *,
    source_id: str,
    source_name: str,
    tool_name: str,
    payload: Any,
    ok: bool,
    error: str | None = None,
    collected_at: str | None = None,
) -> ProbeEvidence:
    excerpt = sanitize_payload(payload if ok else (error or payload or ""))
    stamp = collected_at or collected_at_now()
    meta = parse_time_meta(payload) if ok else None
    if meta is None:
        return ProbeEvidence(
            source_id=source_id,
            source_name=source_name,
            tool_name=tool_name,
            collected_at=stamp,
            watermark=None,
            completeness="unknown",
            watermark_status="unknown_external_mcp",
            label=EXTERNAL_MCP_LABEL,
            payload_excerpt=excerpt,
            ok=ok,
            error=error,
        )
    status: WatermarkStatus = "stale" if meta["stale"] else "verified"
    return ProbeEvidence(
        source_id=source_id,
        source_name=source_name,
        tool_name=tool_name,
        collected_at=stamp,
        watermark=str(meta["watermark"]),
        completeness=str(meta["completeness"]),
        watermark_status=status,
        label="" if status == "verified" else EXTERNAL_MCP_LABEL,
        payload_excerpt=excerpt,
        ok=ok,
        error=error,
    )
