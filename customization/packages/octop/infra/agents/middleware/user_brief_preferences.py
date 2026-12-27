"""Per-turn user-expert preference injection middleware (strictly isolated by user_id + agent_id)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from deepagents.middleware._utils import append_to_system_message
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from octop_harness.middleware.runtime import runtime_config

from octop.infra.agents.teams.primary import request_user_id
from octop.infra.briefs.normalize import render_preference_context
from octop.infra.db.repos.user_briefs import UserBriefRepo
from octop.infra.utils.locale import DEFAULT_LOCALE

logger = logging.getLogger(__name__)


class UserBriefPreferenceMiddleware(AgentMiddleware[Any, Any]):
    """Inject concise per-(user_id, agent_id) preferences into this turn's system message only.

    Never mutates shared SOUL.md or cross-user state.
    """

    def __init__(self, *, brief_repo: UserBriefRepo, agent_id: str) -> None:
        self._brief_repo = brief_repo
        self._agent_id = agent_id

    def _load_block(self, request: ModelRequest[Any]) -> str:
        try:
            cfg = runtime_config(request).get("configurable") or {}
            if not isinstance(cfg, dict):
                return ""
            raw_exec_uid = cfg.get("octop_execution_user_id")
            if (
                isinstance(raw_exec_uid, int)
                and not isinstance(raw_exec_uid, bool)
                and raw_exec_uid > 0
            ):
                user_id: int | None = raw_exec_uid
            elif isinstance(raw_exec_uid, str) and raw_exec_uid.isdigit() and int(raw_exec_uid) > 0:
                user_id = int(raw_exec_uid)
            else:
                user_id = request_user_id({"configurable": cfg})
            if user_id is None:
                return ""
            agent_id = str(cfg.get("agent_id") or self._agent_id).strip()
            if not agent_id:
                return ""
            pref = self._brief_repo.get_preference(user_id, agent_id)
            locale = str(cfg.get("locale") or DEFAULT_LOCALE)
            return render_preference_context(pref, locale=locale)
        except Exception:
            logger.debug(
                "UserBriefPreferenceMiddleware: skipped due to transient lookup error",
                exc_info=True,
            )
            return ""

    @staticmethod
    def _apply_block(request: ModelRequest[Any], block: str) -> ModelRequest[Any]:
        if not block:
            return request
        system = request.system_message
        existing = system.text if system is not None else ""
        if block in existing:
            return request
        return request.override(
            system_message=append_to_system_message(system, block),
        )

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        block = self._load_block(request)
        return handler(self._apply_block(request, block))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        block = await asyncio.to_thread(self._load_block, request)
        return await handler(self._apply_block(request, block))
