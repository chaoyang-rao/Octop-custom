"""Real-time team briefs using existing member-scoped MCP grants.

The model cannot select URLs, credentials, members, tools, or query arguments.
Only an owner's explicit team profile enables this fixed read-only path.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from octop.config import OctopConfig
from octop.i18n import tr
from octop.infra.agents.security.policy_store import (
    SecuritySettingsStore,
    tool_execution_may_pause,
)
from octop.infra.connectors.enterprise_mcp_store import EnterpriseMcpStore
from octop.infra.connectors.overview_data import (
    Call,
    OverviewProfile,
    OverviewSource,
    collect_source,
)
from octop.infra.db.services import RepoBundle
from octop.infra.errors import ErrorCode, OctopError

logger = logging.getLogger(__name__)
Authorize = Callable[[int, str, str], Awaitable[None]]
SessionFactory = Callable[[dict[str, Any]], AbstractAsyncContextManager[Call]]
_MAX_PARALLEL = 4
_SOURCE_TIMEOUT = 30
_TOTAL_TIMEOUT = 45


@asynccontextmanager
async def open_mcp(spec: dict[str, Any]) -> AsyncIterator[Call]:
    async with (
        streamablehttp_client(
            spec["url"],
            headers=spec["headers"],
            timeout=15,
            sse_read_timeout=25,
        ) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()

        async def call(name: str, arguments: dict[str, Any]) -> Any:
            return await session.call_tool(name, arguments)

        yield call


class TeamOverviewReader:
    def __init__(
        self,
        repos: RepoBundle,
        teams: Any,
        config: OctopConfig,
        authorize: Authorize,
        *,
        session_factory: SessionFactory = open_mcp,
    ) -> None:
        self.repos = repos
        self.teams = teams
        self.store = EnterpriseMcpStore(
            repos.settings_repo,
            repos.secret_repo,
            config.enterprise_authority_url or "",
        )
        self.timezone = config.default_timezone
        self.authorize = authorize
        self.open_session = session_factory
        self._gate = asyncio.Semaphore(_MAX_PARALLEL)

    def _profile(self, user_id: int, team_id: str) -> OverviewProfile:
        user = self.repos.user_repo.get(user_id)
        if user is None or user.disabled:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        team = self.repos.agent_repo.get(team_id)
        if team is None or team.user_id != user_id or team.kind != "team" or not team.enabled:
            raise OctopError.localized(ErrorCode.TEAM_NOT_FOUND)
        profile = OverviewProfile.model_validate(
            json.loads(team.config_json or "{}").get("quick_overview") or {}
        )
        if not profile.enabled:
            raise ValueError("Overview profile disabled")
        members = set(self.teams.visible_member_ids(team_id))
        if not {source.agent_id for source in profile.sources} <= members:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        return profile

    def _binding(
        self, user_id: int, team_id: str, source: OverviewSource
    ) -> tuple[str, str, str, dict[str, Any]]:
        if source not in self._profile(user_id, team_id).sources:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        agent = self.repos.agent_repo.get(source.agent_id)
        if agent is None or agent.user_id != user_id or agent.is_shared or not agent.enabled:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        names = json.loads(agent.mcp_servers or "[]")
        if not isinstance(names, list) or len(names) != 1:
            raise ValueError("An unambiguous member MCP binding is required")
        name = str(names[0])
        configs = self.store.harness_configs(user_id)
        spec = configs.get(name)
        if spec is None:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        fingerprint = self.store.binding_for_spec(user_id, name, spec)
        if not fingerprint:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        return agent.name, name, fingerprint, spec

    async def read(self, user_id: int, team_id: str, locale: str) -> dict[str, Any]:
        policy = await asyncio.to_thread(
            SecuritySettingsStore(settings_repo=self.repos.settings_repo).load
        )
        if tool_execution_may_pause(policy):
            # The ordinary member execution path owns individual approvals.
            return {
                "status": "unavailable",
                "fallback_to_experts": True,
                "message": tr("teams.overview.approval_required", locale),
            }
        try:
            profile = await asyncio.to_thread(self._profile, user_id, team_id)
        except ValueError:
            return {
                "status": "unavailable",
                "fallback_to_experts": True,
                "message": tr("teams.overview.not_configured", locale),
            }
        now = datetime.now(ZoneInfo(self.timezone))
        bindings: dict[str, tuple[str, str]] = {}
        labels: dict[str, str] = {}

        def failure(source: OverviewSource, key: str) -> dict[str, Any]:
            return {
                "agent_id": source.agent_id,
                "source": labels.get(source.agent_id, tr("teams.overview.unknown_source", locale)),
                "status": "unavailable",
                "metrics": {},
                "warnings": [tr("teams.overview." + key, locale)],
            }

        async def one(source: OverviewSource) -> dict[str, Any]:
            try:
                async with self._gate, asyncio.timeout(_SOURCE_TIMEOUT):
                    label, name, fingerprint, spec = await asyncio.to_thread(
                        self._binding, user_id, team_id, source
                    )
                    bindings[source.agent_id] = (name, fingerprint)
                    labels[source.agent_id] = label
                    await self.authorize(user_id, name, fingerprint)
                    async with self.open_session(spec) as raw_call:

                        async def call(tool: str, arguments: dict[str, Any]) -> Any:
                            await self.authorize(user_id, name, fingerprint)
                            return await raw_call(tool, arguments)

                        data = await collect_source(source, call, now, locale)
                    # Never return data after the owner, roster, profile or grant changed.
                    await self.authorize(user_id, name, fingerprint)
                    current = await asyncio.to_thread(self._binding, user_id, team_id, source)
                    if current[1:3] != (name, fingerprint):
                        raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
                    return {
                        "agent_id": source.agent_id,
                        "source": label,
                        "status": "available",
                        "fetched_at": datetime.now(ZoneInfo(self.timezone)).isoformat(),
                        **data,
                    }
            except TimeoutError:
                return failure(source, "timeout")
            except OctopError:
                return failure(source, "access_unavailable")
            except Exception as exc:
                # Do not log connection specs, upstream bodies, grants or record values.
                logger.warning("Team overview source failed: %s", type(exc).__name__)
                return failure(source, "source_error")

        tasks = [asyncio.create_task(one(source)) for source in profile.sources]
        try:
            _, pending = await asyncio.wait(tasks, timeout=_TOTAL_TIMEOUT)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            results = [
                failure(source, "timeout") if task.cancelled() else task.result()
                for source, task in zip(profile.sources, tasks, strict=True)
            ]
            # Later source calls refresh the whole member catalogue. Drop any earlier
            # result invalidated while the remaining sources were still in flight.
            for index, source in enumerate(profile.sources):
                if results[index]["status"] != "available":
                    continue
                try:
                    current = await asyncio.to_thread(self._binding, user_id, team_id, source)
                    if current[1:3] != bindings[source.agent_id]:
                        raise ValueError("Source binding changed")
                except (OctopError, ValueError):
                    results[index] = failure(source, "access_unavailable")
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        available = sum(source["status"] == "available" for source in results)
        return {
            "mode": "realtime_team_overview",
            "status": "ok" if available == len(results) else "partial",
            "timezone": self.timezone,
            "fetched_at": datetime.now(ZoneInfo(self.timezone)).isoformat(),
            "cached_business_data": False,
            "sources": results,
            "guidance": tr("teams.overview.guidance", locale),
        }
