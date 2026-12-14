"""Local company MCP synchronization status and member-owned authorization."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from octop.api.deps import current_user, get_server
from octop.infra.connectors.enterprise_account_auth import member_account_request
from octop.infra.connectors.enterprise_catalog import CatalogEntry
from octop.infra.connectors.enterprise_mcp_protocol import AuthMode
from octop.infra.connectors.enterprise_mcp_sync import sync_for
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User
from octop.infra.users.permissions import user_has_permission
from octop.infra.utils.locale import resolve_request_locale


class _CredentialRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError:
                error = OctopError.localized(ErrorCode.CONNECTOR_INVALID_CREDENTIALS)
                return JSONResponse(
                    status_code=error.status,
                    content=error.to_envelope(locale=resolve_request_locale(request)),
                )

        return handler


router = APIRouter(route_class=_CredentialRoute)


class McpAccountSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account_id: str = Field(min_length=1, max_length=64)
    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.get("/connectors/enterprise-mcp/entries/{entry_id}/accounts")
async def available_accounts(
    entry_id: str,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _member(user, response)
    return await member_account_request(server, user, entry_id)


@router.post("/connectors/enterprise-mcp/entries/{entry_id}/account-authorization")
async def authorize_account(
    entry_id: str,
    body: McpAccountSelection,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _member(user, response)
    return await member_account_request(server, user, entry_id, body.model_dump())


class EnterpriseMcpEntryState(CatalogEntry):
    server_name: str
    fingerprint: str
    authorized: bool
    local_disabled: bool
    needs_reauthorization: bool
    one_click: bool = False
    configuration_error: str | None = None
    auth_modes: list[AuthMode] = Field(default_factory=list)
    selected_auth_mode: AuthMode = "none"
    authorization_error: str | None = None


class EnterpriseMcpNodeState(BaseModel):
    enabled: bool
    authority_url: str | None
    revision: int
    last_synced_at: int | None
    sync_error: str | None
    pending_apply: bool
    entries: list[EnterpriseMcpEntryState]


class OneClickMcpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OneClickMcpResult(BaseModel):
    status: Literal["pending", "authorized"]
    authorization_url: str | None = None
    state: EnterpriseMcpNodeState | None = None


class EnterpriseMcpCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    auth_mode: AuthMode | None = None
    use_company_identity: bool = False
    account_id: str = Field(default="", max_length=64)
    token: SecretStr | None = Field(default=None, max_length=16384, repr=False)
    username: SecretStr | None = Field(default=None, max_length=4096, repr=False)
    password: SecretStr | None = Field(default=None, max_length=12288, repr=False)


def _member(user: User, response: Response) -> None:
    if not user_has_permission(user, "connector_enabled"):
        raise OctopError.localized(ErrorCode.FORBIDDEN, user.locale)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.get(
    "/connectors/enterprise-mcp",
    response_model=EnterpriseMcpNodeState,
    summary="Read the local company MCP synchronization status",
    description="Returns cached definitions and authorization flags, never member credentials. Requires permission to use enabled connectors.",
)
async def company_mcp_status(
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> Any:
    _member(user, response)
    return await asyncio.to_thread(sync_for(server).status, user)


@router.post(
    "/connectors/enterprise-mcp/sync",
    response_model=EnterpriseMcpNodeState,
    summary="Synchronize the current member's company MCP definitions",
    description="Reads a credential-free company snapshot. Busy experts retain their active configuration until a safe application boundary.",
)
async def synchronize_company_mcp(
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> Any:
    _member(user, response)
    return await sync_for(server).sync(user)


@router.post(
    "/connectors/enterprise-mcp/entries/{entry_id}/one-click",
    response_model=OneClickMcpResult,
    summary="Authorize this enterprise MCP with the member's verified identity",
)
async def one_click_company_mcp(
    entry_id: str,
    body: OneClickMcpRequest,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> Any:
    _member(user, response)
    return await sync_for(server).one_click(user, entry_id, body.expected_fingerprint)


@router.post(
    "/connectors/enterprise-mcp/entries/{entry_id}/one-click/status",
    response_model=OneClickMcpResult,
    summary="Complete a pending business login authorization",
)
async def poll_one_click_company_mcp(
    entry_id: str,
    body: OneClickMcpRequest,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> Any:
    _member(user, response)
    return await sync_for(server).poll_one_click(user, entry_id, body.expected_fingerprint)


@router.put(
    "/connectors/enterprise-mcp/entries/{entry_id}/credentials",
    response_model=EnterpriseMcpNodeState,
    summary="Validate and store this member's company MCP authorization",
    description="Probes initialization and tool listing, then encrypts credentials locally. The directory center never receives them.",
)
async def authorize_company_mcp(
    entry_id: str,
    body: EnterpriseMcpCredentials,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> Any:
    _member(user, response)
    credentials = {
        key: value.get_secret_value()
        for key in ("token", "username", "password")
        if (value := getattr(body, key)) is not None
    }
    options: dict[str, Any] = {}
    if body.auth_mode is not None:
        options.update(
            auth_mode=body.auth_mode,
            use_company_identity=body.use_company_identity,
            account_id=body.account_id,
        )
    return await sync_for(server).save_credentials(
        user, entry_id, credentials, body.expected_fingerprint, **options
    )


@router.delete(
    "/connectors/enterprise-mcp/entries/{entry_id}/credentials",
    response_model=EnterpriseMcpNodeState,
    summary="Disconnect this member's company MCP authorization",
    description="Removes only the current member's local credentials. Subsequent managed tool calls are denied even if an expert still holds an older cached tool.",
)
async def disconnect_company_mcp(
    entry_id: str,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> Any:
    _member(user, response)
    return await sync_for(server).revoke_credentials(user, entry_id)
