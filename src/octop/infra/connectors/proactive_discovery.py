"""Four-way dynamic discovery of colleague MCPs and first-day health checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, Protocol

from octop.infra.agents.settings.profile import id_list_from_row
from octop.infra.connectors.catalog import get_catalog_entry
from octop.infra.connectors.custom_mcp import (
    CUSTOM_MCP_KIND,
    custom_mcp_allows_auto_probe,
    custom_mcp_schema_fingerprint,
    custom_mcp_source_id,
    extract_servers,
    is_custom_mcp_kind,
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
    stdio_auto_launch_allowed,
)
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

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("mcp_server_name", None)
        payload.pop("entry_id", None)
        payload.pop("known_builtin_stdio", None)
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
    if not previous:
        return
    prior = previous.get(source.source_id)
    if prior is None:
        return
    if prior.schema_fingerprint != source.schema_fingerprint:
        source.trust_state = "candidate_unverified"
        source.reason = "schema_fingerprint changed; prior admission invalidated"
        source.has_time_meta_support = None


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
        source = ProactiveSource(
            source_id=source_id,
            source_kind="enterprise_mcp",
            display_name=str(item.get("display_name") or entry.display_name),
            user_id=user_id,
            visible_agent_ids=[],
            transport=transport,
            schema_fingerprint=entry_fingerprint(entry),
            trust_state=trust,
            reason=reason,
            mcp_server_name=str(item.get("mcp_server_name") or ""),
            entry_id=entry_id,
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
                reason = (
                    "custom shared MCP awaiting readonly review"
                    if custom_mcp_allows_auto_probe(spec)
                    else "unknown stdio command; auto-launch blocked"
                )
                source = ProactiveSource(
                    source_id=custom_mcp_source_id(
                        local_name, spec, parent_instance_id=parent_instance
                    ),
                    source_kind="custom_mcp",
                    display_name=str(item.get("display_name") or local_name),
                    user_id=user_id,
                    visible_agent_ids=[],
                    transport=transport,
                    schema_fingerprint=custom_mcp_schema_fingerprint(spec),
                    trust_state="candidate_unverified",
                    reason=reason,
                    mcp_server_name=shared_mcp_server_name(parent_instance, local_name),
                )
            else:
                spec = owned_custom.get(server_name) or {}
                if not isinstance(spec, dict) or not server_enabled(spec):
                    continue
                transport = "stdio" if str(spec.get("transport") or "") == "stdio" else "http"
                reason = (
                    "custom MCP awaiting readonly review"
                    if custom_mcp_allows_auto_probe(spec)
                    else "unknown stdio command; auto-launch blocked"
                )
                source = ProactiveSource(
                    source_id=custom_mcp_source_id(server_name, spec, parent_instance_id=parent_id),
                    source_kind="custom_mcp",
                    display_name=server_display_name(server_name, spec),
                    user_id=user_id,
                    visible_agent_ids=[],
                    transport=transport,
                    schema_fingerprint=custom_mcp_schema_fingerprint(spec),
                    trust_state="candidate_unverified",
                    reason=reason,
                    mcp_server_name=server_name,
                )
            _apply_previous(source, previous)
            out.append(source)
            continue
        instance_id = str(item.get("instance_id") or "")
        if not instance_id or not item.get("has_credentials"):
            continue
        transport = _transport_for_catalog(kind)
        source = ProactiveSource(
            source_id=f"conn:{instance_id}",
            source_kind="builtin_connector",
            display_name=str(item.get("display_name") or kind),
            user_id=user_id,
            visible_agent_ids=[],
            transport=transport,
            schema_fingerprint=_fingerprint(
                {
                    "kind": kind,
                    "instance_id": instance_id,
                    "updated_at": item.get("updated_at"),
                    "mcp_server_name": item.get("mcp_server_name"),
                }
            ),
            trust_state="candidate_unverified",
            reason="builtin connector awaiting readonly review",
            mcp_server_name=str(item.get("mcp_server_name") or ""),
            known_builtin_stdio=transport == "stdio",
        )
        _apply_previous(source, previous)
        out.append(source)
    return out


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
    paused_targets = set()
    enabled_targets = set()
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
            if enterprise_status is not None and agent_id not in enabled_targets:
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
        source = ProactiveSource(
            source_id=(f"cer:{agent_id}" if enterprise else f"agent:{agent_id}"),
            source_kind="enterprise_expert" if enterprise else "local_expert",
            display_name=str(row.name or agent_id),
            user_id=user_id,
            visible_agent_ids=[agent_id],
            transport="unknown",
            schema_fingerprint=_fingerprint(
                {
                    "agent_id": agent_id,
                    "mcp_servers": id_list_from_row(row, "mcp_servers"),
                    "updated_at": getattr(row, "updated_at", 0),
                }
            ),
            trust_state="candidate_unverified",
            reason="expert source registered; MCP bindings probed separately",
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
    enterprise_status = None
    if enterprise_resources is not None and enterprise_user is not None:
        enterprise_status = enterprise_resources.status(enterprise_user)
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
    )


def _probe_args(decision: ProbeToolDecision) -> dict[str, Any]:
    if decision.matched_template == "small_page_overview":
        return {"limit": 5, "page_size": 5}
    return {}


async def run_first_day_health_check(
    source: ProactiveSource,
    *,
    runtime: ProbeRuntime | None = None,
    tools: list[dict[str, Any]] | None = None,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    concurrency: int = PROBE_CONCURRENCY,
) -> SourceHealthReport:
    """R6/E3 first-day check. Sources that fail locks 1–3 are never invoked."""
    if source.trust_state == "auth_expired":
        source.reason = "auth expired; no probe"
        return _blocked_report(
            source, action="auth_expired", summary=f"{source.display_name}：授权已过期，未探测"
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
    if runtime is None and tools is None:
        source.trust_state = "candidate_unverified"
        source.reason = "no probe runtime"
        return _blocked_report(
            source,
            action="candidate_manual_review",
            summary=f"{source.display_name}：无探测器，保留待复核",
        )

    listed: list[dict[str, Any]]
    try:
        async with asyncio.timeout(timeout):
            if tools is not None:
                listed = list(tools)
            else:
                assert runtime is not None
                listed = await runtime.list_tools(source)
    except Exception as exc:
        source.trust_state = "unavailable"
        source.reason = str(exc) or "tool listing failed"
        return _blocked_report(
            source, action="blocked", summary=f"{source.display_name}：工具清单不可用"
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

    evidences: list[ProbeEvidence] = []
    if runtime is not None:
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def _one(decision: ProbeToolDecision) -> ProbeEvidence:
            async with semaphore:
                try:
                    async with asyncio.timeout(timeout):
                        payload = await runtime.call_tool(
                            source, decision.tool_name, _probe_args(decision)
                        )
                    return evidence_from_payload(
                        source_id=source.source_id,
                        source_name=source.display_name,
                        tool_name=decision.tool_name,
                        payload=payload,
                        ok=True,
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

        evidences = list(await asyncio.gather(*[_one(item) for item in allowed]))

    has_meta = any(item.watermark_status == "verified" for item in evidences)
    source.has_time_meta_support = has_meta if evidences else None
    source.schema_fingerprint = _fingerprint(
        {
            "prior": source.schema_fingerprint,
            "tools": [
                {
                    "name": tool.get("name"),
                    "schema": tool.get("inputSchema"),
                    "annotations": tool.get("annotations"),
                }
                for tool in listed
            ],
        }
    )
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

    return SourceHealthReport(
        source=source,
        total_tools=len(listed),
        readonly_tools=[item.tool_name for item in allowed],
        blocked_tools=blocked,
        evidences=evidences,
        has_valid_time_meta=has_meta,
        recommended_action=action,
        summary_line=summary,
    )
