"""Compatibility relay stays within the selected local owner and intake start time."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

spec = importlib.util.spec_from_file_location(
    "meeting_relay", Path(__file__).parents[3] / "scripts/custom/meeting_intake_relay.py"
)
relay_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay_module)


def test_record_selector_and_payload_allowlist():
    path = "inbound/feishu-meetings/" + "a" * 24 + "/" + "b" * 24 + "/123/record.json"
    assert relay_module.relative_record(path) == path
    assert relay_module.relative_record("prefix/" + path) == path
    assert relay_module.relative_record("inbound/secrets/record.json") is None
    assert relay_module.relative_record(path + "/../private") is None
    assert relay_module.submission("expert", {"saved_at": 1, "lines": [{"text": "old"}]}, 2) is None
    value = relay_module.submission(
        "expert",
        {"saved_at": 3, "api_key": "private", "lines": [{"text": "new", "token": "private"}]},
        2,
    )
    assert value == {"agent_id": "expert", "record": {"saved_at": 3, "lines": [{"text": "new"}]}}


@pytest.mark.asyncio
async def test_relay_filters_other_owners_and_retries_without_persisting_content(
    company, monkeypatch
):
    node = company.nodes[0]
    s = node.server.services
    s.agent_repo.create(agent_id="own", user_id=node.user.id, name="own")
    other = s.user_repo.create(username="other", role="user")
    s.agent_repo.create(agent_id="foreign", user_id=other, name="foreign")
    for agent, user in [("own", node.user.id), ("foreign", other)]:
        s.repos.channel_repo.create(
            channel_id="channel-" + agent,
            agent_id=agent,
            user_id=user,
            kind="feishu",
            name=agent,
            config_json="{}",
        )
    home = node.server.paths.root
    (home / "custom-desktop-port").write_text("8088")
    path = "inbound/feishu-meetings/" + "a" * 24 + "/" + "b" * 24 + "/123/record.json"
    record = {
        "app_id": "fixture-app",
        "meeting_id": "123",
        "inviter_id": "fixture",
        "saved_at": 200,
        "status": "ended",
        "joined_at": 100,
        "meeting_started_at": 100,
        "lines": [{"key": "one", "timestamp": 101, "text": "private meeting fixture"}],
    }

    def respond(request):
        assert "/foreign/" not in request.url.path
        if request.url.path.endswith("/glob"):
            return httpx.Response(200, json=[{"path": path}])
        return httpx.Response(200, json={"content": json.dumps(record)})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        relay_module.httpx,
        "AsyncClient",
        lambda *a, **kw: original(*a, transport=httpx.MockTransport(respond), **kw),
    )
    checkpoint = home / "relay.json"
    relay = relay_module.Relay(home, node.user.id, "https://company.example", checkpoint, 150)
    remote = AsyncMock()

    async def call(method, path, **kwargs):
        if path.endswith("/session"):
            return {"subject": "fixture-subject"}
        if path.endswith("/access"):
            return {"enabled": True}
        return await remote(method, path, **kwargs)

    relay.enterprise = SimpleNamespace(
        _state=lambda _: {"subject": "fixture-subject", "token": "fixture-token"}, _remote=call
    )
    remote.side_effect = OSError("offline")
    with pytest.raises(OSError):
        await relay.once()
    assert not checkpoint.exists()
    remote.side_effect = None
    assert (await relay.once())["submitted"] == 1
    assert (await relay.once())["submitted"] == 0
    assert remote.await_count == 2
    assert "private meeting fixture" not in checkpoint.read_text()
    assert "fixture-token" not in checkpoint.read_text()
    relay.pool.connection.close()
