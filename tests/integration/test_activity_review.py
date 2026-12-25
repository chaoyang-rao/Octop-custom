"""Third-batch behavior through the local HTTP app, without live providers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, HumanMessage

from octop.infra.agents.versions import begin_capture
from octop.infra.db.repos import activity
from octop.infra.knowledge import retrieve
from octop.infra.knowledge.index import KnowledgeIndex
from tests.support.auth import create_user


async def setup_thread(env):
    c, s, auth, aid = env
    tid = (await c.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
    row = s.services.repos.thread_repo.get(tid)
    return row.user_id, tid, f"/api/agents/{aid}/threads/{tid}", s.services.repos.activity_repo


async def test_interrupted_turn_persists_and_is_owner_scoped(env_with_agent, monkeypatch):
    c, s, auth, aid = env_with_agent
    uid, tid, path, repo = await setup_thread(env_with_agent)
    run = repo.begin(uid, aid, tid, "sensitive question")
    assert run and not repo.begin(uid + 100, aid, tid, "other")
    repo.retry(run, 5)
    view = (await c.get(path + "/activity", headers=auth)).json()
    assert view["outcome"] == "retrying" and view["retry_count"] == 1
    monkeypatch.setattr(activity, "_PROCESS", "new-server")
    view = (await c.get(path + "/activity", headers=auth)).json()
    assert view["outcome"] == "interrupted" and view["actions"] == ["continue"]
    pending = await c.get("/api/activity/pending", headers=auth)
    assert pending.json()[0]["thread_id"] == tid and "sensitive" not in pending.text
    other = await create_user(c, auth, username="other")
    assert (await c.get(path + "/activity", headers=other)).status_code in {403, 404}
    assert (await c.get("/api/activity/pending", headers=other)).json() == []
    assert repo.claim(run, uid, 0) and not repo.claim(run, uid, 0)


async def test_member_results_and_summary_can_be_recovered_separately(env_with_agent, monkeypatch):
    c, s, auth, aid = env_with_agent
    uid, tid, path, repo = await setup_thread(env_with_agent)
    run = repo.begin(uid, aid, tid, "compare")
    repo.report(run, uid, tid, "job1", aid, "find", "saved answer", "done", tid)
    repo.report(run, uid, tid, "job2", aid, "check", "", "failed", tid)
    repo.phase(run, "summary_failed")
    agents = s.app_runtime.agent_registry
    monkeypatch.setattr(agents.teams, "visible_member_ids", lambda key: [aid])
    model = SimpleNamespace(
        ainvoke=AsyncMock(
            side_effect=[AIMessage(content="recovered"), AIMessage(content="summary")]
        )
    )
    fake = SimpleNamespace(
        config=SimpleNamespace(pick_default_model_ref=lambda: "provider/model"),
        graph=SimpleNamespace(
            aget_state=AsyncMock(
                return_value=SimpleNamespace(values={"messages": [HumanMessage(content="q")]})
            )
        ),
        model_factory=SimpleNamespace(get=lambda ref: model),
    )
    monkeypatch.setattr(agents, "get_agent", lambda key: fake)
    monkeypatch.setattr(agents, "model_ref_allowed_for_user", lambda uid, ref: True)

    async def invoke(action, job=""):
        view = (await c.get(path + "/activity", headers=auth)).json()
        return await c.post(
            path + "/recover",
            headers=auth,
            json={"run_id": run, "revision": view["revision"], "action": action, "job_id": job},
        )

    assert (await invoke("member", "job1")).status_code == 409
    assert model.ainvoke.await_count == 0
    r = await invoke("member", "job2")
    assert r.status_code == 200, r.text
    assert repo.latest(uid, tid)["reports"][0]["result"] == "saved answer"
    r = await invoke("summary")
    assert r.status_code == 200, r.text
    assert "saved answer" in str(model.ainvoke.call_args) and "recovered" in str(
        model.ainvoke.call_args
    )
    assert (await invoke("summary")).status_code == 409
    assert model.ainvoke.await_count == 2
    assert repo.latest(uid, tid)["outcome"] == "done"


async def test_document_restore_roundtrip_and_conflict(env_with_agent):
    c, s, auth, aid = env_with_agent
    uid, tid, path, repo = await setup_thread(env_with_agent)
    ws = s.app_runtime.agent_registry.get_agent(aid).workspace
    run = repo.begin(uid, aid, tid, "write")
    data = b"PK\x03\x04\x00\xffexcel"
    await ws.aupload_bytes("sales.xlsx", data)
    call = {"name": "write_file", "args": {"file_path": "sales.xlsx"}}
    snapshot = begin_capture(repo, ws, aid, uid, tid, run, call)
    assert snapshot
    assert repo.versions(uid, aid, tid)[0]["action"] == "pending"
    await ws.aupload_bytes("sales.xlsx", b"new")
    snapshot.finish()
    items = (await c.get(path + "/versions", headers=auth)).json()
    assert len(items) == 1 and items[0]["action"] == "modified"
    url = path + "/versions/" + items[0]["version_id"]
    assert (await c.get(url, headers=auth)).content == data
    assert not repo.version(uid + 1, aid, tid, items[0]["version_id"])
    assert (await c.post(url + "/restore", headers=auth)).status_code == 204
    assert await ws.adownload_bytes("sales.xlsx") == data
    assert repo.versions(uid, aid, tid)[0]["action"] == "restored"
    await ws.aupload_bytes("sales.xlsx", b"manual")
    assert (await c.post(url + "/restore", headers=auth)).status_code == 409
    assert await ws.adownload_bytes("sales.xlsx") == b"manual"


async def test_usage_sources_and_duplicate_signal(env_with_agent):
    c, s, auth, aid = env_with_agent
    uid, tid, path, repo = await setup_thread(env_with_agent)
    run = repo.begin(uid, aid, tid, "private")
    repo.retry(run, 2)
    repo.finish(run, "partial", 4, 2, 1, {"input_tokens": 8, "output_tokens": 3})
    for source in ("team", "memory_extract", "chat"):
        s.services.usage_repo.record(
            agent_id=aid,
            user_id=uid,
            thread_id=tid,
            model="m",
            source=source,
            input_tokens=8,
            output_tokens=3,
        )
    r = await c.get("/api/usage/analysis?window=all", headers=auth)
    assert r.status_code == 200, r.text
    result = r.json()
    assert sum(item["total_tokens"] for item in result["usage"]) == 33
    assert result["signals"][0]["duplicate_calls"] == 2
    assert "private" not in r.text


async def test_retrieval_hit_test_respects_scope_and_matches_question(env, monkeypatch):
    c, s, auth = env
    user = s.services.user_repo.get_by_username("admin")
    kb = s.services.knowledge_repo
    base = kb.create_base(owner_user_id=user.id, name="quality")
    doc = kb.create_document(
        kb_id=base.id, filename="rules.md", content_type="text/plain", byte_size=1, status="ready"
    )
    index = KnowledgeIndex(base.id)
    index.replace_doc_chunks(
        doc.id,
        ["generic", "model", "DEF-231 后摄洗斑"],
        [[1.0, 0.0], [0.0, 1.0], [0.0, 1.0]],
        metadata=[{}, {"semantic_group": 1}, {"semantic_group": 1, "gap": "\n"}],
    )
    monkeypatch.setattr(retrieve, "assert_knowledge_usable", lambda *a: None)
    monkeypatch.setattr(retrieve, "embed_knowledge_texts", lambda *a, **kw: [[1.0, 0.0]])
    path = f"/api/knowledge-bases/{base.id}/hit-test"
    body = {"query": "DEF-231", "k": 1}
    r = await c.post(path, json=body, headers=auth)
    assert r.status_code == 200, r.text
    first = r.json()[0]
    assert first["matched"] == "DEF-231 后摄洗斑" and first["passage"].startswith("model")
    context = await retrieve.retrieve_context(
        s.services,
        user_id=user.id,
        is_admin=True,
        query="DEF-231",
        k=1,
        knowledge_base_ids=[base.id],
    )
    assert first["passage"] in context
    other = await create_user(c, auth, username="outside")
    assert (await c.post(path, json=body, headers=other)).status_code in {403, 404}


async def test_deleted_file_and_shell_document_capture(env_with_agent):
    c, s, auth, aid = env_with_agent
    uid, tid, path, repo = await setup_thread(env_with_agent)
    ws = s.app_runtime.agent_registry.get_agent(aid).workspace
    await ws.aupload_bytes("archive.docx", b"original")
    before = begin_capture(repo, ws, aid, uid, tid, "r1", {"name": "execute", "args": {}})
    assert before
    await ws.adelete("archive.docx")
    await ws.aupload_bytes("new.xlsx", b"created")
    before.finish()
    changes = {r["path"]: r for r in repo.versions(uid, aid, tid)}
    assert changes["archive.docx"]["action"] == "deleted"
    assert changes["new.xlsx"]["action"] == "created"
    assert not changes["new.xlsx"]["has_before"]
    for target in ("../other.docx", ".octop/auth/password.txt", "sessions/test.db", "USER.md"):
        assert not begin_capture(
            repo, ws, aid, uid, tid, "r1", {"name": "write_file", "args": {"path": target}}
        )
