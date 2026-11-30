"""Desktop first-entry HTML remains reachable without unlocking account APIs."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from octop.api.middleware import jwt_auth, setup_lockdown
from octop.api.routers.client_updates import router


def _app(manager: SimpleNamespace | None, authority: str) -> FastAPI:
    config = SimpleNamespace(enterprise_authority_url=authority, enable_api_docs=False)
    server = SimpleNamespace(
        config=config,
        services=SimpleNamespace(config=config) if manager is not None else None,
        user_manager=manager,
        app_runtime=None,
    )
    app = FastAPI()
    app.state.octop_server = server
    app.include_router(router, prefix="/api")
    jwt_auth.install(app, server)
    setup_lockdown.install(app, server)
    return app


@pytest.mark.parametrize("authority", ["", "https://company.example"])
@pytest.mark.parametrize("user_count", [None, 0, 1], ids=["unbound", "empty", "existing"])
async def test_desktop_bootstrap_reaches_html_before_first_login(authority, user_count):
    manager = None if user_count is None else SimpleNamespace(count=lambda: user_count)
    app = _app(manager, authority)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        result = await client.get(
            "/api/client-updates/bootstrap", params={"version": "1.0.3b3.post2026112905"}
        )
        assert result.status_code == 200, result.text
        assert result.headers["content-type"].startswith("text/html")
        assert result.headers["cache-control"] == "no-store"
        assert "location.replace('/')" in result.text
        assert "localStorage.clear" not in result.text
        assert "sessionStorage.clear" not in result.text
        assert app.state.octop_server.user_manager is manager


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("HEAD", "/api/client-updates/bootstrap"),
        ("POST", "/api/client-updates/bootstrap"),
        ("GET", "/api/client-updates/status"),
        ("POST", "/api/client-updates/check"),
        ("POST", "/api/client-updates/download"),
    ],
)
async def test_desktop_bootstrap_exception_keeps_first_user_protection(method, path):
    app = _app(SimpleNamespace(count=lambda: 0), "https://company.example")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        result = await client.request(method, path)
        assert result.status_code == 503
        if method != "HEAD":
            assert result.json() == {"setup_required": True}
