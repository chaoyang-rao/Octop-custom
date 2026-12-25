"""Template visibility, remote grants, and transfer of read-only board definitions."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from tests.unit.api.test_board_plan import PLAN, PROMPT, REFRESH
from tests.unit.api.test_board_plan import api as api
from tests.unit.auth.test_enterprise import approved, employee
from tests.unit.auth.test_enterprise import servers as servers
from tests.unit.connectors.test_enterprise_mcp_sync import authorize, snapshot
from tests.unit.connectors.test_enterprise_mcp_sync import node as node

from octop.api.app import build_app
from octop.api.deps import current_user, get_server
from octop.api.routers.board_templates import router
from octop.config import OctopConfig
from octop.infra.auth import enterprise
from octop.infra.auth.enterprise import BOARD_TEMPLATES_PATH, EnterpriseCenter, client_for
from octop.infra.connectors.board_plan import BoardPlanner
from octop.infra.errors import OctopError
from octop.infra.users.identity import Role

PATH = "/api/boards/templates"
PRESET = {"type": "kpi", "width": 1, "metrics": ["b_rate"]}
DRAFT = {
    "name": "Weekly quality",
    "audience": "selected",
    "member_ids": [],
    "refreshMinutes": 15,
    "cards": [PRESET],
}


def member_api(context):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_server] = lambda: context.server
    app.dependency_overrides[current_user] = lambda: context.actor

    @app.exception_handler(OctopError)
    async def handle(request, exc):
        return JSONResponse(status_code=exc.status, content=exc.to_envelope())

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://node.example"
    )


@pytest.fixture
async def local(servers):
    server = servers("local", OctopConfig())
    for name in ("Alice", "Bob", "Carol"):
        server.services.user_repo.create(
            username=name, role=Role.USER, permissions=["connector_enabled"]
        )
    await server.user_manager.boot()
    alice, bob, carol = server.user_manager.list()
    context = SimpleNamespace(server=server, actor=alice, alice=alice, bob=bob, carol=carol)
    async with member_api(context) as http:
        context.http = http
        yield context


async def test_local_visibility_and_revision_guards(local):
    http = local.http
    response = await http.get(PATH)
    assert response.headers["Cache-Control"] == "no-store"
    directory = response.json()
    assert directory["mode"] == "local"
    bob_id = next(m["id"] for m in directory["members"] if m["name"] == "Bob")
    result = await http.post(PATH, json={**DRAFT, "member_ids": [bob_id]})
    template = result.json()["template"]
    assert template["mine"] and template["member_ids"] == [bob_id]
    assert template["sources"] == ["aftersales-quality"]
    path = PATH + "/" + template["id"]
    local.actor = local.carol
    assert not (await http.get(PATH)).json()["templates"]
    assert (await http.post(path + "/copy?revision=1")).status_code == 404
    local.actor = local.bob
    (visible,) = (await http.get(PATH)).json()["templates"]
    assert visible["member_ids"] == [] and not visible["mine"]
    assert (await http.post(path + "/copy?revision=1")).json()["cards"] == [PRESET]
    assert (await http.delete(path + "?revision=1")).status_code == 403
    update = {**DRAFT, "audience": "all", "revision": 1}
    assert (await http.put(path, json=update)).status_code == 403
    local.actor = local.alice
    assert (await http.put(path, json=update)).json()["template"]["revision"] == 2
    assert (await http.put(path, json=update)).status_code == 409
    assert (await http.delete(path + "?revision=1")).status_code == 409
    local.actor = local.carol
    assert (await http.post(path + "/copy?revision=1")).status_code == 409
    assert (await http.post(path + "/copy?revision=2")).status_code == 200
    local.actor = local.alice
    assert (await http.delete(path + "?revision=2")).status_code == 204
    assert (await http.post(path + "/copy?revision=2")).status_code == 404


async def test_no_private_state_or_actions_accepted(local):
    for changes in (
        {"page": {"code": "DO-NOT-ECHO"}},
        {"member_ids": ["1" * 64]},
        {"cards": [{**PRESET, "smart": {"auto": True}}]},
        {"cards": [{**PRESET, "type": "action"}]},
        {"cards": [{**PRESET, "title": "Bearer DO-NOT-ECHO"}]},
        {"cards": [{**PRESET, "rows": [["DO-NOT-ECHO"]]}]},
        {"cards": [{**PRESET, "metrics": ["DO-NOT-ECHO"]}]},
        {"cards": [{**PRESET, "metrics": [], "recipe": "DO-NOT-ECHO"}]},
    ):
        response = await local.http.post(PATH, json={**DRAFT, **changes})
        assert response.status_code == 400 and "DO-NOT-ECHO" not in response.text
    assert not (await local.http.get(PATH)).json()["templates"]


@pytest.fixture
async def company(api, servers, monkeypatch):
    server = servers("center", OctopConfig(enterprise_center_enabled=True, enable_api_docs=True))
    center = EnterpriseCenter(server)
    client = client_for(api.server)
    subjects = {}
    for user in api.users:
        identity = await employee(server, subject=user.username, name=user.username)
        await server.user_manager.set_permissions(identity.username, ["connector_enabled"])
        _, grant = await approved(center, identity)
        subjects[user.id] = center.require_employee(identity)
        client._store_state(
            user.id,
            {
                "authority": client.authority,
                "subject": subjects[user.id],
                "token": grant["access_token"],
            },
        )

    async def fetch(user):
        return subjects[user.id], api.remote[user.id], False

    api.client.fetch_mcp_catalog.side_effect = fetch
    await authorize(api)
    transport = httpx.ASGITransport(app=build_app(server))
    monkeypatch.setattr(
        enterprise,
        "httpx",
        SimpleNamespace(
            HTTPError=httpx.HTTPError,
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
        ),
    )
    api.center = server
    api.transport = transport
    async with member_api(api) as http:
        api.templates = http
        yield api


async def test_remote_layout_binds_only_after_checking_member_and_tool(company):
    http = company.templates
    catalog = (await http.get(PATH)).json()
    assert catalog["mode"] == "enterprise"
    (member,) = catalog["members"]
    response = await company.http.post(PLAN, json=PROMPT)
    (card,) = response.json()["cards"]
    recipe = card["recipe"]
    planner = BoardPlanner(company.sync, company.alice.id, "en")
    private = await planner._unseal(recipe)
    private.query.arguments["customer"] = "DO-NOT-TRANSFER"
    dynamic = {"metrics": [], "recipe": recipe, "type": "bar", "width": 2}
    result = await http.post(
        PATH,
        json={
            **DRAFT,
            "member_ids": [member["id"]],
            "cards": [dynamic, {**dynamic, "recipe": await planner._seal(private)}],
        },
    )
    assert result.status_code == 200
    assert result.json()["skipped"] == 1
    target = result.json()["template"]
    assert target["card_count"] == 1 and target["sources"] == ["quality"]
    saved = company.center.services.settings_repo.get("boards.templates.v1.company")
    assert "@week-7" in saved and "read_scrap" in saved
    for sensitive in (
        recipe,
        "DO-NOT-TRANSFER",
        "alice-private-token",
        "Tuesday",
        "93572",
        "personal@example.org",
    ):
        assert sensitive not in saved
    path = PATH + "/" + target["id"]
    company.actor = company.bob
    copy = await http.post(path + "/copy?revision=1")
    assert copy.json()["cards"] == [] and copy.json()["missing_sources"] == ["quality"]
    await authorize(company, company.bob, "bob-private-token")
    copy = await http.post(path + "/copy?revision=1")
    (copied,) = copy.json()["cards"]
    assert len(company.calls) == 1
    assert copied["recipe"] != recipe
    assert (await company.http.post(REFRESH, json={"recipe": recipe})).status_code == 403
    current = await company.http.post(REFRESH, json={"recipe": copied["recipe"]})
    assert current.json()["rows"] == [["Tuesday", 93573]]
    company.read.description = "changed contract"
    assert not (await http.post(path + "/copy?revision=1")).json()["cards"]
    company.remote[company.bob.id] = snapshot([], revision=2)
    assert not (await http.post(path + "/copy?revision=1")).json()["cards"]
    company.actor = company.alice
    assert (await http.put(path, json={**DRAFT, "revision": 1})).status_code == 200
    assert (await http.delete(path + "?revision=1")).status_code == 409
    company.actor = company.bob
    assert (await http.post(path + "/copy?revision=2")).status_code == 404
    company.actor = company.alice
    assert (await http.delete(path + "?revision=2")).status_code == 204


async def test_old_center_only_explicit_local_demo_is_private(company, monkeypatch):
    profile = EnterpriseCenter.profile

    def old_profile(center, token, **kwargs):
        result = profile(center, token)
        del result["board_templates"]
        return result

    monkeypatch.setattr(EnterpriseCenter, "profile", old_profile)
    http = company.templates
    assert (await http.get(PATH)).json()["mode"] == "unsupported"
    assert (await http.post(PATH, json=DRAFT)).status_code != 200
    local = PATH + "?local=true"
    assert (await http.get(local)).json() == {"mode": "local", "members": [], "templates": []}
    assert (await http.post(local, json=DRAFT)).status_code == 200
    assert len((await http.get(local)).json()["templates"]) == 1
    company.actor = company.bob
    assert (await http.get(local)).json()["templates"] == []
    assert not company.center.services.settings_repo.get("boards.templates.v1.company")


async def test_company_boundary_rejects_tampered_publication(company):
    token = client_for(company.server)._state(company.alice.id)["token"]
    async with httpx.AsyncClient(
        transport=company.transport,
        base_url="https://company.example",
        headers={"Authorization": f"Bearer {token}"},
    ) as http:
        assert (await http.get("/api/boards/templates")).status_code == 403
        response = await http.post(
            BOARD_TEMPLATES_PATH + "/publish",
            json={"layout": {**DRAFT, "cards": [{**PRESET, "recipe": "DO-NOT-ECHO"}]}},
        )
        assert response.status_code == 400 and "DO-NOT-ECHO" not in response.text
