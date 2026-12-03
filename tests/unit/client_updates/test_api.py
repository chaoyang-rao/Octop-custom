"""Update reservations cover HTTP saves and WebSocket task admission."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from octop.api.deps import current_user, get_server, resolve_websocket_user
from octop.api.middleware import jwt_auth
from octop.api.routers.client_updates import center_router, router
from octop.infra.errors import OctopError
from tests.unit.client_updates.test_protocol import company as company
from tests.unit.client_updates.test_protocol import publish, stage_companion


@pytest.mark.parametrize(
    "payload,interrupt", [(None, False), ({}, False), ({"interrupt": True}, True)]
)
async def test_install_mode_is_explicit_and_old_clients_remain_idle(
    company, monkeypatch, payload, interrupt
):
    catalog, user, _ = company
    prepare = AsyncMock(return_value={"job_id": "a" * 32})
    monkeypatch.setattr(
        "octop.api.routers.client_updates.updates_for",
        lambda server: SimpleNamespace(prepare_install=prepare),
    )
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[get_server] = lambda: catalog.server
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        result = await client.post(
            "/api/client-updates/jobs/" + "a" * 32 + "/prepare", json=payload
        )
        assert result.status_code == 200
    prepare.assert_awaited_once_with(user, "a" * 32, interrupt=interrupt)


async def test_admin_http_surface_is_typed_and_contains_no_signing_secret(company):
    catalog, user, _ = company
    app = FastAPI()
    app.include_router(center_router, prefix="/api")
    app.include_router(router, prefix="/api")
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[get_server] = lambda: catalog.server
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        result = await client.get("/api/enterprise/client-updates/admin")
        assert result.status_code == 200
        assert result.json()["signing_configured"]
        assert not any(word in result.text for word in ["private", "signature", "token"])
        bootstrap = await client.get("/api/client-updates/bootstrap")
        assert bootstrap.headers["cache-control"] == "no-store"
        assert "localStorage.clear" not in bootstrap.text
        assert "sessionStorage.clear" not in bootstrap.text
        assert app.openapi()["paths"]["/api/enterprise/client-updates/admin"]["get"]["responses"][
            "200"
        ]["content"]["application/json"]["schema"]["$ref"].endswith("AdminState")


async def test_companion_admin_api_keeps_desktop_publication_unchanged(company):
    catalog, user, _ = company
    desktop_envelope, _ = publish(company)
    stage_companion(catalog)
    app = FastAPI()
    app.include_router(center_router, prefix="/api")
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[get_server] = lambda: catalog.server
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        path = "/api/enterprise/client-updates/admin"
        selected = (await client.get(path, params={"product": "octop-companion"})).json()
        assert selected["product"] == "octop-companion"
        assert selected["draft"]["version"] == "0.10.0"
        result = await client.post(
            path + "/publish",
            json={
                "product": "octop-companion",
                "expected_etag": selected["etag"],
                "allowed_subjects": [],
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["published"]["release"]["product"] == "octop-companion"
        assert catalog.member(user, "octop-desktop")["envelope"] == desktop_envelope.model_dump()
        result = await client.post(
            path + "/withdraw",
            json={"product": "octop-companion", "expected_etag": result.json()["etag"]},
        )
        assert result.status_code == 200
        assert catalog.member(user, "octop-desktop")["envelope"] == desktop_envelope.model_dump()
        assert (await client.get(path, params={"product": "unknown"})).status_code == 400


async def test_update_approved_during_remote_authorization_rejects_late_save(company, monkeypatch):
    catalog, user, _ = company
    server = catalog.server
    registry = SimpleNamespace(application_update_pending=False)
    server.app_runtime = SimpleNamespace(agent_registry=registry)
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def authorize(_):
        entered.set()
        await proceed.wait()
        return user

    monkeypatch.setattr(jwt_auth, "client_for", lambda _: SimpleNamespace(authorize=authorize))
    monkeypatch.setattr(jwt_auth, "authenticate_request", lambda request, server: user)
    app = FastAPI()
    jwt_auth.install(app, server)
    saved = []

    @app.post("/api/save")
    async def save():
        saved.append(True)
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        pending = asyncio.create_task(client.post("/api/save"))
        await entered.wait()
        registry.application_update_pending = True
        proceed.set()
        result = await pending
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "CLIENT_UPDATE_IN_PROGRESS"
        assert not saved


async def test_reserved_upgrade_rejects_new_websocket_task(company, monkeypatch):
    catalog, user, _ = company
    server = catalog.server
    server.app_runtime = SimpleNamespace(
        agent_registry=SimpleNamespace(application_update_pending=True)
    )
    monkeypatch.setattr("octop.api.deps.resolve_user_from_token", lambda *args: user)
    monkeypatch.setattr(
        "octop.infra.auth.enterprise.client_for",
        lambda _: SimpleNamespace(authorize=AsyncMock(return_value=user)),
    )
    with pytest.raises(OctopError) as error:
        await resolve_websocket_user(server, "test-credential")
    assert error.value.code.value == "CLIENT_UPDATE_IN_PROGRESS"
