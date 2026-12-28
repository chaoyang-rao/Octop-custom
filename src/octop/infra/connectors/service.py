"""Connector service — MCP config assembly and credential access."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from octop.config import OctopConfig
from octop.infra.connectors import chrome_devtools, qcc
from octop.infra.connectors.builder import build_http_mcp_spec, mcp_server_name, new_internal_token
from octop.infra.connectors.catalog import get_catalog_entry, uses_internal_http_mcp
from octop.infra.connectors.crypto import decrypt_credentials, encrypt_credentials
from octop.infra.connectors.custom_mcp import (
    CUSTOM_MCP_DISPLAY_NAME,
    CUSTOM_MCP_KIND,
    build_oauth_storage,
    enabled_harness_configs,
    expand_custom_instances,
    extract_servers,
    is_custom_mcp_kind,
    mark_oauth_reauth_required,
    merge_preserved_oauth,
    oauth_configured,
    oauth_tokens_from_spec,
    redact_servers_for_api,
    server_enabled,
    set_oauth_required_in_spec,
    shared_mcp_server_name,
    validate_servers_map,
    wrap_servers,
)
from octop.infra.connectors.default_open import merge_mcp_servers_with_defaults, read_default_open
from octop.infra.connectors.gateway import agently_auth
from octop.infra.connectors.gateway.cli_dirs import (
    remove_connector_cli_dirs,
    resolve_cli_config_key,
)
from octop.infra.connectors.gateway.feishu_user_auth import (
    PERSONAL_FEISHU_MIN_SCOPES,
    complete_user_device_login,
    start_user_device_login,
    verify_personal_user_grant,
)
from octop.infra.connectors.oauth import refresh_oauth_credentials
from octop.infra.connectors.oauth.registry import refresh_custom_mcp_oauth
from octop.infra.db.repos.connectors import ConnectorRepo, ConnectorRow
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.paths import PathLayout
from octop.infra.utils.ulid import new_ulid

if TYPE_CHECKING:
    from octop.infra.connectors.enterprise_mcp_store import EnterpriseMcpStore
    from octop.infra.db.repos._base import DbRow
    from octop.infra.db.repos.proactive_onboarding import ProactiveOnboardingRepo

logger = logging.getLogger(__name__)

_OAUTH_REFRESH_SKEW_SEC = 120

# Shared only within one process and application repository.
_QCC_LOCKS: WeakKeyDictionary[ConnectorRepo, dict[str, asyncio.Lock]] = WeakKeyDictionary()
_AGENTLY_LOCKS: WeakKeyDictionary[ConnectorRepo, dict[str, asyncio.Lock]] = WeakKeyDictionary()


@dataclass(frozen=True)
class _ManagedFeishuAttempt:
    cli_key: str
    expires_at: float
    device_code: str = field(repr=False)
    binding: tuple[str, str, str]


# HTTP requests and onboarding share the same application repository.
_MANAGED_FEISHU_ATTEMPTS: WeakKeyDictionary[ConnectorRepo, dict[str, _ManagedFeishuAttempt]] = (
    WeakKeyDictionary()
)


class ConnectorNameTakenError(ValueError):
    """Raised when a connector display name is already owned by the user."""


class ManagedFeishuIdentityMismatch(ValueError):
    """A managed Feishu device grant belongs to a different account."""


def list_user_connector_instances(
    repo: ConnectorRepo,
    user_id: int,
    *,
    active_only: bool = False,
    with_credentials: bool = False,
) -> list[ConnectorRow]:
    """List connector instances for *user_id* with optional filters."""
    rows = repo.list_by_user(user_id)
    if active_only:
        rows = [r for r in rows if r.status == "active"]
    if with_credentials:
        rows = [r for r in rows if r.has_credentials]
    return rows


class ConnectorService:
    def __init__(
        self,
        *,
        repo: ConnectorRepo,
        secret_repo: SecretRepo,
        settings_repo: Any,
        config: OctopConfig,
        proactive_onboarding_repo: ProactiveOnboardingRepo | None = None,
    ) -> None:
        self._repo = repo
        self._secret_repo = secret_repo
        self._settings_repo = settings_repo
        self._config = config
        self._proactive_onboarding_repo = proactive_onboarding_repo

    def managed_feishu_binding(self, instance_id: str) -> DbRow | None:
        repo = self._proactive_onboarding_repo
        return repo.by_connector(instance_id) if repo is not None else None

    def _require_unmanaged_feishu_app(self, app_id: str) -> None:
        # The CLI token store is keyed by app and user, so a second connector
        # with the same app must not overwrite the managed grant.
        repo = self._proactive_onboarding_repo
        if repo is not None and repo.by_app(app_id) is not None:
            raise OctopError.localized(ErrorCode.FORBIDDEN)

    def enterprise_mcp_store(self) -> EnterpriseMcpStore:
        from octop.infra.connectors.enterprise_mcp_store import EnterpriseMcpStore

        return EnterpriseMcpStore(
            self._settings_repo,
            self._secret_repo,
            str(getattr(self._config, "enterprise_authority_url", "")),
        )

    def enterprise_mcp_fingerprint(
        self, user_id: int, server_name: str, spec: dict[str, Any]
    ) -> str | None:
        if server_name in self.get_custom_servers(user_id):
            return None
        if re.fullmatch(r"corp_[a-f0-9]{16}", server_name) is None:
            return None
        return self.enterprise_mcp_store().binding_for_spec(user_id, server_name, spec)

    def list_user_instances(
        self,
        user_id: int,
        *,
        active_only: bool = False,
        with_credentials: bool = False,
    ) -> list[ConnectorRow]:
        return list_user_connector_instances(
            self._repo,
            user_id,
            active_only=active_only,
            with_credentials=with_credentials,
        )

    def decrypt(self, instance_id: str) -> dict[str, Any]:
        row = self._repo.get(instance_id)
        if row is None or not row.credential_blob:
            return {}
        return decrypt_credentials(self._secret_repo, row.credential_blob)

    def encrypt_and_store(
        self,
        *,
        instance_id: str,
        payload: dict[str, Any],
    ) -> None:
        stored = dict(payload)
        row = self._repo.get(instance_id)
        if row is not None:
            entry = get_catalog_entry(row.kind)
            if entry is not None and uses_internal_http_mcp(entry):
                existing = (
                    decrypt_credentials(self._secret_repo, row.credential_blob)
                    if row.credential_blob
                    else {}
                )
                stored["internal_token"] = (
                    existing.get("internal_token")
                    or stored.get("internal_token")
                    or new_internal_token()
                )
            if row.kind in {"agently-cli", "feishu-cli"} and row.credential_blob:
                # Editing a connector must never switch to another instance's grant.
                existing = decrypt_credentials(self._secret_repo, row.credential_blob)
                stored["cli_config_key"] = resolve_cli_config_key(existing)
            elif row.kind == "feishu-cli":
                raw_key = str(stored.get("cli_config_key") or "").strip()
                if raw_key:
                    self.assert_feishu_cli_key_available(raw_key, exclude_instance_id=instance_id)
                    stored["cli_config_key"] = raw_key
                else:
                    stored["cli_config_key"] = new_ulid()
        self._store_credentials(instance_id, stored)

    def _store_credentials(self, instance_id: str, stored: dict[str, Any]) -> None:
        stored["instance_id"] = instance_id
        expires_at = stored.get("expires_at")
        exp = int(expires_at) if expires_at is not None else None
        blob = encrypt_credentials(self._secret_repo, stored)
        self._repo.upsert_credentials(instance_id=instance_id, blob=blob, expires_at=exp)

    async def ensure_fresh_credentials(
        self,
        instance_id: str,
        kind: str,
    ) -> dict[str, Any]:
        if kind == "qcc":
            return await self._fresh_qcc(instance_id)
        creds = self.decrypt(instance_id)
        entry = get_catalog_entry(kind)
        if entry is None or entry.auth_kind != "oauth2":
            return creds
        expires_at = creds.get("expires_at")
        if expires_at and int(expires_at) > int(time.time()) + 120:
            return creds
        refresh = str(creds.get("refresh_token") or "")
        if not refresh:
            return creds
        try:
            refreshed = await refresh_oauth_credentials(
                kind=kind,
                creds=creds,
                settings_repo=self._settings_repo,
            )
        except Exception:
            return creds
        creds.update(refreshed)
        self.encrypt_and_store(instance_id=instance_id, payload=creds)
        return creds

    def _qcc_lock(self, instance_id: str) -> asyncio.Lock:
        locks = _QCC_LOCKS.setdefault(self._repo, {})
        return locks.setdefault(instance_id, asyncio.Lock())

    async def _fresh_qcc(
        self, instance_id: str, *, rejected_token: str | None = None
    ) -> dict[str, Any]:
        async with self._qcc_lock(instance_id):
            row = self._repo.get(instance_id)
            if row is None or row.kind != "qcc" or row.status != "active":
                return {}
            creds = self.decrypt(instance_id)
            if not qcc.is_oauth_grant(creds):
                return creds
            token = qcc.bearer_token(creds)
            # Another request may already have rotated the token rejected by a 401.
            force = rejected_token is not None and rejected_token == token
            expires = int(creds.get("expires_at") or 0)
            if not force and expires > int(time.time()) + _OAUTH_REFRESH_SKEW_SEC:
                return creds
            if not creds.get("refresh_token"):
                if force or (expires and expires <= int(time.time())):
                    raise ValueError("QCC authorization expired; please authorize again")
                return creds
            if not creds.get("oauth_client_id"):
                raise ValueError("QCC client registration missing; please authorize again")
            refreshed = await refresh_oauth_credentials(
                kind="qcc", creds=creds, settings_repo=self._settings_repo
            )
            creds.update(refreshed)
            self.encrypt_and_store(instance_id=instance_id, payload=creds)
            return creds

    async def _qcc_request(
        self, instance_id: str, resource: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        creds = await self._fresh_qcc(instance_id)
        token = qcc.bearer_token(creds)
        if not token:
            raise ValueError("QCC connector is disconnected")
        try:
            return await qcc.request_resource(resource, token, method, params)
        except Exception as exc:
            if not qcc.is_oauth_grant(creds) or not qcc.unauthorized(exc):
                raise
        creds = await self._fresh_qcc(instance_id, rejected_token=token)
        token = qcc.bearer_token(creds)
        if not token:
            raise ValueError("QCC connector is disconnected")
        return await qcc.request_resource(resource, token, method, params)

    async def handle_qcc_request(self, instance_id: str, body: dict[str, Any]) -> dict[str, Any]:
        from octop.infra.connectors.gateway.protocol import handle_mcp_request

        method = body.get("method")
        if method not in ("tools/list", "tools/call"):
            return handle_mcp_request(kind="qcc", creds={}, body=body)
        try:
            if method == "tools/list":
                listed = await asyncio.gather(
                    *[
                        self._qcc_request(instance_id, resource, "tools/list", {})
                        for resource in qcc.RESOURCES
                    ],
                    return_exceptions=True,
                )
                tools: list[dict[str, Any]] = []
                for resource, item in zip(qcc.RESOURCES, listed, strict=True):
                    if isinstance(item, BaseException):
                        continue
                    tools.extend(qcc.namespace_tools(resource, item))
                if not tools:
                    raise ValueError("QCC MCP request failed; check connection or authorize again")
                result: dict[str, Any] = {"tools": tools}
            else:
                params = dict(body.get("params") or {})
                resource, sep, name = str(params.get("name") or "").partition("__")
                if not sep or resource not in qcc.RESOURCES or not name:
                    raise ValueError("Unknown QCC tool")
                result = await self._qcc_request(
                    instance_id, resource, "tools/call", {**params, "name": name}
                )
            return {"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        except Exception:
            # Upstream exceptions may include credential-bearing request details.
            return {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "error": {
                    "code": -32603,
                    "message": "QCC MCP request failed; check connection or authorize again",
                },
            }

    async def disconnect_qcc(self, instance_id: str) -> None:
        async with self._qcc_lock(instance_id):
            row = self._repo.get(instance_id)
            if row is None:
                return
            if row.kind != "qcc":
                raise ValueError("Not a QCC connector")
            try:
                creds = self.decrypt(instance_id)
                if qcc.is_oauth_grant(creds):
                    await qcc.revoke(creds)
            except Exception as exc:
                # Keep the encrypted grant so the user can retry remote revocation.
                raise ValueError("QCC revocation failed; retry disconnect") from exc
            self._repo.delete(instance_id)

    def reserved_builtin_mcp_names(self, user_id: int) -> set[str]:
        names: set[str] = set()
        for inst in self._repo.list_by_user(user_id):
            if is_custom_mcp_kind(inst.kind):
                continue
            names.add(inst.mcp_server_name)
        return names

    def get_custom_servers(self, user_id: int) -> dict[str, Any]:
        row = self._repo.get_by_user_kind(user_id, CUSTOM_MCP_KIND)
        if row is None or not row.has_credentials:
            return {}
        return extract_servers(self.decrypt(row.instance_id))

    def get_custom_servers_for_api(self, user_id: int) -> dict[str, Any]:
        return redact_servers_for_api(self.get_custom_servers(user_id))

    def put_custom_servers(self, user_id: int, servers: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_custom_servers(user_id)
        merged = merge_preserved_oauth(servers, existing)
        return self._save_custom_servers(user_id, merged)

    def _save_custom_servers(self, user_id: int, servers: dict[str, Any]) -> dict[str, Any]:
        existing = set(self.get_custom_servers(user_id))
        managed_reserved = self.enterprise_mcp_store().known_names(user_id) - existing
        normalized = validate_servers_map(
            servers,
            reserved_names=self.reserved_builtin_mcp_names(user_id) | managed_reserved,
        )
        display_names: set[str] = set()
        for name, spec in normalized.items():
            display_name = (
                str(spec.get("display_name") or "").strip() if isinstance(spec, dict) else ""
            ) or name
            if display_name in display_names or self._repo.name_exists(user_id, display_name):
                raise ConnectorNameTakenError(display_name)
            display_names.add(display_name)
        row = self._repo.get_by_user_kind(user_id, CUSTOM_MCP_KIND)
        if not normalized:
            if row is not None:
                self._repo.delete(row.instance_id)
            return {}
        if row is None:
            instance_id = new_ulid()
            self._repo.create(
                instance_id=instance_id,
                user_id=user_id,
                kind=CUSTOM_MCP_KIND,
                display_name=CUSTOM_MCP_DISPLAY_NAME,
                mcp_server_name=mcp_server_name(CUSTOM_MCP_KIND, instance_id),
            )
        else:
            instance_id = row.instance_id
        self.encrypt_and_store(
            instance_id=instance_id,
            payload=wrap_servers(normalized),
        )
        return normalized

    def apply_custom_server_oauth(
        self,
        user_id: int,
        server_name: str,
        tokens: dict[str, Any],
        *,
        issuer: str,
        resource: str | None,
    ) -> dict[str, Any]:
        servers = dict(self.get_custom_servers(user_id))
        if server_name not in servers:
            raise KeyError(server_name)
        access = str(tokens.get("access_token") or "").strip()
        if not access:
            raise ValueError("missing access_token")
        spec = dict(servers[server_name])
        spec["oauth"] = build_oauth_storage(tokens, issuer=issuer, resource=resource)
        spec = set_oauth_required_in_spec(spec, required=False)
        servers[server_name] = spec
        return self._save_custom_servers(user_id, servers)

    async def ensure_fresh_custom_servers(self, user_id: int) -> dict[str, Any]:
        servers = dict(self.get_custom_servers(user_id))
        changed = False
        now = int(time.time())
        for name, raw in list(servers.items()):
            if not isinstance(raw, dict):
                continue
            oauth = oauth_tokens_from_spec(raw)
            if not oauth_configured(raw):
                continue
            expires_at_raw = oauth.get("expires_at")
            expires_at = int(expires_at_raw) if expires_at_raw is not None else None
            refresh = str(oauth.get("refresh_token") or "").strip()
            if expires_at is not None and expires_at <= now and not refresh:
                servers[name] = mark_oauth_reauth_required(dict(raw))
                changed = True
                continue
            if not refresh:
                continue
            if expires_at is not None and expires_at > now + _OAUTH_REFRESH_SKEW_SEC:
                continue
            try:
                refreshed = await refresh_custom_mcp_oauth(oauth)
            except Exception:
                logger.warning(
                    "custom MCP oauth refresh failed for %r (user_id=%s)",
                    name,
                    user_id,
                    exc_info=True,
                )
                if expires_at is not None and expires_at <= now:
                    servers[name] = mark_oauth_reauth_required(dict(raw))
                    changed = True
                continue
            spec = dict(raw)
            spec["oauth"] = refreshed
            servers[name] = spec
            changed = True
        if not changed:
            return servers
        return self._save_custom_servers(user_id, servers)

    def patch_custom_server_enabled(
        self,
        user_id: int,
        server_name: str,
        *,
        enabled: bool,
    ) -> dict[str, Any]:
        return self.patch_custom_server(user_id, server_name, enabled=enabled)

    def patch_custom_server(
        self,
        user_id: int,
        server_name: str,
        *,
        enabled: bool | None = None,
        default_open: bool | None = None,
        shared: bool | None = None,
    ) -> dict[str, Any]:
        servers = dict(self.get_custom_servers(user_id))
        if server_name not in servers:
            raise KeyError(server_name)
        spec = dict(servers[server_name])
        if enabled is not None:
            spec["enabled"] = enabled
            if not enabled:
                spec.pop("default_open", None)
        if default_open is not None:
            if default_open:
                spec["default_open"] = True
            else:
                spec.pop("default_open", None)
        if shared is not None:
            if shared:
                spec["shared"] = True
            else:
                spec.pop("shared", None)
        servers[server_name] = spec
        return self.put_custom_servers(user_id, servers)

    def note_custom_server_oauth_required(
        self,
        user_id: int,
        server_name: str,
        *,
        required: bool,
    ) -> dict[str, Any]:
        servers = dict(self.get_custom_servers(user_id))
        if server_name not in servers:
            raise KeyError(server_name)
        spec = dict(servers[server_name])
        servers[server_name] = set_oauth_required_in_spec(spec, required=required)
        return self._save_custom_servers(user_id, servers)

    def patch_custom_server_default_open(
        self,
        user_id: int,
        server_name: str,
        *,
        default_open: bool,
    ) -> dict[str, Any]:
        return self.patch_custom_server(user_id, server_name, default_open=default_open)

    def list_instances_for_api(self, user_id: int) -> list[dict[str, Any]]:
        """Built-in rows + expanded custom servers (hide parent custom-mcp row)."""
        out: list[dict[str, Any]] = []
        visible = self._repo.list_visible(user_id)
        custom_row = self._repo.get_by_user_kind(user_id, CUSTOM_MCP_KIND)
        for inst in visible:
            if is_custom_mcp_kind(inst.kind):
                continue
            config = ConnectorRepo.parse_config_json(inst)
            out.append(
                {
                    "instance_id": inst.instance_id,
                    "kind": inst.kind,
                    "display_name": inst.display_name,
                    "description": config.get("description"),
                    "status": inst.status,
                    "mcp_server_name": inst.mcp_server_name,
                    "has_credentials": inst.has_credentials,
                    "default_open": read_default_open(config),
                    "shared": inst.shared,
                    "owner_user_id": inst.user_id,
                    "created_at": inst.created_at,
                    "updated_at": inst.updated_at,
                }
            )
        if custom_row is not None and custom_row.has_credentials:
            out.extend(
                expand_custom_instances(
                    parent=custom_row,
                    servers=extract_servers(self.decrypt(custom_row.instance_id)),
                )
            )
        # Per-server ``shared`` lives in the encrypted bag, not on the parent row.
        for parent in self._repo.list_by_kind(CUSTOM_MCP_KIND):
            if parent.user_id == user_id or not parent.has_credentials:
                continue
            out.extend(
                expand_custom_instances(
                    parent=parent,
                    servers=extract_servers(self.decrypt(parent.instance_id)),
                    shared_view=True,
                )
            )
        for item in out:
            item.setdefault("owner_user_id", user_id)
            item.setdefault("shared", False)
            # list_visible already applied the per-instance group layer.
            item["usable"] = True
        existing_names = {str(item["mcp_server_name"]) for item in out}
        out.extend(self.enterprise_mcp_store().instances(user_id, existing_names))
        return out

    def list_active_mcp_server_names(self, user_id: int) -> list[str]:
        if not self._repo.connector_feature_allows(user_id):
            return []
        names: list[str] = []
        for inst in self._repo.list_visible(user_id):
            if is_custom_mcp_kind(inst.kind):
                continue
            if inst.status != "active" or not inst.has_credentials:
                continue
            names.append(inst.mcp_server_name)
        for name, spec in self.get_custom_servers(user_id).items():
            if isinstance(spec, dict) and server_enabled(spec):
                names.append(name)
        for parent in self._repo.list_by_kind(CUSTOM_MCP_KIND):
            if parent.user_id == user_id or not parent.has_credentials:
                continue
            for name, spec in extract_servers(self.decrypt(parent.instance_id)).items():
                if isinstance(spec, dict) and spec.get("shared") is True and server_enabled(spec):
                    names.append(shared_mcp_server_name(parent.instance_id, name))
        reserved = set(self.get_custom_servers(user_id))
        names.extend(
            name
            for name in self.enterprise_mcp_store().harness_configs(user_id)
            if name not in names and name not in reserved
        )
        return sorted(names)

    def _active_private_chrome(self, user_id: int) -> ConnectorRow | None:
        if not chrome_devtools.desktop_available() or not self._repo.connector_feature_allows(
            user_id
        ):
            return None
        row = self._repo.get_by_user_kind(user_id, chrome_devtools.KIND)
        if row and row.status == "active" and row.has_credentials and not row.shared:
            return row
        return None

    def chrome_server_for_request(
        self, user_id: int, text: str, *, previous_messages: list[str] | None = None
    ) -> str | None:
        row = self._active_private_chrome(user_id)
        if row is None:
            return None
        domains = chrome_devtools.normalize_domains(str(self.decrypt(row.instance_id)["domains"]))
        if chrome_devtools.requests_browser(text, domains) or (
            previous_messages
            and chrome_devtools.continues_browser_request(text)
            and chrome_devtools.previous_turn_used_browser(previous_messages, row.mcp_server_name)
        ):
            return row.mcp_server_name
        return None

    def chrome_harness_configs(self, user_id: int) -> dict[str, Any]:
        row = self._active_private_chrome(user_id)
        if row is None:
            return {}
        entry = get_catalog_entry(row.kind)
        assert entry is not None
        return {
            row.mcp_server_name: build_http_mcp_spec(
                entry=entry,
                instance_id=row.instance_id,
                creds=self.decrypt(row.instance_id),
                config=self._config,
            )
        }

    def list_default_open_mcp_server_names(self, user_id: int) -> list[str]:
        """Active connectors marked default_open (dashboard + all IM channels)."""
        if not self._repo.connector_feature_allows(user_id):
            return []
        names: list[str] = []
        for inst in self._repo.list_by_user(user_id):
            if is_custom_mcp_kind(inst.kind):
                continue
            if inst.status != "active" or not inst.has_credentials:
                continue
            if read_default_open(ConnectorRepo.parse_config_json(inst)):
                names.append(inst.mcp_server_name)
        for name, spec in self.get_custom_servers(user_id).items():
            if not isinstance(spec, dict) or not server_enabled(spec):
                continue
            if spec.get("default_open") is True:
                names.append(name)
        return names

    def merge_turn_mcp_servers(
        self,
        user_id: int,
        explicit: list[str] | None,
        *,
        apply_defaults: bool | None = None,
        extra_defaults: list[str] | None = None,
    ) -> list[str] | None:
        """Resolve turn MCP servers vs the user's default_open set.

        Dashboard passes an explicit list (``apply_defaults=False``) so users can
        opt out for a turn. IM uses ``explicit is None`` + defaults. Cron follows
        defaults when the job has no picks; explicit Cron picks win as-is.
        ``extra_defaults`` (expert composer picks) are unioned with default_open
        when defaults apply, but only names still available to *user_id*.
        """
        defaults = list(self.list_default_open_mcp_server_names(user_id))
        if extra_defaults:
            allowed = set(self.list_active_mcp_server_names(user_id))
            for name in extra_defaults:
                text = str(name).strip()
                if text and text in allowed and text not in defaults:
                    defaults.append(text)
        return merge_mcp_servers_with_defaults(
            explicit,
            defaults,
            apply_defaults=apply_defaults,
        )

    def validate_mcp_servers_for_user(self, user_id: int, names: list[str]) -> list[str]:
        allowed = set(self.list_active_mcp_server_names(user_id))
        unknown = sorted(set(names) - allowed)
        if unknown:
            raise ValueError(f"mcp_servers not available for user: {unknown}")
        return list(names)

    def custom_harness_configs(self, user_id: int) -> dict[str, Any]:
        if not self._repo.connector_feature_allows(user_id):
            return {}
        configs = enabled_harness_configs(self.get_custom_servers(user_id))
        for parent in self._repo.list_by_kind(CUSTOM_MCP_KIND):
            if parent.user_id == user_id or not parent.has_credentials:
                continue
            servers = extract_servers(self.decrypt(parent.instance_id))
            for name, spec in servers.items():
                if (
                    not isinstance(spec, dict)
                    or spec.get("shared") is not True
                    or not server_enabled(spec)
                ):
                    continue
                built = enabled_harness_configs({name: spec}).get(name)
                if built is not None:
                    configs[shared_mcp_server_name(parent.instance_id, name)] = built
        reserved = set(self.get_custom_servers(user_id))
        for name, spec in self.enterprise_mcp_store().harness_configs(user_id).items():
            if name not in configs and name not in reserved:
                configs[name] = spec
        return configs

    async def mcp_configs_for_user(self, user_id: int) -> dict[str, Any]:
        if not self._repo.connector_feature_allows(user_id):
            return {}
        configs: dict[str, Any] = {}
        for inst in self._repo.list_visible(user_id):
            if inst.status != "active":
                continue
            if is_custom_mcp_kind(inst.kind):
                continue
            entry = get_catalog_entry(inst.kind)
            if entry is None:
                continue
            creds = await self.ensure_fresh_credentials(inst.instance_id, inst.kind)
            if not creds:
                continue
            configs[inst.mcp_server_name] = build_http_mcp_spec(
                entry=entry,
                instance_id=inst.instance_id,
                creds=creds,
                config=self._config,
            )
        await self.ensure_fresh_custom_servers(user_id)
        for parent in self._repo.list_by_kind(CUSTOM_MCP_KIND):
            if parent.user_id == user_id or not parent.has_credentials:
                continue
            servers = extract_servers(self.decrypt(parent.instance_id))
            if any(
                isinstance(spec, dict) and spec.get("shared") is True for spec in servers.values()
            ):
                await self.ensure_fresh_custom_servers(parent.user_id)
        configs.update(self.custom_harness_configs(user_id))
        return configs

    def verify_internal_token(self, instance_id: str, token: str) -> dict[str, Any] | None:
        creds = self.decrypt(instance_id)
        expected = str(creds.get("internal_token") or "")
        if not expected or expected != token:
            return None
        return creds

    async def agently_auth_for_instance(
        self,
        instance_id: str,
        user_id: int,
        action: agently_auth.AuthAction,
        *,
        locale: str = "en",
    ) -> agently_auth.AuthResult:
        locks = _AGENTLY_LOCKS.setdefault(self._repo, {})
        async with locks.setdefault(instance_id, asyncio.Lock()):
            inst = self._repo.get(instance_id)
            if inst is None:
                raise OctopError.localized(ErrorCode.CONNECTOR_NOT_FOUND, locale)
            if inst.user_id != user_id:
                raise OctopError.localized(ErrorCode.FORBIDDEN, locale)
            if inst.kind not in ("agently-cli", "dingtalk-cli"):
                raise OctopError.localized(ErrorCode.CONNECTOR_KIND_UNSUPPORTED, locale)
            creds = self.decrypt(instance_id)
            creds.setdefault("instance_id", instance_id)
            result = await agently_auth.authorize(creds, action, kind=inst.kind, locale=locale)
            if action == "disconnect" and result["status"] == "idle":
                self._repo.delete(instance_id)
            return result

    # --- Feishu CLI device-code user auth (domain orchestration) ---

    @staticmethod
    def feishu_cli_config_dir(cli_config_key: str) -> Path:
        return PathLayout.from_env().ensure_connector_cli_instance_dir("feishu-cli", cli_config_key)

    @staticmethod
    def _validate_pre_save_feishu_cli_key(cli_key: str) -> str:
        key = str(cli_key or "").strip()
        if not key or "/" in key or "\\" in key or ".." in key or key.startswith("."):
            raise ValueError("invalid cli_config_key")
        if not all(ch.isalnum() or ch in "-_" for ch in key) or len(key) > 80:
            raise ValueError("invalid cli_config_key")
        return key

    def _cli_key_belongs_to_saved_feishu(
        self, cli_key: str, *, exclude_instance_id: str | None = None
    ) -> bool:
        for row in self._repo.list_all():
            if row.kind != "feishu-cli":
                continue
            if exclude_instance_id and row.instance_id == exclude_instance_id:
                continue
            if row.instance_id == cli_key:
                return True
            if row.credential_blob:
                try:
                    existing = decrypt_credentials(self._secret_repo, row.credential_blob)
                    if str(existing.get("cli_config_key") or "").strip() == cli_key:
                        return True
                except Exception:
                    continue
        return False

    def assert_feishu_cli_key_available(
        self, cli_key: str, *, exclude_instance_id: str | None = None
    ) -> str:
        """Validate ``cli_key`` is a safe single-segment key unclaimed by any saved instance."""
        validated = self._validate_pre_save_feishu_cli_key(cli_key)
        if self._cli_key_belongs_to_saved_feishu(
            validated, exclude_instance_id=exclude_instance_id
        ):
            raise OctopError(
                ErrorCode.FORBIDDEN,
                "cli_config_key is already used by another connector instance",
            )
        return validated

    async def start_feishu_user_auth(
        self,
        *,
        app_id: str,
        app_secret: str,
        cli_config_key: str | None = None,
        domains: list[str] | None = None,
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Begin OAuth device-code login (anonymous / pre-save credentials)."""
        del cli_config_key  # Never let callers target an existing user/instance CLI dir.
        app_id = str(app_id or "").strip()
        app_secret = str(app_secret or "").strip()
        if not app_id or not app_secret:
            raise ValueError("app_id and app_secret are required")
        self._require_unmanaged_feishu_app(app_id)
        cli_key = new_ulid()
        config_dir = self.feishu_cli_config_dir(cli_key)
        started = await asyncio.to_thread(
            start_user_device_login,
            config_dir=config_dir,
            app_id=app_id,
            app_secret=app_secret,
            domains=domains,
            scopes=scopes,
        )
        return {**started, "cli_config_key": cli_key}

    async def complete_feishu_user_auth(
        self,
        *,
        app_id: str,
        app_secret: str,
        device_code: str,
        cli_config_key: str,
        check_search_docs: bool = True,
    ) -> dict[str, Any]:
        """Finish device-code login for pre-save credentials (no instance write)."""
        app_id = str(app_id or "").strip()
        app_secret = str(app_secret or "").strip()
        device_code = str(device_code or "").strip()
        cli_key = self._validate_pre_save_feishu_cli_key(cli_config_key)
        if not app_id or not app_secret or not device_code or not cli_key:
            raise ValueError("app_id, app_secret, device_code and cli_config_key are required")
        self._require_unmanaged_feishu_app(app_id)
        if self._cli_key_belongs_to_saved_feishu(cli_key):
            raise OctopError(
                ErrorCode.FORBIDDEN,
                "cli_config_key belongs to an existing connector instance",
            )
        config_dir = self.feishu_cli_config_dir(cli_key)
        result = await asyncio.to_thread(
            complete_user_device_login,
            config_dir=config_dir,
            app_id=app_id,
            app_secret=app_secret,
            device_code=device_code,
            check_search_docs=check_search_docs,
        )
        return {**result, "cli_config_key": cli_key, "default_as": "user"}

    def _require_feishu_cli_instance(
        self, instance_id: str, user_id: int
    ) -> tuple[ConnectorRow, dict[str, Any]]:
        inst = self._repo.get(instance_id)
        if inst is None:
            raise OctopError(ErrorCode.CONNECTOR_NOT_FOUND, f"instance {instance_id!r} not found")
        if inst.user_id != user_id:
            raise OctopError(ErrorCode.FORBIDDEN, "not your connector instance")
        if inst.kind != "feishu-cli":
            raise OctopError(
                ErrorCode.CONNECTOR_KIND_UNSUPPORTED,
                "only feishu-cli supports user device login",
            )
        if not inst.has_credentials:
            raise OctopError(ErrorCode.CONNECTOR_INVALID_CREDENTIALS, "missing credentials")
        return inst, dict(self.decrypt(instance_id))

    @staticmethod
    def _verified_feishu_binding(
        inst: ConnectorRow, row: DbRow, app_id: str
    ) -> tuple[str, str, str]:
        if (
            row["user_id"] != inst.user_id
            or inst.shared
            or row["app_id"] != app_id
            or not row["open_id"]
            or not row["union_id"]
        ):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        return str(row["open_id"]), str(row["union_id"]), str(row["tenant_key"])

    async def start_feishu_user_auth_for_instance(
        self,
        instance_id: str,
        user_id: int,
        *,
        domains: list[str] | None = None,
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start device login using App Secret stored on the instance."""
        inst, creds = self._require_feishu_cli_instance(instance_id, user_id)
        app_id = str(creds.get("app_id") or "").strip()
        app_secret = str(creds.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            raise OctopError(
                ErrorCode.CONNECTOR_INVALID_CREDENTIALS,
                "stored Feishu app credentials incomplete",
                details={"reason": "stored Feishu app credentials incomplete"},
            )
        if not str(creds.get("cli_config_key") or "").strip():
            creds["cli_config_key"] = instance_id
        cli_key = resolve_cli_config_key(creds)
        binding = self.managed_feishu_binding(instance_id)
        if binding is not None:
            expected = self._verified_feishu_binding(inst, binding, app_id)
            # Keep a pending grant away from the live CLI profile until its owner is verified.
            pending_key = new_ulid()
            config_dir = self.feishu_cli_config_dir(pending_key)
            try:
                started = await asyncio.to_thread(
                    start_user_device_login,
                    config_dir=config_dir,
                    app_id=app_id,
                    app_secret=app_secret,
                    domains=[],
                    scopes=list(PERSONAL_FEISHU_MIN_SCOPES),
                )
                attempt = _ManagedFeishuAttempt(
                    pending_key,
                    time.monotonic() + min(900, max(1, int(started.get("expires_in") or 600))),
                    started["device_code"],
                    expected,
                )
            except (ValueError, KeyError, TypeError):
                await asyncio.to_thread(remove_connector_cli_dirs, "feishu-cli", pending_key)
                raise OctopError.localized(ErrorCode.CONNECTOR_INVALID_CREDENTIALS) from None
            attempts = _MANAGED_FEISHU_ATTEMPTS.setdefault(self._repo, {})
            previous = attempts.get(instance_id)
            attempts[instance_id] = attempt
            if previous is not None:
                await asyncio.to_thread(remove_connector_cli_dirs, "feishu-cli", previous.cli_key)
            return {**started, "cli_config_key": cli_key}

        self._require_unmanaged_feishu_app(app_id)
        config_dir = self.feishu_cli_config_dir(cli_key)
        effective_domains = domains
        effective_scopes = scopes
        if effective_domains is None and effective_scopes is None:
            raw_scopes = creds.get("user_auth_scopes")
            if isinstance(raw_scopes, list):
                parsed = [str(item).strip() for item in raw_scopes if str(item).strip()]
                if parsed:
                    effective_scopes = parsed
            raw_domains = creds.get("user_auth_domains")
            if isinstance(raw_domains, list):
                effective_domains = [str(item).strip() for item in raw_domains if str(item).strip()]
        started = await asyncio.to_thread(
            start_user_device_login,
            config_dir=config_dir,
            app_id=app_id,
            app_secret=app_secret,
            domains=effective_domains,
            scopes=effective_scopes,
        )
        return {**started, "cli_config_key": cli_key}

    async def complete_feishu_user_auth_for_instance(
        self,
        instance_id: str,
        user_id: int,
        *,
        device_code: str,
        cli_config_key: str | None = None,
        check_search_docs: bool | None = None,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        """Finish device login and persist ``default_as=user`` on the instance."""
        inst, creds = self._require_feishu_cli_instance(instance_id, user_id)
        app_id = str(creds.get("app_id") or "").strip()
        app_secret = str(creds.get("app_secret") or "").strip()
        device_code = str(device_code or "").strip()
        if not str(creds.get("cli_config_key") or "").strip():
            creds["cli_config_key"] = instance_id
        cli_key = resolve_cli_config_key(creds)
        override = str(cli_config_key or "").strip()
        if override and override != cli_key:
            raise OctopError(
                ErrorCode.FORBIDDEN,
                "cli_config_key cannot be rebound to another connector instance",
            )
        if not app_id or not app_secret or not device_code:
            raise OctopError(
                ErrorCode.CONNECTOR_INVALID_CREDENTIALS,
                "incomplete Feishu user auth payload",
                details={"reason": "incomplete Feishu user auth payload"},
            )
        binding = self.managed_feishu_binding(instance_id)
        if binding is not None:
            expected = self._verified_feishu_binding(inst, binding, app_id)
            attempts = _MANAGED_FEISHU_ATTEMPTS.get(self._repo, {})
            attempt = attempts.get(instance_id)
            if attempt is not None and time.monotonic() >= attempt.expires_at:
                del attempts[instance_id]
                await asyncio.to_thread(remove_connector_cli_dirs, "feishu-cli", attempt.cli_key)
                attempt = None
            if attempt is None or attempt.device_code != device_code or attempt.binding != expected:
                raise OctopError.localized(ErrorCode.FORBIDDEN)
            del attempts[instance_id]
            config_dir = self.feishu_cli_config_dir(attempt.cli_key)
            stored = False
            try:
                result = await asyncio.to_thread(
                    complete_user_device_login,
                    config_dir=config_dir,
                    app_id=app_id,
                    app_secret=app_secret,
                    device_code=device_code,
                    check_search_docs=False,
                    timeout_s=timeout_s,
                )
                identity = await asyncio.to_thread(
                    verify_personal_user_grant,
                    config_dir=config_dir,
                    app_id=app_id,
                    app_secret=app_secret,
                )
                open_id, union_id, tenant_key = expected
                if (
                    identity.get("open_id") != open_id
                    or identity.get("union_id") != union_id
                    or (identity.get("tenant_key") and identity["tenant_key"] != tenant_key)
                ):
                    raise ManagedFeishuIdentityMismatch()
                current = self._repo.get(instance_id)
                current_binding = self.managed_feishu_binding(instance_id)
                if (
                    current is None
                    or current.credential_blob != inst.credential_blob
                    or current_binding is None
                    or self._verified_feishu_binding(current, current_binding, app_id) != expected
                ):
                    raise OctopError.localized(ErrorCode.FORBIDDEN)
                creds.update(
                    default_as="user",
                    cli_config_key=attempt.cli_key,
                    user_auth_domains=[],
                    user_auth_scopes=list(PERSONAL_FEISHU_MIN_SCOPES),
                )
                self._store_credentials(instance_id, creds)
                stored = True
            except ManagedFeishuIdentityMismatch:
                raise
            except (ValueError, KeyError, TypeError):
                raise OctopError.localized(ErrorCode.CONNECTOR_INVALID_CREDENTIALS) from None
            finally:
                if not stored:
                    await asyncio.to_thread(
                        remove_connector_cli_dirs, "feishu-cli", attempt.cli_key
                    )
            if not self._cli_key_belongs_to_saved_feishu(cli_key):
                await asyncio.to_thread(remove_connector_cli_dirs, "feishu-cli", cli_key)
            return {**result, "cli_config_key": attempt.cli_key, "default_as": "user"}

        self._require_unmanaged_feishu_app(app_id)
        config_dir = self.feishu_cli_config_dir(cli_key)
        if check_search_docs is None:
            raw_scopes = creds.get("user_auth_scopes")
            if isinstance(raw_scopes, list) and raw_scopes:
                should_check = "search:docs:read" in {str(s).strip() for s in raw_scopes}
            else:
                should_check = True
        else:
            should_check = bool(check_search_docs)
        result = await asyncio.to_thread(
            complete_user_device_login,
            config_dir=config_dir,
            app_id=app_id,
            app_secret=app_secret,
            device_code=device_code,
            check_search_docs=should_check,
            timeout_s=timeout_s,
        )
        creds["default_as"] = "user"
        creds["cli_config_key"] = cli_key
        self.encrypt_and_store(instance_id=instance_id, payload=creds)
        return {**result, "cli_config_key": cli_key, "default_as": "user"}
