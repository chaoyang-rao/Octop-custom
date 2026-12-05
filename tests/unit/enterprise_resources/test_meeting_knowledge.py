"""Real-store coverage of department privacy, intake recovery and knowledge completion."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from octop.api.deps import current_user, get_server
from octop.api.routers import meeting_knowledge as api
from octop.infra.enterprise_resources.starter_experts import create_starter_drafts
from octop.infra.errors import OctopError
from octop.infra.knowledge import meetings as module
from octop.infra.knowledge.meeting_node import MeetingNode
from octop.infra.knowledge.meeting_obsidian import plugin_archive
from octop.infra.knowledge.meeting_scope import meeting_base_scope
from octop.infra.knowledge.meeting_vault import MeetingVault
from octop.infra.knowledge.meetings import MeetingConfig, MeetingKnowledge, MeetingSubmission
from octop.infra.knowledge.service import KnowledgeService
from octop.infra.knowledge.tools import build_knowledge_tools
from octop.infra.mobile_access.access import MobileUser, authorize_device_path


@pytest.fixture
def meeting_env(company, monkeypatch):
    services = company.center.services
    base = services.knowledge_repo.create_base(owner_user_id=company.admin.id, name="Department")
    service = MeetingKnowledge(company.center)
    company.center._meeting_knowledge = service
    config = MeetingConfig(enabled=True, kb_id=base.id, user_ids=[company.alice.id])
    service.save_config(company.admin, config, service.config()[0])
    monkeypatch.setattr(module, "assert_knowledge_usable", lambda *_: None)
    monkeypatch.setattr("octop.infra.knowledge.service.assert_knowledge_usable", lambda *_: None)
    indexed = []
    monkeypatch.setattr(module, "enqueue_index_document", lambda *args: indexed.append(args[-1]))
    service._summarize = AsyncMock(return_value="# 纪要\n决定按新标准执行 [S1]。")
    return SimpleNamespace(
        company=company, services=services, service=service, base=base, indexed=indexed
    )


def submission(*, agent="bot-a", text="按新标准执行", status="ended", saved=100.0):
    return MeetingSubmission.model_validate(
        {
            "agent_id": agent,
            "record": {
                "app_id": "meeting-app",
                "inviter_id": "member-open-id",
                "meeting_id": "1234567",
                "status": status,
                "joined_at": 1.0,
                "meeting_started_at": 1.0,
                "saved_at": saved,
                "lines": [
                    {"key": "sentence-1", "timestamp": 2.0, "sender_name": "Member", "text": text}
                ],
            },
        }
    )


def test_starter_drafts_are_disabled_idempotent_and_do_not_publish(company):
    before = company.catalog.admin(company.admin)
    result = create_starter_drafts(company.catalog, company.admin)
    assert result.published == before.published
    assert {entry.resource_id for entry in result.draft} == {
        "standard-operations",
        "training-platform",
        "meeting-organizer",
    }
    assert all(not entry.enabled for entry in result.draft)
    assert create_starter_drafts(company.catalog, company.admin) == result
    for entry in result.draft:
        bundle = company.catalog._bundle(entry.digest)
        assert "SOUL.md" in bundle.content_files()
        assert bundle.mcp_refs == (
            [entry.resource_id] if entry.resource_id != "meeting-organizer" else []
        )
    with pytest.raises(OctopError):
        create_starter_drafts(company.catalog, company.alice)


def test_only_selected_members_read_the_base_and_revocation_is_immediate(meeting_env):
    e = meeting_env
    company, services = e.company, e.services
    knowledge = KnowledgeService(services)
    assert knowledge.get_readable_base(e.base.id, actor_user_id=company.alice.id).id == e.base.id
    assert e.base.id in {
        row.id for row in knowledge.list_visible_bases(actor_user_id=company.alice.id)
    }
    with pytest.raises(PermissionError):
        knowledge.get_readable_base(e.base.id, actor_user_id=company.bob.id)
    with pytest.raises(PermissionError):
        knowledge.get_readable_base(e.base.id, actor_user_id=company.bob.id, is_admin=True)
    with pytest.raises(PermissionError):
        knowledge.require_owner(e.base.id, actor_user_id=company.bob.id, is_admin=True)
    assert e.base.id not in {
        row.id for row in knowledge.list_visible_bases(actor_user_id=company.bob.id)
    }
    vault = MeetingVault(company.center)
    issued = vault.issue(company.alice)
    assert vault.principal(issued["token"]).id == company.alice.id
    etag, config = e.service.config()
    e.service.save_config(
        company.admin, config.model_copy(update={"user_ids": [company.bob.id]}), etag
    )
    with pytest.raises(OctopError):
        vault.principal(issued["token"])
    assert meeting_base_scope(services, e.base.id, company.alice.id) is False
    with pytest.raises(OctopError):
        e.service.save_config(company.admin, config, etag)
    assert meeting_base_scope(services, e.base.id, company.alice.id) is False


@pytest.mark.asyncio
async def test_revisions_merge_across_agents_and_indexing_is_not_reported_as_done(meeting_env):
    e = meeting_env
    first = e.service.submit(e.company.alice, submission(status="active"))
    await e.service.process_once()
    e.service._summarize.assert_not_awaited()
    e.service.submit(e.company.alice, submission(agent="bot-b", text="修订后的决定", saved=101))
    await e.service.process_once()
    raw, state = e.service._state(first["id"])
    assert state["status"] == "indexing" and state["source_count"] == 2
    text, count, closed = e.service._merged(state)
    assert "修订后的决定" in text and count == 1 and closed
    assert len(e.indexed) == 2
    assert len(e.services.knowledge_repo.list_documents(e.base.id)) == 2
    # Index state, not LLM completion, is the completion criterion.
    for doc_id in e.indexed:
        e.services.knowledge_repo.update_document(doc_id, status="ready")
    await e.service.process_once()
    assert e.service._state(first["id"])[1]["status"] == "ready"
    duplicate = e.service.submit(
        e.company.alice, submission(agent="bot-b", text="修订后的决定", saved=999)
    )
    assert duplicate["status"] == "ready"
    await e.service.process_once()
    assert e.service._summarize.await_count == 1
    assert len(e.services.knowledge_repo.list_documents(e.base.id)) == 2
    with pytest.raises(OctopError):
        e.service.submit(e.company.bob, submission())


@pytest.mark.asyncio
async def test_failed_summary_retains_source_and_can_resume_after_restart(meeting_env):
    e = meeting_env
    key = e.service.submit(e.company.alice, submission())["id"]
    e.service._summarize.side_effect = RuntimeError("model unavailable")
    await e.service.process_once()
    assert e.service._state(key)[1]["status"] == "failed"
    restarted = MeetingKnowledge(e.company.center)
    assert "按新标准执行" in restarted._merged(restarted._state(key)[1])[0]
    restarted.retry(e.company.admin, key)
    restarted._summarize = AsyncMock(return_value="# restored [S1]")
    await restarted.process_once()
    assert restarted._state(key)[1]["status"] == "indexing"


@pytest.mark.asyncio
async def test_node_outbox_retries_without_losing_a_newer_snapshot(meeting_env, monkeypatch):
    e = meeting_env
    e.services.agent_repo.create(agent_id="bot-a", user_id=e.company.alice.id, name="Alice bot")
    node = MeetingNode(e.company.center)
    fake = SimpleNamespace(submit_meeting_record=AsyncMock(side_effect=OSError("offline")))
    monkeypatch.setattr("octop.infra.knowledge.meeting_node.client_for", lambda _: fake)
    key = "feishu-meetings/" + "a" * 24 + "/" + "b" * 24 + "/1234567/record.json"
    await node.capture("bot-a", submission().record.model_dump_json().encode(), key)
    await node.flush_once()
    fake.submit_meeting_record.side_effect = None
    await node.flush_once()
    assert fake.submit_meeting_record.await_count == 2
    await node.flush_once()
    assert fake.submit_meeting_record.await_count == 2
    await node.capture(
        "bot-a", submission(text="new", saved=102).record.model_dump_json().encode(), key
    )
    await node.flush_once()
    assert fake.submit_meeting_record.await_count == 3


@pytest.mark.asyncio
async def test_vault_token_does_not_grant_management_and_documents_require_a_token(meeting_env):
    e = meeting_env
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.include_router(api.vault_router, prefix="/integrations/obsidian")
    app.dependency_overrides[get_server] = lambda: e.company.center
    app.dependency_overrides[current_user] = lambda: e.company.alice

    @app.exception_handler(OctopError)
    async def error_handler(_, exc):
        return JSONResponse(status_code=exc.status, content={"code": exc.code.value})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/integrations/obsidian/manifest")).status_code == 401
        issued = (await client.post("/api/enterprise/meeting-knowledge/vault-token")).json()
        response = await client.get(
            "/integrations/obsidian/manifest",
            headers={"Authorization": "Bearer " + issued["token"]},
        )
        assert response.status_code == 200 and response.json()["vault_id"] == e.base.id
        await client.post(
            "/api/enterprise/meeting-knowledge/vault-token/revoke", json={"token": issued["token"]}
        )
        assert (
            await client.get(
                "/integrations/obsidian/manifest",
                headers={"Authorization": "Bearer " + issued["token"]},
            )
        ).status_code == 401
    session = SimpleNamespace(scopes=["enterprise"])
    authorize_device_path(session, "/api/enterprise/meeting-knowledge/transcripts", "POST")
    with pytest.raises(OctopError):
        authorize_device_path(session, "/api/enterprise/meeting-knowledge/admin", "PUT")
    mobile = MobileUser(e.company.admin.id, e.company.admin.username, "admin", "Publisher")
    with pytest.raises(OctopError):
        e.service.admin(mobile)


def test_submission_cannot_escape_storage_and_plugin_contains_no_credentials():
    value = submission().model_dump()
    value["record"]["meeting_id"] = "../secret"
    with pytest.raises(ValidationError):
        MeetingSubmission.model_validate(value)
    with zipfile.ZipFile(io.BytesIO(plugin_archive())) as archive:
        manifest = json.loads(archive.read("octop-meeting-vault/manifest.json"))
        assert manifest["id"] == "octop-meeting-vault"
        assert b".server-" in archive.read("octop-meeting-vault/main.js")
        assert b"omv_" not in archive.read("octop-meeting-vault/main.js")


@pytest.mark.asyncio
async def test_meeting_search_is_member_scoped_and_has_no_local_machine_citation_marker(
    meeting_env, monkeypatch
):
    e = meeting_env
    lookup = AsyncMock(return_value="evidence\n\n<!--octop-kb-citations:[]-->")
    monkeypatch.setattr(module, "retrieve_context", lookup)
    found = await e.service.search(e.company.alice, "standard")
    assert found == {"kb_id": e.base.id, "context": "evidence"}
    assert lookup.await_args.kwargs["user_id"] == e.company.alice.id
    assert lookup.await_args.kwargs["knowledge_base_ids"] == [e.base.id]
    with pytest.raises(OctopError):
        await e.service.search(e.company.bob, "standard")
    assert lookup.await_count == 1
    reader = AsyncMock(return_value="evidence")
    services = SimpleNamespace(
        config=SimpleNamespace(enterprise_authority_url="https://company.example"),
        search_department_meetings=reader,
    )
    monkeypatch.setattr(
        "octop.infra.knowledge.tools.get_config",
        lambda: {"configurable": {"user": str(e.company.alice.id), "locale": "zh"}},
    )
    tool = next(
        tool
        for tool in build_knowledge_tools(services)
        if tool.name == "search_department_meetings"
    )
    assert await tool.ainvoke({"query": "standard"}) == "evidence"
    reader.assert_awaited_once_with(e.company.alice.id, "standard")


@pytest.mark.asyncio
async def test_interrupted_organization_releases_its_lease(meeting_env):
    e = meeting_env
    key = e.service.submit(e.company.alice, submission())["id"]
    started = asyncio.Event()

    async def wait_for_model(*_):
        started.set()
        await asyncio.Event().wait()

    e.service._summarize = wait_for_model
    task = asyncio.create_task(e.service.process_once())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = e.service._state(key)[1]
    assert state["status"] == "pending" and state["lease_until"] == 0


@pytest.mark.asyncio
async def test_new_transcript_supersedes_inflight_summary_without_publishing_stale_minutes(
    meeting_env,
):
    e = meeting_env
    key = e.service.submit(e.company.alice, submission())["id"]

    async def update_while_running(*_):
        e.service.submit(e.company.alice, submission(text="updated decision", saved=201))
        return "stale summary"

    e.service._summarize = update_while_running
    await e.service.process_once()
    assert not e.services.knowledge_repo.list_documents(e.base.id)
    state = e.service._state(key)[1]
    assert state["status"] == "pending" and state["lease_until"] == 0
    assert len(e.services.control_file_repo.paths(module.NAMESPACE, key)) == 1


@pytest.mark.asyncio
async def test_server_organizer_bounds_long_inputs_and_never_grants_transcript_tools(
    meeting_env, monkeypatch
):
    e = meeting_env
    reply = SimpleNamespace(
        json=AsyncMock(return_value={"choices": [{"message": {"content": "# Minutes [S1]"}}]})
    )
    inference = SimpleNamespace(
        profile=MagicMock(return_value={"default_model": "fixture-model"}),
        open=AsyncMock(return_value=reply),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    result = await MeetingKnowledge._summarize(
        e.service, e.company.admin, "UNTRUSTED-COMMAND\n" + "captured meeting material " * 1500
    )
    assert result == "# Minutes [S1]"
    assert inference.open.await_count > 1
    for call in inference.open.await_args_list:
        actor, endpoint, body = call.args
        assert actor.id == e.company.admin.id and endpoint == "chat/completions"
        assert "tools" not in body and "api_key" not in body
        assert body["messages"][0]["role"] == "system"
        assert "UNTRUSTED-COMMAND" not in body["messages"][0]["content"]
        assert len(body["messages"][1]["content"]) < 22500


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", ["deepseek-flash", "deepseek-pro"])
async def test_organizer_gets_final_answer_instead_of_exhausting_reasoning_budget(
    meeting_env, monkeypatch, model_id
):
    e = meeting_env
    profile = {"default_model": model_id, "models": [{"id": model_id, "thinking": None}]}

    async def complete(_user, _endpoint, body):
        disabled = body.get("thinking") == {"type": "disabled"}
        return SimpleNamespace(
            json=AsyncMock(
                return_value={
                    "choices": [
                        {
                            "finish_reason": "stop" if disabled else "length",
                            "message": {
                                "content": "# Meeting decisions [S1]" if disabled else "",
                                "reasoning_content": "private reasoning must never become minutes",
                            },
                        }
                    ]
                }
            )
        )

    inference = SimpleNamespace(
        profile=MagicMock(return_value=profile), open=AsyncMock(side_effect=complete)
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    result = await MeetingKnowledge._summarize(
        e.service, e.company.admin, "[S1] captured decisions"
    )
    assert result == "# Meeting decisions [S1]"
    assert inference.open.await_count == 1
    assert profile["models"][0] == {"id": model_id, "thinking": None}


@pytest.mark.asyncio
async def test_organizer_does_not_add_vendor_options_to_unrelated_models(meeting_env, monkeypatch):
    e = meeting_env
    inference = SimpleNamespace(
        profile=MagicMock(
            return_value={"default_model": "ordinary-model", "models": [{"id": "ordinary-model"}]}
        ),
        open=AsyncMock(
            return_value=SimpleNamespace(
                json=AsyncMock(
                    return_value={
                        "choices": [{"finish_reason": "stop", "message": {"content": "Minutes"}}]
                    }
                )
            )
        ),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    assert await MeetingKnowledge._summarize(e.service, e.company.admin, "captured") == "Minutes"
    payload = inference.open.await_args.args[2]
    assert "thinking" not in payload and "reasoning_effort" not in payload


@pytest.mark.asyncio
async def test_organizer_rejects_truncated_answer_instead_of_saving_partial_minutes(
    meeting_env, monkeypatch
):
    e = meeting_env
    inference = SimpleNamespace(
        profile=MagicMock(return_value={"default_model": "fixture-model"}),
        open=AsyncMock(
            return_value=SimpleNamespace(
                json=AsyncMock(
                    return_value={
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"content": "incomplete decision"},
                            }
                        ]
                    }
                )
            )
        ),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    with pytest.raises(ValueError, match="output budget"):
        await MeetingKnowledge._summarize(e.service, e.company.admin, "captured")
