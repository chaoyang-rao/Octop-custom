"""Octop enterprise authorization for first-party project bridges."""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from octop.infra.connectors.enterprise_catalog import CatalogEntry, entry_fingerprint
from octop.infra.errors import ErrorCode, OctopError

_PROJECT_IDS = frozenset({"standard-operations", "training-platform"})
_CODE = re.compile(r"[A-Za-z0-9_-]{43}")


def supports_browser_grant(authority: str, entry: CatalogEntry) -> bool:
    return (
        authority.startswith("https://")
        and entry.entry_id in _PROJECT_IDS
        and entry.auth_kind == "bearer"
        and entry.url == f"{authority.rstrip('/')}/team-mcp/{entry.entry_id}"
    )


class ProjectBrowserGrants:
    def __init__(self) -> None:
        self._links: dict[tuple[int, str], tuple[str, str, float]] = {}

    @staticmethod
    async def _post(
        endpoint: str, payload: dict[str, str], *, token: str = "", allow_unlinked: bool = False
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                timeout=8, trust_env=False, follow_redirects=False
            ) as client:
                headers = {"Authorization": "Bearer " + token} if token else {}
                response = await client.post(endpoint, json=payload, headers=headers)
                if allow_unlinked and response.status_code == 403:
                    value = response.json()
                    if (
                        isinstance(value, dict)
                        and value.get("error") == "business_account_unavailable"
                    ):
                        return {"status": "unlinked"}
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError
                return body
        except (ValueError, httpx.HTTPError):
            raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE) from None

    async def activate(self, entry: CatalogEntry, company_token: str) -> dict[str, str] | None:
        result = await self._post(
            entry.url + "/authorization/builtin", {}, token=company_token, allow_unlinked=True
        )
        if result.get("status") == "unlinked":
            return None
        token, expires = result.get("token"), result.get("expires_at")
        now = time.time()
        if (
            result.get("status") != "authorized"
            or not isinstance(token, str)
            or not token.startswith("ocp_")
            or not _CODE.fullmatch(token[4:])
            or not isinstance(expires, str)
            or not re.fullmatch(r"[0-9]{10}", expires)
            or not now < int(expires) <= now + 8 * 3600 + 60
        ):
            raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
        return {"token": token, "expires_at": expires}

    async def begin_link(
        self, user_id: int, entry: CatalogEntry, subject: str, company_token: str
    ) -> str:
        if entry.entry_id != "standard-operations":
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        result = await self._post(entry.url + "/authorization/link", {}, token=company_token)
        url = result.get("authorization_url")
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (
                parsed is None
                or parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.fragment
                or parsed.path != "/octop-mcp-pilot/standard-operations/api/octop-mcp/link"
                or not re.fullmatch(r"ticket=[A-Za-z0-9_-]{100,650}\.[a-f0-9]{64}", parsed.query)
            ):
                raise ValueError
        except ValueError:
            raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE) from None
        assert isinstance(url, str)
        now = time.monotonic()
        self._links = {key: value for key, value in self._links.items() if value[2] > now}
        self._links[user_id, entry.entry_id] = (entry_fingerprint(entry), subject, now + 300)
        return url

    async def poll_link(
        self, user_id: int, entry: CatalogEntry, subject: str, company_token: str
    ) -> dict[str, str] | None:
        key = user_id, entry.entry_id
        link = self._links.get(key)
        if (
            link is None
            or link[:2] != (entry_fingerprint(entry), subject)
            or link[2] <= time.monotonic()
        ):
            self.cancel(*key)
            raise OctopError.localized(ErrorCode.ENTERPRISE_MCP_CATALOG_CONFLICT)
        credentials = await self.activate(entry, company_token)
        if credentials is not None:
            self.cancel(*key)
        return credentials

    def cancel(self, user_id: int, entry_id: str) -> None:
        self._links.pop((user_id, entry_id), None)
