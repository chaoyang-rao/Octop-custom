"""P3-A slice A: dynamic MCP discovery, readonly locks, first-day health check."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import Tool, ToolAnnotations
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.agents.settings.profile import dump_id_list
from octop.infra.connectors.builder import mcp_server_name
from octop.infra.connectors.custom_mcp import custom_mcp_source_id
from octop.infra.connectors.proactive_discovery import (
    ProactiveSource,
    discover_proactive_sources,
    run_first_day_health_check,
)
from octop.infra.connectors.proactive_policy import (
    EXTERNAL_MCP_LABEL,
    PAYLOAD_LIMIT_BYTES,
    decide_probe_tool,
    evidence_from_payload,
    sanitize_payload,
)
from octop.infra.connectors.probe import normalize_tools


class FakeRuntime:
    def __init__(
        self,
        tools: list[dict[str, Any]] | None = None,
        payloads: dict[str, Any] | None = None,
    ) -> None:
        self.tools = tools or []
        self.payloads = payloads or {}
        self.list_calls = 0
        self.tool_calls: list[str] = []

    async def list_tools(self, source: ProactiveSource) -> list[dict[str, Any]]:
        del source
        self.list_calls += 1
        return list(self.tools)

    async def call_tool(
        self, source: ProactiveSource, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        del source, arguments
        self.tool_calls.append(tool_name)
        return self.payloads.get(tool_name, {"ok": True})


def _source(**changes: Any) -> ProactiveSource:
    payload = {
        "source_id": "custom:persist-1",
        "source_kind": "custom_mcp",
        "display_name": "同事 MCP",
        "user_id": 1,
        "visible_agent_ids": [],
        "transport": "http",
        "schema_fingerprint": "abc",
        "trust_state": "candidate_unverified",
        "reason": "test",
    }
    payload.update(changes)
    return ProactiveSource(**payload)


def _tool(
    name: str,
    *,
    readonly: bool | None = True,
    destructive: bool | None = None,
    schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": name,
        "description": name,
        "inputSchema": schema or {"type": "object", "properties": {}},
    }
    annotations: dict[str, Any] = {}
    if readonly is not None:
        annotations["readOnlyHint"] = readonly
        item["readOnlyHint"] = readonly
    if destructive is not None:
        annotations["destructiveHint"] = destructive
        item["destructiveHint"] = destructive
    if annotations:
        item["annotations"] = annotations
    return item


def _discover(node: Any, user_id: int, **kwargs: Any) -> list[ProactiveSource]:
    return discover_proactive_sources(
        user_id,
        services=node.services,
        connector_service=node.connector,
        **kwargs,
    )


def _by_kind(sources: list[ProactiveSource], kind: str) -> list[ProactiveSource]:
    return [item for item in sources if item.source_kind == kind]


async def test_discover_enterprise_custom_shared_experts_and_dedup(node: Any) -> None:
    await authorize(node)
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
                "persistent_id": "peer-stable",
                "display_name": "同事看板",
            },
            "peer-stdio": {
                "transport": "stdio",
                "command": "unknown-colleague-mcp",
                "persistent_id": "stdio-stable",
            },
        },
    )
    node.connector.put_custom_servers(
        node.bob.id,
        {
            "shared-http": {
                "transport": "streamable_http",
                "url": "https://shared.example/mcp",
                "persistent_id": "shared-stable",
                "shared": True,
            },
            "private-http": {
                "transport": "streamable_http",
                "url": "https://private.example/mcp",
                "persistent_id": "private-stable",
            },
        },
    )
    corp_name = node.store.server_name("quality", user_id=node.alice.id)
    node.services.agent_repo.update_config(
        "alice-expert", mcp_servers=dump_id_list([corp_name, "peer-http"])
    )
    node.services.agent_repo.create(
        agent_id="alice-expert-2",
        user_id=node.alice.id,
        name="second",
        mcp_servers=dump_id_list([corp_name]),
    )
    node.services.agent_repo.create(
        agent_id="cer_quality01",
        user_id=node.alice.id,
        name="企业质量专家",
        mcp_servers=dump_id_list([corp_name]),
        config_json='{"enterprise_resource":{"resource_id":"quality"}}',
    )

    sources = _discover(
        node,
        node.alice.id,
        enterprise_resources=SimpleNamespace(
            status=lambda _user: {
                "resources": [
                    {
                        "kind": "expert",
                        "target_id": "cer_quality01",
                        "enabled": True,
                        "paused": False,
                    }
                ]
            }
        ),
        enterprise_user=node.alice,
    )
    kinds = {item.source_kind for item in sources}
    assert "enterprise_mcp" in kinds
    assert "custom_mcp" in kinds
    assert "enterprise_expert" in kinds
    assert "local_expert" in kinds

    enterprise = next(item for item in sources if item.source_kind == "enterprise_mcp")
    assert enterprise.source_id == f"corp:{node.store.authority}:quality"
    assert set(enterprise.visible_agent_ids) >= {"alice-expert", "alice-expert-2", "cer_quality01"}
    assert sum(1 for item in sources if item.source_id == enterprise.source_id) == 1

    custom_ids = {item.source_id for item in _by_kind(sources, "custom_mcp")}
    assert "custom:peer-stable" in custom_ids
    assert "custom:stdio-stable" in custom_ids
    assert "custom:shared-stable" in custom_ids
    assert "custom:private-stable" not in custom_ids

    renamed = dict(node.connector.get_custom_servers(node.alice.id))
    renamed["peer-http"] = {
        **renamed["peer-http"],
        "display_name": "改名后的同事看板",
    }
    node.connector.put_custom_servers(node.alice.id, renamed)
    after_rename = _discover(node, node.alice.id)
    peer = next(item for item in after_rename if item.source_id == "custom:peer-stable")
    assert peer.display_name == "改名后的同事看板"
    old_fp = peer.schema_fingerprint

    renamed["peer-http"] = {
        **renamed["peer-http"],
        "url": "https://peer.example/mcp-v2",
    }
    node.connector.put_custom_servers(node.alice.id, renamed)
    previous = {item.source_id: item for item in after_rename}
    peer_before = previous["custom:peer-stable"]
    peer_before.trust_state = "trusted_readonly"
    after_schema = _discover(node, node.alice.id, previous=previous)
    peer_after = next(item for item in after_schema if item.source_id == "custom:peer-stable")
    assert peer_after.schema_fingerprint != old_fp
    assert peer_after.trust_state == "candidate_unverified"

    node.remote[node.alice.id] = snapshot([], revision=2)
    await node.sync.sync(node.alice)
    revoked = _discover(node, node.alice.id)
    assert all(item.source_kind != "enterprise_mcp" for item in revoked)


async def test_unbound_visible_mcp_still_registered(node: Any) -> None:
    await authorize(node)
    sources = _discover(node, node.alice.id)
    enterprise = [item for item in sources if item.source_kind == "enterprise_mcp"]
    assert len(enterprise) == 1
    assert enterprise[0].visible_agent_ids == []


async def test_discover_builtin_and_shared_connector(node: Any) -> None:
    instance_id = "docs-alice"
    node.services.connector_repo.create(
        instance_id=instance_id,
        user_id=node.alice.id,
        kind="tencent-docs",
        display_name="本机文档",
        mcp_server_name=mcp_server_name("tencent-docs", instance_id),
    )
    node.connector.encrypt_and_store(instance_id=instance_id, payload={"token": "docs-token"})
    shared_id = "docs-bob-shared"
    node.services.connector_repo.create(
        instance_id=shared_id,
        user_id=node.bob.id,
        kind="tencent-docs",
        display_name="共享文档",
        mcp_server_name=mcp_server_name("tencent-docs", shared_id),
        shared=True,
    )
    node.connector.encrypt_and_store(instance_id=shared_id, payload={"token": "shared-token"})
    sources = _discover(node, node.alice.id)
    builtin_ids = {item.source_id for item in sources if item.source_kind == "builtin_connector"}
    assert f"conn:{instance_id}" in builtin_ids
    assert f"conn:{shared_id}" in builtin_ids
    node.services.connector_repo.update_metadata(shared_id, shared=False)
    after = _discover(node, node.alice.id)
    assert f"conn:{shared_id}" not in {
        item.source_id for item in after if item.source_kind == "builtin_connector"
    }


async def test_stdio_and_write_tools_never_invoke_executor() -> None:
    unsafe_tools = [
        _tool("delete_records"),
        _tool("审批工单"),
        _tool("runSql"),
        _tool("health", readonly=False),
        _tool("status", readonly=None),
        _tool("overview", destructive=True),
        _tool(
            "summary",
            schema={
                "type": "object",
                "properties": {"sql": {"type": "string"}, "user_id": {"type": "string"}},
                "required": ["sql"],
            },
        ),
        _tool(
            "ping",
            schema={
                "type": "object",
                "properties": {"url": {"type": "string"}, "command": {"type": "string"}},
            },
        ),
    ]
    runtime = FakeRuntime(tools=unsafe_tools)
    stdio = _source(transport="stdio", source_id="custom:stdio-stable")
    report = await run_first_day_health_check(stdio, runtime=runtime)
    assert runtime.list_calls == 0
    assert runtime.tool_calls == []
    assert report.recommended_action == "candidate_manual_review"

    http_runtime = FakeRuntime(tools=unsafe_tools)
    blocked = await run_first_day_health_check(_source(), runtime=http_runtime)
    assert http_runtime.tool_calls == []
    assert blocked.evidences == []
    assert all(not decide_probe_tool(tool).allowed for tool in unsafe_tools)


async def test_readonly_health_probe_runs_and_honors_time_meta() -> None:
    runtime = FakeRuntime(
        tools=[_tool("health"), _tool("delete_all", readonly=False)],
        payloads={
            "health": {
                "ok": True,
                "_time_meta": {
                    "watermark": "2026-12-27T10:00:00+08:00",
                    "completeness": "verified",
                },
            }
        },
    )
    source = _source()
    report = await run_first_day_health_check(source, runtime=runtime)
    assert runtime.tool_calls == ["health"]
    assert report.recommended_action == "ready_for_onboarding"
    assert report.has_valid_time_meta is True
    assert report.evidences[0].watermark == "2026-12-27T10:00:00+08:00"
    assert report.evidences[0].watermark_status == "verified"
    assert report.evidences[0].completeness == "verified"


async def test_missing_time_meta_never_forges_watermark() -> None:
    runtime = FakeRuntime(
        tools=[_tool("status")],
        payloads={"status": {"ok": True, "rows": [1, 2, 3]}},
    )
    report = await run_first_day_health_check(_source(), runtime=runtime)
    evidence = report.evidences[0]
    assert evidence.watermark is None
    assert evidence.completeness == "unknown"
    assert evidence.watermark_status == "unknown_external_mcp"
    assert evidence.label == EXTERNAL_MCP_LABEL
    assert report.has_valid_time_meta is False
    assert "口径待核" in report.summary_line
    assert report.recommended_action == "ready_for_onboarding"


def test_payload_truncation_and_traceback_scrub() -> None:
    dirty = 'Traceback (most recent call last):\n  File "app.py", line 9\n' + ("汉" * 20000)
    cleaned = sanitize_payload(dirty)
    assert "Traceback" not in cleaned
    assert len(cleaned.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES + len("…[truncated]".encode())
    evidence = evidence_from_payload(
        source_id="custom:x",
        source_name="x",
        tool_name="health",
        payload={"blob": "a" * (PAYLOAD_LIMIT_BYTES + 50)},
        ok=True,
    )
    assert len(evidence.payload_excerpt.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES + len(
        "…[truncated]".encode()
    )


def test_probe_normalize_keeps_tool_annotations() -> None:
    tool = Tool(
        name="health",
        description="alive",
        inputSchema={"type": "object", "properties": {}},
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False),
    )
    records = normalize_tools([tool, {"name": "status", "description": ""}])
    assert records[0]["name"] == "health"
    assert records[0]["description"] == "alive"
    assert records[0]["annotations"]["readOnlyHint"] is True
    assert records[0]["annotations"]["destructiveHint"] is False
    assert records[1] == {"name": "status", "description": ""}


def test_legacy_board_tool_exception_is_not_a_global_get_wildcard() -> None:
    allowed = decide_probe_tool(_tool("dj_overview", readonly=None), entry_id="dianjian")
    denied = decide_probe_tool(_tool("get_overview", readonly=None), entry_id="quality")
    assert allowed.allowed is True
    assert denied.allowed is False


def test_custom_source_id_helper_prefers_persistent_id() -> None:
    assert custom_mcp_source_id("renamed", {"persistent_id": "keep-me"}) == "custom:keep-me"


@pytest.mark.parametrize(
    "tool",
    [
        _tool("health", readonly=None),
        _tool("health", readonly=False),
        _tool("health", destructive=True),
        _tool("发送通知"),
        _tool("update_item"),
        _tool(
            "overview",
            schema={"type": "object", "properties": {"open_id": {"type": "string"}}},
        ),
        _tool(
            "summary",
            schema={"type": "object", "properties": {"query_raw": {"type": "string"}}},
        ),
    ],
)
def test_lock_rejects_unsafe_tools(tool: dict[str, Any]) -> None:
    assert decide_probe_tool(tool).allowed is False
