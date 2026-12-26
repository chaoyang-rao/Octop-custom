"""tests/integration/test_acp_api.py — ACP runner configuration API."""

from __future__ import annotations

import pytest


@pytest.fixture
async def env(env_acp_agent):
    yield env_acp_agent


async def test_acp_config_round_trip(env) -> None:
    c, _srv, auth, agent_id = env

    r = await c.get(f"/api/agents/{agent_id}/acp", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["tool_enabled"] is False
    assert "opencode" in body["runners"]

    payload = {
        "tool_enabled": True,
        "runners": {
            "opencode": {
                "enabled": True,
                "command": "opencode",
                "args": ["acp"],
                "env": {},
                "trusted": False,
                "tool_parse_mode": "update_detail",
                "stdio_buffer_limit_bytes": 52428800,
            },
        },
    }
    r = await c.put(f"/api/agents/{agent_id}/acp", headers=auth, json=payload)
    assert r.status_code == 200
    assert r.json()["tool_enabled"] is True
    assert r.json()["runners"]["opencode"]["enabled"] is True

    r = await c.get(f"/api/agents/{agent_id}/acp/opencode", headers=auth)
    assert r.status_code == 200
    assert r.json()["command"] == "opencode"


async def test_acp_custom_runner_crud(env) -> None:
    c, _srv, auth, agent_id = env

    runner = {
        "enabled": True,
        "command": "python",
        "args": ["-m", "my_runner"],
        "env": {"FOO": "bar"},
        "trusted": True,
        "tool_parse_mode": "call_title",
        "stdio_buffer_limit_bytes": 52428800,
    }
    r = await c.put(f"/api/agents/{agent_id}/acp/my_runner", headers=auth, json=runner)
    assert r.status_code == 200
    assert r.json()["env"]["FOO"] == "bar"

    r = await c.delete(f"/api/agents/{agent_id}/acp/my_runner", headers=auth)
    assert r.status_code == 204

    r = await c.get(f"/api/agents/{agent_id}/acp/my_runner", headers=auth)
    assert r.status_code == 404


async def test_acp_builtin_runner_cannot_delete(env) -> None:
    c, _srv, auth, agent_id = env
    r = await c.delete(f"/api/agents/{agent_id}/acp/opencode", headers=auth)
    assert r.status_code == 403


async def test_acp_tool_allowed_for_scoped_root_dir(env) -> None:
    """Directory sandbox does not block enabling outbound acp_runner."""
    c, _srv, auth, _agent_id = env
    from tests.support.auth import create_agent

    agent_id = await create_agent(
        c,
        auth,
        name="acp-scoped",
        config={
            "backend": {
                "type": "local_shell",
                "root_dir": "/tmp/octop-acp-scoped",
                "virtual_mode": True,
            }
        },
    )
    r = await c.put(
        f"/api/agents/{agent_id}/acp/tool",
        headers=auth,
        json={"tool_enabled": True},
    )
    assert r.status_code == 200
    assert r.json()["tool_enabled"] is True


@pytest.mark.parametrize("tool_enabled", [False, True])
async def test_owned_runners_preserve_tool_toggle_and_user_isolation(
    env, tool_enabled: bool
) -> None:
    from tests.support.auth import create_agent, create_user

    c, _srv, admin_auth, other_agent = env
    alice_auth = await create_user(c, admin_auth, username="alice")
    alice_agent = await create_agent(c, alice_auth, name="alice-acp", config={})
    path = f"/api/agents/{alice_agent}/acp-runners"
    admin_before = (await c.get("/api/acp", headers=admin_auth)).json()
    r = await c.put(
        f"/api/agents/{alice_agent}/acp/tool",
        headers=alice_auth,
        json={"tool_enabled": tool_enabled},
    )
    assert r.status_code == 200
    r = await c.put(
        path,
        headers=alice_auth,
        json={"runners": {"mine": {"command": "my-acp", "env": {"PERSONAL": "alice"}}}},
    )
    assert r.status_code == 200
    assert r.json()["runners"]["mine"]["env"] == {"PERSONAL": "alice"}
    assert (await c.get(path, headers=alice_auth)).json() == r.json()
    r = await c.get(f"/api/agents/{alice_agent}/acp", headers=alice_auth)
    assert r.json()["tool_enabled"] is tool_enabled
    assert (await c.get("/api/acp", headers=admin_auth)).json() == admin_before
    for method in ("GET", "PUT"):
        kwargs = {"json": {"runners": {}}} if method == "PUT" else {}
        r = await c.request(method, "/api/acp", headers=alice_auth, **kwargs)
        assert r.status_code == 403
        r = await c.request(
            method, f"/api/agents/{other_agent}/acp-runners", headers=alice_auth, **kwargs
        )
        assert r.status_code == 403
    assert (await c.get("/api/acp", headers=admin_auth)).json() == admin_before
