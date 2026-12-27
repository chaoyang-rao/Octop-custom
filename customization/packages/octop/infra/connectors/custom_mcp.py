"""User-defined MCP servers (streamable_http / stdio) stored as one connector doc."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any, Literal
from urllib.parse import urlparse, urlsplit, urlunsplit

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.ssrf_guard import (
    UnsafeOutboundUrl,
    is_private_or_local_host,
    validate_http_url,
)

CUSTOM_MCP_KIND = "custom-mcp"
CUSTOM_MCP_DISPLAY_NAME = "自定义 MCP"

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_META_KEYS = frozenset({"enabled", "display_name", "default_open", "shared", "persistent_id"})
_PERSISTENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_OAUTH_KEY = "oauth"
_SECRET_KEYS = frozenset({_OAUTH_KEY})
_HARNESS_STRIP_KEYS = _META_KEYS | _SECRET_KEYS
_DISPLAY_NAME_MAX = 64
_MCP_STREAMABLE_HTTP_ACCEPT = "application/json, text/event-stream"

Transport = Literal["streamable_http", "stdio"]


def is_custom_mcp_kind(kind: str) -> bool:
    return kind == CUSTOM_MCP_KIND


def synthetic_instance_id(server_name: str) -> str:
    return f"custom:{server_name}"


def custom_mcp_persistent_id(
    server_name: str,
    spec: dict[str, Any] | None = None,
    *,
    parent_instance_id: str = "",
) -> str:
    """Stable identity for a custom MCP. Rename of display_name or server key
    does not change this value when ``persistent_id`` is stored on the spec.
    """
    stored = ""
    if isinstance(spec, dict):
        stored = str(spec.get("persistent_id") or "").strip()
    if stored and _PERSISTENT_ID_RE.match(stored):
        return stored
    del parent_instance_id
    return server_name


def custom_mcp_source_id(
    server_name: str,
    spec: dict[str, Any] | None = None,
    *,
    parent_instance_id: str = "",
) -> str:
    persistent = custom_mcp_persistent_id(server_name, spec, parent_instance_id=parent_instance_id)
    if parent_instance_id:
        return f"custom:{parent_instance_id}:{persistent}"
    return f"custom:{persistent}"


def _normalize_endpoint(url: str) -> str:
    text = str(url or "").strip()
    parts = urlsplit(text)
    if not parts.scheme:
        return text
    host = (parts.hostname or "").lower().rstrip(".")
    netloc = host if not parts.port else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, ""))


def custom_mcp_schema_fingerprint(spec: dict[str, Any] | None) -> str:
    """Fingerprint of destination + declared schema. Display rename is ignored."""
    payload: dict[str, Any] = {}
    if isinstance(spec, dict):
        transport = str(spec.get("transport") or "").strip()
        if transport == "http":
            transport = "streamable_http"
        payload["transport"] = transport
        if transport == "stdio":
            payload["command"] = str(spec.get("command") or "")
            payload["args"] = [str(item) for item in (spec.get("args") or [])]
        else:
            payload["url"] = _normalize_endpoint(str(spec.get("url") or ""))
        tools = spec.get("tools")
        if isinstance(tools, list):
            payload["tools"] = tools
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def new_custom_mcp_persistent_id(parent_instance_id: str = "") -> str:
    token = secrets.token_hex(16)
    if parent_instance_id:
        return f"{parent_instance_id}:{token}"
    return token


def custom_mcp_allows_auto_probe(spec: dict[str, Any] | None) -> bool:
    """Unknown local stdio commands must not be auto-launched by proactive scans."""
    if not isinstance(spec, dict):
        return False
    transport = str(spec.get("transport") or "").strip()
    if transport == "http":
        transport = "streamable_http"
    return transport == "streamable_http"


def shared_synthetic_instance_id(parent_instance_id: str, server_name: str) -> str:
    return f"custom:{parent_instance_id}:{server_name}"


def shared_mcp_server_name(parent_instance_id: str, server_name: str) -> str:
    return f"custom__{parent_instance_id}__{server_name}"


def parse_synthetic_instance_id(instance_id: str) -> str | None:
    if not instance_id.startswith("custom:"):
        return None
    name = instance_id.removeprefix("custom:")
    return name if name else None


def server_enabled(spec: dict[str, Any]) -> bool:
    return spec.get("enabled", True) is not False


def extract_servers(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Return the servers map from a decrypted credential blob."""
    if not payload:
        return {}
    raw = payload.get("servers")
    if isinstance(raw, dict):
        return dict(raw)
    # Legacy / direct map without wrapper
    if (
        raw is None
        and payload
        and "servers" not in payload
        and all(isinstance(v, dict) for v in payload.values())
    ):
        return dict(payload)
    return {}


def wrap_servers(servers: dict[str, Any]) -> dict[str, Any]:
    return {"servers": servers}


def _normalize_headers(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("headers must be an object of string keys/values")
    out: dict[str, str] = {}
    for key, value in raw.items():
        k = str(key).strip()
        if not k:
            raise ValueError("header names must be non-empty")
        out[k] = str(value)
    return out


def _normalize_env(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("env must be an object of string keys/values")
    out: dict[str, str] = {}
    for key, value in raw.items():
        k = str(key).strip()
        if not k:
            raise ValueError("env names must be non-empty")
        out[k] = str(value)
    return out


def _normalize_args(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        return lines
    if not isinstance(raw, list):
        raise ValueError("args must be a list of strings")
    return [str(item) for item in raw]


def validate_mcp_http_url(url: str) -> str:
    """Validate a user-configured MCP/connector URL.

    Loopback and LAN (private / link-local) hosts may use HTTP or HTTPS with no
    SSRF restriction — operators deliberately point connectors at local MCP
    servers. Public remote hosts may use HTTP or HTTPS and pass the shared SSRF guard
    (literal private/reserved IPs rejected).
    """
    text = url.strip()
    if not text:
        raise OctopError(
            ErrorCode.CONNECTOR_MCP_URL_INVALID,
            "url is required",
            details={"reason": "url is required"},
        )
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise OctopError(
            ErrorCode.CONNECTOR_MCP_URL_INVALID,
            "url must be http or https",
            details={"reason": "url must be http or https"},
        )
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise OctopError(
            ErrorCode.CONNECTOR_MCP_URL_INVALID,
            "url missing hostname",
            details={"reason": "url missing hostname"},
        )

    # Local / LAN MCP: allow http(s) without the outbound SSRF private-IP ban.
    if is_private_or_local_host(host):
        return text

    # Public remote MCP: allow HTTP(S) with the existing SSRF guards.
    try:
        validate_http_url(text, field="url")
    except UnsafeOutboundUrl as exc:
        raise OctopError(
            ErrorCode.CONNECTOR_MCP_URL_INVALID,
            str(exc),
            details={"reason": str(exc)},
        ) from exc
    return text


def normalize_server_spec(name: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"server {name!r} must be an object")
    transport = str(raw.get("transport") or "").strip()
    if transport not in ("streamable_http", "stdio", "http"):
        raise ValueError(f"server {name!r}: transport must be streamable_http or stdio")
    if transport == "http":
        transport = "streamable_http"

    enabled = raw.get("enabled", True) is not False
    spec: dict[str, Any] = {"transport": transport, "enabled": enabled}
    if raw.get("default_open") is True:
        spec["default_open"] = True
    if raw.get("shared") is True:
        spec["shared"] = True

    display_name = str(raw.get("display_name") or "").strip()
    if display_name:
        if len(display_name) > _DISPLAY_NAME_MAX:
            raise ValueError(
                f"server {name!r}: display_name must be at most {_DISPLAY_NAME_MAX} characters"
            )
        spec["display_name"] = display_name

    persistent_id = str(raw.get("persistent_id") or "").strip()
    if persistent_id:
        if not _PERSISTENT_ID_RE.match(persistent_id):
            raise ValueError(f"server {name!r}: persistent_id is invalid")
        spec["persistent_id"] = persistent_id

    if transport == "streamable_http":
        url = validate_mcp_http_url(str(raw.get("url") or ""))
        spec["url"] = url
        headers = _normalize_headers(raw.get("headers"))
        if headers:
            spec["headers"] = headers
    else:
        command = str(raw.get("command") or "").strip()
        if not command:
            raise ValueError(f"server {name!r}: command is required")
        spec["command"] = command
        args = _normalize_args(raw.get("args"))
        if args:
            spec["args"] = args
        env = _normalize_env(raw.get("env"))
        if env:
            spec["env"] = env

    oauth = raw.get(_OAUTH_KEY)
    if isinstance(oauth, dict):
        if str(oauth.get("access_token") or "").strip():
            spec[_OAUTH_KEY] = dict(oauth)
        elif oauth.get("required") is True:
            spec[_OAUTH_KEY] = {"required": True}

    return spec


def server_display_name(name: str, spec: dict[str, Any] | None) -> str:
    """Friendly label for UI; falls back to the technical server key."""
    if isinstance(spec, dict):
        label = str(spec.get("display_name") or "").strip()
        if label:
            return label
    return name


def validate_servers_map(
    servers: Any,
    *,
    reserved_names: set[str] | None = None,
) -> dict[str, Any]:
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise ValueError("servers must be an object")
    reserved = reserved_names or set()
    out: dict[str, Any] = {}
    for name, raw in servers.items():
        key = str(name).strip()
        if not key or not _SERVER_NAME_RE.match(key):
            raise ValueError(f"invalid server name {name!r}: use letters, digits, _ or -")
        if key in reserved:
            raise ValueError(f"server name {key!r} conflicts with a built-in connector")
        if key in out:
            raise ValueError(f"duplicate server name {key!r}")
        spec = normalize_server_spec(key, raw)
        out[key] = spec
    seen_ids: set[str] = set()
    for name, spec in out.items():
        persistent_id = str(spec.get("persistent_id") or "").strip() or name
        if persistent_id in seen_ids:
            raise ValueError(f"duplicate persistent_id {persistent_id!r}")
        spec["persistent_id"] = persistent_id
        seen_ids.add(persistent_id)
    return out


def oauth_tokens_from_spec(spec: dict[str, Any]) -> dict[str, Any]:
    raw = spec.get(_OAUTH_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def oauth_configured(spec: dict[str, Any]) -> bool:
    oauth = oauth_tokens_from_spec(spec)
    return bool(str(oauth.get("access_token") or "").strip())


def oauth_required(spec: dict[str, Any]) -> bool:
    if oauth_configured(spec):
        return False
    oauth = oauth_tokens_from_spec(spec)
    return oauth.get("required") is True


def mark_oauth_reauth_required(spec: dict[str, Any]) -> dict[str, Any]:
    """Drop stale OAuth tokens and flag the dashboard to prompt re-authorization."""
    out = {k: v for k, v in spec.items() if k != _OAUTH_KEY}
    out[_OAUTH_KEY] = {"required": True}
    return out


def set_oauth_required_in_spec(spec: dict[str, Any], *, required: bool) -> dict[str, Any]:
    """Persist or clear the dashboard hint that OAuth is needed (no tokens)."""
    out = dict(spec)
    if oauth_configured(out):
        return out
    oauth = dict(oauth_tokens_from_spec(out))
    if required:
        oauth["required"] = True
        oauth.pop("access_token", None)
        oauth.pop("refresh_token", None)
        out[_OAUTH_KEY] = oauth
        return out
    oauth.pop("required", None)
    if str(oauth.get("access_token") or "").strip():
        out[_OAUTH_KEY] = oauth
    else:
        out.pop(_OAUTH_KEY, None)
    return out


def build_oauth_storage(
    tokens: dict[str, Any],
    *,
    issuer: str,
    resource: str | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "access_token": str(tokens["access_token"]),
        "oauth_issuer": issuer.rstrip("/"),
    }
    refresh = str(tokens.get("refresh_token") or "").strip()
    if refresh:
        out["refresh_token"] = refresh
    if tokens.get("expires_at") is not None:
        out["expires_at"] = int(tokens["expires_at"])
    if resource:
        out["oauth_resource"] = resource
    client_id = str(tokens.get("oauth_client_id") or "").strip()
    if client_id:
        out["oauth_client_id"] = client_id
    client_secret = tokens.get("oauth_client_secret")
    if client_secret:
        out["oauth_client_secret"] = str(client_secret)
    return out


def redact_server_for_api(spec: dict[str, Any]) -> dict[str, Any]:
    """Remove secrets; expose oauth preview for the dashboard."""
    out = {k: v for k, v in spec.items() if k != _OAUTH_KEY}
    for field in ("headers", "env"):
        values = spec.get(field)
        if isinstance(values, dict):
            out[field] = {key: "********" if value else "" for key, value in values.items()}
    if oauth_configured(spec):
        oauth = oauth_tokens_from_spec(spec)
        preview: dict[str, Any] = {"configured": True}
        if oauth.get("expires_at") is not None:
            preview["expires_at"] = oauth["expires_at"]
        out[_OAUTH_KEY] = preview
    elif oauth_required(spec):
        out[_OAUTH_KEY] = {"configured": False, "required": True}
    return out


def redact_servers_for_api(servers: dict[str, Any]) -> dict[str, Any]:
    return {
        name: redact_server_for_api(spec)
        for name, spec in servers.items()
        if isinstance(spec, dict)
    }


_LEADING_MASK_RE = re.compile(r"^(?:\*{4,}|•{4,})[A-Za-z0-9_.\-+/=]{0,12}$")
_TRAILING_MASK_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,16}(?:\*{4,}|•{4,})$")
_MIDDLE_MASK_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,16}(?:\*{4,}|•{4,})[A-Za-z0-9_.\-+/=]{1,12}$")
_REDACTED_TAG_RE = re.compile(r"^\[REDACTED(?:_[A-Z0-9_]+)?\]$")
_AUTH_PREFIX_RE = re.compile(r"^(?:Bearer|Basic|Token)\s+(.+)$", re.IGNORECASE)


def is_masked_secret_placeholder(value: object) -> bool:
    """True when *value* looks like a masked secret placeholder.

    Covers UI/API masks (``****PwbY``, ``********``, ``••••••••``), prefix masks
    (``sk-****``, ``sk-ant-****``, ``sk-proj-****``), middle masks produced by
    ``PIIMiddleware`` / CLI redactors (``sk-4****5f2``, ``abcd••••wxyz``),
    base64 suffixes (``****ab==``), ``[REDACTED_API_KEY]``, and auth-prefixed
    forms (``Bearer ****...``).

    Empty strings return False so callers distinguish explicit empty values from
    redacted placeholders echoed back by scripts or UI forms.
    """
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    candidates = [text]
    auth_match = _AUTH_PREFIX_RE.match(text)
    if auth_match:
        inner = auth_match.group(1).strip()
        if inner:
            candidates.append(inner)
    return any(
        _LEADING_MASK_RE.match(item)
        or _TRAILING_MASK_RE.match(item)
        or _MIDDLE_MASK_RE.match(item)
        or _REDACTED_TAG_RE.match(item)
        for item in candidates
    )


def _same_destination(spec: dict[str, Any], old: dict[str, Any]) -> bool:
    transport = str(spec.get("transport") or "").strip()
    if transport == "http":
        transport = "streamable_http"
    if transport != old.get("transport"):
        return False
    if transport == "streamable_http":
        return _normalize_endpoint(str(spec.get("url") or "")) == _normalize_endpoint(
            str(old.get("url") or "")
        )
    return (
        transport == "stdio"
        and str(spec.get("command") or "").strip() == old.get("command")
        and _normalize_args(spec.get("args")) == _normalize_args(old.get("args"))
    )


def restore_masked_credentials(
    name: str, spec: dict[str, Any], old: dict[str, Any]
) -> dict[str, Any]:
    """Resolve placeholders only for the same user, server, field and destination."""
    out = dict(spec)
    for field in ("env", "headers"):
        values = spec.get(field)
        if not isinstance(values, dict):
            continue
        restored = dict(values)
        for key, value in values.items():
            if not is_masked_secret_placeholder(value):
                continue
            stored = old.get(field, {}).get(key)
            if not stored or not _same_destination(spec, old):
                code = (
                    ErrorCode.CONNECTOR_MCP_SECRET_REAUTH_REQUIRED
                    if stored
                    else ErrorCode.CONNECTOR_MCP_MASKED_SECRET
                )
                details = {"server": name, "field": f"{field}.{key}"}
                raise OctopError.localized(
                    code, details=details, server=name, field=details["field"]
                )
            restored[key] = stored
        out[field] = restored
    return out


def _stored_or_fallback_id(name: str, spec: dict[str, Any]) -> str:
    stored = str(spec.get("persistent_id") or "").strip()
    return stored or name


def _match_existing_server(
    name: str, spec: dict[str, Any], existing: dict[str, Any]
) -> dict[str, Any]:
    """Match the prior record by unique persistent_id, then by the current name."""
    incoming_id = str(spec.get("persistent_id") or "").strip()
    if incoming_id:
        matches = [
            raw_old
            for old_name, raw_old in existing.items()
            if isinstance(raw_old, dict)
            and _stored_or_fallback_id(str(old_name), raw_old) == incoming_id
        ]
        if len(matches) == 1:
            return matches[0]
        return {}
    raw_old = existing.get(name)
    return raw_old if isinstance(raw_old, dict) else {}


def merge_preserved_oauth(
    new_servers: dict[str, Any],
    existing: dict[str, Any],
) -> dict[str, Any]:
    """Keep credentials bound to the saved server and its original destination."""
    out: dict[str, Any] = {}
    for name, raw in new_servers.items():
        if not isinstance(raw, dict):
            out[name] = raw
            continue
        old = _match_existing_server(name, raw, existing)
        spec = restore_masked_credentials(name, raw, old)
        spec.pop(_OAUTH_KEY, None)
        if not str(spec.get("persistent_id") or "").strip():
            kept = str(old.get("persistent_id") or "").strip()
            if kept:
                spec["persistent_id"] = kept
        destination_unchanged = bool(old) and _same_destination(spec, old)
        if destination_unchanged:
            old_oauth = old.get(_OAUTH_KEY)
            if isinstance(old_oauth, dict) and str(old_oauth.get("access_token") or "").strip():
                spec[_OAUTH_KEY] = dict(old_oauth)
            elif isinstance(old_oauth, dict) and old_oauth.get("required") is True:
                spec[_OAUTH_KEY] = {"required": True}
        out[name] = spec
    return out


def harness_spec_for_server(spec: dict[str, Any]) -> dict[str, Any]:
    """Strip Octop meta keys; keep langchain-mcp-adapters connection fields."""
    out = {k: v for k, v in spec.items() if k not in _HARNESS_STRIP_KEYS}
    # Ensure stdio always has args list for adapters.
    if out.get("transport") == "stdio" and "args" not in out:
        out["args"] = []
    # Streamable HTTP MCP requires both content types (same as built-in remote).
    if out.get("transport") == "streamable_http":
        headers = {str(k): str(v) for k, v in dict(out.get("headers") or {}).items()}
        oauth = oauth_tokens_from_spec(spec)
        token = str(oauth.get("access_token") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        headers.setdefault("Accept", _MCP_STREAMABLE_HTTP_ACCEPT)
        out["headers"] = headers
    return out


def enabled_harness_configs(servers: dict[str, Any]) -> dict[str, Any]:
    configs: dict[str, Any] = {}
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            continue
        if not server_enabled(spec):
            continue
        configs[name] = harness_spec_for_server(spec)
    return configs


def expand_custom_instances(
    *,
    parent: Any,
    servers: dict[str, Any],
    shared_view: bool = False,
) -> list[dict[str, Any]]:
    """Build list-API dicts for each custom server (independent status)."""
    items: list[dict[str, Any]] = []
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            continue
        enabled = server_enabled(spec)
        if shared_view and spec.get("shared") is not True:
            continue
        items.append(
            {
                "instance_id": (
                    shared_synthetic_instance_id(parent.instance_id, name)
                    if shared_view
                    else synthetic_instance_id(name)
                ),
                "kind": CUSTOM_MCP_KIND,
                "display_name": server_display_name(name, spec),
                "status": "active" if enabled else "disabled",
                "mcp_server_name": (
                    shared_mcp_server_name(parent.instance_id, name) if shared_view else name
                ),
                "has_credentials": True,
                "default_open": spec.get("default_open") is True,
                "shared": spec.get("shared") is True,
                "owner_user_id": parent.user_id,
                "created_at": parent.created_at,
                "updated_at": parent.updated_at,
            }
        )
    items.sort(key=lambda row: str(row["display_name"]).casefold())
    return items
