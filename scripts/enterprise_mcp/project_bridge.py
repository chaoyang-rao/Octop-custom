"""Serve the two project MCPs over the enterprise HTTPS ingress."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from project_authorization import ProjectAuthorization
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

_QUALITY_MEDIA = {"template_image", "template_video", "interpretation_image", "board_snapshot"}
_QUALITY_TOOLS = {"qc_find_template", "qc_read_media", "qc_read_online"}


@dataclass(frozen=True)
class Project:
    name: str
    package: Path
    upstream: str
    identity_path: str
    cookie: str
    url_env: str
    session_env: str
    token_pattern: re.Pattern[str]

    @property
    def quality(self) -> bool:
        return self.cookie == "qc_session"


@asynccontextmanager
async def _connect(project: Project, node: str, token: str = "") -> AsyncIterator[ClientSession]:
    params = StdioServerParameters(
        command=node,
        args=[str(project.package / "server.mjs")],
        env={project.url_env: project.upstream, project.session_env: token},
    )
    # Prevent package diagnostics and remote data from reaching service logs.
    with open(os.devnull, "w") as stderr:
        async with (
            stdio_client(params, errlog=stderr) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session


def _catalog(project: Project, tools: list[types.Tool]) -> dict[str, types.Tool]:
    result = {}
    for tool in tools:
        if tool.annotations is None or tool.annotations.readOnlyHint is not True:
            continue
        if project.quality and tool.name not in _QUALITY_TOOLS:
            continue
        if tool.name == "qc_find_template":
            tool = tool.model_copy(deep=True)
            tool.inputSchema["properties"].pop("source", None)
            tool.description = "按品类、维修项、属性项、属性值、标签或现象值查当前线上模板。"
        if tool.name == "qc_read_media":
            tool = tool.model_copy(deep=True)
            file_schema = tool.inputSchema["properties"]["file"]
            file_schema["anyOf"] = [
                option
                for group in file_schema["anyOf"]
                for option in group.get("oneOf", [group])
                if option["properties"]["kind"].get("const") in _QUALITY_MEDIA
            ]
            tool.description = "分段读取已登记的线上图片、视频和看板快照。"
        result[tool.name] = tool
    return result


class ProjectMcp:
    def __init__(
        self, project: Project, node: str, hosts: list[str], authorization: ProjectAuthorization
    ) -> None:
        self.project = project
        self.authorization = authorization
        self.node = node
        self.slots = asyncio.Semaphore(8)
        self.tools: dict[str, types.Tool] = {}
        self.server = Server(project.name)
        self.server.list_tools()(self.list_tools)  # type: ignore[no-untyped-call]
        self.server.call_tool()(self.call_tool)
        self.transport = StreamableHTTPSessionManager(
            self.server,
            stateless=True,
            json_response=True,
            security_settings=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[]),
        )

    async def load(self) -> None:
        async with asyncio.timeout(15), _connect(self.project, self.node) as session:
            self.tools = _catalog(self.project, (await session.list_tools()).tools)
        if not self.tools or (self.project.quality and set(self.tools) != _QUALITY_TOOLS):
            raise RuntimeError(f"Unexpected MCP tool catalogue for {self.project.name}")

    async def list_tools(self) -> list[types.Tool]:
        return list(self.tools.values())

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        if name not in self.tools:
            raise ValueError("该工具未开放给企业连接器。")
        if name == "qc_find_template":
            arguments = {**arguments, "source": "online"}
        if name == "qc_read_media" and arguments["file"]["kind"] not in _QUALITY_MEDIA:
            raise ValueError("企业连接器只读取已登记的线上素材。")
        request = self.server.request_context.request
        assert request is not None
        token = self.authorization.business_session(
            self.project.name, request.headers["authorization"].partition(" ")[2]
        )
        if not self.project.token_pattern.fullmatch(token):
            raise ValueError("授权已过期，请重新连接。")
        try:
            async with asyncio.timeout(110), _connect(self.project, self.node, token) as session:
                return await session.call_tool(name, arguments)
        except Exception:
            return types.CallToolResult(
                isError=True,
                content=[types.TextContent(type="text", text="项目 MCP 未能完成本次查询。")],
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] != "POST":
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        headers = Headers(scope=scope)
        auth = headers.getlist("authorization")
        scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
        if scheme.lower() != "bearer" or not await self.authorization.allowed(
            self.project.name, token
        ):
            await self._denied(scope, receive, send)
            return
        token = self.authorization.business_session(self.project.name, token)
        if not self.project.token_pattern.fullmatch(token):
            await self._denied(scope, receive, send)
            return
        if self.slots.locked():
            await Response(status_code=503, headers={"Retry-After": "2"})(scope, receive, send)
            return

        async with self.slots:
            try:
                async with httpx.AsyncClient(
                    timeout=8, trust_env=False, follow_redirects=False
                ) as client:
                    response = await client.get(
                        self.project.upstream + self.project.identity_path,
                        headers={"Cookie": f"{self.project.cookie}={token}"},
                    )
                if response.status_code in (401, 403):
                    await self._denied(scope, receive, send)
                    return
                response.raise_for_status()
                identity = response.json()
            except (httpx.HTTPError, ValueError):
                await Response(status_code=502)(scope, receive, send)
                return
            if not isinstance(identity, dict) or (
                self.project.quality and not identity.get("user")
            ):
                await self._denied(scope, receive, send)
                return
            await self.transport.handle_request(scope, receive, send)

    @staticmethod
    async def _denied(scope: Scope, receive: Receive, send: Send) -> None:
        response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)


def build_app(
    packages: Path,
    node: str,
    *,
    allowed_hosts: list[str],
    quality_url: str = "http://127.0.0.1:18096",
    training_url: str = "http://127.0.0.1:18081",
) -> Starlette:
    projects = (
        Project(
            "standard-operations",
            packages / "quality-template-mcp",
            quality_url,
            "/api/session",
            "qc_session",
            "QC_API_URL",
            "QC_SESSION",
            re.compile(r"[A-Za-z0-9_-]{43}"),
        ),
        Project(
            "training-platform",
            packages / "training-platform-mcp",
            training_url,
            "/api/auth/me",
            "training_session",
            "TRAINING_MCP_URL",
            "TRAINING_MCP_SESSION",
            re.compile(r"[A-Za-z0-9._~-]{1,4096}"),
        ),
    )
    authorization = ProjectAuthorization(projects)
    services = [ProjectMcp(project, node, allowed_hosts, authorization) for project in projects]

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for service in services:
                await service.load()
                await stack.enter_async_context(service.transport.run())
            yield

    return Starlette(
        routes=[
            *[Route(f"/team-mcp/{svc.project.name}", svc) for svc in services],
            *authorization.routes(),
        ],
        lifespan=lifespan,
    )


def create_app() -> Starlette:
    return build_app(
        Path(os.environ["OCTOP_PROJECT_MCP_PACKAGES"]),
        os.environ["OCTOP_PROJECT_MCP_NODE"],
        allowed_hosts=["127.0.0.1:18124"],
    )
