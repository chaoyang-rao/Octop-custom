"""Enterprise identity grants; local files and agent execution never leave the node."""

from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import secrets
import time
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
from cryptography.fernet import InvalidToken

from octop.infra.crypto.fernet import decrypt_json, encrypt_json
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.mobile_access.service import MobileAccessService, service_for, validate_server_url
from octop.infra.users.identity import Role, User
from octop.infra.users.permissions import PERMISSIONS, user_has_permission
from octop.infra.utils.feishu_colleague import feishu_group_colleague_enabled

if TYPE_CHECKING:
    from octop_gateway.models import InboundMessage

CLIENT_PATH = "/api/auth/enterprise"
CENTER_PATH = "/api/enterprise"
PROACTIVE_CENTER_PATH = CENTER_PATH + "/proactive/onboarding"
BOARD_TEMPLATES_PATH = CENTER_PATH + "/resources/board-templates"
FEISHU_SENDER_PATH = CENTER_PATH + "/im/feishu/verify"
SHARED_MEETING_INTAKE_PATH = CENTER_PATH + "/meeting-knowledge/shared-intake"
SHARED_MEETING_SUMMARY_PATH = SHARED_MEETING_INTAKE_PATH + "/summary"
SHARED_MEETING_INTAKE_SECRET = "meeting.shared_intake.token"
FEISHU_DIRECT_START_PATH = CENTER_PATH + "/feishu/start"
FEISHU_DIRECT_COMPLETE_PREFIX = CENTER_PATH + "/feishu/complete?code="
FEISHU_DIRECT_DONE_PATH = CENTER_PATH + "/feishu/done"
_SECRET_PURPOSE = "enterprise_identity_fernet"
_CACHE_SECONDS = 30

# The original authority keys existing identities, MCP grants and signed updates.
# Login prefers the domain. Company sync prefers the original endpoint.
_COMPANY_AUTHORITY = "https://120.79.0.171:18443"
_COMPANY_LOGIN = "https://octop.yongdeshang.cn"
_LOGIN_PATHS = {
    CENTER_PATH + suffix
    for suffix in ("/pairings", "/pairings/exchange", "/session", "/session/revoke")
}
_SYNC_READ_PATHS = {
    CENTER_PATH + suffix
    for suffix in (
        "/companion/inference/profile",
        "/mcp/catalog",
        "/resources/catalog",
        "/client-updates/catalog",
    )
}
_GATEWAY_FAILURES = {502, 503, 504, 520, 521, 522, 523, 524, 525, 526}


def mcp_transport_origin(authority: str, via_domain: bool) -> str:
    """Only the built-in company gateway has a second trusted HTTPS origin."""
    return _COMPANY_LOGIN if via_domain and authority == _COMPANY_AUTHORITY else authority


def local_machine_id(services: Any) -> str:
    """Stable per-installation machine identifier for device diagnostics (never blocks login)."""
    settings = getattr(services, "settings_repo", None)
    if settings is None:
        return hashlib.sha256(platform.node().encode("utf-8", errors="ignore")).hexdigest()[:24]
    existing = settings.get("enterprise.machine_id")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()[:64]
    generated = secrets.token_hex(16)
    if hasattr(settings, "set_if_missing"):
        return str(settings.set_if_missing("enterprise.machine_id", generated))[:64]
    if hasattr(settings, "set"):
        settings.set("enterprise.machine_id", generated)
    return generated


@dataclass
class EnterpriseSocketContext:
    user: User | None = None


CURRENT_ENTERPRISE_SOCKET: ContextVar[EnterpriseSocketContext | None] = ContextVar(
    "enterprise_socket", default=None
)


def enterprise_error(code: ErrorCode) -> OctopError:
    return OctopError.localized(code)


def verify_company_tenant(
    services: Any, users: Any, claims: dict[str, Any], binding_user_id: int | None
) -> str:
    """An authenticated installation admin pins the company through their Feishu bind."""
    tenant = claims.get("tenant_key")
    if not isinstance(tenant, str) or not tenant:
        raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_REQUIRED)
    expected = services.settings_repo.get("enterprise.tenant_key")
    if expected is None:
        actor = users.get_by_id(binding_user_id) if binding_user_id is not None else None
        if actor is None or not actor.is_admin:
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_REQUIRED)
        expected = services.settings_repo.set_if_missing("enterprise.tenant_key", tenant)
    if tenant != expected:
        raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
    return tenant


def record_company_identity(
    services: Any, user_id: int, client_id: str, subject: str, tenant: str
) -> None:
    services.settings_repo.set(
        f"enterprise.feishu.{user_id}",
        json.dumps({"client_id": client_id, "subject": subject, "tenant_key": tenant}),
    )


class EnterpriseCenter:
    """Use the existing revocable device store with an identity-only grant kind."""

    def __init__(self, server: Any) -> None:
        self.server = server

    def require_enabled(self) -> None:
        if not self.server.services.config.enterprise_center_enabled:
            raise enterprise_error(ErrorCode.ENTERPRISE_NOT_CONFIGURED)

    def require_employee(self, user: User) -> str:
        self.require_enabled()
        provider = self.server.services.sso_repo.get_by_kind("feishu")
        linked = self.server.user_manager.list_sso_identities(user.id)
        identity = next(
            (
                item
                for item in linked
                if item.kind == "feishu"
                and provider is not None
                and item.provider_id == provider.id
            ),
            None,
        )
        if (
            provider is None
            or not provider.enabled
            or not provider.client_id.strip()
            or not provider.client_secret_enc
            or identity is None
        ):
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_REQUIRED)
        try:
            verified = json.loads(
                self.server.services.settings_repo.get(f"enterprise.feishu.{user.id}") or "null"
            )
            tenant = self.server.services.settings_repo.get("enterprise.tenant_key")
            if not tenant or verified != {
                "client_id": provider.client_id,
                "subject": identity.subject,
                "tenant_key": tenant,
            }:
                raise ValueError
        except (ValueError, TypeError):
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_REQUIRED) from None
        return hashlib.sha256(f"{provider.client_id}:{identity.subject}".encode()).hexdigest()

    @property
    def devices(self) -> MobileAccessService:
        return service_for(self.server)

    async def begin(
        self, name: str, network_key: str, *, machine_id: str | None = None
    ) -> dict[str, Any]:
        self.require_enabled()
        result = await self.devices.begin_pairing(
            name=name,
            platform="web",
            network_key=network_key,
            kind="enterprise",
            machine_id=machine_id,
        )
        return {**result, "direct_login_uri": FEISHU_DIRECT_START_PATH}

    def has_pending_pairing(self, code: str) -> bool:
        self.require_enabled()
        return self.devices.has_pending_pairing(code=code, kind="enterprise")

    async def inspect(self, user: User, code: str) -> dict[str, Any]:
        await asyncio.to_thread(self.require_employee, user)
        try:
            return await self.devices.inspect_pairing(user_id=user.id, code=code, kind="enterprise")
        except OctopError as error:
            if error.code == ErrorCode.AUTH_FAILED and error.status == 401:
                raise enterprise_error(ErrorCode.ENTERPRISE_CODE_INVALID) from None
            raise

    async def approve(self, user: User, code: str) -> dict[str, Any]:
        await asyncio.to_thread(self.require_employee, user)
        try:
            return await self.devices.approve_pairing(
                user_id=user.id, code=code, scopes=["enterprise"], kind="enterprise"
            )
        except OctopError as error:
            if error.code == ErrorCode.AUTH_FAILED and error.status == 401:
                raise enterprise_error(ErrorCode.ENTERPRISE_CODE_INVALID) from None
            raise

    async def exchange(self, secret: str, network_key: str) -> dict[str, Any]:
        self.require_enabled()
        return await self.devices.exchange_pairing(
            pairing_secret=secret, network_key=network_key, kind="enterprise"
        )

    def profile(self, token: str, *, board_recipient: bool = False) -> dict[str, Any]:
        self.require_enabled()
        session = self.devices.authenticate(token)
        if session.scopes != ("enterprise",):
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        user = self.server.user_manager.get_by_id(session.user_id)
        if user is None:
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        subject = self.require_employee(user)
        from octop.infra.enterprise_resources.member_access import MCP_IDS, access_for

        access = access_for(self.server)
        permissions = {key for key in PERMISSIONS if user_has_permission(user, key)}
        member_access = access.status(user) if access.configured else None
        if member_access:
            if member_access["mcp_ids"]:
                permissions.add("connector_enabled")
            if member_access["companion"]:
                permissions.add("experts")
            # Older clients validate these three literal IDs in session profiles.
            # Full MCP access remains enforced by the dedicated catalog endpoint.
            member_access = {
                **member_access,
                "mcp_ids": [
                    entry_id for entry_id in member_access["mcp_ids"] if entry_id in MCP_IDS
                ],
            }
        recipient = None
        if board_recipient and "connector_enabled" in permissions:
            # Only the verified employee's own union ID, never a client-supplied target.
            identity = json.loads(
                self.server.services.settings_repo.get(f"enterprise.feishu.{user.id}") or "{}"
            )
            if (
                str(identity.get("subject")).startswith("on_")
                and hashlib.sha256(
                    f"{identity.get('client_id')}:{identity.get('subject')}".encode()
                ).hexdigest()
                == subject
            ):
                recipient = identity.get("subject")
        return {
            **({"board_recipient": recipient} if recipient else {}),
            "subject": subject,
            "display_name": user.label,
            "board_templates": True,
            "permissions": sorted(permissions),
            **({"member_access": member_access} if member_access else {}),
            "device_id": session.device_id,
            "expires_at": session.expires_at,
        }

    async def revoke(self, token: str) -> None:
        await asyncio.to_thread(self.profile, token)
        session = await asyncio.to_thread(self.devices.authenticate, token)
        await self.devices.revoke(user_id=session.user_id, device_id=session.device_id)

    def proactive_member(self, token: str) -> tuple[str, str, str]:
        """Return only the authenticated device's verified Feishu identity."""
        self.require_enabled()
        session = self.devices.authenticate(token)
        if session.scopes != ("enterprise",):
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        user = self.server.user_manager.get_by_id(session.user_id)
        if user is None:
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        subject = self.require_employee(user)
        identity = json.loads(
            self.server.services.settings_repo.get(f"enterprise.feishu.{user.id}") or "{}"
        )
        if (
            hashlib.sha256(
                f"{identity.get('client_id')}:{identity.get('subject')}".encode()
            ).hexdigest()
            != subject
        ):
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_REQUIRED)
        return subject, str(identity["tenant_key"]), str(identity["subject"])

    def _verify_tenant_feishu_member(self, union_id: str, tenant_key: str) -> Any | None:
        if not union_id or not tenant_key:
            return None
        expected_tenant = self.server.services.settings_repo.get("enterprise.tenant_key")
        provider = self.server.services.sso_repo.get_by_kind("feishu")
        if (
            not expected_tenant
            or provider is None
            or not provider.enabled
            or not provider.client_id.strip()
            or not provider.client_secret_enc
            or not secrets.compare_digest(str(expected_tenant).encode(), tenant_key.encode())
        ):
            return None
        sender = self.server.services.user_repo.get_by_sso(provider.id, union_id)
        if sender is None or sender.disabled:
            return None
        try:
            verified = json.loads(
                self.server.services.settings_repo.get(f"enterprise.feishu.{sender.id}") or "null"
            )
        except (ValueError, TypeError):
            return None
        if not isinstance(verified, dict):
            return None
        if not (
            secrets.compare_digest(
                str(verified.get("client_id") or "").encode(), provider.client_id.encode()
            )
            and secrets.compare_digest(
                str(verified.get("subject") or "").encode(), union_id.encode()
            )
            and secrets.compare_digest(
                str(verified.get("tenant_key") or "").encode(), str(expected_tenant).encode()
            )
        ):
            return None
        return sender

    def verify_feishu_sender(
        self,
        token: str,
        union_id: str,
        tenant_key: str,
        *,
        allow_tenant_member: bool = False,
    ) -> dict[str, Any]:
        """Compare a live device owner's (or same-tenant employee's) verified Feishu identity."""
        profile = self.profile(token)
        session = self.devices.authenticate(token)
        identity = json.loads(
            self.server.services.settings_repo.get(f"enterprise.feishu.{session.user_id}") or "null"
        )
        is_owner = bool(
            identity
            and union_id
            and tenant_key
            and secrets.compare_digest(str(identity["subject"]).encode(), union_id.encode())
            and secrets.compare_digest(str(identity["tenant_key"]).encode(), tenant_key.encode())
        )
        if not allow_tenant_member:
            return {"verified": is_owner, "subject": profile["subject"]}
        if is_owner:
            owner_name = str(profile.get("display_name") or "").strip()
            return {
                "verified": True,
                "subject": profile["subject"],
                "is_owner": True,
                **({"sender_name": owner_name} if owner_name else {}),
            }
        sender = self._verify_tenant_feishu_member(union_id, tenant_key)
        if sender is None:
            return {"verified": False, "subject": profile["subject"]}
        sender_name = str(sender.display_name or sender.username or "").strip()
        return {
            "verified": True,
            "subject": profile["subject"],
            "is_owner": False,
            **({"sender_name": sender_name} if sender_name else {}),
        }


class EnterpriseClient:
    """Pull only identity and permissions. The center cannot send commands to this node."""

    def __init__(self, server: Any) -> None:
        self.server = server
        config = server.services.config
        self.services = server.services
        self.authority = validate_server_url(config.enterprise_authority_url)
        self.login_url = _COMPANY_LOGIN if self.authority == _COMPANY_AUTHORITY else self.authority
        if config.enterprise_center_enabled or config.bind_host not in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            raise ValueError(
                "enterprise clients must be separate from the center and bind to loopback"
            )
        self._pending: dict[str, dict[str, Any]] = {}
        self._cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()

    async def _remote(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _, data = await self._remote_with_origin(method, path, token=token, body=body)
        return data

    async def _remote_with_origin(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: dict[str, Any] | None = None,
        use_backup: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        origins: tuple[str, ...] = (self.authority,)
        route = path.partition("?")[0]
        if path in _LOGIN_PATHS and self.login_url == _COMPANY_LOGIN:
            origins = (_COMPANY_AUTHORITY,) if use_backup else (_COMPANY_LOGIN, _COMPANY_AUTHORITY)
        elif method == "POST" and route.startswith(CENTER_PATH + "/mcp/grants/"):
            # Issue once on the catalog's working connection. A grant is not an idempotent read.
            origins = (mcp_transport_origin(self.authority, use_backup),)
        elif self.authority == _COMPANY_AUTHORITY and (
            (
                method == "GET"
                and (
                    route in _SYNC_READ_PATHS
                    or route.startswith(CENTER_PATH + "/resources/bundles/")
                )
            )
            # Device status is an upsert. Never replay inference or other writes.
            or (method == "POST" and route == CENTER_PATH + "/client-updates/report")
        ):
            origins = (_COMPANY_AUTHORITY, _COMPANY_LOGIN)
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            if path == CENTER_PATH + "/mcp/catalog":
                headers["X-Octop-MCP-Protocols"] = "http,https"
                headers["X-Octop-MCP-Gateway"] = "1"
            timeout = 75 if route.startswith(PROACTIVE_CENTER_PATH) and method == "POST" else 10
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                for origin in origins:
                    can_retry = origin != origins[-1]
                    try:
                        response = await client.request(
                            method,
                            origin + path,
                            headers=headers,
                            json=body,
                            timeout=httpx.Timeout(10, connect=3) if can_retry else timeout,
                        )
                    except httpx.TransportError:
                        if can_retry:
                            continue
                        raise
                    if not can_retry or response.status_code not in _GATEWAY_FAILURES:
                        break
            if response.status_code in {401, 403}:
                raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
            if path.startswith(BOARD_TEMPLATES_PATH + "/"):
                codes = {
                    400: ErrorCode.ENTERPRISE_RESOURCE_INVALID,
                    404: ErrorCode.NOT_FOUND,
                    409: ErrorCode.ENTERPRISE_RESOURCE_CONFLICT,
                }
                if response.status_code in codes:
                    raise enterprise_error(codes[response.status_code])
            if route.startswith(PROACTIVE_CENTER_PATH):
                if response.status_code == 404:
                    raise enterprise_error(ErrorCode.NOT_FOUND)
                if response.status_code == 409:
                    raise OctopError.localized(ErrorCode.CHANNEL_BOT_ALREADY_BOUND, status=409)
                if response.status_code == 400:
                    raise enterprise_error(ErrorCode.CHANNEL_INVALID_CREDENTIALS)
            response.raise_for_status()
            if response.status_code == 204:
                return origin, {}
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError("invalid enterprise response")
            return origin, result
        except OctopError:
            raise
        except (httpx.HTTPError, ValueError):
            # Do not include response text, credentials or private network details in errors.
            raise enterprise_error(ErrorCode.ENTERPRISE_UNAVAILABLE) from None

    async def begin(self, name: str, *, binding_user_id: int | None = None) -> dict[str, Any]:
        now = time.time()
        self._pending = {key: row for key, row in self._pending.items() if row["expires_at"] > now}
        if len(self._pending) >= 32:
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        machine_id = await asyncio.to_thread(local_machine_id, self.services)
        host_label = platform.node().strip()
        device_label = name.strip() or host_label or "Octop Desktop"
        if (
            host_label
            and host_label not in device_label
            and len(device_label) + len(host_label) + 3 <= 80
        ):
            device_label = f"{device_label} ({host_label})"
        origin, challenge = await self._remote_with_origin(
            "POST",
            CENTER_PATH + "/pairings",
            body={"name": device_label[:80], "machine_id": machine_id},
        )
        try:
            credential = str(challenge["pairing_secret"])
            code = str(challenge["user_code"])
            expires = min(int(challenge["expires_at"]), int(now) + 300)
            if not 20 <= len(credential) <= 100 or expires <= now:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise enterprise_error(ErrorCode.ENTERPRISE_UNAVAILABLE) from None
        login_id = secrets.token_urlsafe(32)
        self._pending[login_id] = {
            "secret": credential,
            "use_backup": origin != self.login_url,
            "expires_at": expires,
            "next_poll": 0.0,
            "binding_user_id": binding_user_id,
        }
        direct_path = challenge.get("direct_login_uri")
        direct_login_uri = (
            origin + direct_path + "?" + urlencode({"code": code})
            if isinstance(direct_path, str) and direct_path.startswith("/api/enterprise/")
            else None
        )
        return {
            "login_id": login_id,
            "user_code": code,
            "verification_uri": origin + "/enterprise/approve?" + urlencode({"code": code}),
            **({"direct_login_uri": direct_login_uri} if direct_login_uri else {}),
            "expires_at": expires,
            "interval": 2,
        }

    def _state(self, user_id: int) -> dict[str, Any]:
        raw = self.server.services.secret_repo.get(f"enterprise.identity.{user_id}")
        if raw is None:
            raise enterprise_error(ErrorCode.ENTERPRISE_LOGIN_REQUIRED)
        try:
            state = decrypt_json(self.server.services.secret_repo, _SECRET_PURPOSE, raw)
            if state.get("authority") != self.authority or not state.get("token"):
                raise ValueError
            return state
        except (InvalidToken, ValueError, TypeError):
            raise enterprise_error(ErrorCode.ENTERPRISE_LOGIN_REQUIRED) from None

    def _store_state(self, user_id: int, state: dict[str, Any]) -> None:
        from octop.infra.utils.json_file import read_json_object, write_json_atomic

        # Keep the explicitly approved company mode when a later installer has no preset.
        path = self.server.paths.config
        config = read_json_object(path) or {}
        if config.get("enterprise_authority_url") != self.authority:
            config["enterprise_authority_url"] = self.authority
            write_json_atomic(path, config)
        repo = self.services.secret_repo
        from octop.infra.connectors.enterprise_mcp_store import EnterpriseMcpStore

        EnterpriseMcpStore(self.services.settings_repo, repo, self.authority).reset_subject(
            user_id, str(state["subject"])
        )
        repo.set(f"enterprise.identity.{user_id}", encrypt_json(repo, _SECRET_PURPOSE, state))

    @staticmethod
    def _profile(raw: dict[str, Any], subject: str | None = None) -> dict[str, Any]:
        try:
            if raw.get("member_access") is not None:
                from octop.infra.enterprise_resources.member_access import MemberAccessStatus

                MemberAccessStatus.model_validate(raw["member_access"])
            actual = raw["subject"]
            permissions = raw["permissions"]
            if (
                not isinstance(actual, str)
                or not actual
                or (subject is not None and subject != actual)
                or not isinstance(permissions, list)
                or not all(isinstance(key, str) for key in permissions)
                or int(raw["expires_at"]) <= time.time()
            ):
                raise ValueError
            return {**raw, "permissions": sorted(set(permissions) & PERMISSIONS.keys())}
        except (KeyError, TypeError, ValueError):
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED) from None

    async def poll(
        self, login_id: str, *, confirmed: bool = False
    ) -> tuple[dict[str, Any], User | None]:
        async with self._login_lock:
            row = self._pending.get(login_id)
            if row is None or row["expires_at"] <= time.time():
                self._pending.pop(login_id, None)
                return {"status": "expired"}, None
            if row["next_poll"] > time.monotonic() and not (confirmed and row.get("grant")):
                return {"status": "pending"}, None
            row["next_poll"] = time.monotonic() + 2
            result = row.get("grant")
            if result is None:
                origin, result = await self._remote_with_origin(
                    "POST",
                    CENTER_PATH + "/pairings/exchange",
                    use_backup=row["use_backup"],
                    body={"pairing_secret": row["secret"]},
                )
                row["use_backup"] = origin != self.login_url
            if result.get("status") == "pending":
                return {"status": "pending"}, None
            token = result.get("access_token")
            if result.get("status") != "approved" or not isinstance(token, str):
                raise enterprise_error(ErrorCode.ENTERPRISE_UNAVAILABLE)
            row["grant"] = result
            _, raw_profile = await self._remote_with_origin(
                "GET", CENTER_PATH + "/session", token=token, use_backup=row["use_backup"]
            )
            profile = self._profile(raw_profile, row.get("company_subject"))
            row["company_subject"] = profile["subject"]
            if row["binding_user_id"] is not None and not confirmed:
                local_user = self.server.user_manager.get_by_id(row["binding_user_id"])
                if local_user is None:
                    raise enterprise_error(ErrorCode.ENTERPRISE_LOCAL_LOGIN_REQUIRED)
                return {
                    "status": "confirm",
                    "company_name": profile.get("display_name", ""),
                    "local_name": local_user.label,
                }, None
            services = self.server.services
            provider = await asyncio.to_thread(
                services.sso_repo.upsert_by_kind,
                "enterprise",
                enabled=False,
                display_name="Enterprise",
                issuer=self.authority,
                client_id="octop-desktop",
                client_secret_enc=None,
                scopes="",
                dashboard_origin=None,
            )
            subject = hashlib.sha256(self.authority.encode()).hexdigest() + ":" + profile["subject"]
            if row["binding_user_id"] is not None:
                user = await self.server.user_manager.bind_sso_identity(
                    user_id=row["binding_user_id"],
                    provider_id=provider.id,
                    subject=subject,
                    claims={"name": profile.get("display_name")},
                )
            else:
                user = await self.server.user_manager.resolve_or_create_sso_user(
                    provider_id=provider.id,
                    subject=subject,
                    claims={"name": profile.get("display_name")},
                )
            state = {"authority": self.authority, "token": token, "subject": profile["subject"]}
            async with self._lock:
                previous_token = None
                with suppress(OctopError):
                    previous_token = (await asyncio.to_thread(self._state, user.id))["token"]
                await asyncio.to_thread(self._store_state, user.id, state)
                self._pending.pop(login_id, None)
                self._cache[user.id] = (
                    time.monotonic() + min(_CACHE_SECONDS, profile["expires_at"] - time.time()),
                    profile,
                )
            if previous_token and previous_token != token:
                with suppress(OctopError):
                    await self._remote(
                        "POST", CENTER_PATH + "/session/revoke", token=previous_token
                    )
            return {"status": "approved"}, replace(
                user, role=Role.USER, permissions=profile["permissions"]
            )

    async def authorize(self, user: User, *, force: bool = False) -> User:
        async with self._lock:
            cached = self._cache.get(user.id)
            if not force and cached is not None and cached[0] > time.monotonic():
                profile = cached[1]
            else:
                state = await asyncio.to_thread(self._state, user.id)
                try:
                    profile = self._profile(
                        await self._remote("GET", CENTER_PATH + "/session", token=state["token"]),
                        state["subject"],
                    )
                except OctopError:
                    self._cache.pop(user.id, None)
                    raise
                deadline = min(_CACHE_SECONDS, max(0, profile["expires_at"] - time.time()))
                self._cache[user.id] = (time.monotonic() + deadline, profile)
            return replace(user, role=Role.USER, permissions=list(profile["permissions"]))

    async def authorize_id(self, user_id: int) -> None:
        manager = self.server.user_manager
        user = manager.get_by_id(user_id) if manager is not None else None
        if user is None:
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        await self.authorize(user, force=True)

    async def authorize_feishu_sender(
        self, msg: InboundMessage, owner_id: int | None
    ) -> int | None:
        """Admit only the enabled channel owner's own company Feishu identity."""
        if msg.channel_type != "feishu":
            return None
        if owner_id is None:
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_SENDER_UNVERIFIED)
        local_user = await asyncio.to_thread(self.services.user_repo.get, owner_id)
        if local_user is None or local_user.disabled:
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        channel = await asyncio.to_thread(self.services.repos.channel_repo.get, msg.channel_id)
        metadata = msg.metadata or {}
        union_id = metadata.get("sender_union_id")
        tenant_key = metadata.get("sender_tenant_key")
        if (
            channel is None
            or not channel.enabled
            or channel.kind != "feishu"
            or channel.user_id != owner_id
            or channel.agent_id != msg.tenant_id
            or not isinstance(union_id, str)
            or not 1 <= len(union_id) <= 128
            or not isinstance(tenant_key, str)
            or not 1 <= len(tenant_key) <= 128
        ):
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_SENDER_UNVERIFIED)
        state = await asyncio.to_thread(self._state, owner_id)
        colleague_group = metadata.get("chat_type") == "group" and feishu_group_colleague_enabled(
            channel
        )
        body: dict[str, Any] = {"union_id": union_id, "tenant_key": tenant_key}
        if colleague_group:
            body["allow_tenant_member"] = True
        proof = await self._remote(
            "POST",
            FEISHU_SENDER_PATH,
            token=state["token"],
            body=body,
        )
        if proof.get("verified") is not True or proof.get("subject") != state["subject"]:
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_SENDER_MISMATCH)
        if colleague_group and not metadata.get("sender_name"):
            resolved_name = proof.get("sender_name")
            if isinstance(resolved_name, str) and resolved_name.strip():
                if msg.metadata is None:
                    msg.metadata = {}
                msg.metadata["sender_name"] = resolved_name.strip()
        # Older centers only support sender verification. Keep the verified identity
        # (never a chat or thread handle) for revalidation when a personal alert fires.
        if metadata.get("chat_type") == "p2p":
            await asyncio.to_thread(self._remember_sender, owner_id, union_id, tenant_key)
        return owner_id

    def _remember_sender(self, user_id: int, union_id: str, tenant_key: str) -> None:
        repo = self.services.secret_repo
        key = f"enterprise.board_sender.{user_id}"
        payload = {"union_id": union_id, "tenant_key": tenant_key}
        if (raw := repo.get(key)) is not None:
            with suppress(InvalidToken):
                if decrypt_json(repo, _SECRET_PURPOSE, raw) == payload:
                    return
        repo.set(key, encrypt_json(repo, _SECRET_PURPOSE, payload))

    async def proactive_request(
        self,
        user_id: int,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> dict[str, Any]:
        state = await asyncio.to_thread(self._state, user_id)
        return await self._remote(
            method,
            PROACTIVE_CENTER_PATH + path,
            token=state["token"],
            body=body,
        )

    async def board_recipient(self, user_id: int, subject: str) -> str | None:
        """Get only the grant owner's verified Feishu union ID for a private bot push."""
        state = await asyncio.to_thread(self._state, user_id)
        if not subject or state["subject"] != subject:
            return None
        profile = self._profile(
            await self._remote(
                "GET", CENTER_PATH + "/session?board_recipient=true", token=state["token"]
            ),
            subject,
        )
        if "connector_enabled" not in profile["permissions"]:
            return None
        recipient = profile.get("board_recipient")
        if isinstance(recipient, str) and recipient.startswith("on_") and 3 < len(recipient) <= 128:
            return recipient
        repo = self.services.secret_repo
        raw = await asyncio.to_thread(repo.get, f"enterprise.board_sender.{user_id}")
        if not raw:
            return None
        sender = await asyncio.to_thread(decrypt_json, repo, _SECRET_PURPOSE, raw)
        proof = await self._remote("POST", FEISHU_SENDER_PATH, token=state["token"], body=sender)
        return (
            str(sender["union_id"])
            if proof.get("verified") is True
            and proof.get("subject") == subject
            and str(sender["union_id"]).startswith("on_")
            else None
        )

    def cached_member_access(self, user_id: int) -> dict[str, Any] | None:
        cached = self._cache.get(user_id)
        value = cached[1].get("member_access") if cached else None
        return value if isinstance(value, dict) else None

    async def board_templates(
        self, user: User, operation: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Old centers deny unknown device paths. Negotiate before sending any layout."""
        current = await self.authorize(user, force=True)
        if not user_has_permission(current, "connector_enabled"):
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        profile = self._cache[user.id][1]
        if profile.get("board_templates") is not True:
            if operation == "catalog":
                return {"mode": "unsupported", "members": [], "templates": []}
            raise enterprise_error(ErrorCode.ENTERPRISE_NOT_CONFIGURED)
        method = {"catalog": "GET", "publish": "POST", "copy": "POST", "withdraw": "POST"}[
            operation
        ]
        state = await asyncio.to_thread(self._state, user.id)
        if state["subject"] != profile["subject"]:
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        return await self._remote(
            method, BOARD_TEMPLATES_PATH + "/" + operation, token=state["token"], body=body
        )

    async def fetch_mcp_catalog(self, user: User) -> tuple[str, dict[str, Any], bool]:
        """Use the company credential only for its dedicated read-only directory."""
        current = await self.authorize(user, force=True)
        if not user_has_permission(current, "connector_enabled"):
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        state = await asyncio.to_thread(self._state, user.id)
        origin, snapshot = await self._remote_with_origin(
            "GET", CENTER_PATH + "/mcp/catalog", token=state["token"]
        )
        return str(state["subject"]), snapshot, origin != self.authority

    async def submit_meeting_record(
        self, user: User, body: dict[str, Any], *, expected_subject: str = ""
    ) -> dict[str, Any]:
        """Send captured meeting data using this member's revocable identity grant."""
        await self.authorize(user, force=True)
        state = await asyncio.to_thread(self._state, user.id)
        if expected_subject and state["subject"] != expected_subject:
            raise enterprise_error(ErrorCode.ENTERPRISE_FEISHU_SENDER_MISMATCH)
        return await self._remote(
            "POST", CENTER_PATH + "/meeting-knowledge/transcripts", token=state["token"], body=body
        )

    async def shared_meeting_intake(self, token: str) -> dict[str, Any]:
        return await self._remote("GET", SHARED_MEETING_INTAKE_PATH, token=token)

    async def submit_shared_meeting_record(
        self, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._remote("POST", SHARED_MEETING_INTAKE_PATH, token=token, body=body)

    async def shared_meeting_summary(
        self, token: str, meeting_id: str, inviter: str, recipient: str
    ) -> dict[str, Any]:
        return await self._remote(
            "POST",
            SHARED_MEETING_SUMMARY_PATH,
            token=token,
            body={
                "meeting_id": meeting_id,
                "inviter_open_id": inviter,
                "recipient_open_id": recipient,
            },
        )

    async def meeting_vault_request(
        self, user: User, operation: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        method, path = {
            "access": ("GET", "/access"),
            "token": ("POST", "/vault-token"),
            "revoke": ("POST", "/vault-token/revoke"),
            "search": ("POST", "/search"),
            "graph": ("GET", "/graph"),
        }[operation]
        await self.authorize(user, force=True)
        state = await asyncio.to_thread(self._state, user.id)
        return await self._remote(
            method, CENTER_PATH + "/meeting-knowledge" + path, token=state["token"], body=body
        )

    async def fetch_resource_catalog(self, user: User) -> tuple[str, dict[str, Any]]:
        current = await self.authorize(user, force=True)
        if not any(user_has_permission(current, key) for key in ("experts", "skills")):
            raise enterprise_error(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        state = await asyncio.to_thread(self._state, user.id)
        value = await self._remote("GET", CENTER_PATH + "/resources/catalog", token=state["token"])
        return str(state["subject"]), value

    async def fetch_resource_bundle(self, user: User, content_digest: str) -> dict[str, Any]:
        if len(content_digest) != 64 or any(c not in "0123456789abcdef" for c in content_digest):
            raise enterprise_error(ErrorCode.ENTERPRISE_RESOURCE_INVALID)
        state = await asyncio.to_thread(self._state, user.id)
        return await self._remote(
            "GET", CENTER_PATH + "/resources/bundles/" + content_digest, token=state["token"]
        )

    async def logout(self, user_id: int) -> None:
        async with self._lock:
            try:
                state = await asyncio.to_thread(self._state, user_id)
                await self._remote("POST", CENTER_PATH + "/session/revoke", token=state["token"])
            except OctopError:
                pass
            finally:
                self._cache.pop(user_id, None)
                await asyncio.to_thread(
                    self.services.secret_repo.delete, f"enterprise.identity.{user_id}"
                )
                await asyncio.to_thread(
                    self.services.secret_repo.delete, f"enterprise.board_sender.{user_id}"
                )


def center_for(server: Any) -> EnterpriseCenter:
    return EnterpriseCenter(server)


def client_for(server: Any) -> EnterpriseClient | None:
    services = getattr(server, "services", None)
    if services is None or not getattr(
        getattr(services, "config", None), "enterprise_authority_url", ""
    ):
        return None
    client = getattr(server, "_enterprise_client", None)
    if client is None or client.services is not services:
        client = EnterpriseClient(server)
        server._enterprise_client = client
    return client


def has_local_password_account(server: Any) -> bool:
    return any(row.password_hash for row in server.services.user_repo.list(include_disabled=False))
