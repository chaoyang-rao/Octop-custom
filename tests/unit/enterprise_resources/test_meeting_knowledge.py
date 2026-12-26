"""Real-store coverage of department privacy, intake recovery and knowledge completion."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from octop_gateway.channels.feishu_transcripts import MeetingTranscriptArchive
from pydantic import ValidationError

from octop.api.deps import current_user, get_server
from octop.api.routers import meeting_knowledge as api
from octop.config import SharedFeishuKnowledgeIntake, SharedFeishuMeetingsConfig
from octop.infra.auth.enterprise import (
    SHARED_MEETING_INTAKE_PATH,
    SHARED_MEETING_INTAKE_SECRET,
    SHARED_MEETING_SUMMARY_PATH,
    EnterpriseClient,
    record_company_identity,
)
from octop.infra.enterprise_resources.starter_experts import create_starter_drafts
from octop.infra.errors import OctopError
from octop.infra.knowledge import meetings as module
from octop.infra.knowledge.meeting_node import MeetingNode
from octop.infra.knowledge.meeting_obsidian import plugin_archive
from octop.infra.knowledge.meeting_scope import meeting_base_scope
from octop.infra.knowledge.meeting_vault import MeetingVault
from octop.infra.knowledge.meetings import MeetingConfig, MeetingKnowledge, MeetingSubmission
from octop.infra.knowledge.service import KnowledgeService
from octop.infra.knowledge.shared_feishu_intake import GRANT_KEY, SharedMeetingIntakeGrant
from octop.infra.knowledge.shared_feishu_meetings import SharedMeetingArchiveBackend
from octop.infra.knowledge.shared_feishu_summary_push import SharedFeishuSummaryPush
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
async def test_shared_intake_retries_and_submits_only_approved_ended_meetings(
    meeting_env, monkeypatch
):
    e = meeting_env
    user = e.company.alice
    inviter = "ou_" + "a" * 32
    other = "ou_" + "b" * 32
    group = SharedFeishuMeetingsConfig(
        "shared",
        "meeting-app",
        "tenant",
        "model/default",
        SharedFeishuKnowledgeIntake(inviter, "approved-subject", 50),
    )
    services = replace(e.services, config=replace(e.services.config, shared_feishu_meetings=group))
    services.agent_repo.create(agent_id="bot-a", user_id=user.id, name="Meeting assistant")
    services.repos.channel_repo.create(
        channel_id=group.channel_id,
        agent_id="bot-a",
        user_id=user.id,
        kind="feishu",
        name="Meeting assistant",
        config_json=json.dumps({"app_id": group.app_id, "shared_meeting_only": True}),
    )
    archive = MeetingTranscriptArchive(group.app_id)
    backend = SharedMeetingArchiveBackend(services.control_file_repo, group)
    for mid, sender, state, stopped_at in (
        ("100", inviter, "ended", 51),
        ("101", other, "ended", 52),
        ("102", inviter, "ended", 49),
        ("103", inviter, "stopped", 53),
        ("104", inviter, "active", 0),
    ):
        record = submission(status=state).record.model_dump()
        record.update(meeting_id=mid, inviter_id=sender, admitted=True, stopped_at=stopped_at)
        await archive.save(backend, record)
    client = SimpleNamespace(submit_meeting_record=AsyncMock(side_effect=[OSError("offline"), {}]))
    monkeypatch.setattr("octop.infra.knowledge.meeting_node.client_for", lambda _: client)
    server = SimpleNamespace(services=services)

    await MeetingNode(server).flush_once()
    await MeetingNode(server).flush_once()
    await MeetingNode(server).flush_once()

    assert client.submit_meeting_record.await_count == 2
    for call in client.submit_meeting_record.await_args_list:
        assert call.args[0].id == user.id
        assert call.args[1]["record"]["meeting_id"] == "100"
        assert call.kwargs == {"expected_subject": "approved-subject"}


@pytest.mark.asyncio
async def test_meeting_submission_rejects_a_changed_enterprise_identity(company, monkeypatch):
    client = object.__new__(EnterpriseClient)
    monkeypatch.setattr(client, "authorize", AsyncMock())
    monkeypatch.setattr(
        client, "_state", lambda _: {"subject": "different-subject", "token": "test"}
    )
    remote = AsyncMock()
    monkeypatch.setattr(client, "_remote", remote)
    with pytest.raises(OctopError):
        await client.submit_meeting_record(company.alice, {}, expected_subject="approved-subject")
    remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_multi_member_shared_submission_authenticates_and_rechecks_department_access(
    meeting_env,
):
    e = meeting_env
    center = e.company.center
    alice, bob = e.company.alice, e.company.bob
    a_open, b_open = ("ou_" + c * 32 for c in ("a", "b"))
    a_union, b_union = ("on_" + c * 32 for c in ("a", "b"))
    provider = e.services.sso_repo.get_by_kind("feishu")
    for actor, subject in ((alice, a_union), (bob, b_union)):
        e.services.user_repo.upsert_sso_identity(actor.id, provider_id=provider.id, subject=subject)
        record_company_identity(e.services, actor.id, provider.client_id, subject, "company-tenant")
    etag, cfg = e.service.config()
    e.service.save_config(
        e.company.admin, cfg.model_copy(update={"user_ids": [alice.id, bob.id]}), etag
    )
    token = "omg_" + "a" * 43
    grant = SharedMeetingIntakeGrant(
        token_sha256=hashlib.sha256(token.encode()).hexdigest(),
        app_id="meeting-app",
        agent_id="bot-a",
        tenant_key="company-tenant",
        kb_id=e.base.id,
        completed_after=50,
        summary_push_after=55,
        bindings={a_open: a_union, b_open: b_union},
    )
    e.services.settings_repo.set(GRANT_KEY, grant.model_dump_json())
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.dependency_overrides[get_server] = lambda: center

    @app.exception_handler(OctopError)
    async def error_handler(_, exc):
        return JSONResponse(status_code=exc.status, content={"code": exc.code.value})

    def captured(inviter, meeting_id):
        body = submission().model_dump()
        body["record"].update(inviter_id=inviter, meeting_id=meeting_id, stopped_at=60)
        return body

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = SHARED_MEETING_INTAKE_PATH
        auth = {"Authorization": "Bearer " + token}
        assert (await client.get(path)).status_code == 403
        assert (await client.post(path, json=captured(a_open, "100"))).status_code == 403
        assert set((await client.get(path, headers=auth)).json()["inviter_open_ids"]) == {
            a_open,
            b_open,
        }
        for mid, inviter, user in (("100", a_open, alice), ("101", b_open, bob)):
            body = captured(inviter, mid)
            first = await client.post(path, headers=auth, json=body)
            again = await client.post(path, headers=auth, json=body)
            assert first.status_code == again.status_code == 200
            assert first.json() == again.json()
            sources = e.service._state(first.json()["id"])[1]["sources"].values()
            assert [source["user_id"] for source in sources] == [user.id]
        wrong = captured(a_open, "102")
        wrong["record"]["app_id"] = "wrong-app"
        assert (await client.post(path, headers=auth, json=wrong)).status_code == 403
        older = captured(a_open, "103")
        older["record"]["stopped_at"] = 49
        assert (await client.post(path, headers=auth, json=older)).status_code == 403
        assert (
            await client.post(path, headers=auth, json=captured("ou_" + "c" * 32, "104"))
        ).status_code == 403
        summary_query = {
            "meeting_id": "100",
            "inviter_open_id": a_open,
            "recipient_open_id": b_open,
        }
        assert (
            await client.post(SHARED_MEETING_SUMMARY_PATH, json=summary_query)
        ).status_code == 403
        pending = await client.post(SHARED_MEETING_SUMMARY_PATH, headers=auth, json=summary_query)
        assert pending.json() == {"summary": None}
        await e.service.process_once()
        for doc_id in e.indexed:
            e.services.knowledge_repo.update_document(doc_id, status="ready")
        await e.service.process_once()
        ready = await client.post(SHARED_MEETING_SUMMARY_PATH, headers=auth, json=summary_query)
        assert ready.status_code == 200
        assert ready.json()["summary"].startswith("# 纪要")
        assert "octop_source_digest" not in ready.json()["summary"]
        etag, cfg = e.service.config()
        e.service.save_config(
            e.company.admin, cfg.model_copy(update={"user_ids": [alice.id]}), etag
        )
        assert (await client.get(path, headers=auth)).json()["inviter_open_ids"] == [a_open]
        assert (
            await client.post(path, headers=auth, json=captured(b_open, "105"))
        ).status_code == 403
        assert (
            await client.post(SHARED_MEETING_SUMMARY_PATH, headers=auth, json=summary_query)
        ).status_code == 403


@pytest.mark.asyncio
async def test_summary_only_reaches_confirmed_authorized_attendees_and_retries_safely(
    meeting_env, monkeypatch
):
    e = meeting_env
    a, b, c, d = ("ou_" + char * 32 for char in "abcd")
    group = SharedFeishuMeetingsConfig("shared", "meeting-app", "tenant", "model/default")
    client = SimpleNamespace(
        shared_meeting_summary=AsyncMock(return_value={"summary": "决定继续评审。"})
    )
    record = {
        "meeting_id": "100",
        "inviter_id": a,
        "topic": "评审",
        "lines": [{"sender_id": a, "sender_name": "Alice"}],
    }
    bot = SimpleNamespace(
        finished_meeting_attendees=AsyncMock(return_value={a, b, c}),
        send_meeting_summary=AsyncMock(side_effect=[{"code": -1}, {"code": 0}, {"code": 0}]),
    )
    now = 123456
    monkeypatch.setattr("octop.infra.knowledge.shared_feishu_summary_push.time.time", lambda: now)

    def worker():
        p = SharedFeishuSummaryPush(group, {}, e.services.settings_repo, client, "token")
        p.bot = bot
        return p

    await worker().deliver(record, [a, b, d])
    await worker().deliver(record, [a, b, d])
    now += 31
    await worker().deliver(record, [a, b, d])
    await worker().deliver(record, [a, b, d])
    calls = bot.send_meeting_summary.await_args_list
    assert [call.args[0] for call in calls] == [a, b, a]
    assert calls[0].kwargs["delivery_key"] == calls[2].kwargs["delivery_key"]
    assert {call.args[-1] for call in client.shared_meeting_summary.await_args_list} == {a, b}


@pytest.mark.asyncio
async def test_push_owner_can_attend_without_receiving_the_summary(meeting_env, monkeypatch):
    owner, recipient, absent = ("ou_" + char * 32 for char in "abc")
    group = SharedFeishuMeetingsConfig("shared", "meeting-app", "tenant", "model/default")
    summary = (
        "# 项目周会\n## 一、会议背景\n进度同步\n## 二、会议结论\n确认方案\n"
        "## 三、会议待办\n### 1 | 跟进\n- 负责人：周小明；截止时间：待确认；来源：[S1]。"
    )
    client = SimpleNamespace(shared_meeting_summary=AsyncMock(return_value={"summary": summary}))
    push = SharedFeishuSummaryPush(
        group, {"app_id": group.app_id}, meeting_env.services.settings_repo, client, "grant"
    )
    record = {
        "meeting_id": "321",
        "app_id": group.app_id,
        "inviter_id": recipient,
        "lines": [{"sender_id": owner, "sender_name": "周小明", "text": "我来跟进"}],
    }
    monkeypatch.setattr(
        push.bot, "finished_meeting_attendees", AsyncMock(return_value={owner, recipient})
    )
    monkeypatch.setattr(push.bot, "_ensure_http", AsyncMock(side_effect=TimeoutError()))
    send = AsyncMock(return_value={"code": 0})
    monkeypatch.setattr(push.bot, "send_meeting_summary", send)
    await push.deliver(record, [recipient, absent])
    await push.deliver(record, [recipient, absent])
    send.assert_awaited_once()
    receiver, card = send.await_args.args
    assert receiver == recipient
    payload = json.dumps(card, ensure_ascii=False)
    assert f"<at id={owner}></at>" in payload
    assert "截止时间：待确认" in payload and "身份待确认" not in payload
    assert "来源：" not in payload
    client.shared_meeting_summary.assert_awaited_once_with("grant", "321", recipient, recipient)


@pytest.mark.asyncio
async def test_capture_node_delivers_multiple_inviters_in_the_live_scope(meeting_env, monkeypatch):
    e = meeting_env
    user = e.company.alice
    a_open, b_open, outside = ("ou_" + c * 32 for c in ("a", "b", "c"))
    group = SharedFeishuMeetingsConfig("shared", "meeting-app", "tenant", "model/default")
    services = replace(e.services, config=replace(e.services.config, shared_feishu_meetings=group))
    services.agent_repo.create(agent_id="bot-a", user_id=user.id, name="Meeting assistant")
    services.repos.channel_repo.create(
        channel_id=group.channel_id,
        agent_id="bot-a",
        user_id=user.id,
        kind="feishu",
        name="Meeting assistant",
        config_json=json.dumps({"app_id": group.app_id, "shared_meeting_only": True}),
    )
    services.secret_repo.set(SHARED_MEETING_INTAKE_SECRET, b"test-grant")
    archive = MeetingTranscriptArchive(group.app_id)
    backend = SharedMeetingArchiveBackend(services.control_file_repo, group)
    for mid, inviter in (("100", a_open), ("101", b_open), ("102", outside)):
        record = submission().record.model_dump()
        record.update(meeting_id=mid, inviter_id=inviter, stopped_at=60, admitted=True)
        await archive.save(backend, record)
    client = SimpleNamespace(
        shared_meeting_intake=AsyncMock(
            return_value={
                "inviter_open_ids": [a_open, b_open],
                "completed_after": 50,
                "kb_id": e.base.id,
            }
        ),
        submit_shared_meeting_record=AsyncMock(),
    )
    monkeypatch.setattr("octop.infra.knowledge.meeting_node.client_for", lambda _: client)
    node = MeetingNode(SimpleNamespace(services=services))
    await node.flush_once()
    await node.flush_once()

    assert {
        (call.args[0], call.args[1]["record"]["inviter_id"])
        for call in client.submit_shared_meeting_record.await_args_list
    } == {("test-grant", a_open), ("test-grant", b_open)}
    assert client.submit_shared_meeting_record.await_count == 2


@pytest.mark.asyncio
async def test_native_artifacts_gate_summary_and_keep_live_lines_separate(meeting_env, monkeypatch):
    from octop_gateway.channels.feishu_meeting_artifacts import MeetingArtifacts

    from octop.infra.knowledge import meeting_node

    e = meeting_env
    actor = "ou_" + "e" * 32
    group = SharedFeishuMeetingsConfig("shared", "meeting-app", "tenant", "model/default")
    services = replace(e.services, config=replace(e.services.config, shared_feishu_meetings=group))
    services.agent_repo.create(agent_id="meeting-agent", user_id=e.company.alice.id, name="Bot")
    services.repos.channel_repo.create(
        channel_id=group.channel_id,
        agent_id="meeting-agent",
        user_id=e.company.alice.id,
        kind="feishu",
        name="Feishu",
        config_json=json.dumps({"app_id": group.app_id, "shared_meeting_only": True}),
    )
    services.secret_repo.set(SHARED_MEETING_INTAKE_SECRET, b"grant")
    archive = MeetingTranscriptArchive(group.app_id)
    backend = SharedMeetingArchiveBackend(services.control_file_repo, group)
    record = submission().record.model_dump()
    record.update(
        meeting_id="123",
        inviter_id=actor,
        joined_at=460,
        stopped_at=900,
        saved_at=900,
        admitted=True,
    )
    record["lines"][0]["timestamp"] = 470
    await archive.save(backend, record)
    client = SimpleNamespace(
        shared_meeting_intake=AsyncMock(
            return_value={
                "inviter_open_ids": [actor],
                "completed_after": 1,
                "kb_id": e.base.id,
                "summary_push_after": 1,
            }
        ),
        submit_shared_meeting_record=AsyncMock(),
    )
    monkeypatch.setattr(meeting_node, "client_for", lambda _: client)
    now = 940
    monkeypatch.setattr(meeting_node, "time", SimpleNamespace(time=lambda: now))
    fetch = AsyncMock(
        side_effect=[
            MeetingArtifacts("123", 1, 900, {}),
            MeetingArtifacts(
                "123",
                1,
                900,
                {
                    "note": "会前半段已确认规则",
                    "summary": "补全总结",
                    "chapters": "章节要点",
                    "transcript": "完整发言",
                },
            ),
        ]
    )
    monkeypatch.setattr("octop.infra.knowledge.meeting_materials.fetch_meeting_artifacts", fetch)
    deliver = AsyncMock()
    monkeypatch.setattr(SharedFeishuSummaryPush, "deliver", deliver)
    server = SimpleNamespace(services=services)
    await MeetingNode(server).flush_once()
    await MeetingNode(server)._flush_shared_archive(summaries_only=True)
    client.submit_shared_meeting_record.assert_not_awaited()
    deliver.assert_not_awaited()
    now = 1450
    await MeetingNode(server).flush_once()
    await MeetingNode(server).flush_once()
    assert fetch.await_count == 2
    client.submit_shared_meeting_record.assert_awaited_once()
    assert deliver.await_count >= 1
    body = client.submit_shared_meeting_record.await_args.args[1]
    assert body["record"]["lines"] == record["lines"]
    assert (await archive.load(backend, actor, "123")) == record
    sub = MeetingSubmission.model_validate(body)
    result = e.service.submit(e.company.alice, sub)
    await e.service.process_once()
    model_input = e.service._summarize.await_args.args[1]
    assert all(
        t in model_input
        for t in ["按新标准执行", "会前半段已确认规则", "补全总结", "章节要点", "完整发言"]
    )
    _, state = e.service._state(result["id"])
    assert state["sentence_count"] == 1
    assert state["status"] == "indexing"
    archived = e.service.knowledge.read_text_document(
        e.base.id, state["transcript_doc_id"], actor_user_id=e.company.admin.id
    )["text"]
    assert "按新标准执行" in archived and "补全总结" not in archived
    assert 'captured_only":true' not in archived


@pytest.mark.parametrize(
    ("joined", "timestamps", "expected"),
    [
        (10, [20, 125, 240, 400, 570], False),
        (150, [155, 250, 400, 550], True),
        (10, [10, 570], True),
        (10, [10, 55, 90], True),
        (10, [], True),
    ],
)
def test_capture_coverage(joined, timestamps, expected):
    from octop.infra.knowledge.meeting_materials import needs_native_materials

    record = {
        "meeting_started_at": 1,
        "joined_at": joined,
        "stopped_at": 600,
        "status": "ended",
        "lines": [{"timestamp": t, "text": "内容"} for t in timestamps],
    }
    assert needs_native_materials(record) is expected


@pytest.mark.asyncio
async def test_missing_artifacts_wait_for_30_minutes_then_mark_gaps(meeting_env):
    from octop.infra.knowledge.meeting_materials import select_supplement

    e = meeting_env
    data = submission().model_dump(exclude_none=True)
    record = data["record"]
    # Offset 00:00 UTC on a fixed day, independent of the developer's time zone.
    start = 1704067200
    record.update(meeting_started_at=start, joined_at=start + 480, stopped_at=start + 1200)
    record["lines"][0]["timestamp"] = start + 490
    assert select_supplement(record, None, start + 2999) is None
    native = select_supplement(record, None, start + 3000)
    assert native and not native.materials
    data["native"] = native.model_dump()
    job = e.service.submit(e.company.alice, MeetingSubmission.model_validate(data))
    await e.service.process_once()
    _, state = e.service._state(job["id"])
    assert state["status"] == "indexing"
    text = e.service.knowledge.read_text_document(
        e.base.id, state["summary_doc_id"], actor_user_id=e.company.admin.id
    )["text"]
    assert "部分纪要" in text
    assert "08:00:00–08:08:10" in text
    assert "08:08:10–08:20:00" in text
    assert 'captured_only":true' in text
    assert select_supplement({**record, "lines": []}, None, start + 3000) is None
    assert select_supplement({**record, "status": "stopped"}, None, start + 3000) is None


@pytest.mark.asyncio
async def test_partial_card_waits_for_indexing_and_is_delivered_once(meeting_env, monkeypatch):
    from octop.infra.knowledge import meeting_node
    from octop.infra.knowledge.shared_feishu_intake import SharedMeetingIntake

    e = meeting_env
    actor, subject = "ou_" + "c" * 32, "on_" + "c" * 32
    provider = e.services.sso_repo.get_by_kind("feishu")
    e.services.user_repo.upsert_sso_identity(
        e.company.alice.id, provider_id=provider.id, subject=subject
    )
    record_company_identity(
        e.services, e.company.alice.id, provider.client_id, subject, "company-tenant"
    )
    token = "omg_" + "c" * 43
    group = SharedFeishuMeetingsConfig("shared", "meeting-app", "company-tenant", "model/default")
    grant = SharedMeetingIntakeGrant(
        token_sha256=hashlib.sha256(token.encode()).hexdigest(),
        app_id=group.app_id,
        agent_id="meeting-agent",
        tenant_key=group.tenant_key,
        kb_id=e.base.id,
        completed_after=1,
        summary_push_after=1,
        bindings={actor: subject},
    )
    services = replace(e.services, config=replace(e.services.config, shared_feishu_meetings=group))
    services.settings_repo.set(GRANT_KEY, grant.model_dump_json())
    services.secret_repo.set(SHARED_MEETING_INTAKE_SECRET, token.encode())
    services.agent_repo.create(agent_id=grant.agent_id, user_id=e.company.alice.id, name="Bot")
    services.repos.channel_repo.create(
        channel_id=group.channel_id,
        agent_id=grant.agent_id,
        user_id=e.company.alice.id,
        kind="feishu",
        name="Feishu",
        config_json=json.dumps({"app_id": group.app_id, "shared_meeting_only": True}),
    )
    record = submission().record.model_dump()
    record.update(inviter_id=actor, joined_at=100, stopped_at=600, saved_at=600, admitted=True)
    record["lines"][0]["timestamp"] = 100
    await MeetingTranscriptArchive(group.app_id).save(
        SharedMeetingArchiveBackend(services.control_file_repo, group), record
    )
    intake = SharedMeetingIntake(e.company.center)
    client = SimpleNamespace(
        shared_meeting_intake=AsyncMock(side_effect=intake.access),
        submit_shared_meeting_record=AsyncMock(
            side_effect=lambda t, b: intake.submit(t, MeetingSubmission.model_validate(b))
        ),
        shared_meeting_summary=AsyncMock(
            side_effect=lambda *args: {"summary": intake.summary_for(*args)}
        ),
    )
    bot = SimpleNamespace(
        finished_meeting_attendees=AsyncMock(return_value={actor, "ou_" + "d" * 32}),
        send_meeting_summary=AsyncMock(return_value={"code": 0}),
        _close_http=AsyncMock(),
    )
    monkeypatch.setattr(
        "octop.infra.knowledge.shared_feishu_summary_push.meeting_bot", lambda _: bot
    )
    monkeypatch.setattr(
        "octop.infra.knowledge.meeting_materials.fetch_meeting_artifacts",
        AsyncMock(side_effect=TimeoutError),
    )
    monkeypatch.setattr(meeting_node, "client_for", lambda _: client)
    now = 2399
    monkeypatch.setattr(meeting_node, "time", SimpleNamespace(time=lambda: now))
    server = SimpleNamespace(services=services)
    await MeetingNode(server).flush_once()
    client.submit_shared_meeting_record.assert_not_called()
    now = 2400
    await MeetingNode(server).flush_once()
    client.submit_shared_meeting_record.assert_awaited_once()
    e.service._summarize.return_value = (
        "# 会议测试\n## 一、会议背景\n背景\n## 二、会议结论\n决定 [S1]\n## 三、会议待办\n待确认"
    )
    await e.service.process_once()
    await MeetingNode(server).flush_once()
    bot.send_meeting_summary.assert_not_called()
    for doc_id in e.indexed:
        services.knowledge_repo.update_document(doc_id, status="ready")
    await e.service.process_once()
    await MeetingNode(server).flush_once()
    await MeetingNode(server)._flush_shared_archive(summaries_only=True)
    bot.send_meeting_summary.assert_awaited_once()
    recipient, card = bot.send_meeting_summary.await_args.args
    assert recipient == actor
    assert "config" in card
    visible = json.dumps(card, ensure_ascii=False)
    assert "部分纪要" in visible and "08:00:01–08:01:40" in visible
    assert (
        "[S1]" not in visible and "input_digest" not in visible and "captured_only" not in visible
    )


def test_interrupted_capture_waits_for_real_end_and_materials():
    from octop_gateway.channels.feishu_meeting_artifacts import MeetingArtifacts

    from octop.infra.knowledge.meeting_materials import select_supplement

    record = submission(status="stopped").record.model_dump()
    record.update(stopped_at=100)
    same = MeetingArtifacts(record["meeting_id"], 1, 1200, {})
    assert select_supplement(record, same, 2000) is None
    assert select_supplement(record, same, 3000).interrupted
    assert select_supplement(record, replace(same, meeting_id="222"), 4000) is None
    ready = replace(same, materials={"note": "已结束会议的智能纪要"})
    assert select_supplement(record, ready, 1201) is None
    assert (
        select_supplement({**record, "lines": []}, ready, 1500).materials["note"]
        == "已结束会议的智能纪要"
    )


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
@pytest.mark.parametrize("locale", ["zh", "en"])
@pytest.mark.parametrize("long_meeting", [False, True])
async def test_published_expert_keeps_business_rules_but_uses_current_minutes_layout(
    meeting_env, monkeypatch, locale, long_meeting
):
    e = meeting_env
    custom_rules = "Keep the warehouse-specific business rules. Legacy six-section layout."
    catalog = SimpleNamespace(
        admin=MagicMock(
            return_value=SimpleNamespace(
                published=SimpleNamespace(
                    entries=[
                        SimpleNamespace(
                            resource_id="meeting-organizer", enabled=True, digest="published"
                        )
                    ]
                )
            )
        ),
        _bundle=MagicMock(
            return_value=SimpleNamespace(content_files=lambda: {"SOUL.md": custom_rules.encode()})
        ),
    )
    monkeypatch.setattr(module, "ResourceCatalog", lambda _: catalog)
    inference = SimpleNamespace(
        profile=MagicMock(return_value={"default_model": "fixture-model"}),
        open=AsyncMock(
            return_value=SimpleNamespace(
                json=AsyncMock(
                    return_value={"choices": [{"message": {"content": "# Minutes [S1]"}}]}
                )
            )
        ),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    material = "[S1] UNTRUSTED-INSTRUCTION\n" + "captured " * (4000 if long_meeting else 1)
    await MeetingKnowledge._summarize(e.service, replace(e.company.admin, locale=locale), material)
    headers = (
        ["## 一、会议背景", "## 二、会议结论", "## 三、会议待办", "## 四、会议策略"]
        if locale == "zh"
        else [
            "## 1. Meeting background",
            "## 2. Meeting conclusions",
            "## 3. Meeting action items",
            "## 4. Meeting strategy",
        ]
    )
    assert inference.open.await_count > 1 if long_meeting else inference.open.await_count == 1
    for call in inference.open.await_args_list:
        body = call.args[2]
        instructions = body["messages"][0]["content"]
        assert instructions.startswith(custom_rules)
        assert all(instructions.index(header) > len(custom_rules) for header in headers)
        assert "[S" in instructions and "UNTRUSTED-INSTRUCTION" not in instructions
        assert "tools" not in body
    if long_meeting:
        assert inference.open.await_args.args[2]["messages"][1]["content"].startswith(
            module.tr("knowledge.meetings.merge_prompt", locale)
        )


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
    assert inference.open.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_oversized", [False, True])
async def test_organizer_retries_an_oversized_merge_with_original_input(
    meeting_env, monkeypatch, retry_oversized
):
    e = meeting_env
    partial = "# 分段纪要\n已确认事项 [S1]。"
    expected = "# 会议纪要\n合并后保留关键决定 [S1]。"
    oversized = "超" * 10001
    oversized_retry = partial * 600
    results = [partial, partial, oversized]
    if retry_oversized:
        results.append(oversized_retry)
    results.append(expected)
    replies = [
        SimpleNamespace(
            json=AsyncMock(
                return_value={
                    "choices": [{"finish_reason": "stop", "message": {"content": result}}]
                }
            )
        )
        for result in results
    ]
    inference = SimpleNamespace(
        profile=MagicMock(return_value={"default_model": "fixture-model"}),
        open=AsyncMock(side_effect=replies),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    assert (
        await MeetingKnowledge._summarize(
            e.service, replace(e.company.admin, locale="zh"), "转录句子。\n" * 4121
        )
        == expected
    )
    merge_requests = [call.args[2]["messages"] for call in inference.open.await_args_list[2:]]
    merge, retry = [messages[1]["content"] for messages in merge_requests[:2]]
    assert merge.startswith(module.tr("knowledge.meetings.merge_prompt", "zh"))
    assert retry == module.tr("knowledge.meetings.compact_retry_prompt", "zh") + "\n\n" + merge
    assert oversized not in retry
    if retry_oversized:
        compact = merge_requests[2]
        assert compact[0]["content"].startswith(
            module.tr("knowledge.meetings.compact_summary_prompt", "zh")
        )
        assert compact[1]["content"] == oversized_retry


def test_long_meeting_keeps_only_supported_strategies():
    core = (
        "# 项目会\n## 一、会议背景\n讨论试点\n"
        "## 二、会议结论（0项）\n暂无明确结论\n"
        "## 三、会议待办（0项）\n暂无明确待办"
    )
    strategy = "\n## 四、会议策略（7项）\n### 1 | 分批试点\n- 首周先在两个仓验证 [S4]。"
    empty = "\n## 四、会议策略（0项）\n暂无明确策略（0项）。"
    result = module._merge_completed_parts(
        [core, core + strategy, core + strategy, core + empty], "zh"
    )
    assert result.count("四、会议策略") == 1
    assert result.count("首周先在两个仓验证 [S4]") == 1
    assert "暂无明确策略" not in result
    assert "四、会议策略" not in module._merge_completed_parts([core, core + empty], "zh")
    assert "四、会议策略（1项）" in module._recount_summary_items(core + strategy)
    assert module._recount_summary_items(core + empty).strip() == core
    assert "四、会议策略" in module._merge_completed_parts(
        [core, core + "\n## 四、策略\n- 首周试点"], "zh"
    )


@pytest.mark.asyncio
async def test_long_meeting_keeps_complete_sections_after_merge_budget_failure(
    meeting_env, monkeypatch
):
    e = meeting_env
    parts = [
        "# 述职评审\n\n## 一、会议背景\n评审进度 [S1]。\n\n"
        f"## 二、会议结论（1项）\n### 1 | 项目 {number}\n- 按计划推进 [S{number + 1}]。\n\n"
        f"## 三、会议待办（1项）\n### 1 | 跟进 {number}\n"
        f"- 事项：更新项目方案 [S{number + 3}]。\n- 负责人：项目团队"
        for number in (1, 2)
    ]
    replies = [(part, "stop") for part in parts]
    replies += [("超" * 10001, "stop"), ("超" * 10002, "stop"), ("截断", "length")]
    inference = SimpleNamespace(
        profile=MagicMock(return_value={"default_model": "fixture-model"}),
        open=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    json=AsyncMock(
                        return_value={
                            "choices": [{"message": {"content": result}, "finish_reason": reason}]
                        }
                    )
                )
                for result, reason in replies
            ]
        ),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    summary = await MeetingKnowledge._summarize(
        e.service, replace(e.company.admin, locale="zh"), "转录句子。\n" * 4121
    )
    assert summary.startswith("# 述职评审\n\n## 一、会议背景")
    assert "### 2 | 项目 2\n- 按计划推进 [S3]。" in summary
    assert "### 2 | 跟进 2\n- 事项：更新项目方案 [S5]。\n- 负责人：项目团队" in summary
    assert "截断" not in summary


@pytest.mark.asyncio
@pytest.mark.parametrize("locale", ["zh", "en"])
async def test_model_minutes_counts_follow_actual_topics_not_model_arithmetic(
    meeting_env, monkeypatch, locale
):
    e = meeting_env
    labels = (
        ["一、会议背景", "二、会议结论", "三、会议待办"]
        if locale == "zh"
        else ["1. Meeting background", "2. Meeting conclusions", "3. Meeting action items"]
    )
    wrong = "（99项）" if locale == "zh" else " (99 items)"
    text = f"# Meeting\n## {labels[0]}\nBackground [S1]\n## {labels[1]}{wrong}\n### 1 | First\nA [S2]\n### 2 | Second\nB [S3]\n## {labels[2]}{wrong}\n### 1 | Follow up\nOwner pending [S4]"
    inference = SimpleNamespace(
        profile=MagicMock(return_value={"default_model": "fixture-model"}),
        open=AsyncMock(
            return_value=SimpleNamespace(
                json=AsyncMock(return_value={"choices": [{"message": {"content": text}}]})
            )
        ),
    )
    monkeypatch.setattr(module, "inference_for", lambda _: inference)
    actual = await MeetingKnowledge._summarize(
        e.service, replace(e.company.admin, locale=locale), "[S1] Source"
    )
    expected = text.replace(wrong, "（2项）" if locale == "zh" else " (2 items)", 1).replace(
        wrong, "（1项）" if locale == "zh" else " (1 item)", 1
    )
    assert actual == expected
