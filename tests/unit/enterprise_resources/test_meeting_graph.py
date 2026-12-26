"""Visible notes form a graph without inventing semantic or people relations."""

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from octop.api.deps import current_user, get_server
from octop.api.routers import meeting_knowledge as api
from octop.infra.errors import OctopError
from octop.infra.knowledge.meeting_graph import GraphDocument, build_note_graph
from octop.infra.knowledge.meeting_vault import MeetingVault
from octop.infra.knowledge.meetings import MeetingConfig, MeetingKnowledge
from octop.infra.mobile_access.access import authorize_device_path


def build(*documents):
    return build_note_graph(documents, kb_id="kb", name="Department")


def test_explicit_links_tags_and_meeting_pairs_are_connected():
    value = build(
        GraphDocument(
            id="one",
            path="A.md",
            text="---\ntags: [质量]\noctop_meeting: '123'\n---\n# A\n[[B#章节|另一个名字]] #项目/一期",
        ),
        GraphDocument(
            id="two", path="B.md", text="---\ntags:\n  - 质量\noctop_meeting: '123'\n---\n# B\n原文"
        ),
    )
    assert value.note_count == 2
    assert any(
        e.kind == "link" and {e.source, e.target} == {"note:one", "note:two"} for e in value.edges
    )
    assert {n.label for n in value.nodes if n.kind == "tag"} == {"#质量", "#项目/一期"}
    assert any(e.kind == "meeting" for e in value.edges)
    assert "原文" not in value.model_dump_json()


def test_code_examples_external_urls_and_self_links_do_not_make_note_connections():
    value = build(
        GraphDocument(
            id="one",
            path="A.md",
            text="# A\n`[[inline]]`\n```\n[[code]] #example\n```\n[外部](https://example.com) [[A]]",
        )
    )
    assert len(value.nodes) == 1 and not value.edges


def test_unknown_or_ambiguous_names_remain_unresolved_without_reading_private_notes():
    value = build(
        GraphDocument(id="a", path="A.md", text="# A\n[[Private]] [[Twin]]"),
        GraphDocument(id="b", path="one.md", text="# Twin"),
        GraphDocument(id="c", path="two.md", text="# Twin"),
    )
    unresolved = [n for n in value.nodes if n.kind == "unresolved"]
    assert {n.label for n in unresolved} == {"Private", "Twin"}
    assert all(n.document_id is None for n in unresolved)


def test_relative_links_resolve_inside_the_supplied_collection_and_duplicates_are_stable():
    a = GraphDocument(id="a", path="folder/A.md", text="# A\n[[./B]] [[./B]] [B](B.md)")
    b = GraphDocument(id="b", path="folder/B.md", text="# B")
    first, second = build(a, b), build(b, a)
    assert len(first.edges) == 1 and first.model_dump() == second.model_dump()


@pytest.fixture
def note_env(company, monkeypatch):
    service = MeetingKnowledge(company.center)
    company.center._meeting_knowledge = service
    base = company.center.services.knowledge_repo.create_base(
        owner_user_id=company.admin.id, name="Department"
    )
    service.save_config(
        company.admin,
        MeetingConfig(enabled=True, kb_id=base.id, user_ids=[company.alice.id]),
        service.config()[0],
    )
    monkeypatch.setattr("octop.infra.knowledge.service.assert_knowledge_usable", lambda *_: None)

    def create(name, text):
        return service.knowledge.create_text_document(
            base.id, actor_user_id=company.admin.id, name=name, format="md", content=text
        )

    return company, service, base, create


def test_note_edits_additions_and_deletions_update_the_graph_without_an_index_job(note_env):
    company, service, base, create = note_env
    first = create("A.md", "# A\n[[B]] #old")
    second = create("B.md", "# B")
    vault = MeetingVault(company.center)
    before = vault.graph(company.alice)
    service.knowledge.update_text_document(
        base.id, first.id, actor_user_id=company.admin.id, content="# A\n[[B]] #new"
    )
    changed = vault.graph(company.alice)
    assert changed["revision"] != before["revision"]
    assert "#new" in {n["label"] for n in changed["nodes"]}
    assert "#old" not in {n["label"] for n in changed["nodes"]}
    company.center.services.knowledge_repo.delete_document(second.id)
    removed = vault.graph(company.alice)
    assert removed["note_count"] == 1
    assert all(n["document_id"] != second.id for n in removed["nodes"])
    assert any(n["label"] == "B" and n["kind"] == "unresolved" for n in removed["nodes"])


@pytest.mark.asyncio
async def test_graph_api_is_member_scoped_and_never_returns_note_bodies(note_env):
    company, service, _, create = note_env
    create("A.md", "# A\n正文的内部细节不进入图响应")
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.dependency_overrides[get_server] = lambda: company.center
    app.dependency_overrides[current_user] = lambda: company.alice

    @app.exception_handler(OctopError)
    async def error(_, exc):
        return JSONResponse(status_code=exc.status, content={"code": exc.code.value})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/enterprise/meeting-knowledge/graph")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["note_count"] == 1 and "正文的内部细节" not in response.text
        etag, config = service.config()
        service.save_config(
            company.admin, config.model_copy(update={"user_ids": [company.bob.id]}), etag
        )
        assert (await client.get("/api/enterprise/meeting-knowledge/graph")).status_code == 403


def test_enterprise_graph_grants_are_read_only():
    from types import SimpleNamespace

    session = SimpleNamespace(scopes=["enterprise"])
    authorize_device_path(session, "/api/enterprise/meeting-knowledge/graph", "GET")
    with pytest.raises(OctopError):
        authorize_device_path(session, "/api/enterprise/meeting-knowledge/graph", "POST")
