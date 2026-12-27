"""Read-only safety locks for proactive MCP scans.

Active scans must never invoke write tools. Missing or conflicting
annotations are denied; nested parameter schemas are fully walked.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

PAYLOAD_LIMIT_BYTES = 32 * 1024
PROBE_CONCURRENCY = 2
PROBE_TIMEOUT_SECONDS = 15.0
EXTERNAL_MCP_LABEL = "外部新 MCP（口径待核）"
_CST = timezone(timedelta(hours=8))
_TRUNCATE_SUFFIX = "…[truncated]"
_FRESHNESS = timedelta(hours=36)
_FUTURE_SKEW = timedelta(minutes=5)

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
    r"Traceback \(most recent call last\):.*?(?=\n\S|\Z)"
    r"|File \".+?\", line \d+(?:, in .+)?"
    r"|^\s*at .+\(.+:\d+:\d+\)"
    r"|at\s+\S+\s+\([^)]+:\d+:\d+\)"
    r"|^\s*at (?:async )?(?:file://|https?://|/|[A-Za-z]:\\|node:)\S+:\d+:\d+"
    r"|at\s+(?:async )?(?:file://|https?://|/|[A-Za-z]:\\|node:)\S+:\d+:\d+"
    r"|During handling of the above exception, another exception occurred:",
    re.M | re.S,
)
_UNREVIEWED_SCHEMA_KEYS = ("if", "then", "else", "not", "$ref")
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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


def _as_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _hints(tool: dict[str, Any]) -> tuple[bool | None, bool | None, bool]:
    """Return readOnlyHint, destructiveHint, and whether annotations conflict."""
    annotations = tool.get("annotations")
    top_read = _as_bool(tool.get("readOnlyHint"))
    top_destructive = _as_bool(tool.get("destructiveHint"))
    nested_read = None
    nested_destructive = None
    if isinstance(annotations, dict):
        nested_read = _as_bool(annotations.get("readOnlyHint"))
        nested_destructive = _as_bool(annotations.get("destructiveHint"))
    conflict = False
    if top_read is not None and nested_read is not None and top_read != nested_read:
        conflict = True
    if (
        top_destructive is not None
        and nested_destructive is not None
        and top_destructive != nested_destructive
    ):
        conflict = True
    read_only = nested_read if nested_read is not None else top_read
    destructive = nested_destructive if nested_destructive is not None else top_destructive
    if read_only is True and destructive is True:
        conflict = True
    return read_only, destructive, conflict


def _schema_unsafe_reason(schema: Any, *, depth: int = 0) -> str | None:
    if depth > 12:
        return "schema recursion depth exceeded"
    if schema is None:
        return None
    if isinstance(schema, list):
        for item in schema:
            reason = _schema_unsafe_reason(item, depth=depth + 1)
            if reason:
                return reason
        return None
    if not isinstance(schema, dict):
        return None
    for key in _UNREVIEWED_SCHEMA_KEYS:
        if key in schema:
            return f"unreviewed schema keyword {key}"
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for key, value in properties.items():
            if _unsafe_key(str(key)):
                return f"parameter {key!r} is a write/SQL/URL/identity override"
            reason = _schema_unsafe_reason(value, depth=depth + 1)
            if reason:
                return reason
    required = schema.get("required")
    if isinstance(required, list):
        for key in required:
            if _unsafe_key(str(key)):
                return f"parameter {key!r} is a write/SQL/URL/identity override"
    for union_key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if union_key in schema:
            reason = _schema_unsafe_reason(schema.get(union_key), depth=depth + 1)
            if reason:
                return reason
    if "items" in schema:
        reason = _schema_unsafe_reason(schema.get("items"), depth=depth + 1)
        if reason:
            return reason
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        reason = _schema_unsafe_reason(additional, depth=depth + 1)
        if reason:
            return reason
    pattern_properties = schema.get("patternProperties")
    if isinstance(pattern_properties, dict):
        for key, value in pattern_properties.items():
            if _unsafe_key(str(key)):
                return f"parameter {key!r} is a write/SQL/URL/identity override"
            reason = _schema_unsafe_reason(value, depth=depth + 1)
            if reason:
                return reason
    defs = schema.get("$defs") or schema.get("definitions")
    if isinstance(defs, dict):
        reason = _schema_unsafe_reason(list(defs.values()), depth=depth + 1)
        if reason:
            return reason
    return None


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
    del entry_id  # legacy name exceptions are not used for proactive scans
    name = str(tool.get("name") or "").strip()
    read_only, destructive, conflict = _hints(tool)
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    normalized = normalize_tool_name(name)

    if conflict:
        return ProbeToolDecision(
            name, False, "conflicting tool annotations", read_only, destructive, None
        )
    if destructive is True:
        return ProbeToolDecision(
            name, False, "destructiveHint is true", read_only, destructive, None
        )
    if read_only is False:
        return ProbeToolDecision(name, False, "readOnlyHint is false", read_only, destructive, None)
    if read_only is not True:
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
    unsafe_schema = _schema_unsafe_reason(schema)
    if unsafe_schema:
        return ProbeToolDecision(name, False, unsafe_schema, read_only, destructive, None)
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


def _strip_stacks(value: Any) -> Any:
    if isinstance(value, str):
        return _TRACEBACK.sub("[traceback stripped]", value)
    if isinstance(value, dict):
        return {key: _strip_stacks(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strip_stacks(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_stacks(item) for item in value]
    return value


def sanitize_payload(payload: Any, *, limit: int = PAYLOAD_LIMIT_BYTES) -> str:
    cleaned = _strip_stacks(payload)
    if cleaned is None:
        text = ""
    elif isinstance(cleaned, str):
        text = cleaned
    else:
        try:
            text = json.dumps(cleaned, ensure_ascii=False, default=str)
        except TypeError:
            text = _TRACEBACK.sub("[traceback stripped]", str(cleaned))
    text = _TRACEBACK.sub("[traceback stripped]", text)
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    suffix = _TRUNCATE_SUFFIX.encode("utf-8")
    budget = max(0, limit - len(suffix))
    clipped = encoded[:budget]
    while clipped:
        try:
            return clipped.decode("utf-8") + _TRUNCATE_SUFFIX
        except UnicodeDecodeError:
            clipped = clipped[:-1]
    return _TRUNCATE_SUFFIX[:limit]


def _as_mapping(payload: Any) -> dict[str, Any] | None:
    if hasattr(payload, "model_dump"):
        dumped = payload.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else None
    if isinstance(payload, dict):
        return payload
    return None


def unwrap_probe_payload(payload: Any) -> tuple[Any, bool, str | None]:
    """Unwrap a standard MCP CallToolResult. ``isError=True`` is a failed probe."""
    mapping = _as_mapping(payload)
    if mapping is None:
        if isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                return payload, False, None
            return unwrap_probe_payload(parsed)
        return payload, False, None
    is_error = mapping.get("isError") is True
    body: Any = mapping
    if "structuredContent" in mapping or "content" in mapping or "isError" in mapping:
        structured = mapping.get("structuredContent")
        if structured is not None:
            body = structured
        else:
            texts = [
                str(block.get("text") or "")
                for block in mapping.get("content") or []
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            if len(texts) == 1:
                try:
                    body = json.loads(texts[0])
                except json.JSONDecodeError:
                    body = texts[0]
            elif texts:
                body = "\n".join(texts)
        if isinstance(body, dict) and set(body) == {"result"}:
            inner = body.get("result")
            if isinstance(inner, str):
                try:
                    body = json.loads(inner)
                except json.JSONDecodeError:
                    body = inner
            else:
                body = inner
    if isinstance(body, dict) and (body.get("ok") is False or body.get("success") is False):
        is_error = True
    error = None
    if is_error:
        error = sanitize_payload(body if body not in (None, "") else "MCP tool returned isError")
    return body, is_error, error


def _parse_watermark(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if _DATE_ONLY.fullmatch(text):
            parsed = datetime.fromisoformat(text)
            return parsed.replace(tzinfo=_CST)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_CST)
    return parsed


def _extract_time_meta(data: Any) -> dict[str, Any] | None:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    meta = data.get("_time_meta")
    if isinstance(meta, dict):
        return meta
    nested = data.get("result")
    nested_meta = nested.get("_time_meta") if isinstance(nested, dict) else None
    if isinstance(nested_meta, dict):
        return nested_meta
    if isinstance(nested, str):
        return _extract_time_meta(nested)
    return None


def parse_time_meta(payload: Any) -> dict[str, Any] | None:
    body, is_error, _error = unwrap_probe_payload(payload)
    if is_error:
        return None
    meta = _extract_time_meta(body)
    if meta is None and body is not payload:
        meta = _extract_time_meta(payload)
    if not isinstance(meta, dict):
        return None
    watermark_raw = (
        meta.get("watermark")
        or meta.get("as_of")
        or meta.get("data_as_of")
        or meta.get("cutoff")
        or meta.get("until")
        or meta.get("data_cutoff")
        or meta.get("cutoff_at")
    )
    parsed = _parse_watermark(watermark_raw)
    if parsed is None:
        return None
    complete_flag = meta.get("complete")
    completeness_raw = meta.get("completeness")
    if complete_flag is False:
        completeness = "partial"
    elif completeness_raw is None and complete_flag is True:
        completeness = "verified"
    elif completeness_raw is None:
        completeness = "unknown"
    else:
        completeness = str(completeness_raw)
        if completeness in {"true", "1", "complete"}:
            completeness = "verified"
        if completeness not in {"verified", "partial", "unverified", "unknown"}:
            completeness = "unverified"
    now = datetime.now(_CST)
    stale = bool(meta.get("stale") is True or str(meta.get("status") or "") == "stale")
    if parsed > now + _FUTURE_SKEW:
        return None
    if now - parsed > _FRESHNESS:
        stale = True
    verified = completeness == "verified" and complete_flag is not False and not stale
    return {
        "watermark": parsed.isoformat(timespec="seconds"),
        "completeness": completeness,
        "stale": stale,
        "verified": verified,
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
    body, is_error, unwrap_error = unwrap_probe_payload(payload)
    failed = (not ok) or is_error
    err_text = error or unwrap_error
    excerpt = sanitize_payload(body if not failed else (err_text or body or ""))
    stamp = collected_at or collected_at_now()
    clean_error = sanitize_payload(err_text) if err_text else None
    meta = parse_time_meta(payload) if not failed else None
    if meta is None or not meta.get("verified"):
        status: WatermarkStatus = "stale" if meta and meta.get("stale") else "unknown_external_mcp"
        completeness = str(meta["completeness"]) if meta else "unknown"
        watermark = str(meta["watermark"]) if meta and status == "stale" else None
        if meta is None:
            completeness = "unknown"
        return ProbeEvidence(
            source_id=source_id,
            source_name=source_name,
            tool_name=tool_name,
            collected_at=stamp,
            watermark=watermark,
            completeness=completeness,
            watermark_status=status if meta is not None else "unknown_external_mcp",
            label=EXTERNAL_MCP_LABEL,
            payload_excerpt=excerpt,
            ok=not failed,
            error=clean_error,
        )
    return ProbeEvidence(
        source_id=source_id,
        source_name=source_name,
        tool_name=tool_name,
        collected_at=stamp,
        watermark=str(meta["watermark"]),
        completeness=str(meta["completeness"]),
        watermark_status="verified",
        label="",
        payload_excerpt=excerpt,
        ok=True,
        error=None,
    )
