"""Desktop, enterprise and isolated-worker API for the personal Feishu pilot."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Callable, Coroutine
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from octop.api.deps import current_user, extract_raw_token, get_server
from octop.infra.auth.enterprise import PROACTIVE_CENTER_PATH, center_for, client_for
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.proactive.onboarding import (
    EXISTING_PRIVATE_APP,
    PILOT_STATUS_OFF,
    PilotIdentity,
    internal_token,
    onboarding_for,
    onboarding_services,
    pilot_slot,
)
from octop.infra.server import OctopServer
from octop.infra.utils.locale import resolve_request_locale

INTERNAL_PREFIX = "/api/internal/proactive/onboarding"
LOCAL_PREFIX = "/api/briefs/proactive/onboarding"


class _PrivateRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def run(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                eligibility = await _dispatch(get_server(request), request, Response(), "")
                error = OctopError.localized(
                    ErrorCode.CHANNEL_INVALID_CREDENTIALS
                    if eligibility.get("eligible")
                    else ErrorCode.FORBIDDEN,
                )
                return JSONResponse(
                    status_code=error.status,
                    content=error.to_envelope(locale=resolve_request_locale(request)),
                    headers={"Cache-Control": "no-store"},
                )

        return run


router = APIRouter(route_class=_PrivateRoute)


class BindBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_id: str = Field(pattern=r"^cli_[a-f0-9]{16}$")
    app_secret: SecretStr = Field(min_length=8, max_length=256)


class ReminderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["snooze", "dismiss", "pause", "resume"]


async def _pass_to_node(
    server: OctopServer,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> dict[str, Any]:
    config = onboarding_services(server).config
    if not config.enterprise_center_enabled or not config.proactive_onboarding_enabled:
        if method == "GET" and not path:
            return dict(PILOT_STATUS_OFF)
        raise OctopError.localized(ErrorCode.FORBIDDEN)
    subject, tenant, union_id = await asyncio.to_thread(center_for(server).proactive_member, token)
    authority = config.proactive_authority
    if not pilot_slot(config, authority, subject):
        if method == "GET" and not path:
            return dict(PILOT_STATUS_OFF)
        raise OctopError.localized(ErrorCode.FORBIDDEN)
    node_token = await asyncio.to_thread(internal_token, config)
    if not node_token:
        raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
    try:
        timeout = 70 if method == "POST" else 8
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.request(
                method,
                f"http://127.0.0.1:18288{INTERNAL_PREFIX}{path}",
                headers={
                    "X-Octop-Proactive-Token": node_token,
                    "X-Octop-Proactive-Subject": subject,
                    "X-Octop-Proactive-Tenant": tenant,
                    "X-Octop-Proactive-Union": union_id,
                },
                json=body,
            )
        errors = {
            400: ErrorCode.CHANNEL_INVALID_CREDENTIALS,
            403: ErrorCode.FORBIDDEN,
            404: ErrorCode.NOT_FOUND,
            409: ErrorCode.CHANNEL_BOT_ALREADY_BOUND,
        }
        if response.status_code in errors:
            raise OctopError.localized(errors[response.status_code], status=response.status_code)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            return data
    except (httpx.HTTPError, ValueError):
        pass
    raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)


async def _node_actor(server: OctopServer, request: Request) -> PilotIdentity:
    config = onboarding_services(server).config
    token = await asyncio.to_thread(internal_token, config) if config.proactive_pilot_mode else ""
    subject = request.headers.get("X-Octop-Proactive-Subject", "")
    tenant = request.headers.get("X-Octop-Proactive-Tenant", "")
    union_id = request.headers.get("X-Octop-Proactive-Union", "")
    if (
        not token
        or request.client is None
        or request.client.host != "127.0.0.1"
        or not secrets.compare_digest(
            request.headers.get("X-Octop-Proactive-Token", "").encode(), token.encode()
        )
        or not re.fullmatch(r"[a-f0-9]{64}", subject)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tenant)
        or not re.fullmatch(r"on_[A-Za-z0-9]{1,128}", union_id)
    ):
        raise OctopError.localized(ErrorCode.FORBIDDEN)
    return PilotIdentity(config.proactive_authority, subject, tenant, union_id)


def _has_existing_local_hub(
    server: OctopServer,
    user_id: int,
    *,
    active_channel_only: bool = False,
) -> bool:
    from octop.infra.briefs.runner import authorized_proactive_hubs

    repos = onboarding_services(server).repos
    for hub in authorized_proactive_hubs(repos, user_id):
        connector_id = hub.preferences.get("personal_feishu_connector_id")
        connector = repos.connector_repo.get(connector_id) if connector_id else None
        if not (
            connector
            and connector.user_id == user_id
            and connector.kind == "feishu-cli"
            and connector.status == "active"
            and not connector.shared
            and connector.credential_blob
        ):
            continue
        for channel in repos.channel_repo.list_by_agent(
            hub.agent_id, include_disabled=not active_channel_only
        ):
            if (
                channel.kind == "feishu"
                and channel.user_id == user_id
                and (json.loads(channel.config_json or "{}").get("app_id") == EXISTING_PRIVATE_APP)
            ):
                return True
    return False


async def _dispatch(
    server: OctopServer,
    request: Request,
    response: Response,
    path: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    method = request.method if path else "GET"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    if request.url.path.startswith(INTERNAL_PREFIX):
        actor = await _node_actor(server, request)
        service = onboarding_for(server)
        if not path:
            return service.status(actor)
        if path == "/bind" and body is not None:
            return await service.bind(actor, body["app_id"], body["app_secret"])
        if path == "/reminder" and body is not None:
            return await service.reminder(actor, body["mode"])
        if path == "/welcome":
            return await service.resume_welcome(actor)
        if path == "/oauth/start":
            return await service.oauth_start(actor)
        return service.oauth_status(actor, path.rsplit("/", 1)[-1])
    if request.url.path.startswith(PROACTIVE_CENTER_PATH):
        token = extract_raw_token(authorization=request.headers.get("Authorization")) or ""
        return await _pass_to_node(server, token, method, path, body)
    user = await current_user(
        request,
        server,
        authorization=request.headers.get("Authorization"),
        access_token=None,
    )
    client = client_for(server)
    if client is None:
        if not path:
            return dict(PILOT_STATUS_OFF)
        raise OctopError.localized(ErrorCode.FORBIDDEN)
    if (
        path == "/bind"
        and body is not None
        and body["app_id"] == EXISTING_PRIVATE_APP
        and await asyncio.to_thread(
            _has_existing_local_hub, server, user.id, active_channel_only=True
        )
    ):
        # The original private app must release its desktop connection first.
        raise OctopError.localized(ErrorCode.CHANNEL_BOT_ALREADY_BOUND, status=409)
    try:
        data = await client.proactive_request(user.id, method, path, body)
    except OctopError as error:
        if not path and error.code in {ErrorCode.NOT_FOUND, ErrorCode.ENTERPRISE_UNAVAILABLE}:
            return dict(PILOT_STATUS_OFF)
        raise
    if (
        not path
        and data.get("eligible")
        and data.get("status") not in {"ready", "paused"}
        and await asyncio.to_thread(_has_existing_local_hub, server, user.id)
    ):
        data["local_migration_available"] = True
        data["auto_prompt"] = False
        if data.get("status") == "not_started":
            data["status"] = "already_onboarded_local"
    return data


@router.get("", summary="Get the current member's personal Feishu onboarding state")
async def status(
    request: Request,
    response: Response,
    server: OctopServer = Depends(get_server),
) -> dict[str, Any]:
    return await _dispatch(server, request, response, "")


@router.post("/bind", summary="Bind a private Feishu application and start its connection")
async def bind(
    body: BindBody,
    request: Request,
    response: Response,
    server: OctopServer = Depends(get_server),
) -> dict[str, Any]:
    return await _dispatch(
        server,
        request,
        response,
        "/bind",
        {
            "app_id": body.app_id,
            "app_secret": body.app_secret.get_secret_value(),
        },
    )


@router.post("/reminder", summary="Snooze or change the automatic desktop prompt")
async def reminder(
    body: ReminderBody,
    request: Request,
    response: Response,
    server: OctopServer = Depends(get_server),
) -> dict[str, Any]:
    return await _dispatch(server, request, response, "/reminder", body.model_dump())


@router.post("/oauth/start", summary="Start the personal Feishu read-only device authorization")
async def oauth_start(
    request: Request,
    response: Response,
    server: OctopServer = Depends(get_server),
) -> dict[str, Any]:
    return await _dispatch(server, request, response, "/oauth/start")


@router.get("/oauth/status/{attempt_id}", summary="Poll this member's Feishu authorization attempt")
async def oauth_status(
    attempt_id: str,
    request: Request,
    response: Response,
    server: OctopServer = Depends(get_server),
) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9A-Z]{26}", attempt_id):
        raise OctopError.localized(ErrorCode.NOT_FOUND)
    return await _dispatch(server, request, response, "/oauth/status/" + attempt_id)


@router.post("/welcome", summary="Resume an unclaimed Feishu welcome card after reconnecting")
async def welcome(
    request: Request,
    response: Response,
    server: OctopServer = Depends(get_server),
) -> dict[str, Any]:
    return await _dispatch(server, request, response, "/welcome")
