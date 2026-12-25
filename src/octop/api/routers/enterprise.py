"""Enterprise identity pairing for clients that execute on their own computer."""

from __future__ import annotations

import asyncio
import html
from functools import partial
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field, SecretStr

from octop.api.common.public_base import resolve_public_base
from octop.api.common.sso_cookie import set_sso_state_cookie
from octop.api.deps import current_user, extract_raw_token, get_server, resolve_user_from_token
from octop.api.routers.auth import me_payload
from octop.infra.auth.enterprise import (
    FEISHU_DIRECT_COMPLETE_PREFIX,
    center_for,
    client_for,
    enterprise_error,
)
from octop.infra.auth.mfa.service import MfaService
from octop.infra.enterprise_resources.member_access import MemberAccessStatus
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.mobile_access.service import normalize_code
from octop.infra.users.identity import User
from octop.infra.users.permissions import user_has_permission

router = APIRouter()


class DeviceName(BaseModel):
    name: str = Field(min_length=1, max_length=80, description="Device label shown before consent.")
    machine_id: str | None = Field(
        default=None,
        max_length=80,
        description="Stable installation identifier for device diagnostics.",
    )


class NodeDeviceName(DeviceName):
    bind_current: bool = Field(
        default=False, description="Explicitly keep the signed-in local account and its data."
    )


class PairingSecret(BaseModel):
    pairing_secret: SecretStr = Field(min_length=20, max_length=100)


class PairingCode(BaseModel):
    code: str = Field(
        min_length=8, max_length=12, description="Code displayed on the local computer."
    )


class LocalLogin(BaseModel):
    login_id: SecretStr = Field(min_length=20, max_length=100)
    confirmed: bool = Field(
        default=False,
        description="Confirm the displayed company identity before linking local data.",
    )


class EnterpriseStatus(BaseModel):
    center_enabled: bool
    node_enabled: bool
    authority_url: str | None


class EnterpriseChallenge(BaseModel):
    pairing_secret: str = Field(repr=False)
    user_code: str
    expires_at: int
    interval: int
    host_fingerprint: str
    direct_login_uri: str | None = None


class EnterpriseExchange(BaseModel):
    status: Literal["pending", "approved"]
    expires_at: int
    access_token: str | None = Field(default=None, repr=False)
    device_id: str | None = None
    scopes: list[str] | None = None
    host_fingerprint: str | None = None


class EnterpriseProfile(BaseModel):
    subject: str
    display_name: str
    permissions: list[str]
    device_id: str
    expires_at: int
    member_access: MemberAccessStatus | None = None
    board_templates: bool = False
    board_recipient: str | None = Field(
        default=None,
        description="Verified owner Union ID, only requested for personal board alerts.",
    )


class FeishuSender(BaseModel):
    union_id: str = Field(min_length=1, max_length=128, description="Feishu event sender Union ID.")
    tenant_key: str = Field(min_length=1, max_length=128, description="Feishu event sender tenant.")
    allow_tenant_member: bool = Field(
        default=False,
        description="When true (Feishu group colleague mode), also admit other active employees verified in the same company tenant.",
    )


class FeishuSenderVerification(BaseModel):
    verified: bool
    subject: str
    is_owner: bool | None = None
    sender_name: str | None = None


class CompanyDevice(BaseModel):
    device_id: str
    name: str
    revoked_at: int | None


class DevicePreview(BaseModel):
    name: str
    platform: str
    expires_at: int
    host_fingerprint: str


class NodeChallenge(BaseModel):
    login_id: str = Field(repr=False)
    user_code: str
    verification_uri: str
    direct_login_uri: str | None = None
    expires_at: int
    interval: int


class NodeResult(BaseModel):
    status: Literal["pending", "approved", "expired", "confirm"]
    company_name: str | None = None
    local_name: str | None = None
    access_token: str | None = Field(default=None, repr=False)
    token_type: str | None = None
    expires_in: int | None = None
    user: dict[str, Any] | None = None


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _network(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.get(
    "/auth/enterprise/status", response_model=EnterpriseStatus, summary="Enterprise mode status"
)
async def status(response: Response, server: Any = Depends(get_server)) -> Any:
    _no_store(response)
    cfg = server.services.config if server.services else server.config
    client = client_for(server)
    return {
        "center_enabled": bool(cfg and cfg.enterprise_center_enabled),
        "node_enabled": bool(client),
        "authority_url": client.authority if client else None,
    }


@router.post(
    "/enterprise/pairings", response_model=EnterpriseChallenge, summary="Request company sign-in"
)
async def begin_pairing(
    body: DeviceName, request: Request, response: Response, server: Any = Depends(get_server)
) -> Any:
    _no_store(response)
    return await center_for(server).begin(body.name, _network(request), machine_id=body.machine_id)


def _feishu_result_html(title: str, detail: str, *, ok: bool) -> HTMLResponse:
    safe_title = html.escape(title)
    safe_detail = html.escape(detail)
    accent = "#16a34a" if ok else "#dc2626"
    icon = "&#10003;" if ok else "!"
    auto_close = (
        "<script>setTimeout(function(){try{window.close();}catch(e){}},1200);</script>"
        if ok
        else ""
    )
    body = (
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
        f"<title>{safe_title}</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f5f7fb;color:#111827}"
        ".card{background:#fff;border-radius:16px;padding:36px 40px;max-width:420px;text-align:center;"
        "box-shadow:0 12px 32px rgba(15,23,42,.08)}"
        f".badge{{width:52px;height:52px;border-radius:50%;background:{accent};color:#fff;"
        "font-size:26px;line-height:52px;margin:0 auto 18px;font-weight:700}"
        "h1{margin:0 0 10px;font-size:20px}p{margin:0;color:#4b5563;font-size:14px;line-height:1.6}</style>"
        f"<div class='card'><div class='badge'>{icon}</div><h1>{safe_title}</h1><p>{safe_detail}</p></div>"
        f"{auto_close}</html>"
    )
    return HTMLResponse(
        body,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'",
        },
    )


@router.get(
    "/enterprise/feishu/start",
    summary="Redirect directly to Feishu OAuth for one-click desktop login",
)
async def feishu_direct_start(
    request: Request,
    code: str = Query(min_length=8, max_length=12),
    server: Any = Depends(get_server),
) -> Response:
    normalized = normalize_code(code)
    center = center_for(server)
    try:
        pending = await asyncio.to_thread(center.has_pending_pairing, normalized)
    except OctopError:
        return _feishu_result_html(
            "企业登录未启用",
            "企业中心未开启飞书登录，请联系管理员。",
            ok=False,
        )
    if not pending:
        return _feishu_result_html(
            "登录请求已过期",
            "请返回 Octop 桌面端重新点击「飞书登录」。",
            ok=False,
        )
    try:
        started = await asyncio.get_running_loop().run_in_executor(
            None,
            partial(
                server.sso_service.start_login_for_kind,
                "feishu",
                redirect_after=FEISHU_DIRECT_COMPLETE_PREFIX + normalized,
                public_base=resolve_public_base(request),
            ),
        )
        state = started.get("state")
        auth_url = started.get("authorization_url")
        if not isinstance(state, str) or not state or not isinstance(auth_url, str) or not auth_url:
            raise ValueError("Feishu authorization URL missing")
    except ValueError:
        return _feishu_result_html(
            "飞书登录暂不可用",
            "企业中心尚未完成飞书 SSO 配置，请联系管理员。",
            ok=False,
        )
    response = RedirectResponse(auth_url, status_code=302)
    set_sso_state_cookie(response, request, state)
    _no_store(response)
    return response


@router.get(
    "/enterprise/feishu/done",
    response_class=HTMLResponse,
    summary="One-click Feishu desktop login completion page",
)
async def feishu_direct_done(
    ok: str = "1",
    error: str | None = None,
) -> HTMLResponse:
    if ok == "1":
        return _feishu_result_html(
            "飞书登录成功",
            "已自动完成账号验证，请返回 Octop 桌面端，此页面可直接关闭。",
            ok=True,
        )
    messages = {
        "expired": "本次登录请求已过期，请返回 Octop 重新点击「飞书登录」。",
        "denied": "当前飞书账号不属于本企业组织，无法登录。",
        "setup": "企业中心尚未完成飞书组织初始化，请联系管理员。",
    }
    return _feishu_result_html(
        "登录未完成",
        messages.get(error or "", "请返回 Octop 重新点击「飞书登录」。"),
        ok=False,
    )


@router.post(
    "/enterprise/pairings/exchange",
    response_model=EnterpriseExchange,
    response_model_exclude_none=True,
    summary="Exchange approved company device grant",
)
async def exchange_pairing(
    body: PairingSecret, request: Request, response: Response, server: Any = Depends(get_server)
) -> Any:
    _no_store(response)
    return await center_for(server).exchange(
        body.pairing_secret.get_secret_value(), _network(request)
    )


@router.post(
    "/enterprise/pairings/inspect",
    response_model=DevicePreview,
    summary="Inspect a company device before approval",
)
async def inspect_pairing(
    body: PairingCode, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return await center_for(server).inspect(user, body.code)


@router.post(
    "/enterprise/pairings/approve",
    response_model=CompanyDevice,
    summary="Approve identity-only local execution sign-in",
)
async def approve_pairing(
    body: PairingCode, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return await center_for(server).approve(user, body.code)


@router.get(
    "/enterprise/session",
    response_model=EnterpriseProfile,
    summary="Verify current company permissions",
)
async def profile(
    response: Response,
    board_recipient: bool = False,
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    server: Any = Depends(get_server),
) -> Any:
    _no_store(response)
    return await asyncio.to_thread(
        center_for(server).profile,
        extract_raw_token(authorization=authorization) or "",
        board_recipient=board_recipient,
    )


@router.post(
    "/enterprise/session/revoke", status_code=204, summary="Revoke this company device grant"
)
async def revoke_session(
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    server: Any = Depends(get_server),
) -> None:
    await center_for(server).revoke(extract_raw_token(authorization=authorization) or "")


@router.post(
    "/enterprise/im/feishu/verify",
    response_model=FeishuSenderVerification,
    response_model_exclude_none=True,
    summary="Verify a Feishu sender against this company device owner",
    description="Requires a live identity-only enterprise device grant. Does not grant permissions or bind another member.",
)
async def verify_feishu_sender(
    body: FeishuSender,
    response: Response,
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    server: Any = Depends(get_server),
) -> Any:
    _no_store(response)
    return await asyncio.to_thread(
        center_for(server).verify_feishu_sender,
        extract_raw_token(authorization=authorization) or "",
        body.union_id,
        body.tenant_key,
        allow_tenant_member=body.allow_tenant_member,
    )


def _device_owner(user: User, user_id: int | None) -> int:
    owner = user_id or user.id
    if owner != user.id and not user_has_permission(user, "users"):
        raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
    return owner


@router.get(
    "/enterprise/devices",
    response_model=list[CompanyDevice],
    summary="List company grants for an account",
)
async def devices(
    user_id: int | None = None,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> list[dict[str, Any]]:
    center = center_for(server)
    center.require_enabled()
    rows = await center.devices.list_devices(_device_owner(user, user_id))
    return [row for row in rows if row["scopes"] == ["enterprise"]]


@router.delete(
    "/enterprise/devices/{device_id}",
    status_code=204,
    summary="Revoke an owned or administered company device",
)
async def revoke_device(
    device_id: str,
    user_id: int | None = None,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> None:
    center = center_for(server)
    center.require_enabled()
    await center.devices.revoke(user_id=_device_owner(user, user_id), device_id=device_id)


@router.post(
    "/auth/enterprise/start",
    response_model=NodeChallenge,
    summary="Start enterprise sign-in on this computer",
)
async def begin_local(
    body: NodeDeviceName,
    response: Response,
    server: Any = Depends(get_server),
    authorization: str | None = Header(default=None),
) -> Any:
    _no_store(response)
    client = client_for(server)
    if client is None:
        raise enterprise_error(ErrorCode.ENTERPRISE_NOT_CONFIGURED)
    local_id = None
    if body.bind_current:
        try:
            local_id = resolve_user_from_token(
                server, extract_raw_token(authorization=authorization) or ""
            ).id
        except OctopError:
            raise enterprise_error(ErrorCode.ENTERPRISE_LOCAL_LOGIN_REQUIRED) from None
    return await client.begin(body.name, binding_user_id=local_id)


@router.post(
    "/auth/enterprise/poll",
    response_model=NodeResult,
    response_model_exclude_none=True,
    summary="Complete enterprise sign-in on this computer",
)
async def poll_local(
    body: LocalLogin, response: Response, server: Any = Depends(get_server)
) -> dict[str, Any]:
    _no_store(response)
    client = client_for(server)
    if client is None:
        raise enterprise_error(ErrorCode.ENTERPRISE_NOT_CONFIGURED)
    result, user = await client.poll(body.login_id.get_secret_value(), confirmed=body.confirmed)
    if user is None:
        return result
    from octop.infra.enterprise_resources.chat_sync import chat_sync_for
    from octop.infra.enterprise_resources.inference_node import builtin_models_for

    await builtin_models_for(server).try_ensure(user)
    asyncio.create_task(chat_sync_for(server).sync_user_best_effort(user))
    token, ttl = MfaService(server.services).mint_access_token(user)
    return {
        **result,
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "user": me_payload(user, server),
    }
