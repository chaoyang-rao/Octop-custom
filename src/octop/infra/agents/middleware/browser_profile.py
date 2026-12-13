"""Force browser tool calls onto the current user's isolated profile."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command
from octop_harness.middleware.runtime import runtime_config

from octop.i18n import tr
from octop.infra.connectors.chrome_devtools import WRITE_TOOLS
from octop.infra.control.browser.bundled import browser_enabled
from octop.infra.utils.browser_media import parse_octop_user_id, user_browser_profile

logger = logging.getLogger(__name__)

_BROWSER_TOOL = "browser_use"
_LEGACY_BROWSER_TOOLS = frozenset({_BROWSER_TOOL, "browser_control"})
_CHROME_SERVER = re.compile(r"^chrome-devtools__[0-9A-Z]{26}$")
_CHROME_TOOL = re.compile(r"^chrome-devtools__([0-9A-Z]{26})_([a-z_]+)$")
_MISSING_USER = (
    "browser_use blocked: the current turn has no Octop user id, "
    "so a browser profile cannot be isolated."
)
_NOT_ENABLED = (
    "browser_use blocked: Chromium is installed but not enabled. "
    "Ask the user to enable it on the Remote Browser page."
)


def _chrome_selected(configurable: dict[str, Any]) -> bool:
    servers = configurable.get("mcp_servers")
    return isinstance(servers, (list, tuple)) and any(
        isinstance(name, str) and _CHROME_SERVER.fullmatch(name) for name in servers
    )


def _bind_browser_profile(request: ToolCallRequest) -> ToolCallRequest | ToolMessage:
    tool_call = request.tool_call
    if str(tool_call.get("name") or "") != _BROWSER_TOOL:
        return request

    if not browser_enabled():
        return ToolMessage(
            content=_NOT_ENABLED,
            tool_call_id=str(tool_call.get("id") or ""),
            status="error",
        )

    configurable = dict(get_config().get("configurable") or {})
    user_id = parse_octop_user_id(configurable.get("user"))
    if user_id is None:
        logger.warning("browser_use blocked: configurable.user is missing or invalid")
        return ToolMessage(
            content=_MISSING_USER,
            tool_call_id=str(tool_call.get("id") or ""),
            status="error",
        )

    raw_args = tool_call.get("args")
    args = dict(raw_args) if isinstance(raw_args, dict) else {}
    args["profile"] = user_browser_profile(user_id)
    return request.override(tool_call={**tool_call, "args": args})


class BrowserProfileMiddleware(AgentMiddleware[Any, Any]):
    """Prevent model-selected profiles from crossing Octop user boundaries."""

    def __init__(
        self,
        chrome_owner: Callable[[str], int | None] | None = None,
        chrome_write_ready: Callable[[str], bool] | None = None,
    ) -> None:
        self._chrome_owner = chrome_owner
        self._chrome_write_ready = chrome_write_ready

    def _bind(self, request: ToolCallRequest) -> ToolCallRequest | ToolMessage:
        tool_call = request.tool_call
        name = str(tool_call.get("name") or "")
        if name in _LEGACY_BROWSER_TOOLS and _chrome_selected(
            get_config().get("configurable") or {}
        ):
            return ToolMessage(
                content=tr("connectors.chrome.chrome_selected"),
                tool_call_id=str(tool_call.get("id") or ""),
                status="error",
            )
        match = _CHROME_TOOL.match(name)
        if match is not None:
            configurable = dict(get_config().get("configurable") or {})
            user_id = parse_octop_user_id(configurable.get("user"))
            owner = self._chrome_owner(match.group(1)) if self._chrome_owner else None
            if user_id is None or user_id != owner:
                return ToolMessage(
                    content=tr("connectors.chrome.other_owner"),
                    tool_call_id=str(tool_call.get("id") or ""),
                    status="error",
                )
            if match.group(2) in WRITE_TOOLS and (
                self._chrome_write_ready is None or not self._chrome_write_ready(name)
            ):
                return ToolMessage(
                    content=tr("connectors.chrome.approval_unavailable"),
                    tool_call_id=str(tool_call.get("id") or ""),
                    status="error",
                )
        return _bind_browser_profile(request)

    @staticmethod
    def _with_browser_tools(request: ModelRequest[Any]) -> ModelRequest[Any]:
        if not _chrome_selected(runtime_config(request).get("configurable") or {}):
            return request
        tools = [
            tool
            for tool in request.tools
            if (tool.get("name") if isinstance(tool, dict) else tool.name)
            not in _LEGACY_BROWSER_TOOLS
        ]
        return request.override(tools=tools)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        return handler(self._with_browser_tools(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        return await handler(self._with_browser_tools(request))

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        bound = self._bind(request)
        if isinstance(bound, ToolMessage):
            return bound
        return handler(bound)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        bound = self._bind(request)
        if isinstance(bound, ToolMessage):
            return bound
        return await handler(bound)


__all__ = ["BrowserProfileMiddleware"]
