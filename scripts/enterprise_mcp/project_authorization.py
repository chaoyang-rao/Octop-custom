"""Octop enterprise authorization for the two read-only project bridges."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

_ID = re.compile(r"[A-Za-z0-9_-]{43}")
_SUBJECT = re.compile(r"[0-9a-f]{64}")


@dataclass
class Grant:
    project: str
    session: str
    expires: float
    owner: str
    company_token: str
    session_expires: int


class ProjectAuthorization:
    def __init__(self, projects) -> None:
        self.token_patterns = {project.name: project.token_pattern for project in projects}
        self.providers: dict[str, tuple[str, str]] = {}
        for name in self.token_patterns:
            prefix = "OCTOP_PROJECT_AUTH_" + name.upper().replace("-", "_")
            origin = os.getenv(prefix + "_ORIGIN", "").rstrip("/")
            secret = os.getenv(prefix + "_DELEGATION_SECRET", "")
            if not (origin or secret):
                continue
            address = urlsplit(origin)
            if (
                address.scheme != "https"
                or not address.hostname
                or address.username is not None
                or address.path != "/octop-mcp-pilot/" + name
                or address.query
                or address.fragment
                or len(secret) < 32
                or not secret.isascii()
            ):
                raise ValueError(f"Invalid delegation configuration for {name}")
            self.providers[name] = (origin, secret)

        self.pilot_owner = os.getenv("OCTOP_MCP_PILOT_SUBJECT", "")
        if self.providers and not _SUBJECT.fullmatch(self.pilot_owner):
            raise ValueError("A verified company account is required for the pilot.")
        self.authority = os.getenv("OCTOP_PROJECT_AUTH_CENTER", "").rstrip("/")
        base = urlsplit(self.authority)
        if self.providers and (
            base.scheme != "https"
            or not base.hostname
            or base.username is not None
            or base.path
            or base.query
            or base.fragment
        ):
            raise ValueError("An HTTPS Octop company identity center is required")
        self.grants: dict[str, Grant] = {}

    async def _entitled(self, project: str, owner: str, company_token: str) -> bool:
        if not secrets.compare_digest(owner, self.pilot_owner):
            return False
        try:
            async with httpx.AsyncClient(
                timeout=6,
                trust_env=False,
                follow_redirects=False,
                headers={"Authorization": "Bearer " + company_token, "X-Octop-MCP-Gateway": "1"},
            ) as client:
                profile = await client.get(self.authority + "/api/enterprise/session")
                profile.raise_for_status()
                if profile.json().get("subject") != owner:
                    return False
                catalog = await client.get(self.authority + "/api/enterprise/mcp/catalog")
                catalog.raise_for_status()
                return any(
                    entry.get("entry_id") == project
                    and entry.get("enabled") is True
                    and entry.get("url") == f"{self.authority}/team-mcp/{project}"
                    for entry in catalog.json()["entries"]
                )
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            return False

    async def allowed(self, project: str, token: str) -> bool:
        if not self._is_grant(token):
            return True
        grant = self.grants.get(self._digest(token))
        if (
            grant is None
            or grant.project != project
            or grant.expires <= time.monotonic()
            or not await self._entitled(project, grant.owner, grant.company_token)
        ):
            return False
        if grant.session_expires <= time.time() + 15:
            refreshed = await self._delegate(project, grant.owner)
            if refreshed is None:
                return False
            grant.session, grant.session_expires = refreshed
        return True

    def routes(self):
        return [
            Route("/team-mcp/{project}/authorization/builtin", self.builtin, methods=["POST"]),
            Route("/team-mcp/{project}/authorization/link", self.link, methods=["POST"]),
        ]

    async def link(self, request: Request) -> JSONResponse:
        project = request.path_params["project"]
        if project != "standard-operations" or project not in self.providers:
            return self._reply({"error": "unsupported"}, 404)
        headers = request.headers.getlist("authorization")
        scheme, _, token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        if (
            scheme.lower() != "bearer"
            or not token
            or len(token) > 2048
            or not await self._entitled(project, self.pilot_owner, token)
        ):
            return self._reply({"error": "denied"}, 401)
        claims = {
            "iss": "octop-enterprise",
            "aud": project,
            "sub": self.pilot_owner,
            "scope": "mcp.link.readonly",
            "exp": int(time.time()) + 300,
            "jti": secrets.token_urlsafe(16),
        }
        proof = (
            base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode())
            .decode()
            .rstrip("=")
        )
        sig = hmac.new(
            self.providers[project][1].encode(), proof.encode(), hashlib.sha256
        ).hexdigest()
        return self._reply(
            {
                "authorization_url": self.providers[project][0]
                + "/api/octop-mcp/link?"
                + urlencode({"ticket": proof + "." + sig})
            }
        )

    async def _delegate(self, project: str, owner: str) -> tuple[str, int] | None:
        provider = self.providers.get(project)
        if provider is None or owner != self.pilot_owner:
            return None
        origin, secret = provider
        claims = {
            "iss": "octop-enterprise",
            "aud": project,
            "sub": owner,
            "scope": "mcp.readonly",
            "exp": int(time.time()) + 25,
            "jti": secrets.token_urlsafe(16),
        }
        proof = (
            base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode())
            .decode()
            .rstrip("=")
        )
        signature = hmac.new(secret.encode(), proof.encode(), hashlib.sha256).hexdigest()
        try:
            async with httpx.AsyncClient(
                timeout=9, trust_env=False, follow_redirects=False
            ) as client:
                response = await client.post(
                    origin + "/api/octop-mcp/delegate",
                    json={"proof": proof, "signature": signature},
                )
                response.raise_for_status()
                result = response.json()
            session, expires = result["session"], result["expires_at"]
            now = int(time.time())
            if (
                not self._matches(self.token_patterns[project], session)
                or not isinstance(expires, int)
                or not now + 15 < expires <= now + 122
            ):
                return None
            return session, expires
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return None

    async def builtin(self, request: Request) -> JSONResponse:
        project = request.path_params["project"]
        if project not in self.providers:
            return self._reply({"error": "unsupported"}, 404)
        headers = request.headers.getlist("authorization")
        scheme, _, company_token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        if (
            scheme.lower() != "bearer"
            or not company_token
            or len(company_token) > 2048
            or not await self._entitled(project, self.pilot_owner, company_token)
        ):
            return self._reply({"error": "denied"}, 401)
        minted = await self._delegate(project, self.pilot_owner)
        if minted is None:
            return self._reply({"error": "business_account_unavailable"}, 403)
        now = time.monotonic()
        self._prune(now)
        if len(self.grants) >= 128:
            return self._reply({"error": "try_later"}, 429)
        session, session_expires = minted
        token = "ocp_" + secrets.token_urlsafe(32)
        self.grants[self._digest(token)] = Grant(
            project, session, now + 1800, self.pilot_owner, company_token, session_expires
        )
        return self._reply(
            {"status": "authorized", "token": token, "expires_at": str(int(time.time()) + 1800)}
        )

    def _prune(self, now: float) -> None:
        self.grants = {k: v for k, v in self.grants.items() if v.expires > now}

    @staticmethod
    def _reply(body: dict, status: int = 200) -> JSONResponse:
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _matches(pattern, value: object) -> bool:
        return isinstance(value, str) and bool(pattern.fullmatch(value))

    @staticmethod
    def _is_grant(token: str) -> bool:
        return token.startswith("ocp_") and bool(_ID.fullmatch(token[4:]))

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def business_session(self, project: str, token: str) -> str:
        if not self._is_grant(token):
            return token
        grant = self.grants.get(self._digest(token))
        if grant and grant.project == project and grant.expires > time.monotonic():
            return grant.session
        return ""
