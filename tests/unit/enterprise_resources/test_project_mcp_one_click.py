"""Exercise Octop enterprise authorization against isolated project bridges."""

import base64
import hashlib
import hmac
import importlib.util
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette

from octop.infra.connectors.enterprise_catalog import CatalogEntry
from octop.infra.connectors.enterprise_mcp_browser_grant import (
    ProjectBrowserGrants,
    supports_browser_grant,
)
from octop.infra.errors import OctopError

STANDARD = "standard-operations"
TRAINING = "training-platform"
AUTHORITY = "https://enterprise.example.test"
OWNER = "a" * 64
OTHER = "b" * 64
SERVER_SECRET = "fixture-server-secret-not-a-real-value"


def broker_module(monkeypatch):
    path = Path(__file__).resolve().parents[3] / "scripts/enterprise_mcp/project_authorization.py"
    spec = importlib.util.spec_from_file_location("test_project_authorization_module", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize("project", [STANDARD, TRAINING])
async def test_one_click_delegates_to_the_business_as_the_verified_pilot_member(
    monkeypatch, project
):
    module = broker_module(monkeypatch)
    prefix = "OCTOP_PROJECT_AUTH_" + project.upper().replace("-", "_")
    provider = f"https://{project}.example.test/octop-mcp-pilot/{project}"
    monkeypatch.setenv(prefix + "_ORIGIN", provider)
    monkeypatch.setenv(prefix + "_DELEGATION_SECRET", SERVER_SECRET)
    monkeypatch.setenv("OCTOP_MCP_PILOT_SUBJECT", OWNER)
    monkeypatch.setenv("OCTOP_PROJECT_AUTH_CENTER", AUTHORITY)
    authorization = module.ProjectAuthorization(
        [SimpleNamespace(name=project, token_pattern=re.compile(r"[A-Z0-9]{43}"))]
    )
    access_granted = True
    business_session = "S" * 43
    calls = 0

    def outbound(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/api/enterprise/session":
            subject = OWNER if request.headers["authorization"] == "Bearer owner" else OTHER
            return httpx.Response(200, json={"subject": subject})
        if request.url.path == "/api/enterprise/mcp/catalog":
            return httpx.Response(
                200,
                json={
                    "entries": [
                        {
                            "entry_id": project,
                            "enabled": access_granted,
                            "url": f"{AUTHORITY}/team-mcp/{project}",
                        }
                    ]
                },
            )
        assert str(request.url) == provider + "/api/octop-mcp/delegate"
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        proof = payload["proof"]
        assert (
            payload["signature"]
            == hmac.new(SERVER_SECRET.encode(), proof.encode(), hashlib.sha256).hexdigest()
        )
        claims = json.loads(base64.urlsafe_b64decode(proof + "=" * (-len(proof) % 4)))
        assert claims["iss"] == "octop-enterprise"
        assert claims["sub"] == OWNER
        assert claims["aud"] == project
        assert claims["scope"] == "mcp.readonly"
        assert 0 < claims["exp"] - int(time.time()) <= 25
        assert claims["jti"]
        calls += 1
        return httpx.Response(
            200, json={"session": business_session, "expires_at": int(time.time()) + 120}
        )

    def outbound_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(outbound), **kwargs)

    monkeypatch.setattr(
        module, "httpx", SimpleNamespace(AsyncClient=outbound_client, HTTPError=httpx.HTTPError)
    )
    entry = CatalogEntry(
        entry_id=project,
        display_name="fixture",
        url=f"{AUTHORITY}/team-mcp/{project}",
        auth_kind="bearer",
    )
    assert supports_browser_grant(AUTHORITY, entry)
    assert not supports_browser_grant(
        AUTHORITY, entry.model_copy(update={"url": "https://wrong.example.test/"})
    )
    app = Starlette(routes=authorization.routes())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=AUTHORITY
    ) as client:
        builtin = entry.url + "/authorization/builtin"
        assert (await client.post(builtin)).status_code == 401
        assert (
            await client.post(builtin, headers={"Authorization": "Bearer another-member"})
        ).status_code == 401
        assert calls == 0

        coordinator = ProjectBrowserGrants()

        async def post(endpoint, payload, *, token="", allow_unlinked=False):
            response = await client.post(
                endpoint, json=payload, headers={"Authorization": "Bearer " + token}
            )
            response.raise_for_status()
            assert response.headers["cache-control"] == "no-store"
            return response.json()

        monkeypatch.setattr(coordinator, "_post", post)
        credentials = await coordinator.activate(entry, "owner")
        assert credentials is not None and credentials["token"].startswith("ocp_")
        assert business_session not in credentials.values()
        token = credentials["token"]
        other_project = TRAINING if project == STANDARD else STANDARD
        assert not await authorization.allowed(other_project, token)
        assert await authorization.allowed(project, token)
        assert authorization.business_session(project, token) == business_session
        assert calls == 1

        grant = authorization.grants[hashlib.sha256(token.encode()).hexdigest()]
        grant.session_expires = int(time.time())
        business_session = "R" * 43
        assert await authorization.allowed(project, token)
        assert authorization.business_session(project, token) == business_session
        assert calls == 2
        access_granted = False
        assert not await authorization.allowed(project, token)


def test_project_bridge_can_keep_personal_credentials_without_a_pilot(monkeypatch):
    module = broker_module(monkeypatch)
    monkeypatch.delenv("OCTOP_MCP_PILOT_SUBJECT", raising=False)
    monkeypatch.delenv("OCTOP_PROJECT_AUTH_STANDARD_OPERATIONS_ORIGIN", raising=False)
    monkeypatch.delenv("OCTOP_PROJECT_AUTH_STANDARD_OPERATIONS_DELEGATION_SECRET", raising=False)
    authorization = module.ProjectAuthorization(
        [SimpleNamespace(name=STANDARD, token_pattern=re.compile(r"[A-Z0-9]{43}"))]
    )
    assert authorization.business_session(STANDARD, "P" * 43) == "P" * 43


@pytest.mark.asyncio
async def test_builtin_project_auth_retries_only_the_pending_users_binding(monkeypatch):
    entry = CatalogEntry(
        entry_id=STANDARD,
        display_name="标准运营",
        url=AUTHORITY + "/team-mcp/" + STANDARD,
        auth_kind="bearer",
    )
    coordinator = ProjectBrowserGrants()
    business_linked = False
    seconds = str(int(time.time()) + 300)
    link = (
        "https://standard.example.test/octop-mcp-pilot/standard-operations/api/octop-mcp/link"
        + "?ticket="
        + "a" * 120
        + "."
        + "b" * 64
    )

    async def post(endpoint, payload, *, token="", allow_unlinked=False):
        assert payload == {} and token == "fixture-device"
        if endpoint.endswith("/link"):
            assert not allow_unlinked
            return {"authorization_url": link}
        assert endpoint.endswith("/builtin") and allow_unlinked
        if not business_linked:
            return {"status": "unlinked"}
        return {"status": "authorized", "token": "ocp_" + "z" * 43, "expires_at": seconds}

    monkeypatch.setattr(coordinator, "_post", post)
    assert await coordinator.activate(entry, "fixture-device") is None
    assert await coordinator.begin_link(1, entry, OWNER, "fixture-device") == link
    with pytest.raises(OctopError):
        await coordinator.poll_link(2, entry, OWNER, "fixture-device")
    assert await coordinator.poll_link(1, entry, OWNER, "fixture-device") is None
    business_linked = True
    result = await coordinator.poll_link(1, entry, OWNER, "fixture-device")
    assert result is not None and result["expires_at"] == seconds
    with pytest.raises(OctopError):
        await coordinator.poll_link(1, entry, OWNER, "fixture-device")
