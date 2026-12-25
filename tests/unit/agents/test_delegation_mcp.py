"""Targeted tests for sync ask_agent delegation MCP mounting (#2943)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.infra.agents.manager import AgentManager
from octop.infra.agents.teams.team_manager import TeamManager, wire_host_dispatch


class _FakeRequest:
    def __init__(
        self,
        *,
        agent_id: str = "agent_b",
        user: str = "7",
        thread_id: str | None = "thr_peer",
        source: str = "ask_agent",
        configurable: dict[str, Any] | None = None,
        mcp_servers: list[str] | None = None,
    ) -> None:
        self.messages = "hello"
        self.agent_id = agent_id
        self.user = user
        self.thread_id = thread_id
        self.source = source
        self.model: str | None = None
        self.configurable = configurable
        self.mcp_servers = mcp_servers
        self.mcp_use_default = False
        self.conversation_mode: str | None = None


@pytest.mark.asyncio
async def test_wire_host_dispatch_prepares_member_before_call_agent_lookup() -> None:
    """Sync ask_agent prepares/reloads target MCP BEFORE registry.get(agent_id)."""
    order: list[str] = []
    registry: dict[str, str] = {"agent_b": "stale-agent"}
    seen_agent: list[str] = []
    seen_mcp: list[list[str] | None] = []

    class _FakeHarnessTeam:
        enabled = True

        async def call_peer(self, **kwargs: Any) -> Any:
            return await self._invoke_peer(**kwargs)

        async def _call_agent(self, agent_id: str, request: Any) -> dict[str, Any]:
            # Mirrors octop_harness.teams.team_manager.TeamManager._call_agent:
            # entry is fetched BEFORE _enrich_request runs.
            entry = registry[agent_id]
            order.append(f"lookup:{entry}")
            if self._enrich_request is not None:
                request = await self._enrich_request(agent_id, request)
            seen_agent.append(entry)
            seen_mcp.append(request.mcp_servers)
            return {"ok": True}

        _enrich_request: Any = None

    team = _FakeHarnessTeam()

    async def prepare_member(agent_id: str, request: Any) -> None:
        if isinstance(request.configurable, dict) and request.configurable.get(
            "octop_peer_resources"
        ):
            return
        order.append(f"prepare:{agent_id}")
        registry[agent_id] = "reloaded-agent"
        request.mcp_servers = ["pubmed"]
        request.configurable = {**(request.configurable or {}), "octop_peer_resources": True}

    wire_host_dispatch(
        team,
        is_team=lambda aid: aid == "team_host",
        take_prompt=None,
        prepare_member=prepare_member,
    )

    req = _FakeRequest(agent_id="agent_b")
    result = await team._call_agent("agent_b", req)

    assert result == {"ok": True}
    assert order == ["prepare:agent_b", "lookup:reloaded-agent"]
    assert seen_agent == ["reloaded-agent"]
    assert seen_mcp == [["pubmed"]]


@pytest.mark.asyncio
async def test_wire_host_dispatch_wires_enrich_even_when_take_prompt_is_none() -> None:
    """Omitting take_prompt must not skip prepare_member wiring on _enrich_request."""
    prepared: list[str] = []

    class _FakeHarnessTeam:
        enabled = True
        _enrich_request: Any = None

    team = _FakeHarnessTeam()

    async def prepare_member(agent_id: str, request: Any) -> None:
        prepared.append(agent_id)
        request.mcp_servers = ["openviking"]

    wire_host_dispatch(
        team,
        is_team=lambda aid: aid == "team_host",
        take_prompt=None,
        prepare_member=prepare_member,
    )

    assert team._enrich_request is not None
    req = _FakeRequest(agent_id="agent_b")
    enriched = await team._enrich_request("agent_b", req)
    assert prepared == ["agent_b"]
    assert enriched.mcp_servers == ["openviking"]


def test_install_team_host_dispatch_fallback_passes_prepare_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback branch in _install_team_host_dispatch must pass prepare_member."""
    captured: dict[str, Any] = {}

    def _fake_wire(harness_team: Any, **kwargs: Any) -> None:
        captured["team"] = harness_team
        captured.update(kwargs)

    monkeypatch.setattr(
        "octop.infra.agents.teams.team_manager.wire_host_dispatch",
        _fake_wire,
    )

    async def _prepare(agent_id: str, req: Any) -> None:
        return None

    fake_room = SimpleNamespace(
        stream_peer_to_room=lambda *a, **kw: None,
        stream_host_followup_to_room=lambda *a, **kw: None,
        take_peer_prompt=lambda *a, **kw: None,
        _prepare_member_request=_prepare,
    )
    fake_manager = AgentManager.__new__(AgentManager)
    fake_manager._harness_manager = SimpleNamespace(team=object())  # type: ignore[assignment]
    fake_manager._team_processor = SimpleNamespace(teams=fake_room)
    fake_manager.get_row = lambda aid: None  # type: ignore[method-assign]

    fake_manager._install_team_host_dispatch()

    assert captured["prepare_member"] is _prepare


@pytest.mark.asyncio
async def test_prepare_member_request_uses_only_target_defaults_once() -> None:
    manager = MagicMock()
    manager.default_mcp_servers.return_value = ["target"]
    manager.validate_mcp_servers.return_value = ["target"]
    manager.prepare_chat_mcp = AsyncMock(return_value=[])
    room = TeamManager.__new__(TeamManager)
    room._agent_manager = manager
    request = _FakeRequest(mcp_servers=["caller"], configurable={"mcp_servers": ["caller"]})
    await room._prepare_member_request("agent_b", request)
    await room._prepare_member_request("agent_b", request)
    assert request.mcp_servers == ["target"]
    assert request.configurable["mcp_servers"] == ["target"]
    manager.validate_mcp_servers.assert_called_once_with(7, ["target"])
    manager.prepare_chat_mcp.assert_awaited_once_with("agent_b", ["target"], connector_user_id=7)

    manager.validate_mcp_servers.side_effect = PermissionError()
    denied = {"user": "7", "mcp_servers": ["caller"]}
    await room._prepare_member_request("agent_b", denied)
    assert denied["mcp_servers"] == []
    assert denied["configurable"]["octop_peer_connector_error"] == {"code": "denied"}
