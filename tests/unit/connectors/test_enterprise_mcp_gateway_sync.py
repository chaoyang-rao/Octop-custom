import time
from unittest.mock import AsyncMock

import pytest
from tests.unit.connectors.test_enterprise_mcp_sync import definition, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.infra.connectors.enterprise_catalog import entry_fingerprint
from octop.infra.connectors.enterprise_mcp_protocol import gateway_url


@pytest.fixture
def gateway_node(node):
    entries = [
        definition(name, url=gateway_url(node.store.authority, name), auth_kind="none")
        for name in ["aftersales-quality", "quota-workbench", "negative-profit"]
    ]
    node.remote[node.alice.id] = snapshot(entries)
    node.client._state = lambda user_id: {"token": "company-identity-only"}

    async def grant(method, path, *, token, body, use_backup):
        assert method == "POST" and "/mcp/grants/" in path
        assert token == "company-identity-only"
        mode = body["auth_mode"]
        return node.store.authority, {
            "auth_mode": mode,
            "expires_at": str(int(time.time()) + 3600),
            **(
                {"username": "mcp_1", "password": "gateway-basic-private"}
                if mode == "basic"
                else {"token": "gateway-" + mode + "-private"}
            ),
        }

    node.client._remote_with_origin = AsyncMock(side_effect=grant)
    node.gateway_entries = entries
    return node


async def test_company_sign_in_automatically_connects_all_three_without_extra_inputs(gateway_node):
    node = gateway_node
    state = await node.sync.sync(node.alice)
    assert len(state["entries"]) == 3
    assert all(
        e["authorized"] and e["auth_modes"] == ["none", "bearer", "basic"] for e in state["entries"]
    )
    assert node.client._remote_with_origin.await_count == 3
    assert all(
        c["headers"]["Authorization"] == "Bearer gateway-none-private"
        for c in node.store.harness_configs(node.alice.id).values()
    )
    assert "gateway-none-private" not in str(state)
    assert all(e["selected_auth_mode"] == "none" for e in state["entries"])


@pytest.mark.parametrize("mode", ["none", "bearer", "basic"])
async def test_selected_mode_is_private_and_kept_after_sync(gateway_node, mode):
    node = gateway_node
    entry = node.gateway_entries[0]
    result = await node.sync.save_credentials(
        node.alice,
        entry["entry_id"],
        {},
        entry_fingerprint(entry),
        auth_mode=mode,
        use_company_identity=True,
    )
    item = next(e for e in result["entries"] if e["entry_id"] == entry["entry_id"])
    assert item["selected_auth_mode"] == mode and item["authorized"]
    before = node.client._remote_with_origin.await_count
    await node.sync.sync(node.alice)
    assert node.client._remote_with_origin.await_count == before
    assert "gateway-basic-private" not in str(node.store.state(node.alice.id))
    config = node.store.harness_configs(node.alice.id)[item["server_name"]]
    assert config["headers"]["Authorization"].startswith("Basic " if mode == "basic" else "Bearer ")


async def test_disconnected_gateway_is_not_silently_reconnected(gateway_node):
    node = gateway_node
    await node.sync.sync(node.alice)
    await node.sync.revoke_credentials(node.alice, "negative-profit")
    before = node.client._remote_with_origin.await_count
    result = await node.sync.sync(node.alice)
    entry = next(e for e in result["entries"] if e["entry_id"] == "negative-profit")
    assert not entry["authorized"] and entry["local_disabled"]
    assert node.client._remote_with_origin.await_count == before


@pytest.mark.parametrize("manual", [False, True])
async def test_catalog_fallback_routes_grant_probe_and_runtime_without_rewriting_identity(
    node, monkeypatch, manual
):
    import httpx

    from octop.infra.auth.enterprise import EnterpriseClient
    from octop.infra.connectors import enterprise_mcp_sync as sync_module
    from octop.infra.connectors.enterprise_mcp_store import EnterpriseMcpStore
    from octop.infra.errors import OctopError

    primary = "https://120.79.0.171:18443"
    domain = "https://octop.yongdeshang.cn"
    target = "aftersales-quality"
    entry = definition(target, url=gateway_url(primary, target), auth_kind="none")
    outside = definition("external", url="https://vendor.example/mcp", auth_kind="none")
    raw = snapshot([entry, outside])
    from dataclasses import replace

    node.server.config = replace(node.services.config, enterprise_authority_url=primary)
    node.server.services = replace(node.services, config=node.server.config)
    sync = sync_module.EnterpriseMcpSync(node.server)
    client = EnterpriseClient(node.server)
    monkeypatch.setattr(sync_module, "client_for", lambda _: client)
    monkeypatch.setattr(client, "authorize", AsyncMock(side_effect=lambda u, force: u))
    monkeypatch.setattr(
        client, "_state", lambda uid: {"token": "fixture-company", "subject": str(uid)}
    )
    blocked = True
    reject = False
    calls = []

    async def request(_, method, url, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer fixture-company"
        if method == "GET":
            assert url.endswith("/mcp/catalog")
            if blocked and url.startswith(primary):
                raise httpx.ConnectTimeout("offline")
            return httpx.Response(200, request=httpx.Request(method, url), json=raw)
        calls.append(url)
        assert kwargs["json"]["expected_fingerprint"] == entry_fingerprint(entry)
        return httpx.Response(
            403 if reject else 200,
            request=httpx.Request(method, url),
            json={
                "auth_mode": "none",
                "token": "fixture-gateway",
                "expires_at": str(int(time.time()) + 3600),
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    if manual:
        await sync._fetch(node.alice)
        await sync.revoke_credentials(node.alice, target)
        await sync.one_click(node.alice, target, entry_fingerprint(entry))
    else:
        await sync.sync(node.alice)
    uid = node.alice.id
    assert calls == [domain + "/api/enterprise/mcp/grants/" + target]
    name = sync.store.server_name(target, user_id=uid)
    spec = sync.store.harness_configs(uid)[name]
    assert spec == {
        "transport": "streamable_http",
        "url": gateway_url(domain, target),
        "headers": {"Authorization": "Bearer fixture-gateway"},
    }
    node.probe.assert_awaited_once_with(spec)
    assert sync.store.desired_entry(uid, target).url == entry["url"]
    assert (
        sync.store.harness_configs(uid)[sync.store.server_name("external", user_id=uid)]["url"]
        == outside["url"]
    )
    binding = sync.store.binding_for_spec(uid, name, spec)
    assert binding and sync.store.binding_for_spec(uid, name, {**spec, "url": entry["url"]}) == ""
    assert (
        EnterpriseMcpStore(
            node.services.settings_repo, node.services.secret_repo, primary
        ).harness_configs(uid)[name]
        == spec
    )
    assert client.authority == primary
    blocked = False
    node.registry.fail_next = True
    with pytest.raises(OctopError):
        await sync.sync(node.alice)
    assert sync.store.harness_configs(uid)[name] == spec
    await sync.sync(node.alice)
    assert sync.store.harness_configs(uid)[name]["url"] == entry["url"]
    assert sync.store.runtime_binding(uid, target) != binding and len(calls) == 1
    await sync.revoke_credentials(node.alice, target)
    await sync.sync(node.alice)
    assert name not in sync.store.harness_configs(uid)
    reject = True
    with pytest.raises(OctopError):
        await sync.one_click(node.alice, target, entry_fingerprint(entry))
    assert calls[1:] == [primary + "/api/enterprise/mcp/grants/" + target]
    assert name not in sync.store.harness_configs(uid)
