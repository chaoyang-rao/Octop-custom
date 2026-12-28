"""P3-A slice A: dynamic MCP discovery, readonly locks, first-day health check."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import Tool, ToolAnnotations
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.agents.settings.profile import dump_id_list
from octop.infra.connectors.builder import mcp_server_name
from octop.infra.connectors.custom_mcp import (
    custom_mcp_schema_fingerprint,
    custom_mcp_source_id,
    merge_preserved_oauth,
)
from octop.infra.connectors.proactive_discovery import (
    HttpProbeRuntime,
    ProactiveSource,
    ProbeRoundAborted,
    build_http_probe_runtime,
    discover_proactive_sources,
    run_first_day_health_check,
    schema_fingerprint_for,
)
from octop.infra.connectors.proactive_policy import (
    EXTERNAL_MCP_LABEL,
    PAYLOAD_LIMIT_BYTES,
    decide_probe_tool,
    evidence_from_payload,
    parse_time_meta,
    sanitize_payload,
    unwrap_probe_payload,
)
from octop.infra.connectors.probe import normalize_tools, tool_record
from octop.infra.errors import ErrorCode, OctopError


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
        self.tool_args: list[dict[str, Any]] = []

    async def list_tools(self, source: ProactiveSource) -> list[dict[str, Any]]:
        del source
        self.list_calls += 1
        return list(self.tools)

    async def call_tool(
        self, source: ProactiveSource, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        del source
        self.tool_calls.append(tool_name)
        self.tool_args.append(dict(arguments))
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


_CST = timezone(timedelta(hours=8))


def _fresh_watermark() -> str:
    return datetime.now(_CST).replace(microsecond=0).isoformat(timespec="seconds")


def _parent_id(node: Any, user_id: int) -> str:
    row = node.services.connector_repo.get_by_user_kind(user_id, "custom-mcp")
    assert row is not None
    return str(row.instance_id)


def _discover(node: Any, user_id: int, **kwargs: Any) -> list[ProactiveSource]:
    return discover_proactive_sources(
        user_id,
        services=node.services,
        connector_service=node.connector,
        **kwargs,
    )


def _by_kind(sources: list[ProactiveSource], kind: str) -> list[ProactiveSource]:
    return [item for item in sources if item.source_kind == kind]


async def test_enterprise_revalidation_failure_is_retryable_without_expiring_grant(
    node: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await authorize(node)
    uid = node.alice.id
    [source] = _by_kind(_discover(node, uid), "enterprise_mcp")
    runtime = await build_http_probe_runtime(node.connector, uid, enterprise_sync=node.sync)
    original = node.connector.enterprise_mcp_fingerprint
    monkeypatch.setattr(node.connector, "enterprise_mcp_fingerprint", lambda *_a: None)
    changed = await run_first_day_health_check(source, runtime=runtime)
    assert changed.retryable and changed.recommended_action == "candidate_manual_review"
    assert changed.source.reason == "enterprise MCP binding changed"
    monkeypatch.setattr(node.connector, "enterprise_mcp_fingerprint", original)

    node.client.fetch_mcp_catalog.side_effect = OctopError.localized(
        ErrorCode.ENTERPRISE_LOGIN_REQUIRED
    )
    login_missing = await run_first_day_health_check(replace(source), runtime=runtime)
    assert login_missing.retryable and login_missing.source.trust_state == "unavailable"
    assert node.store.state(uid)["sync_error"] == ErrorCode.ENTERPRISE_LOGIN_REQUIRED.value
    assert node.store.authorized(uid, node.store.desired_entry(uid, source.entry_id))
    denied = await run_first_day_health_check(source, runtime=runtime)
    assert denied.retryable and denied.recommended_action == "candidate_manual_review"
    assert denied.source.reason == "enterprise MCP authorization could not be revalidated"
    assert not denied.evidences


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

    alice_parent = _parent_id(node, node.alice.id)
    bob_parent = _parent_id(node, node.bob.id)
    custom_ids = {item.source_id for item in _by_kind(sources, "custom_mcp")}
    assert f"custom:{alice_parent}:peer-stable" in custom_ids
    assert f"custom:{alice_parent}:stdio-stable" in custom_ids
    assert f"custom:{bob_parent}:shared-stable" in custom_ids
    assert f"custom:{bob_parent}:private-stable" not in custom_ids

    renamed = dict(node.connector.get_custom_servers(node.alice.id))
    renamed["peer-http"] = {
        **renamed["peer-http"],
        "display_name": "改名后的同事看板",
    }
    node.connector.put_custom_servers(node.alice.id, renamed)
    after_rename = _discover(node, node.alice.id)
    peer = next(
        item for item in after_rename if item.source_id == f"custom:{alice_parent}:peer-stable"
    )
    assert peer.display_name == "改名后的同事看板"
    old_fp = peer.schema_fingerprint

    renamed["peer-http"] = {
        **renamed["peer-http"],
        "url": "https://peer.example/mcp-v2",
    }
    node.connector.put_custom_servers(node.alice.id, renamed)
    previous = {item.source_id: item for item in after_rename}
    peer_before = previous[f"custom:{alice_parent}:peer-stable"]
    peer_before.trust_state = "trusted_readonly"
    after_schema = _discover(node, node.alice.id, previous=previous)
    peer_after = next(
        item for item in after_schema if item.source_id == f"custom:{alice_parent}:peer-stable"
    )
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
    watermark = _fresh_watermark()
    runtime = FakeRuntime(
        tools=[_tool("health"), _tool("delete_all", readonly=False)],
        payloads={
            "health": {
                "ok": True,
                "_time_meta": {
                    "watermark": watermark,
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
    assert report.evidences[0].watermark == watermark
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
    assert len(cleaned.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES
    evidence = evidence_from_payload(
        source_id="custom:x",
        source_name="x",
        tool_name="health",
        payload={"blob": "a" * (PAYLOAD_LIMIT_BYTES + 50)},
        ok=True,
    )
    assert len(evidence.payload_excerpt.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES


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


def test_missing_annotations_are_denied_even_for_legacy_names() -> None:
    denied_legacy = decide_probe_tool(_tool("dj_overview", readonly=None), entry_id="dianjian")
    denied_get = decide_probe_tool(_tool("get_overview", readonly=None), entry_id="quality")
    assert denied_legacy.allowed is False
    assert denied_get.allowed is False


def test_custom_source_id_helper_prefers_persistent_id() -> None:
    assert (
        custom_mcp_source_id("renamed", {"persistent_id": "keep-me"}, parent_instance_id="parent-a")
        == "custom:parent-a:keep-me"
    )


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


def test_p0_conflicting_annotations_and_nested_schema_are_denied() -> None:
    conflict = _tool("health")
    conflict["readOnlyHint"] = True
    conflict["annotations"] = {"readOnlyHint": False}
    assert decide_probe_tool(conflict).allowed is False
    both = _tool("health", readonly=True, destructive=True)
    assert decide_probe_tool(both).allowed is False
    nested_object = _tool(
        "health",
        schema={
            "type": "object",
            "properties": {
                "filter": {
                    "type": "object",
                    "properties": {"sql": {"type": "string"}},
                }
            },
        },
    )
    nested_array = _tool(
        "overview",
        schema={
            "type": "object",
            "properties": {
                "rows": {
                    "type": "array",
                    "items": {"type": "object", "properties": {"command": {"type": "string"}}},
                }
            },
        },
    )
    nested_anyof = _tool(
        "status",
        schema={"anyOf": [{"type": "object", "properties": {"url": {"type": "string"}}}]},
    )
    nested_oneof = _tool(
        "summary",
        schema={"oneOf": [{"type": "object", "properties": {"user_id": {"type": "string"}}}]},
    )
    assert decide_probe_tool(nested_object).allowed is False
    assert decide_probe_tool(nested_array).allowed is False
    assert decide_probe_tool(nested_anyof).allowed is False
    assert decide_probe_tool(nested_oneof).allowed is False


async def test_p0_health_check_uses_runtime_tools_list_only() -> None:
    assert "tools" not in inspect.signature(run_first_day_health_check).parameters
    runtime = FakeRuntime(tools=[_tool("health", readonly=None)])
    report = await run_first_day_health_check(_source(), runtime=runtime)
    assert runtime.list_calls == 1
    assert runtime.tool_calls == []
    assert report.readonly_tools == []
    assert report.recommended_action != "ready_for_onboarding"


async def test_p0_terminal_states_never_enter_runtime_or_get_rewritten() -> None:
    runtime = FakeRuntime(tools=[_tool("health")])
    for state in ("auth_expired", "unavailable", "blocked_write"):
        source = _source(trust_state=state, schema_fingerprint="old", config_fingerprint="old")
        report = await run_first_day_health_check(source, runtime=runtime)
        assert runtime.list_calls == 0
        assert runtime.tool_calls == []
        assert report.source.trust_state == state
        assert report.recommended_action != "ready_for_onboarding"
    drifted = _source(
        trust_state="auth_expired",
        schema_fingerprint="old",
        config_fingerprint="old",
    )
    current = _source(
        trust_state="auth_expired",
        schema_fingerprint="new",
        config_fingerprint="new",
    )
    from octop.infra.connectors.proactive_discovery import _apply_previous

    _apply_previous(current, {current.source_id: drifted})
    assert current.trust_state == "auth_expired"
    unavailable = _source(
        trust_state="unavailable",
        schema_fingerprint="new",
        config_fingerprint="new",
    )
    _apply_previous(
        unavailable,
        {
            unavailable.source_id: _source(
                trust_state="unavailable",
                schema_fingerprint="old",
                config_fingerprint="old",
            )
        },
    )
    assert unavailable.trust_state == "unavailable"


async def test_p0_revalidate_before_list_and_call_and_endpoint_change_drops_oauth(
    node: Any,
) -> None:
    runtime = FakeRuntime(tools=[_tool("health")], payloads={"health": {"ok": True}})

    def deny(_source: ProactiveSource) -> None:
        raise PermissionError("revoked")

    denied = await run_first_day_health_check(_source(), runtime=runtime, revalidate=deny)
    assert runtime.list_calls == 0
    assert denied.source.trust_state == "auth_expired"

    calls = {"n": 0}

    def revoke_after_list(_source: ProactiveSource) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise PermissionError("revoked")

    runtime2 = FakeRuntime(tools=[_tool("health")], payloads={"health": {"ok": True}})
    failed = await run_first_day_health_check(
        _source(), runtime=runtime2, revalidate=revoke_after_list
    )
    assert runtime2.list_calls == 1
    assert runtime2.tool_calls == []
    assert failed.recommended_action != "ready_for_onboarding"

    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
                "persistent_id": "peer-stable",
            }
        },
    )
    node.connector.apply_custom_server_oauth(
        node.alice.id,
        "peer-http",
        {"access_token": "old-token", "oauth_client_id": "cid"},
        issuer="https://peer.example",
        resource="https://peer.example/mcp",
    )
    before = _discover(node, node.alice.id)
    parent = _parent_id(node, node.alice.id)
    prior = next(item for item in before if item.source_id == f"custom:{parent}:peer-stable")
    prior.trust_state = "trusted_readonly"
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp-v2",
                "persistent_id": "peer-stable",
            }
        },
    )
    stored = node.connector.get_custom_servers(node.alice.id)["peer-http"]
    assert "oauth" not in stored or not stored.get("oauth", {}).get("access_token")
    after = _discover(node, node.alice.id, previous={prior.source_id: prior})
    changed = next(item for item in after if item.source_id == prior.source_id)
    assert changed.trust_state == "candidate_unverified"
    assert changed.schema_fingerprint != prior.schema_fingerprint


async def test_p1_call_tool_result_is_error_never_ready() -> None:
    runtime = FakeRuntime(
        tools=[_tool("health")],
        payloads={
            "health": {
                "isError": True,
                "content": [{"type": "text", "text": "upstream failed"}],
                "structuredContent": {
                    "_time_meta": {
                        "watermark": _fresh_watermark(),
                        "completeness": "verified",
                    }
                },
            }
        },
    )
    report = await run_first_day_health_check(_source(), runtime=runtime)
    assert report.evidences[0].ok is False
    assert report.recommended_action != "ready_for_onboarding"
    body, is_error, error = unwrap_probe_payload(runtime.payloads["health"])
    assert is_error is True
    assert error
    assert body["_time_meta"]["completeness"] == "verified"


def test_p1_time_meta_rejects_bad_dates_incomplete_and_stale() -> None:
    watermark = _fresh_watermark()
    bad = parse_time_meta({"_time_meta": {"watermark": "yesterday", "completeness": "verified"}})
    assert bad is None
    incomplete = parse_time_meta(
        {"_time_meta": {"watermark": watermark, "complete": False, "completeness": "verified"}}
    )
    assert incomplete is not None
    assert incomplete["verified"] is False
    unverified = parse_time_meta(
        {"_time_meta": {"watermark": watermark, "completeness": "partial"}}
    )
    assert unverified is not None
    assert unverified["verified"] is False
    missing = parse_time_meta({"_time_meta": {"watermark": watermark}})
    assert missing is not None
    assert missing["verified"] is False
    stale = parse_time_meta(
        {
            "_time_meta": {
                "watermark": "2020-01-01T00:00:00+08:00",
                "completeness": "verified",
            }
        }
    )
    assert stale is not None
    assert stale["stale"] is True
    assert stale["verified"] is False
    evidence = evidence_from_payload(
        source_id="custom:x",
        source_name="x",
        tool_name="health",
        payload={"_time_meta": {"watermark": watermark, "complete": False}},
        ok=True,
    )
    assert evidence.watermark_status != "verified"


def test_p1_sanitizer_strips_inline_traceback_and_caps_bytes() -> None:
    dirty_error = 'failed Traceback (most recent call last): File "app.py", line 9 boom'
    evidence = evidence_from_payload(
        source_id="custom:x",
        source_name="x",
        tool_name="health",
        payload=dirty_error,
        ok=False,
        error=dirty_error,
    )
    assert evidence.error is not None
    assert "Traceback" not in evidence.error
    assert "Traceback" not in evidence.payload_excerpt
    huge = "汉" * 20000
    cleaned = sanitize_payload(huge)
    assert cleaned.endswith("…[truncated]")
    assert len(cleaned.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES


async def test_p1_persistent_id_is_parent_scoped_and_inherited_on_save(node: Any) -> None:
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
                "persistent_id": "same-name",
            }
        },
    )
    node.connector.put_custom_servers(
        node.bob.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://bob.example/mcp",
                "persistent_id": "same-name",
                "shared": True,
            }
        },
    )
    alice_parent = _parent_id(node, node.alice.id)
    bob_parent = _parent_id(node, node.bob.id)
    alice_ids = {item.source_id for item in _discover(node, node.alice.id)}
    assert f"custom:{alice_parent}:same-name" in alice_ids
    assert f"custom:{bob_parent}:same-name" in alice_ids
    stored = node.connector.get_custom_servers(node.alice.id)["peer-http"]["persistent_id"]
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
                "display_name": "改名",
            }
        },
    )
    assert node.connector.get_custom_servers(node.alice.id)["peer-http"]["persistent_id"] == stored
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-renamed": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
            }
        },
    )
    renamed = node.connector.get_custom_servers(node.alice.id)["peer-renamed"]
    assert renamed["persistent_id"] != stored
    assert renamed["persistent_id"] == "peer-renamed"
    merged = merge_preserved_oauth(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
                "persistent_id": "keep-me",
            }
        },
    )
    assert merged["peer-http"]["persistent_id"] == "keep-me"


async def test_p1_cer_fail_close_without_authoritative_status(node: Any) -> None:
    await authorize(node)
    node.services.agent_repo.create(
        agent_id="cer_quality01",
        user_id=node.alice.id,
        name="企业质量专家",
        mcp_servers=dump_id_list([]),
        config_json='{"enterprise_resource":{"resource_id":"quality"}}',
    )
    closed = _discover(node, node.alice.id)
    assert all(item.source_id != "cer:cer_quality01" for item in closed)
    revoked = _discover(
        node,
        node.alice.id,
        enterprise_resources=SimpleNamespace(
            status=lambda _user: {
                "resources": [
                    {
                        "kind": "expert",
                        "target_id": "cer_quality01",
                        "enabled": False,
                        "paused": False,
                    }
                ]
            }
        ),
        enterprise_user=node.alice,
    )
    assert all(item.source_id != "cer:cer_quality01" for item in revoked)
    allowed = _discover(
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
    assert any(item.source_id == "cer:cer_quality01" for item in allowed)


async def test_p1_fingerprint_is_deterministic_and_updates_with_zero_passed_tools() -> None:
    tools = [_tool("health"), _tool("status")]
    first = schema_fingerprint_for(endpoint="HTTPS://Peer.Example/mcp/", tools=tools)
    second = schema_fingerprint_for(
        endpoint="https://peer.example/mcp/", tools=list(reversed(tools))
    )
    assert first == second
    assert first != schema_fingerprint_for(endpoint="https://peer.example/mcp", tools=tools)
    assert first != schema_fingerprint_for(
        endpoint="https://peer.example/mcp/?tenant=b", tools=tools
    )
    runtime = FakeRuntime(tools=[_tool("health")])
    source = _source(endpoint="https://peer.example/mcp", config_fingerprint="cfg")
    report = await run_first_day_health_check(source, runtime=runtime)
    assert report.source.schema_fingerprint == schema_fingerprint_for(
        endpoint="https://peer.example/mcp",
        tools=[_tool("health")],
        extra={"config": "cfg"},
    )
    empty = FakeRuntime(tools=[_tool("delete_all", readonly=False)])
    blocked = _source(endpoint="https://peer.example/mcp", config_fingerprint="cfg")
    before = blocked.schema_fingerprint
    report_empty = await run_first_day_health_check(blocked, runtime=empty)
    assert report_empty.readonly_tools == []
    assert blocked.schema_fingerprint != before
    assert blocked.trust_state == "blocked_write"


async def test_p1_http_probe_runtime_lists_and_refuses_stdio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = SimpleNamespace(
        tools=[
            Tool(
                name="health",
                description="alive",
                inputSchema={"type": "object", "properties": {}},
                annotations=ToolAnnotations(readOnlyHint=True),
            )
        ]
    )

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> None:
            return None

        async def list_tools(self, cursor: str | None = None) -> Any:
            del cursor
            return listed

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            del arguments
            return {"ok": True, "tool": name}

    class _Client:
        async def __aenter__(self) -> tuple[object, object, Any]:
            return object(), object(), lambda: None

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda *_args, **_kwargs: _Client(),
    )
    monkeypatch.setattr("mcp.ClientSession", lambda *_args, **_kwargs: _Session())
    runtime = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        timeout=1,
        concurrency=1,
    )
    source = _source(mcp_server_name="peer-http")
    tools = await runtime.list_tools(source)
    assert tools[0]["name"] == "health"
    assert tools[0]["annotations"]["readOnlyHint"] is True
    payload = await runtime.call_tool(source, "health", {})
    assert payload["ok"] is True
    await runtime.aclose()
    with pytest.raises(RuntimeError, match="stdio"):
        await runtime.list_tools(_source(transport="stdio", mcp_server_name="peer-http"))

    denied = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        revalidate=lambda _source: (_ for _ in ()).throw(PermissionError("no")),
    )
    with pytest.raises(PermissionError):
        await denied.list_tools(source)


def test_r2_schema_depth_and_unreviewed_keywords_fail_close() -> None:
    deep: dict[str, Any] = {"type": "object", "properties": {}}
    cursor = deep
    for index in range(14):
        nxt: dict[str, Any] = {"type": "object", "properties": {}}
        cursor["properties"][f"n{index}"] = nxt
        cursor = nxt
    assert decide_probe_tool(_tool("health", schema=deep)).allowed is False
    assert decide_probe_tool(_tool("health", schema={"$ref": "#/$defs/x"})).allowed is False
    assert (
        decide_probe_tool(
            _tool("health", schema={"if": {"type": "object"}, "then": {"type": "object"}})
        ).allowed
        is False
    )
    assert decide_probe_tool(_tool("health", schema={"not": {"type": "string"}})).allowed is False


def test_r2_probe_keeps_conflicting_top_level_and_nested_hints() -> None:
    record = tool_record(
        {
            "name": "health",
            "description": "alive",
            "readOnlyHint": True,
            "annotations": {"readOnlyHint": False},
            "inputSchema": {"type": "object", "properties": {}},
        }
    )
    assert record is not None
    assert record["readOnlyHint"] is True
    assert record["annotations"]["readOnlyHint"] is False
    assert decide_probe_tool(record).allowed is False


async def test_r2_probe_args_only_use_declared_schema_fields() -> None:
    runtime = FakeRuntime(
        tools=[
            _tool(
                "overview",
                schema={"type": "object", "properties": {"limit": {"type": "integer"}}},
            )
        ]
    )
    await run_first_day_health_check(_source(), runtime=runtime)
    assert runtime.tool_calls == ["overview"]
    assert runtime.tool_args == [{"limit": 5}]


async def test_r2_http_runtime_reuses_one_session_and_rechecks_call_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed = {"n": 0}
    listed = SimpleNamespace(
        tools=[
            Tool(
                name="health",
                description="alive",
                inputSchema={"type": "object", "properties": {}},
                annotations=ToolAnnotations(readOnlyHint=True),
            ),
            Tool(
                name="delete_all",
                description="wipe",
                inputSchema={"type": "object", "properties": {}},
                annotations=ToolAnnotations(readOnlyHint=False),
            ),
        ]
    )

    class _Session:
        def __init__(self) -> None:
            constructed["n"] += 1

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> None:
            return None

        async def list_tools(self, cursor: str | None = None) -> Any:
            del cursor
            return listed

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            del arguments
            return {"ok": True, "tool": name}

    class _Client:
        async def __aenter__(self) -> tuple[object, object, Any]:
            return object(), object(), lambda: None

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda *_args, **_kwargs: _Client(),
    )
    monkeypatch.setattr("mcp.ClientSession", lambda *_args, **_kwargs: _Session())
    runtime = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        user_id=1,
    )
    source = _source(mcp_server_name="peer-http")
    await runtime.list_tools(source)
    await runtime.call_tool(source, "health", {})
    assert constructed["n"] == 1
    with pytest.raises(PermissionError, match="policy"):
        await runtime.call_tool(source, "delete_all", {})
    with pytest.raises(PermissionError, match="user"):
        await runtime.list_tools(_source(mcp_server_name="peer-http", user_id=2))
    await runtime.aclose()


async def test_r2_query_change_drops_oauth_and_changes_fingerprint(node: Any) -> None:
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp?tenant=a",
                "persistent_id": "peer-stable",
            }
        },
    )
    node.connector.apply_custom_server_oauth(
        node.alice.id,
        "peer-http",
        {"access_token": "old-token", "oauth_client_id": "cid"},
        issuer="https://peer.example",
        resource="https://peer.example/mcp?tenant=a",
    )
    before = custom_mcp_schema_fingerprint(
        node.connector.get_custom_servers(node.alice.id)["peer-http"]
    )
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp?tenant=b",
                "persistent_id": "peer-stable",
            }
        },
    )
    stored = node.connector.get_custom_servers(node.alice.id)["peer-http"]
    assert stored["url"] == "https://peer.example/mcp?tenant=b"
    assert "oauth" not in stored or not stored.get("oauth", {}).get("access_token")
    assert custom_mcp_schema_fingerprint(stored) != before


async def test_r2_legacy_missing_persistent_id_is_deterministic(node: Any) -> None:
    node.connector.put_custom_servers(
        node.alice.id,
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
    )
    first = node.connector.get_custom_servers(node.alice.id)["peer-http"]["persistent_id"]
    second = node.connector.get_custom_servers(node.alice.id)["peer-http"]["persistent_id"]
    assert first == second == "peer-http"
    parent = _parent_id(node, node.alice.id)
    ids = {item.source_id for item in _discover(node, node.alice.id)}
    assert f"custom:{parent}:peer-http" in ids


async def test_r2_business_false_and_cutoff_fields() -> None:
    runtime = FakeRuntime(
        tools=[_tool("health")],
        payloads={"health": {"ok": False, "success": True, "rows": []}},
    )
    report = await run_first_day_health_check(_source(), runtime=runtime)
    assert report.evidences[0].ok is False
    assert report.recommended_action != "ready_for_onboarding"
    watermark = _fresh_watermark()
    meta = parse_time_meta({"_time_meta": {"data_cutoff": watermark, "completeness": "verified"}})
    assert meta is not None
    assert meta["verified"] is True
    partial = evidence_from_payload(
        source_id="custom:x",
        source_name="x",
        tool_name="health",
        payload={"_time_meta": {"cutoff_at": watermark, "completeness": "partial"}},
        ok=True,
    )
    assert partial.watermark_status == "unknown_external_mcp"
    assert partial.watermark is None


def test_r2_sanitize_walks_nested_python_and_js_stacks() -> None:
    payload = {
        "error": 'Traceback (most recent call last):\n  File "app.py", line 3\nValueError: boom',
        "detail": ["at handler (app.js:10:2)", "ok"],
    }
    cleaned = sanitize_payload(payload)
    assert "Traceback" not in cleaned
    assert "app.js:10:2" not in cleaned
    assert "handler" not in cleaned or "[traceback stripped]" in cleaned


def test_final_sdk_tool_object_keeps_top_level_conflict() -> None:
    tool = Tool.model_validate(
        {
            "name": "health",
            "description": "alive",
            "inputSchema": {"type": "object", "properties": {}},
            "readOnlyHint": False,
            "annotations": {"readOnlyHint": True},
        }
    )
    assert not isinstance(tool, dict)
    record = tool_record(tool)
    assert record is not None
    assert record["readOnlyHint"] is False
    assert record["annotations"]["readOnlyHint"] is True
    assert decide_probe_tool(record).allowed is False
    listed = normalize_tools([tool])
    assert listed[0]["readOnlyHint"] is False
    assert decide_probe_tool(listed[0]).allowed is False


async def test_final_binding_change_aborts_without_new_call_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed = {"n": 0}
    calls = {"n": 0}
    listed = SimpleNamespace(
        tools=[
            Tool(
                name="health",
                description="alive",
                inputSchema={"type": "object", "properties": {}},
                annotations=ToolAnnotations(readOnlyHint=True),
            )
        ]
    )

    class _Session:
        def __init__(self) -> None:
            constructed["n"] += 1

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> None:
            return None

        async def list_tools(self, cursor: str | None = None) -> Any:
            del cursor
            return listed

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            del name, arguments
            calls["n"] += 1
            return {"ok": True}

    class _Client:
        async def __aenter__(self) -> tuple[object, object, Any]:
            return object(), object(), lambda: None

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda *_args, **_kwargs: _Client(),
    )
    monkeypatch.setattr("mcp.ClientSession", lambda *_args, **_kwargs: _Session())
    specs = {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}}
    runtime = HttpProbeRuntime(specs, user_id=1)
    source = _source(mcp_server_name="peer-http")
    await runtime.list_tools(source)
    specs["peer-http"]["url"] = "https://peer.example/mcp-v2"
    with pytest.raises(ProbeRoundAborted):
        await runtime.call_tool(source, "health", {})
    assert constructed["n"] == 1
    assert calls["n"] == 0
    await runtime.aclose()

    flipping = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        user_id=1,
    )
    original_list = flipping.list_tools

    async def _list_then_flip(src: ProactiveSource) -> list[dict[str, Any]]:
        tools = await original_list(src)
        flipping._specs["peer-http"]["url"] = "https://peer.example/mcp-v2"
        return tools

    flipping.list_tools = _list_then_flip  # type: ignore[method-assign]
    report = await run_first_day_health_check(source, runtime=flipping)
    assert report.recommended_action != "ready_for_onboarding"
    assert calls["n"] == 0
    await flipping.aclose()


async def test_final_legacy_read_and_first_save_keep_source_id(node: Any) -> None:
    parent = ""
    node.connector.put_custom_servers(
        node.alice.id,
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
    )
    parent = _parent_id(node, node.alice.id)
    fallback = custom_mcp_source_id(
        "peer-http",
        {"transport": "streamable_http", "url": "https://peer.example/mcp"},
        parent_instance_id=parent,
    )
    stored = node.connector.get_custom_servers(node.alice.id)["peer-http"]
    saved = custom_mcp_source_id("peer-http", stored, parent_instance_id=parent)
    assert fallback == saved == f"custom:{parent}:peer-http"
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-renamed": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp",
                "persistent_id": "peer-http",
            }
        },
    )
    renamed = node.connector.get_custom_servers(node.alice.id)["peer-renamed"]
    assert custom_mcp_source_id("peer-renamed", renamed, parent_instance_id=parent) == saved
    ids = {item.source_id for item in _discover(node, node.alice.id)}
    assert saved in ids


def test_final_js_stack_frames_without_function_names() -> None:
    dirty = "\n".join(
        [
            "at /app/foo.js:12:3",
            "at file:///opt/app/bar.js:4:5",
            "at https://cdn.example/app.js:1:2",
        ]
    )
    cleaned = sanitize_payload(dirty)
    assert "/app/foo.js:12:3" not in cleaned
    assert "file:///opt/app/bar.js:4:5" not in cleaned
    assert "https://cdn.example/app.js:1:2" not in cleaned
    assert len(cleaned.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES


async def test_closeout_duplicate_tool_names_are_ambiguous_and_never_called() -> None:
    runtime = FakeRuntime(tools=[_tool("health"), _tool("health")])
    report = await run_first_day_health_check(_source(), runtime=runtime)
    assert runtime.tool_calls == []
    assert report.recommended_action != "ready_for_onboarding"
    assert report.evidences == []


async def test_closeout_cancelled_error_closes_entered_contexts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = {"client": 0, "session": 0}

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            closed["session"] += 1

        async def initialize(self) -> None:
            raise asyncio.CancelledError()

    class _Client:
        async def __aenter__(self) -> tuple[object, object, Any]:
            return object(), object(), lambda: None

        async def __aexit__(self, *_args: object) -> None:
            closed["client"] += 1

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda *_args, **_kwargs: _Client(),
    )
    monkeypatch.setattr("mcp.ClientSession", lambda *_args, **_kwargs: _Session())
    runtime = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        user_id=1,
    )
    with pytest.raises(asyncio.CancelledError):
        await runtime.list_tools(_source(mcp_server_name="peer-http"))
    assert closed["session"] == 1
    assert closed["client"] == 1
    await runtime.aclose()


def test_closeout_windows_and_node_stack_frames() -> None:
    dirty = "\n".join(
        [
            r"at C:\app\a.js:1:2",
            "at node:internal/timers:1:2",
        ]
    )
    cleaned = sanitize_payload({"error": dirty, "ok": False})
    assert r"C:\app\a.js:1:2" not in cleaned
    assert "node:internal/timers:1:2" not in cleaned
    assert len(cleaned.encode("utf-8")) <= PAYLOAD_LIMIT_BYTES


async def test_final_cross_page_duplicate_tool_names_never_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}
    pages = {
        None: SimpleNamespace(
            tools=[
                Tool(
                    name="health",
                    description="alive",
                    inputSchema={"type": "object", "properties": {}},
                    annotations=ToolAnnotations(readOnlyHint=True),
                )
            ],
            nextCursor="page-2",
        ),
        "page-2": SimpleNamespace(
            tools=[
                Tool(
                    name="health",
                    description="alive-again",
                    inputSchema={"type": "object", "properties": {}},
                    annotations=ToolAnnotations(readOnlyHint=True),
                )
            ],
            nextCursor=None,
        ),
    }

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> None:
            return None

        async def list_tools(self, cursor: str | None = None) -> Any:
            return pages[cursor]

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            del name, arguments
            calls["n"] += 1
            return {"ok": True}

    class _Client:
        async def __aenter__(self) -> tuple[object, object, Any]:
            return object(), object(), lambda: None

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda *_args, **_kwargs: _Client(),
    )
    monkeypatch.setattr("mcp.ClientSession", lambda *_args, **_kwargs: _Session())
    runtime = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        user_id=1,
    )
    report = await run_first_day_health_check(_source(mcp_server_name="peer-http"), runtime=runtime)
    assert calls["n"] == 0
    assert report.recommended_action != "ready_for_onboarding"
    assert report.evidences == []
    await runtime.aclose()


async def test_final_whitespace_cursor_cross_page_duplicates_never_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}
    seen_cursors: list[str | None] = []
    pages = {
        None: SimpleNamespace(
            tools=[
                Tool(
                    name="health",
                    description="alive",
                    inputSchema={"type": "object", "properties": {}},
                    annotations=ToolAnnotations(readOnlyHint=True),
                )
            ],
            nextCursor=" ",
        ),
        " ": SimpleNamespace(
            tools=[
                Tool(
                    name="health",
                    description="alive-again",
                    inputSchema={"type": "object", "properties": {}},
                    annotations=ToolAnnotations(readOnlyHint=True),
                )
            ],
            nextCursor="",
        ),
    }

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def initialize(self) -> None:
            return None

        async def list_tools(self, cursor: str | None = None) -> Any:
            seen_cursors.append(cursor)
            return pages[cursor]

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            del name, arguments
            calls["n"] += 1
            return {"ok": True}

    class _Client:
        async def __aenter__(self) -> tuple[object, object, Any]:
            return object(), object(), lambda: None

        async def __aexit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client",
        lambda *_args, **_kwargs: _Client(),
    )
    monkeypatch.setattr("mcp.ClientSession", lambda *_args, **_kwargs: _Session())
    runtime = HttpProbeRuntime(
        {"peer-http": {"transport": "streamable_http", "url": "https://peer.example/mcp"}},
        user_id=1,
    )
    report = await run_first_day_health_check(_source(mcp_server_name="peer-http"), runtime=runtime)
    assert seen_cursors == [None, " "]
    assert calls["n"] == 0
    assert report.recommended_action != "ready_for_onboarding"
    assert report.evidences == []
    await runtime.aclose()


async def test_final_legacy_rename_keeps_id_and_credentials(node: Any) -> None:
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-http": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp?tenant=a",
                "headers": {"Authorization": "Bearer stored-secret"},
            }
        },
    )
    node.connector.apply_custom_server_oauth(
        node.alice.id,
        "peer-http",
        {"access_token": "old-token", "oauth_client_id": "cid"},
        issuer="https://peer.example",
        resource="https://peer.example/mcp?tenant=a",
    )
    stored = node.connector.get_custom_servers(node.alice.id)["peer-http"]
    fallback_id = str(stored.get("persistent_id") or "peer-http")
    node.connector.put_custom_servers(
        node.alice.id,
        {
            "peer-renamed": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp?tenant=a",
                "persistent_id": fallback_id,
                "headers": {"Authorization": "********"},
            }
        },
    )
    renamed = node.connector.get_custom_servers(node.alice.id)["peer-renamed"]
    assert renamed["persistent_id"] == fallback_id
    assert renamed["headers"]["Authorization"] == "Bearer stored-secret"
    assert renamed["oauth"]["access_token"] == "old-token"
    merged = merge_preserved_oauth(
        {
            "peer-moved": {
                "transport": "streamable_http",
                "url": "https://peer.example/mcp/?tenant=a",
                "persistent_id": fallback_id,
            }
        },
        {"peer-renamed": renamed},
    )
    assert "oauth" not in merged["peer-moved"]
