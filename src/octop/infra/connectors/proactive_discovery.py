"""Four-way dynamic discovery of colleague MCPs and first-day health checks."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from octop.infra.agents.settings.profile import id_list_from_row
from octop.infra.connectors.catalog import get_catalog_entry
from octop.infra.connectors.custom_mcp import (
    CUSTOM_MCP_KIND,
    custom_mcp_allows_auto_probe,
    custom_mcp_schema_fingerprint,
    custom_mcp_source_id,
    extract_servers,
    is_custom_mcp_kind,
    oauth_required,
    server_display_name,
    server_enabled,
    shared_mcp_server_name,
)
from octop.infra.connectors.enterprise_catalog import entry_fingerprint
from octop.infra.connectors.proactive_policy import (
    PROBE_CONCURRENCY,
    PROBE_TIMEOUT_SECONDS,
    ProbeEvidence,
    ProbeToolDecision,
    decide_probe_tool,
    evidence_from_payload,
    sanitize_payload,
    stdio_auto_launch_allowed,
    unwrap_probe_payload,
)
from octop.infra.connectors.probe import normalize_tools
from octop.infra.connectors.service import ConnectorService
from octop.infra.users.groups import expert_visible_to

SourceKind = Literal[
    "enterprise_mcp",
    "builtin_connector",
    "custom_mcp",
    "enterprise_expert",
    "local_expert",
]
Transport = Literal["http", "stdio", "gateway", "unknown"]
TrustState = Literal[
    "trusted_readonly",
    "candidate_unverified",
    "blocked_write",
    "auth_expired",
    "unavailable",
]
RecommendedAction = Literal[
    "ready_for_onboarding",
    "candidate_manual_review",
    "blocked",
    "auth_expired",
]
_TERMINAL_TRUST = frozenset({"auth_expired", "unavailable", "blocked_write"})
Revalidate = Callable[["ProactiveSource"], Any]


class ProbeRoundAborted(RuntimeError):
    """Raised when the bound MCP session can no longer be reused this round."""


@dataclass
class ProactiveSource:
    source_id: str
    source_kind: SourceKind
    display_name: str
    user_id: int
    visible_agent_ids: list[str]
    transport: Transport
    schema_fingerprint: str
    trust_state: TrustState
    reason: str
    has_time_meta_support: bool | None = None
    mcp_server_name: str = ""
    entry_id: str = ""
    known_builtin_stdio: bool = False
    config_fingerprint: str = ""
    endpoint: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("mcp_server_name", None)
        payload.pop("entry_id", None)
        payload.pop("known_builtin_stdio", None)
        payload.pop("config_fingerprint", None)
        payload.pop("endpoint", None)
        return payload


@dataclass
class SourceHealthReport:
    source: ProactiveSource
    total_tools: int
    readonly_tools: list[str]
    blocked_tools: list[dict[str, str]]
    evidences: list[ProbeEvidence]
    has_valid_time_meta: bool
    recommended_action: RecommendedAction
    summary_line: str
    # Internal structured business observations are never returned by to_dict().
    verified_snapshots: list[tuple[ProbeEvidence, dict[str, Any]]] = field(default_factory=list)
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.to_dict(),
            "total_tools": self.total_tools,
            "readonly_tools": list(self.readonly_tools),
            "blocked_tools": list(self.blocked_tools),
            "evidences": [item.to_dict() for item in self.evidences],
            "has_valid_time_meta": self.has_valid_time_meta,
            "recommended_action": self.recommended_action,
            "summary_line": self.summary_line,
        }


class ProbeRuntime(Protocol):
    async def list_tools(self, source: ProactiveSource) -> list[dict[str, Any]]: ...

    async def call_tool(
        self, source: ProactiveSource, tool_name: str, arguments: dict[str, Any]
    ) -> Any: ...


def _repos(services: Any) -> Any:
    return getattr(services, "repos", services)


def normalize_endpoint(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.scheme:
        return text
    host = (parts.hostname or "").lower().rstrip(".")
    netloc = host
    if parts.port:
        netloc = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, ""))


def canonical_tools(tools: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, Mapping):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        rows.append(
            {
                "name": name,
                "schema": tool.get("inputSchema") or tool.get("schema") or {},
                "annotations": tool.get("annotations") or {},
            }
        )
    rows.sort(key=lambda item: str(item["name"]))
    return rows


def schema_fingerprint_for(
    *,
    endpoint: str,
    tools: Sequence[Mapping[str, Any]] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> str:
    payload = {
        "endpoint": normalize_endpoint(endpoint) or endpoint,
        "tools": canonical_tools(tools),
        "extra": dict(extra or {}),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _fingerprint(parts: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _transport_for_catalog(kind: str) -> Transport:
    entry = get_catalog_entry(kind)
    if entry is None:
        return "unknown"
    if entry.mcp_mode == "stdio":
        return "stdio"
    if entry.mcp_mode == "gateway":
        return "gateway"
    return "http"


def _apply_previous(
    source: ProactiveSource, previous: Mapping[str, ProactiveSource] | None
) -> None:
    if source.trust_state in {"auth_expired", "unavailable"}:
        return
    if not previous:
        return
    prior = previous.get(source.source_id)
    if prior is None:
        return
    prior_config = prior.config_fingerprint or prior.schema_fingerprint
    current_config = source.config_fingerprint or source.schema_fingerprint
    if prior_config != current_config:
        if source.trust_state not in _TERMINAL_TRUST:
            source.trust_state = "candidate_unverified"
            source.reason = "schema_fingerprint changed; prior admission invalidated"
            source.has_time_meta_support = None
        return
    if prior.schema_fingerprint:
        source.schema_fingerprint = prior.schema_fingerprint
    if prior.trust_state not in _TERMINAL_TRUST and source.trust_state == "candidate_unverified":
        source.trust_state = prior.trust_state
        source.reason = prior.reason
        source.has_time_meta_support = prior.has_time_meta_support


def _enterprise_sources(
    *,
    user_id: int,
    connector_service: ConnectorService,
    previous: Mapping[str, ProactiveSource] | None,
) -> list[ProactiveSource]:
    store = connector_service.enterprise_mcp_store()
    if not store.authority:
        return []
    out: list[ProactiveSource] = []
    for item in store.instances(user_id, set()):
        if str(item.get("status") or "") != "active":
            continue
        instance_id = str(item.get("instance_id") or "")
        entry_id = instance_id.removeprefix("enterprise:")
        if not entry_id:
            continue
        try:
            entry = store.desired_entry(user_id, entry_id)
        except Exception:
            continue
        source_id = f"corp:{store.authority}:{entry_id}"
        authorized = bool(item.get("has_credentials"))
        callable_ok = bool(item.get("usable"))
        if not authorized:
            trust: TrustState = "auth_expired"
            reason = "enterprise MCP credentials missing or expired"
        elif not callable_ok:
            trust = "unavailable"
            reason = "enterprise MCP is not callable on this node"
        else:
            trust = "candidate_unverified"
            reason = "awaiting first-day readonly health check"
        transport: Transport = "gateway" if store.gateway_entry(entry) else "http"
        endpoint = normalize_endpoint(store.connection_url(entry, False))
        config_fp = schema_fingerprint_for(
            endpoint=endpoint, extra={"entry": entry_fingerprint(entry)}
        )
        source = ProactiveSource(
            source_id=source_id,
            source_kind="enterprise_mcp",
            display_name=str(item.get("display_name") or entry.display_name),
            user_id=user_id,
            visible_agent_ids=[],
            transport=transport,
            schema_fingerprint=config_fp,
            trust_state=trust,
            reason=reason,
            mcp_server_name=str(item.get("mcp_server_name") or ""),
            entry_id=entry_id,
            config_fingerprint=config_fp,
            endpoint=endpoint,
        )
        _apply_previous(source, previous)
        out.append(source)
    return out


def _custom_parent_id(connector_service: ConnectorService, user_id: int) -> str:
    row = connector_service._repo.get_by_user_kind(user_id, CUSTOM_MCP_KIND)
    return row.instance_id if row is not None else ""


def _shared_custom_parts(instance_id: str) -> tuple[str, str]:
    parts = instance_id.split(":", 2)
    if len(parts) == 3 and parts[0] == "custom":
        return parts[1], parts[2]
    return "", ""


def _custom_trust(spec: dict[str, Any]) -> tuple[TrustState, str]:
    if oauth_required(spec):
        return "auth_expired", "custom MCP authorization expired"
    if not custom_mcp_allows_auto_probe(spec):
        return "candidate_unverified", "unknown stdio command; auto-launch blocked"
    return "candidate_unverified", "custom MCP awaiting readonly review"


def _connector_sources(
    *,
    user_id: int,
    connector_service: ConnectorService,
    previous: Mapping[str, ProactiveSource] | None,
) -> list[ProactiveSource]:
    out: list[ProactiveSource] = []
    parent_id = _custom_parent_id(connector_service, user_id)
    owned_custom = connector_service.get_custom_servers(user_id)
    for item in connector_service.list_instances_for_api(user_id):
        kind = str(item.get("kind") or "")
        status = str(item.get("status") or "")
        if kind == "enterprise-mcp":
            continue
        if status not in {"active", ""}:
            continue
        if is_custom_mcp_kind(kind):
            server_name = str(item.get("mcp_server_name") or "")
            owner_id = int(item.get("owner_user_id") or user_id)
            shared_view = owner_id != user_id
            if shared_view:
                parent_instance, local_name = _shared_custom_parts(
                    str(item.get("instance_id") or "")
                )
                parent_row = (
                    connector_service._repo.get(parent_instance) if parent_instance else None
                )
                spec: dict[str, Any] = {}
                if parent_row is not None and parent_row.has_credentials:
                    spec = (
                        extract_servers(connector_service.decrypt(parent_row.instance_id)).get(
                            local_name
                        )
                        or {}
                    )
                if (
                    not isinstance(spec, dict)
                    or spec.get("shared") is not True
                    or not server_enabled(spec)
                ):
                    continue
                transport: Transport = (
                    "stdio" if str(spec.get("transport") or "") == "stdio" else "http"
                )
                trust, reason = _custom_trust(spec)
                endpoint = str(spec.get("url") or spec.get("command") or "")
                config_fp = custom_mcp_schema_fingerprint(spec)
                source = ProactiveSource(
                    source_id=custom_mcp_source_id(
                        local_name, spec, parent_instance_id=parent_instance
                    ),
                    source_kind="custom_mcp",
                    display_name=str(item.get("display_name") or local_name),
                    user_id=user_id,
                    visible_agent_ids=[],
                    transport=transport,
                    schema_fingerprint=config_fp,
                    trust_state=trust,
                    reason=reason,
                    mcp_server_name=shared_mcp_server_name(parent_instance, local_name),
                    config_fingerprint=config_fp,
                    endpoint=endpoint,
                )
            else:
                spec = owned_custom.get(server_name) or {}
                if not isinstance(spec, dict) or not server_enabled(spec):
                    continue
                transport = "stdio" if str(spec.get("transport") or "") == "stdio" else "http"
                trust, reason = _custom_trust(spec)
                if trust != "auth_expired" and not custom_mcp_allows_auto_probe(spec):
                    reason = "unknown stdio command; auto-launch blocked"
                endpoint = str(spec.get("url") or spec.get("command") or "")
                config_fp = custom_mcp_schema_fingerprint(spec)
                source = ProactiveSource(
                    source_id=custom_mcp_source_id(server_name, spec, parent_instance_id=parent_id),
                    source_kind="custom_mcp",
                    display_name=server_display_name(server_name, spec),
                    user_id=user_id,
                    visible_agent_ids=[],
                    transport=transport,
                    schema_fingerprint=config_fp,
                    trust_state=trust,
                    reason=reason,
                    mcp_server_name=server_name,
                    config_fingerprint=config_fp,
                    endpoint=endpoint,
                )
            _apply_previous(source, previous)
            out.append(source)
            continue
        instance_id = str(item.get("instance_id") or "")
        if not instance_id:
            continue
        if not item.get("has_credentials"):
            source = ProactiveSource(
                source_id=f"conn:{instance_id}",
                source_kind="builtin_connector",
                display_name=str(item.get("display_name") or kind),
                user_id=user_id,
                visible_agent_ids=[],
                transport=_transport_for_catalog(kind),
                schema_fingerprint=_fingerprint({"kind": kind, "instance_id": instance_id}),
                trust_state="auth_expired",
                reason="connector credentials missing or expired",
                mcp_server_name=str(item.get("mcp_server_name") or ""),
            )
            _apply_previous(source, previous)
            out.append(source)
            continue
        transport = _transport_for_catalog(kind)
        endpoint = str(item.get("mcp_server_name") or instance_id)
        config_fp = schema_fingerprint_for(
            endpoint=endpoint,
            extra={"kind": kind, "instance_id": instance_id, "updated_at": item.get("updated_at")},
        )
        source = ProactiveSource(
            source_id=f"conn:{instance_id}",
            source_kind="builtin_connector",
            display_name=str(item.get("display_name") or kind),
            user_id=user_id,
            visible_agent_ids=[],
            transport=transport,
            schema_fingerprint=config_fp,
            trust_state="candidate_unverified",
            reason="builtin connector awaiting readonly review",
            mcp_server_name=str(item.get("mcp_server_name") or ""),
            known_builtin_stdio=transport == "stdio",
            config_fingerprint=config_fp,
            endpoint=endpoint,
        )
        _apply_previous(source, previous)
        out.append(source)
    return out


def _enterprise_status_for_user(
    *,
    user_id: int,
    enterprise_resources: Any | None,
    enterprise_user: Any | None,
) -> Mapping[str, Any] | None:
    if enterprise_resources is None or enterprise_user is None:
        return None
    owner_id = getattr(enterprise_user, "id", None)
    if owner_id is not None and int(owner_id) != int(user_id):
        return None
    try:
        status = enterprise_resources.status(enterprise_user)
    except Exception:
        return None
    return status if isinstance(status, Mapping) else None


def _visible_agents(
    *,
    user_id: int,
    is_admin: bool,
    services: Any,
    enterprise_status: Mapping[str, Any] | None,
) -> list[Any]:
    repos = _repos(services)
    agent_repo = getattr(services, "agent_repo", None) or repos.agent_repo
    rows = list(agent_repo.list_by_user(user_id, include_disabled=False))
    seen = {row.agent_id for row in rows}
    for row in agent_repo.list_shared(exclude_user_id=user_id, viewer_user_id=user_id):
        if row.agent_id not in seen:
            rows.append(row)
            seen.add(row.agent_id)
    visible = []
    paused_targets: set[str] = set()
    enabled_targets: set[str] = set()
    if enterprise_status:
        for item in enterprise_status.get("resources") or []:
            if not isinstance(item, dict) or item.get("kind") != "expert":
                continue
            target = str(item.get("target_id") or "")
            if not target:
                continue
            if item.get("enabled") and not item.get("paused"):
                enabled_targets.add(target)
            else:
                paused_targets.add(target)
    for row in rows:
        if int(getattr(row, "enabled", 0) or 0) != 1:
            continue
        if not expert_visible_to(repos, row, user_id=user_id, is_admin=is_admin):
            continue
        agent_id = str(row.agent_id)
        if agent_id.startswith("cer_"):
            if enterprise_status is None or agent_id not in enabled_targets:
                continue
            if agent_id in paused_targets:
                continue
        visible.append(row)
    if enterprise_status:
        for target in enabled_targets:
            if target in seen:
                continue
            row = agent_repo.get(target)
            if row is None or int(getattr(row, "enabled", 0) or 0) != 1:
                continue
            if str(row.agent_id).startswith("cer_") and (
                enterprise_status is None or row.agent_id not in enabled_targets
            ):
                continue
            if expert_visible_to(repos, row, user_id=user_id, is_admin=is_admin):
                visible.append(row)
    return visible


def _expert_sources(
    *,
    user_id: int,
    agents: Sequence[Any],
    previous: Mapping[str, ProactiveSource] | None,
) -> list[ProactiveSource]:
    out: list[ProactiveSource] = []
    for row in agents:
        agent_id = str(row.agent_id)
        enterprise = agent_id.startswith("cer_")
        endpoint = agent_id
        config_fp = schema_fingerprint_for(
            endpoint=endpoint,
            extra={
                "agent_id": agent_id,
                "mcp_servers": id_list_from_row(row, "mcp_servers"),
                "updated_at": getattr(row, "updated_at", 0),
            },
        )
        source = ProactiveSource(
            source_id=(f"cer:{agent_id}" if enterprise else f"agent:{agent_id}"),
            source_kind="enterprise_expert" if enterprise else "local_expert",
            display_name=str(row.name or agent_id),
            user_id=user_id,
            visible_agent_ids=[agent_id],
            transport="unknown",
            schema_fingerprint=config_fp,
            trust_state="candidate_unverified",
            reason="expert source registered; MCP bindings probed separately",
            config_fingerprint=config_fp,
            endpoint=endpoint,
        )
        _apply_previous(source, previous)
        out.append(source)
    return out


def _bind_visible_agents(sources: list[ProactiveSource], agents: Sequence[Any]) -> None:
    by_server = {source.mcp_server_name: source for source in sources if source.mcp_server_name}
    for row in agents:
        for name in id_list_from_row(row, "mcp_servers"):
            source = by_server.get(name)
            if source is None:
                continue
            if row.agent_id not in source.visible_agent_ids:
                source.visible_agent_ids.append(row.agent_id)


def discover_proactive_sources(
    user_id: int,
    *,
    services: Any,
    connector_service: ConnectorService,
    is_admin: bool = False,
    previous: Mapping[str, ProactiveSource] | None = None,
    enterprise_resources: Any | None = None,
    enterprise_user: Any | None = None,
) -> list[ProactiveSource]:
    """Collect the four visible source kinds, deduped by stable ``source_id``."""
    enterprise_status = _enterprise_status_for_user(
        user_id=user_id,
        enterprise_resources=enterprise_resources,
        enterprise_user=enterprise_user,
    )
    mcp_sources = _enterprise_sources(
        user_id=user_id, connector_service=connector_service, previous=previous
    )
    mcp_sources.extend(
        _connector_sources(user_id=user_id, connector_service=connector_service, previous=previous)
    )
    agents = _visible_agents(
        user_id=user_id,
        is_admin=is_admin,
        services=services,
        enterprise_status=enterprise_status,
    )
    _bind_visible_agents(mcp_sources, agents)
    expert_sources = _expert_sources(user_id=user_id, agents=agents, previous=previous)
    merged: dict[str, ProactiveSource] = {}
    for source in [*mcp_sources, *expert_sources]:
        existing = merged.get(source.source_id)
        if existing is None:
            merged[source.source_id] = source
            continue
        for agent_id in source.visible_agent_ids:
            if agent_id not in existing.visible_agent_ids:
                existing.visible_agent_ids.append(agent_id)
    return sorted(merged.values(), key=lambda item: item.source_id)


def reconcile_proactive_sources(
    previous: Sequence[ProactiveSource],
    current: Sequence[ProactiveSource],
) -> list[ProactiveSource]:
    """Drop revoked sources; fingerprint changes already reset admission."""
    current_ids = {item.source_id for item in current}
    del previous, current_ids
    return list(current)


def _blocked_report(
    source: ProactiveSource,
    *,
    action: RecommendedAction,
    summary: str,
    blocked: list[dict[str, str]] | None = None,
    retryable: bool = False,
) -> SourceHealthReport:
    return SourceHealthReport(
        source=source,
        total_tools=0,
        readonly_tools=[],
        blocked_tools=blocked or [],
        evidences=[],
        has_valid_time_meta=False,
        recommended_action=action,
        summary_line=summary,
        retryable=retryable,
    )


def _probe_args(
    decision: ProbeToolDecision, tool: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    if decision.matched_template != "small_page_overview":
        return {}
    schema = tool.get("inputSchema") if isinstance(tool, Mapping) else None
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return {}
    args: dict[str, Any] = {}
    for key in properties:
        normalized = str(key).replace("-", "_").casefold()
        if normalized in {"limit", "page_size", "pagesize", "size"}:
            args[str(key)] = 5
        elif normalized in {"page", "offset"}:
            args[str(key)] = 0 if normalized == "offset" else 1
    return args


async def _maybe_revalidate(revalidate: Revalidate | None, source: ProactiveSource) -> None:
    if revalidate is None:
        return
    result = revalidate(source)
    if inspect.isawaitable(result):
        await result


async def _close_runtime(runtime: ProbeRuntime | None) -> None:
    closer = getattr(runtime, "aclose", None)
    if not callable(closer):
        return
    closed = closer()
    if inspect.isawaitable(closed):
        await closed


def source_still_authorized(
    connector_service: ConnectorService,
    source: ProactiveSource,
    *,
    user_id: int | None = None,
) -> bool:
    if user_id is not None and int(source.user_id) != int(user_id):
        return False
    if source.trust_state in {"auth_expired", "unavailable"}:
        return False
    if source.source_kind == "enterprise_mcp":
        store = connector_service.enterprise_mcp_store()
        name = source.mcp_server_name or store.server_name(source.entry_id, user_id=source.user_id)
        return store.callable_entry(source.user_id, name) is not None
    if source.source_kind == "custom_mcp":
        configs = connector_service.custom_harness_configs(source.user_id)
        return source.mcp_server_name in configs
    if source.source_kind == "builtin_connector":
        names = set(connector_service.list_active_mcp_server_names(source.user_id))
        return source.mcp_server_name in names
    return True


def enterprise_mcp_needs_reauthorization(
    connector_service: ConnectorService, source: ProactiveSource, *, user_id: int
) -> bool:
    if source.user_id != user_id:
        return False
    store = connector_service.enterprise_mcp_store()
    state = store.state(user_id)
    if not state["allow_use"] or source.entry_id in state["local_disabled"]:
        return False
    return any(
        item["mcp_server_name"] == source.mcp_server_name
        and item["status"] == "active"
        and not item["has_credentials"]
        for item in store.instances(user_id, set())
    )


def _spec_binding(spec: Mapping[str, Any]) -> str:
    payload = {
        "url": str(spec.get("url") or ""),
        "headers": dict(spec.get("headers") or {}),
        "transport": str(spec.get("transport") or ""),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class HttpProbeRuntime:
    """Read-only streamable HTTP MCP runtime. Unknown stdio is never launched."""

    def __init__(
        self,
        specs: Mapping[str, dict[str, Any]],
        *,
        revalidate: Revalidate | None = None,
        timeout: float = PROBE_TIMEOUT_SECONDS,
        concurrency: int = PROBE_CONCURRENCY,
        connector_service: ConnectorService | None = None,
        user_id: int | None = None,
        enterprise_sync: Any | None = None,
    ) -> None:
        self._specs = dict(specs)
        self._revalidate = revalidate
        self._timeout = timeout
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._connector_service = connector_service
        self._user_id = user_id
        self._enterprise_sync = enterprise_sync
        self._sessions: dict[str, dict[str, Any]] = {}

    def _assert_user(self, source: ProactiveSource) -> None:
        if self._user_id is not None and int(source.user_id) != int(self._user_id):
            raise PermissionError("source user mismatch")

    async def _fresh_spec(self, source: ProactiveSource) -> dict[str, Any]:
        if source.transport == "stdio" and not source.known_builtin_stdio:
            raise RuntimeError("unknown stdio command; auto-launch blocked")
        specs = self._specs
        if self._connector_service is not None and self._user_id is not None:
            specs = await self._connector_service.mcp_configs_for_user(self._user_id)
        spec = specs.get(source.mcp_server_name) if isinstance(specs, Mapping) else None
        if not isinstance(spec, dict) or not spec:
            raise RuntimeError("MCP binding unavailable")
        transport = str(spec.get("transport") or "")
        if transport == "stdio":
            raise RuntimeError("stdio probe runtime is disabled")
        url = str(spec.get("url") or "").strip()
        if not url:
            raise RuntimeError("HTTP MCP url missing")
        return spec

    async def _authorize(self, source: ProactiveSource) -> dict[str, Any]:
        self._assert_user(source)
        await _maybe_revalidate(self._revalidate, source)
        spec = await self._fresh_spec(source)
        if source.source_kind == "enterprise_mcp":
            if self._enterprise_sync is None or self._connector_service is None:
                raise ProbeRoundAborted("enterprise MCP live authorization unavailable")
            fingerprint = self._connector_service.enterprise_mcp_fingerprint(
                source.user_id, source.mcp_server_name, spec
            )
            if not fingerprint:
                raise ProbeRoundAborted("enterprise MCP binding changed")
            from octop.infra.connectors.accounts.actor import authenticated_vault_actor

            with authenticated_vault_actor(source.user_id):
                await self._enterprise_sync.check_call(
                    source.user_id, source.mcp_server_name, fingerprint
                )
        return spec

    def _assert_owner(self, held: Mapping[str, Any]) -> None:
        owner = held.get("owner")
        current = asyncio.current_task()
        if owner is not None and current is not None and owner is not current:
            raise ProbeRoundAborted("MCP session must be used by the task that opened it")

    async def _close_held(self, key: str) -> None:
        held = self._sessions.pop(key, None)
        if held is None:
            return
        self._assert_owner(held)
        await held["stack"].aclose()

    async def _session(self, source: ProactiveSource, spec: dict[str, Any], *, reopen: bool) -> Any:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        key = source.mcp_server_name or source.source_id
        binding = _spec_binding(spec)
        held = self._sessions.get(key)
        if held is not None and held.get("binding") == binding:
            self._assert_owner(held)
            return held["session"]
        if held is not None and not reopen:
            raise ProbeRoundAborted("MCP binding changed; abort probe round")
        if held is not None:
            await self._close_held(key)
        headers = {str(k): str(v) for k, v in dict(spec.get("headers") or {}).items()}
        headers.setdefault("Accept", "application/json, text/event-stream")
        stack = AsyncExitStack()
        try:
            read, write, _sid = await stack.enter_async_context(
                streamablehttp_client(
                    str(spec["url"]),
                    headers=headers,
                    timeout=self._timeout,
                    sse_read_timeout=self._timeout,
                )
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
        except BaseException:
            await stack.aclose()
            raise
        self._sessions[key] = {
            "stack": stack,
            "session": session,
            "binding": binding,
            "tools": {},
            "owner": asyncio.current_task(),
        }
        return session

    async def list_tools(self, source: ProactiveSource) -> list[dict[str, Any]]:
        spec = await self._authorize(source)
        async with self._semaphore:
            async with asyncio.timeout(self._timeout):
                session = await self._session(source, spec, reopen=True)
                listed = await _list_tools(session)
        tools = [item for item in listed if isinstance(item, dict)]
        _reject_duplicate_tool_names(tools)
        key = source.mcp_server_name or source.source_id
        held = self._sessions.get(key)
        if held is not None:
            held["tools"] = {str(item.get("name") or ""): item for item in tools}
        return tools

    async def call_tool(
        self, source: ProactiveSource, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        spec = await self._authorize(source)
        key = source.mcp_server_name or source.source_id
        held = self._sessions.get(key)
        if held is None or held.get("binding") != _spec_binding(spec):
            raise ProbeRoundAborted("MCP binding changed; abort probe round")
        self._assert_owner(held)
        tool = (held.get("tools") or {}).get(tool_name)
        if source.trust_state in {"auth_expired", "unavailable", "blocked_write"}:
            raise PermissionError("source is not eligible for call_tool")
        allowed = (
            isinstance(tool, dict) and decide_probe_tool(tool, entry_id=source.entry_id).allowed
        )
        if not allowed:
            raise PermissionError("call_tool policy recheck failed")
        async with self._semaphore:
            async with asyncio.timeout(self._timeout):
                session = await self._session(source, spec, reopen=False)
                return await session.call_tool(tool_name, arguments)

    async def aclose(self) -> None:
        for key in list(self._sessions):
            await self._close_held(key)


_LIST_TOOLS_MAX_PAGES = 8


def _reject_duplicate_tool_names(tools: Sequence[Mapping[str, Any]]) -> None:
    seen: set[str] = set()
    for item in tools:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if name in seen:
            raise ProbeRoundAborted("ambiguous duplicate tool names")
        seen.add(name)


def _page_next_cursor(page: Any) -> str | None:
    raw = getattr(page, "nextCursor", None)
    if raw is None and isinstance(page, Mapping):
        raw = page.get("nextCursor")
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ProbeRoundAborted("MCP tool catalog cursor is invalid")
    return raw


async def _list_tools(session: Any) -> list[dict[str, Any]]:
    collected: list[Any] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_LIST_TOOLS_MAX_PAGES):
        try:
            page = await session.list_tools(cursor=cursor)
        except ProbeRoundAborted:
            raise
        except Exception as exc:
            raise ProbeRoundAborted("MCP tool catalog listing failed") from exc
        tools = getattr(page, "tools", None)
        if tools is None:
            raise ProbeRoundAborted("MCP tool catalog page is invalid")
        collected.extend(list(tools))
        nxt = _page_next_cursor(page)
        if nxt is None:
            listed = normalize_tools(collected)
            _reject_duplicate_tool_names(listed)
            return listed
        if nxt in seen_cursors:
            raise ProbeRoundAborted("MCP tool catalog cursor loop")
        seen_cursors.add(nxt)
        cursor = nxt
    raise ProbeRoundAborted("MCP tool catalog truncated")


async def build_http_probe_runtime(
    connector_service: ConnectorService,
    user_id: int,
    *,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    concurrency: int = PROBE_CONCURRENCY,
    enterprise_sync: Any | None = None,
) -> HttpProbeRuntime:
    specs = await connector_service.mcp_configs_for_user(user_id)
    http_specs = {
        name: spec
        for name, spec in specs.items()
        if isinstance(spec, dict) and str(spec.get("transport") or "") != "stdio"
    }

    def _revalidate(source: ProactiveSource) -> None:
        if not source_still_authorized(connector_service, source, user_id=user_id):
            if source.user_id == user_id and source.source_kind == "enterprise_mcp":
                raise ProbeRoundAborted("enterprise MCP authorization could not be revalidated")
            raise PermissionError("source authorization recheck failed")

    return HttpProbeRuntime(
        http_specs,
        revalidate=_revalidate,
        timeout=timeout,
        concurrency=concurrency,
        connector_service=connector_service,
        user_id=user_id,
        enterprise_sync=enterprise_sync,
    )


def _apply_health_fingerprint(source: ProactiveSource, listed: Sequence[Mapping[str, Any]]) -> None:
    source.schema_fingerprint = schema_fingerprint_for(
        endpoint=source.endpoint or source.config_fingerprint,
        tools=listed,
        extra={"config": source.config_fingerprint},
    )


async def run_first_day_health_check(
    source: ProactiveSource,
    *,
    runtime: ProbeRuntime | None = None,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    concurrency: int = PROBE_CONCURRENCY,
    revalidate: Revalidate | None = None,
) -> SourceHealthReport:
    """R6/E3 first-day check. Sources that fail locks 1–3 are never invoked."""
    del concurrency
    if source.trust_state == "auth_expired":
        source.reason = "auth expired; no probe"
        return _blocked_report(
            source,
            action="auth_expired",
            summary=f"{source.display_name}：授权已过期，未探测",
            retryable=True,
        )
    if source.trust_state == "unavailable":
        source.reason = source.reason or "source unavailable; no probe"
        return _blocked_report(
            source,
            action="blocked",
            summary=f"{source.display_name}：源不可用，未探测",
            retryable=True,
        )
    if source.trust_state == "blocked_write":
        source.reason = source.reason or "blocked_write; no probe"
        return _blocked_report(
            source, action="blocked", summary=f"{source.display_name}：写工具源已阻断，未探测"
        )
    if source.source_kind in {"enterprise_expert", "local_expert"}:
        return SourceHealthReport(
            source=source,
            total_tools=0,
            readonly_tools=[],
            blocked_tools=[],
            evidences=[],
            has_valid_time_meta=False,
            recommended_action="candidate_manual_review",
            summary_line=f"{source.display_name}：专家源已入册，绑定 MCP 另行体检",
        )
    if source.transport == "stdio" and not stdio_auto_launch_allowed(
        transport=source.transport, known_builtin=source.known_builtin_stdio
    ):
        source.trust_state = "candidate_unverified"
        source.reason = "unknown stdio command; auto-launch blocked"
        return _blocked_report(
            source,
            action="candidate_manual_review",
            summary=f"{source.display_name}：未知 stdio 命令，禁止自动拉起",
        )
    if runtime is None:
        source.trust_state = "candidate_unverified"
        source.reason = "no probe runtime"
        return _blocked_report(
            source,
            action="candidate_manual_review",
            summary=f"{source.display_name}：无探测器，保留待复核",
        )

    listed: list[dict[str, Any]]
    try:
        await _maybe_revalidate(revalidate, source)
        async with asyncio.timeout(timeout):
            listed = await runtime.list_tools(source)
    except PermissionError as exc:
        source.trust_state = "auth_expired"
        source.reason = sanitize_payload(str(exc) or "authorization recheck failed")
        await _close_runtime(runtime)
        return _blocked_report(
            source,
            action="auth_expired",
            summary=f"{source.display_name}：授权复核失败，未探测",
            retryable=True,
        )
    except ProbeRoundAborted as exc:
        source.trust_state = "candidate_unverified"
        source.reason = sanitize_payload(str(exc) or "tool listing aborted")
        await _close_runtime(runtime)
        return _blocked_report(
            source,
            action="candidate_manual_review",
            summary=f"{source.display_name}：工具清单异常，本轮体检中止",
            retryable=True,
        )
    except Exception as exc:
        source.trust_state = "unavailable"
        source.reason = sanitize_payload(str(exc) or "tool listing failed")
        await _close_runtime(runtime)
        return _blocked_report(
            source,
            action="blocked",
            summary=f"{source.display_name}：工具清单不可用",
            retryable=True,
        )
    except BaseException:
        await _close_runtime(runtime)
        raise

    try:
        _reject_duplicate_tool_names(listed)
    except ProbeRoundAborted as exc:
        source.trust_state = "candidate_unverified"
        source.reason = sanitize_payload(str(exc) or "ambiguous duplicate tool names")
        await _close_runtime(runtime)
        return _blocked_report(
            source,
            action="candidate_manual_review",
            summary=f"{source.display_name}：工具清单存在同名歧义，本轮体检中止",
        )

    decisions = [decide_probe_tool(tool, entry_id=source.entry_id) for tool in listed]
    allowed = [item for item in decisions if item.allowed]
    blocked = [
        {"tool_name": item.tool_name, "reason": item.reason}
        for item in decisions
        if not item.allowed
    ]
    missing_annotations = any(
        (not item.allowed) and "readOnlyHint missing" in item.reason for item in decisions
    )
    _apply_health_fingerprint(source, listed)

    if not allowed:
        if missing_annotations:
            source.trust_state = "candidate_unverified"
            source.reason = "missing annotations; candidate_unverified"
            action: RecommendedAction = "candidate_manual_review"
            summary = f"{source.display_name}：缺只读注解，待人工复核"
        else:
            source.trust_state = "blocked_write"
            source.reason = "no readonly probe candidate passed locks 1-3"
            action = "blocked"
            summary = f"{source.display_name}：无通过只读铁锁的探针，已阻断"
        await _close_runtime(runtime)
        return SourceHealthReport(
            source=source,
            total_tools=len(listed),
            readonly_tools=[],
            blocked_tools=blocked,
            evidences=[],
            has_valid_time_meta=False,
            recommended_action=action,
            summary_line=summary,
        )

    tools_by_name = {str(item.get("name") or ""): item for item in listed}
    evidences: list[ProbeEvidence] = []
    verified_snapshots: list[tuple[ProbeEvidence, dict[str, Any]]] = []

    async def _one(decision: ProbeToolDecision) -> ProbeEvidence:
        try:
            await _maybe_revalidate(revalidate, source)
            async with asyncio.timeout(timeout):
                payload = await runtime.call_tool(
                    source,
                    decision.tool_name,
                    _probe_args(decision, tools_by_name.get(decision.tool_name)),
                )
            body, is_error, unwrap_error = unwrap_probe_payload(payload)
            evidence = evidence_from_payload(
                source_id=source.source_id,
                source_name=source.display_name,
                tool_name=decision.tool_name,
                payload=payload,
                ok=not is_error,
                error=unwrap_error,
            )
            snapshot = body.get("proactive_snapshot") if isinstance(body, dict) else None
            if (
                evidence.ok
                and evidence.watermark_status == "verified"
                and isinstance(snapshot, dict)
            ):
                verified_snapshots.append((evidence, snapshot))
            return evidence
        except ProbeRoundAborted:
            raise
        except PermissionError as exc:
            return evidence_from_payload(
                source_id=source.source_id,
                source_name=source.display_name,
                tool_name=decision.tool_name,
                payload="",
                ok=False,
                error=str(exc),
            )
        except Exception as exc:
            return evidence_from_payload(
                source_id=source.source_id,
                source_name=source.display_name,
                tool_name=decision.tool_name,
                payload="",
                ok=False,
                error=str(exc),
            )

    try:
        for item in allowed:
            evidences.append(await _one(item))
    except ProbeRoundAborted as exc:
        source.trust_state = "candidate_unverified"
        source.reason = sanitize_payload(str(exc) or "MCP binding changed")
        await _close_runtime(runtime)
        return _blocked_report(
            source,
            action="candidate_manual_review",
            summary=f"{source.display_name}：会话绑定已变化，本轮体检中止",
            retryable=True,
        )
    except BaseException:
        await _close_runtime(runtime)
        raise

    has_meta = any(item.watermark_status == "verified" for item in evidences)
    source.has_time_meta_support = has_meta if evidences else None
    if evidences and all(item.ok for item in evidences):
        source.trust_state = "trusted_readonly"
        source.reason = "readonly probes succeeded"
        action = "ready_for_onboarding"
        summary = f"{source.display_name}：只读体检通过，可进入接入"
        if not has_meta:
            summary = f"{source.display_name}：只读体检完成，外部新 MCP（口径待核）"
    elif evidences:
        source.trust_state = "candidate_unverified"
        source.reason = "readonly probe failed"
        action = "candidate_manual_review"
        summary = f"{source.display_name}：只读探针失败，待复核"
    else:
        source.trust_state = "candidate_unverified"
        source.reason = "readonly candidates identified; probe runtime not invoked"
        action = "candidate_manual_review"
        summary = f"{source.display_name}：已识别只读探针，尚未执行"

    await _close_runtime(runtime)

    return SourceHealthReport(
        source=source,
        total_tools=len(listed),
        readonly_tools=[item.tool_name for item in allowed],
        blocked_tools=blocked,
        evidences=evidences,
        has_valid_time_meta=has_meta,
        recommended_action=action,
        summary_line=summary,
        verified_snapshots=verified_snapshots,
    )
