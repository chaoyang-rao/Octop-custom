from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from octop.api.deps import current_user, get_server
from octop.api.routers.feedback import center_router, router
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.feedback import service as module
from octop.infra.feedback.models import ChatFault, FeedbackCreate
from octop.infra.feedback.service import FeedbackService
from octop.infra.mobile_access.access import MobileUser, authorize_device_path
from octop.infra.mobile_access.service import DeviceSession
from octop.infra.users.identity import User


@pytest.fixture
def company(tmp_path, monkeypatch):
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repos = RepoBundle.from_pool(pool)
    actors = []
    for username, role in [("publisher", "admin"), ("alice", "user"), ("bob", "user")]:
        user_id = repos.user_repo.create(
            username=username, role=role, display_name=username.title()
        )
        actors.append(
            User(
                id=user_id, username=username, role=role, display_name=username.title(), locale="zh"
            )
        )
    server = SimpleNamespace(
        services=SimpleNamespace(
            feedback_repo=repos.feedback_repo,
            chat_fault_repo=repos.chat_fault_repo,
            audit_repo=repos.audit_repo,
            config=SimpleNamespace(enterprise_center_enabled=False),
        )
    )
    monkeypatch.setattr(module, "client_for", lambda _: None)
    monkeypatch.setattr(
        module, "center_for", lambda _: SimpleNamespace(require_employee=lambda user: str(user.id))
    )
    yield SimpleNamespace(
        server=server,
        service=FeedbackService(server),
        repos=repos,
        admin=actors[0],
        alice=actors[1],
        bob=actors[2],
        pool=pool,
    )
    pool.close()


def draft(**changes):
    return FeedbackCreate.model_validate(
        {
            "submission_key": "a" * 32,
            "section": "token-usage",
            "kind": "problem",
            "title": "统计页布局",
            "content": "切换板块后布局没有对齐",
            **changes,
        }
    )


@pytest.fixture
async def api(company):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.include_router(center_router, prefix="/api")
    actor = {"user": company.alice}
    app.dependency_overrides[current_user] = lambda: actor["user"]
    app.dependency_overrides[get_server] = lambda: company.server

    @app.exception_handler(OctopError)
    async def error(request, failure):
        return JSONResponse(status_code=failure.status, content=failure.to_envelope())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://feedback.test"
    ) as client:
        yield SimpleNamespace(client=client, actor=actor, company=company, app=app)


async def test_feedback_uses_authenticated_author_and_member_sees_only_own(api):
    created = await api.client.post("/api/feedback", json=draft().model_dump())
    assert created.status_code == 200
    assert created.json()["author_name"] == "Alice"
    assert created.headers["cache-control"] == "no-store"
    assert "user_id" not in created.json() and "submission_key" not in created.json()
    api.actor["user"] = api.company.bob
    mine = await api.client.get("/api/feedback/mine?user_id=2")
    assert mine.status_code == 200 and mine.json()["items"] == []
    denied = await api.client.get("/api/feedback/admin")
    assert denied.status_code == 403
    api.actor["user"] = api.company.admin
    records = await api.client.get("/api/feedback/admin?section=token-usage&q=Alice")
    assert (
        records.json()["total"] == 1
        and records.json()["items"][0]["feedback_id"] == created.json()["feedback_id"]
    )


async def test_extra_identity_fields_and_invalid_sections_are_rejected_without_echo(api):
    for changes in [
        {"user_id": "private-rejected-value"},
        {"section": "unknown"},
        {"content": "   "},
    ]:
        body = draft().model_dump() | changes
        result = await api.client.post("/api/feedback", json=body)
        assert result.status_code == 400
        assert result.json()["error"]["code"] == "FEEDBACK_INVALID"
        assert "private-rejected-value" not in result.text
    assert api.company.repos.feedback_repo.list()[1] == 0


async def test_retries_are_idempotent_and_changed_payload_cannot_replace_report(api):
    first = await api.client.post("/api/feedback", json=draft().model_dump())
    second = await api.client.post("/api/feedback", json=draft().model_dump())
    assert first.json()["feedback_id"] == second.json()["feedback_id"]
    assert api.company.repos.feedback_repo.list()[1] == 1
    changed = await api.client.post(
        "/api/feedback", json=draft(content="改变后的内容").model_dump()
    )
    assert changed.status_code == 409
    assert (
        api.company.repos.feedback_repo.get(first.json()["feedback_id"])["content"]
        == draft().content
    )


async def test_admin_reply_revision_conflict_and_member_readback(api):
    row = (await api.client.post("/api/feedback", json=draft().model_dump())).json()
    api.actor["user"] = api.company.admin
    body = {
        "expected_revision": row["revision"],
        "status": "in_progress",
        "reply": "已收到，正在排查。",
    }
    result = await api.client.patch("/api/feedback/admin/" + row["feedback_id"], json=body)
    assert result.status_code == 200 and result.json()["revision"] == 2
    stale = await api.client.patch(
        "/api/feedback/admin/" + row["feedback_id"], json={**body, "reply": "stale"}
    )
    assert stale.status_code == 409
    api.actor["user"] = api.company.alice
    mine = (await api.client.get("/api/feedback/mine")).json()
    assert mine["items"][0]["reply"] == body["reply"]
    assert mine["items"][0]["status"] == "in_progress"


def test_device_even_with_admin_role_cannot_manage_feedback(company):
    device = MobileUser(
        id=company.admin.id, username="device", role="admin", display_name="", locale="zh"
    )
    with pytest.raises(OctopError) as failure:
        company.service.admin_list(device, section=None, status=None, query="", limit=20, offset=0)
    assert failure.value.code == ErrorCode.FORBIDDEN


def test_enterprise_device_feedback_scope_excludes_management():
    session = DeviceSession(
        user_id=1, device_id="test-device", scopes=("enterprise",), expires_at=1
    )
    for path, method in [
        ("/api/enterprise/feedback", "POST"),
        ("/api/enterprise/feedback/chat-faults", "POST"),
        ("/api/enterprise/feedback/mine", "GET"),
        ("/api/enterprise/feedback/options", "GET"),
    ]:
        authorize_device_path(session, path, method)
    for path, method in [
        ("/api/enterprise/feedback/admin", "GET"),
        ("/api/enterprise/feedback/chat-faults", "GET"),
        ("/api/enterprise/feedback/admin/fb_test", "PATCH"),
        ("/api/enterprise/feedback/mine", "DELETE"),
    ]:
        with pytest.raises(OctopError) as failure:
            authorize_device_path(session, path, method)
        assert failure.value.code == ErrorCode.FORBIDDEN


def fault_body():
    return {
        "diagnosis_id": "D-" + "a" * 32,
        "stage": "model",
        "code": "rate_limit",
        "elapsed_ms": 1100,
        "occurred_at": 1800000000,
        "client_version": "1.0.3b3.post2026121301",
    }


async def test_company_chat_fault_requires_safe_fields_and_admin_lookup_is_author_scoped(api):
    path = "/api/enterprise/feedback/chat-faults"
    body = fault_body() | {"client_platform": "windows"}
    for extra in (
        {"message": "private chat"},
        {"code": "private exception"},
        {"author_name": "Bob"},
    ):
        denied = await api.client.post(path, json=body | extra)
        assert denied.status_code == 400
        assert "private" not in denied.text

    for _ in range(2):
        report = await api.client.post(path, json=body)
        assert report.status_code == 204
    alice_feedback = await api.client.post(
        "/api/enterprise/feedback", json=draft(diagnosis_id=body["diagnosis_id"]).model_dump()
    )
    assert alice_feedback.json()["diagnosis_id"] == body["diagnosis_id"]
    assert (await api.client.get(path)).status_code == 403

    api.actor["user"] = api.company.bob
    assert (await api.client.post(path, json=body | {"code": "timeout"})).status_code == 204

    api.actor["user"] = api.company.admin
    filtered = await api.client.get(
        path, params={"feedback_id": alice_feedback.json()["feedback_id"]}
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0] == {
        **body,
        "tool_name": "",
        "detail_code": "",
        "outcome": "unknown",
        "id": 1,
        "user_id": api.company.alice.id,
        "author_name": "Alice",
    }
    assert (await api.client.get(path, params={"q": "Bob", "code": "timeout"})).json()["total"] == 1


async def test_chat_fault_forwarding_uses_the_existing_device_grant(company, monkeypatch):
    client = SimpleNamespace(
        authorize=AsyncMock(),
        _state=lambda _: {"token": "private-device-grant"},
        _remote=AsyncMock(return_value={}),
    )
    monkeypatch.setattr(module, "client_for", lambda _: client)
    await company.service.report_fault(company.alice, ChatFault.model_validate(fault_body()))
    call = client._remote.await_args
    assert call.args == ("POST", "/api/enterprise/feedback/chat-faults")
    assert call.kwargs["token"] == "private-device-grant"
    assert call.kwargs["body"] == {
        **fault_body(),
        "client_platform": module.platform.system().lower().replace("darwin", "macos"),
    }


def test_filters_pagination_and_migration_preserve_existing_feedback(company):
    first = company.service.create_local(company.alice, draft())
    company.service.create_local(company.bob, draft(section="connectors", submission_key="b" * 32))
    result = company.service.admin_list(
        company.admin, section=None, status="new", query="", limit=1, offset=1
    )
    assert result.total == 2 and len(result.items) == 1
    run_migrations(company.pool)
    assert company.repos.feedback_repo.get(first.feedback_id)["author_name"] == "Alice"
    assert company.repos.user_repo.get(company.alice.id).username == "alice"


async def test_company_client_uses_existing_grant_and_does_not_silently_store_locally(
    company, monkeypatch
):
    remote_record = company.service.create_local(company.admin, draft()).model_dump()
    client = SimpleNamespace(
        authorize=AsyncMock(),
        _state=lambda _: {"token": "private-device-grant"},
        _remote=AsyncMock(return_value=remote_record),
    )
    monkeypatch.setattr(module, "client_for", lambda _: client)
    before = company.repos.feedback_repo.list()[1]
    result = await company.service.submit(company.alice, draft(submission_key="c" * 32))
    assert result.feedback_id == remote_record["feedback_id"]
    call = client._remote.await_args
    assert call.args == ("POST", "/api/enterprise/feedback")
    assert call.kwargs["token"] == "private-device-grant"
    assert not {"user_id", "author_name", "token", "project_path"} & call.kwargs["body"].keys()
    assert "diagnosis_id" not in call.kwargs["body"]
    assert company.repos.feedback_repo.list()[1] == before
    client._remote.side_effect = OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
    with pytest.raises(OctopError):
        await company.service.submit(company.alice, draft(submission_key="d" * 32))
    assert company.repos.feedback_repo.list()[1] == before


async def test_company_feedback_requires_verified_employee(api, monkeypatch):
    def reject(user):
        raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)

    monkeypatch.setattr(module, "center_for", lambda _: SimpleNamespace(require_employee=reject))
    result = await api.client.post("/api/enterprise/feedback", json=draft().model_dump())
    assert result.status_code == 403
    assert api.company.repos.feedback_repo.list()[1] == 0


@pytest.mark.parametrize("supports_links", [False, True])
async def test_company_feedback_preserves_body_with_an_older_center(
    company, monkeypatch, supports_links
):
    diagnosis_id = "D-" + "a" * 32
    request = draft(diagnosis_id=diagnosis_id)
    saved = company.service.create_local(company.admin, request).model_dump()

    async def call(method, path, *, token, body):
        if method == "GET":
            assert path == "/api/enterprise/feedback/options"
            return {"diagnosis_links": True} if supports_links else {}
        assert path == "/api/enterprise/feedback"
        assert body["content"] == request.content
        assert body.get("diagnosis_id") == (diagnosis_id if supports_links else None)
        return {**saved, "diagnosis_id": body.get("diagnosis_id")}

    client = SimpleNamespace(
        authorize=AsyncMock(), _state=lambda _: {"token": "test-device"}, _remote=call
    )
    monkeypatch.setattr(module, "client_for", lambda _: client)
    result = await company.service.submit(company.alice, request)
    assert result.diagnosis_id == (diagnosis_id if supports_links else None)


async def test_options_cover_sidebar_boards_and_member_cannot_submit_admin_update(api):
    result = await api.client.get("/api/feedback/options")
    keys = {section["key"] for section in result.json()["sections"]}
    assert {
        "chat",
        "experts",
        "token-usage",
        "connectors",
        "skill-packages",
        "knowledge-bases",
        "models",
        "companion",
        "general",
    } <= keys
    assert not result.json()["local_admin"]
    row = (await api.client.post("/api/feedback", json=draft().model_dump())).json()
    denied = await api.client.patch(
        "/api/feedback/admin/" + row["feedback_id"],
        json={"status": "resolved", "reply": "", "expected_revision": 1},
    )
    assert denied.status_code == 403
    assert api.app.openapi()["paths"]["/api/feedback"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"].endswith("FeedbackRecord")


async def test_chat_fault_details_keep_distinct_tools_and_ignore_late_initial_reports(api):
    path = "/api/enterprise/feedback/chat-faults"
    body = fault_body() | {
        "client_platform": "windows",
        "stage": "tool",
        "code": "tool_failed",
        "tool_name": "get_repair_scope_config",
        "detail_code": "tool_schema_not_loaded",
    }
    for extra in (
        {"tool_name": "C:/private/log"},
        {"detail_code": "raw secret"},
        {"outcome": "ok"},
        {"summary": "private"},
    ):
        assert (await api.client.post(path, json=body | extra)).status_code == 400
    for extra in (
        {},
        {"outcome": "recovered"},
        {},
        {
            "tool_name": "read_file",
            "detail_code": "windows_absolute_path",
            "outcome": "partial",
            "elapsed_ms": 94000,
            "occurred_at": body["occurred_at"] + 86,
        },
    ):
        assert (await api.client.post(path, json=body | extra)).status_code == 204
    api.actor["user"] = api.company.admin
    rows = (await api.client.get(path)).json()
    assert rows["total"] == 2
    assert rows["items"][0]["elapsed_ms"] == 94000
    assert {r["tool_name"]: r["outcome"] for r in rows["items"]} == {
        "get_repair_scope_config": "recovered",
        "read_file": "partial",
    }
    assert (await api.client.get(path, params={"q": "windows_absolute_path"})).json()["total"] == 1


def test_pre_detail_fault_migration_is_idempotent_and_preserves_unknown(company):
    with company.pool.transaction() as conn:
        conn.execute("DROP TABLE chat_fault_details")
        conn.execute("UPDATE _schema_version SET version=32")
        conn.execute(
            "INSERT INTO chat_faults(user_id,author_name,diagnosis_id,stage,code,elapsed_ms,occurred_at,client_version,client_platform) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                company.alice.id,
                "Alice",
                "D-" + "c" * 32,
                "tool",
                "tool_failed",
                7601,
                1798092397,
                "121801",
                "windows",
            ),
        )
    run_migrations(company.pool)
    run_migrations(company.pool)
    result = company.service.admin_faults(
        company.admin, query="Alice", code=None, feedback_id=None, limit=10, offset=0
    )
    assert result.total == 1
    assert result.items[0].outcome == "unknown"
    assert result.items[0].elapsed_ms == 7601
