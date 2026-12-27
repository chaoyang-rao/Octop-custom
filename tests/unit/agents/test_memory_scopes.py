"""Real temporary memory stores: projects share facts, never account identity."""

from __future__ import annotations

import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from langchain_core.messages import HumanMessage
from octop_harness.config import HarnessAgentConfig
from octop_memory import Memory, MemoryService

from octop.infra.agents.memory.scoped_dashboard import ScopedMemoryDashboard
from octop.infra.agents.memory.scopes import MemoryScopePolicy


def source_module(name):
    path = Path(__file__).resolve().parents[3] / "customization/packages/octop_harness" / name
    spec = importlib.util.spec_from_file_location("scoped_memory_test_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path / "octop-home"))
    actors = {
        name: NS(
            agent_id=name, user_id=1, is_shared=False, kind="team" if name == "team" else "expert"
        )
        for name in ("a", "b", "team")
    }
    actors["other"] = NS(agent_id="other", user_id=2, is_shared=False, kind="expert")
    threads = {
        name: NS(
            thread_id=name,
            agent_id=actor,
            user_id=uid,
            project_path=str(tmp_path / project) if project else None,
            project_name=project,
            title=name,
        )
        for name, actor, uid, project in (
            ("a1", "a", 1, "same"),
            ("b1", "b", 1, "same"),
            ("a2", "a", 1, "different"),
            ("a3", "a", 1, None),
            ("room", "team", 1, "same"),
            ("foreign", "other", 2, "same"),
        )
    }
    users = {uid: NS(id=uid, disabled=False) for uid in (1, 2)}
    members = {"a", "b"}
    repos = NS(
        agent_repo=NS(get=actors.get), thread_repo=NS(get=threads.get), user_repo=NS(get=users.get)
    )
    teams = NS(visible_member_ids=lambda _: members, require_primary=lambda _: actors["a"])
    policy = MemoryScopePolicy(repos, teams, NS(database=NS(is_postgresql=False)))
    module = source_module("memory/scoped.py")
    routers = []

    def router(actor):
        cfg = HarnessAgentConfig(name=f"test_{actor}", workspace_dir=str(tmp_path))
        # Keeps the tests usable with the released harness as well as the fork.
        cfg.memory_scope_resolver = lambda context: policy.resolve(actor, context)
        root = Memory(
            namespace=f"legacy_{actor}",
            backend_config={"db_path": str(tmp_path / f"legacy_{actor}.sqlite")},
        )
        service = module.ScopedMemoryService(
            MemoryService(root), config=cfg, workspace_path=tmp_path, llm=None, service_config={}
        )
        routers.append(service)
        return service

    a, b, other = router("a"), router("b"), router("other")

    def bind(router, tid, text="Remember the project baseline is amber", uid=1):
        return router.for_context(
            {"thread_id": tid, "user": str(uid)}, HumanMessage(content=text, id=f"m-{tid}")
        )

    harnesses = {
        "a": NS(memory_for_context=lambda cfg: a.for_context(cfg)),
        "b": NS(memory_for_context=lambda cfg: b.for_context(cfg)),
    }
    registry = NS(get_agent=harnesses.__getitem__)
    dashboard = ScopedMemoryDashboard(registry, repos, teams)
    yield NS(
        a=a,
        b=b,
        other=other,
        bind=bind,
        policy=policy,
        threads=threads,
        users=users,
        members=members,
        dashboard=dashboard,
    )
    for service in routers:
        service.close()
        from octop_harness.memory.store import close_memory_resources

        close_memory_resources(service.memory)


def test_same_project_shares_between_experts_and_group(system):
    s = system
    one = s.bind(s.a, "a1")
    saved = one.save("baseline is amber", evidence="baseline is amber")
    for router, tid in ((s.b, "b1"), (s.a, "room")):
        view = s.bind(router, tid)
        assert view.scope_id == one.scope_id
        assert "amber" in str(view.search("amber"))
    assert "amber" not in str(s.bind(s.a, "a2").search("amber"))
    assert "amber" not in str(s.bind(s.other, "foreign", uid=2).search("amber"))
    listed = s.dashboard.execute("b", "b1", 1, "list")
    assert listed["items"][0]["id"] == saved["atom_id"]
    assert listed["items"][0]["sources"][0]["thread_id"] == "a1"


def test_identity_ignores_forged_project_and_task_worktree(system):
    s = system
    actual = s.policy.resolve("a", {"thread_id": "a1", "user": "1"})
    forged = s.policy.resolve(
        "a",
        {
            "thread_id": "a1",
            "user": "1",
            "octop_project_path": "forged-worktree",
            "octop_project_name": "fake",
        },
    )
    assert actual == forged
    for cfg in (
        {"thread_id": "a1", "user": "2"},
        {"thread_id": "foreign", "user": "1"},
        {"thread_id": "missing", "user": "1"},
        {"thread_id": "a1", "user": True},
    ):
        with pytest.raises(PermissionError):
            s.policy.resolve("a", cfg)
    s.members.remove("b")
    with pytest.raises(PermissionError):
        s.policy.resolve("b", {"thread_id": "room", "user": "1"})
    s.users[1].disabled = True
    with pytest.raises(PermissionError):
        s.policy.resolve("a", {"thread_id": "a1", "user": "1"})


def test_user_preferences_shared_and_session_notes_stay_in_thread(system):
    s = system
    view = s.bind(s.a, "a1", "Always answer in Chinese; temporary note is saffron")
    view.save("Always answer in Chinese", scope="user", evidence="Always answer in Chinese")
    view.save("temporary note is saffron", scope="session", evidence="temporary note is saffron")
    another = s.bind(s.b, "b1")
    assert "Chinese" in str(another.search("Chinese"))
    assert "saffron" not in str(another.search("saffron"))
    assert "saffron" in str(view.search("saffron"))
    assert "Chinese" in str(s.bind(s.a, "a2").search("Chinese"))
    with pytest.raises(ValueError, match="quote evidence"):
        another.save("Assistant speculation becomes fact", evidence="not in the user's message")
    with pytest.raises(ValueError):
        s.bind(s.a, "a3").save("No project", scope="project", evidence="project")


def test_legacy_not_injected_and_cannot_be_written_by_scoped_tools(system):
    s = system
    s.a._root.save("Legacy unclassified memory is cerulean")
    view = s.bind(s.a, "a1")
    assert "cerulean" not in view.recall("cerulean").rendered
    assert "cerulean" not in str(view.search("cerulean"))
    assert "cerulean" in str(view.search("cerulean", scope="legacy"))
    assert "cerulean" in str(s.bind(s.a, "a3").search("cerulean"))
    with pytest.raises(ValueError, match="read-only"):
        view.save("cerulean", scope="legacy", user_action=True)
    shared = {**view.context, "legacy_readable": False}
    with pytest.raises(PermissionError):
        view.owner.open("legacy", shared)


def test_correction_retires_old_atom_and_preserves_journal(system):
    s = system
    view = s.bind(s.a, "a1", "Remember baseline amber; correction baseline vermilion")
    old = view.save("baseline amber", evidence="baseline amber")
    assert "amber" in str(view.search("amber"))
    assert "amber" in view.recall("amber").rendered
    new = view.save("baseline vermilion", evidence="baseline vermilion", replaces=old["atom_id"])
    memory = view.owner.open("project", view.context).memory
    assert memory.get_atom(old["atom_id"]).deprecated_at is not None
    assert memory.get_atom(old["atom_id"]).superseded_by == new["atom_id"]
    assert "amber" not in str(view.search("amber"))
    assert "vermilion" in str(s.bind(s.b, "b1").search("vermilion"))
    journal = s.dashboard.execute(
        "a", "a1", 1, "revisions", scope="project", atom_id=old["atom_id"]
    )
    assert journal["items"]
    assert any("amber" in str(item.get("before")) for item in journal["items"])


def test_background_capture_uses_bound_scope_and_visible_source(system):
    s = system
    first = s.bind(s.a, "a1")
    other = s.bind(s.a, "a2")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(
            pool.map(
                lambda pair: pair[0].capture_turn(
                    user=pair[1],
                    session_id=pair[0].source["thread_id"],
                    thread_id=pair[0].source["thread_id"],
                    user_id="1",
                ),
                [(first, "Project one keyword magenta"), (other, "Project two keyword turquoise")],
            )
        )
    assert "turquoise" not in str(first.search("turquoise"))
    assert "magenta" not in str(other.search("magenta"))
    first_memory = first.owner.open("project", first.context).memory
    assert first_memory.list_raw()[0].thread_id == "a1"
    # The namespace snapshot survives reassignment before the worker executes.
    s.threads["a1"].project_path = s.threads["a2"].project_path
    first.capture_turn(
        user="Old project additional keyword citron", session_id="a1", thread_id="a1", user_id="1"
    )
    assert "citron" not in str(s.bind(s.a, "a1").search("citron"))


def test_scoped_snapshot_replay_never_resurrects_another_project():
    module = source_module("middleware/memory_recall.py")
    message = module.stamp_recall_snapshot(
        HumanMessage(content="question", id="u"), "secret old project", scope_id="project-one"
    )
    assert "secret" in module.replay_recall_snapshots([message], scope_id="project-one")[0].content
    assert (
        module.replay_recall_snapshots([message], scope_id="project-two")[0].content == "question"
    )
    assert "secret" in message.additional_kwargs[module.RECALL_SNAPSHOT_KEY]["suffix"]
    latest = module.stamp_recall_snapshot(
        HumanMessage(content="corrected question", id="u2"),
        "new confirmed fact",
        scope_id="project-one",
    )
    replayed = module.replay_recall_snapshots([message, latest], scope_id="project-one")
    assert replayed[0].content == "question"
    assert "new confirmed fact" in replayed[1].content
    from langchain_core.messages.utils import count_tokens_approximately

    assert module.count_tokens_with_recall([message, latest]) == count_tokens_approximately(
        replayed
    )


def test_dashboard_forbids_other_users_and_retires_without_deleting(system):
    s = system
    from octop.infra.errors import OctopError

    with pytest.raises(OctopError) as error:
        s.dashboard.execute("a", "a1", 2, "list")
    assert error.value.status == 403
    result = s.dashboard.execute(
        "a", "a1", 1, "save", content="User confirmed project specification"
    )
    s.dashboard.execute("a", "a1", 1, "deprecate", atom_id=result["atom_id"])
    assert s.dashboard.execute("b", "b1", 1, "list")["items"] == []
    assert len(s.dashboard.execute("b", "b1", 1, "list", include_deprecated=True)["items"]) == 1


def test_http_scope_authorization_validation_and_documented_schema(system):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from octop.api.deps import current_user, get_server
    from octop.api.routers.memory_scopes import router
    from octop.infra.errors import OctopError

    s = system
    app = FastAPI()
    app.include_router(router, prefix="/api")
    user = NS(id=1, is_admin=True)
    registry = NS(scoped_memory_operation=s.dashboard.execute)
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[get_server] = lambda: NS(app_runtime=NS(agent_registry=registry))

    @app.exception_handler(OctopError)
    async def handle(_, error):
        return JSONResponse(error.to_envelope(), status_code=error.status)

    with TestClient(app) as client:
        base = "/api/agents/a/threads/a1/memory"
        token = client.get(base).json()["scope_token"]
        created = client.post(
            base,
            json={
                "scope": "project",
                "content": "Confirmed project standard",
                "expected_scope_token": token,
            },
        )
        assert created.status_code == 200, created.text
        assert client.get("/api/agents/b/threads/b1/memory").json()["total"] == 1
        assert client.get("/api/agents/a/threads/a2/memory").json()["total"] == 0
        assert (
            client.post(base, json={"scope": "project", "content": "x" * 4001}).status_code == 422
        )
        assert client.get(base, params={"scope": "forged-namespace"}).status_code == 422
        assert client.get("/api/agents/a/threads/foreign/memory").status_code == 403
        assert (
            client.post(
                base,
                json={
                    "scope": "project",
                    "content": "Wrong project must not receive this fact",
                    "expected_scope_token": "previous-project",
                },
            ).status_code
            == 409
        )
        user.id = 2
        assert client.get(base).status_code == 403
        schema = app.openapi()
        route = schema["paths"]["/api/agents/{agent_id}/threads/{thread_id}/memory"]["get"]
        assert route["summary"]
        assert route["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith(
            "ScopedMemories"
        )


def test_task_project_inheritance_preserves_user_choice_and_account_boundary(system):
    from unittest.mock import Mock

    from octop.infra.agents.threads.project_runtime import inherit_task_project

    s = system
    repo = NS(get=s.threads.get, set_project=Mock())
    inherit_task_project(repo, source_id="a1", target_id="b1", user_id=1, agent_id="b")
    repo.set_project.assert_not_called()  # Already bound: preserve user's choice.
    s.threads["b1"].project_path = None
    inherit_task_project(repo, source_id="a1", target_id="b1", user_id=1, agent_id="b")
    assert repo.set_project.call_args.kwargs["project_path"] == s.threads["a1"].project_path
    repo.set_project.reset_mock()
    inherit_task_project(repo, source_id="foreign", target_id="b1", user_id=1, agent_id="b")
    repo.set_project.assert_not_called()


def test_feishu_group_colleague_uses_group_and_team_scopes_without_owner_private_memory(system):
    import json

    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from octop.api.deps import current_user, get_server
    from octop.api.routers.memory_scopes import router
    from octop.infra.errors import OctopError

    s = system
    channels = {
        "ch-feishu": NS(
            channel_id="ch-feishu",
            kind="feishu",
            enabled=1,
            config_json=json.dumps({"app_id": "cli_x", "group_colleague_mode": True}),
        ),
        "ch-personal": NS(
            channel_id="ch-personal",
            kind="feishu",
            enabled=1,
            config_json=json.dumps({"app_id": "cli_y", "group_colleague_mode": False}),
        ),
    }
    sessions = {
        "a:feishu:oc_group_1:group": NS(
            session_key="a:feishu:oc_group_1:group",
            channel_type="feishu",
            channel_id="ch-feishu",
            channel_chat_type="group",
            channel_subject_id="oc_group_1",
            channel_metadata={"chat_id": "oc_group_1", "chat_type": "group"},
        ),
        "a:feishu:omt_topic_1:group": NS(
            session_key="a:feishu:omt_topic_1:group",
            channel_type="feishu",
            channel_id="ch-feishu",
            channel_chat_type="group",
            channel_subject_id="omt_topic_1",
            channel_metadata={"chat_id": "oc_group_1", "chat_type": "group"},
        ),
        "a:feishu:oc_group_2:group": NS(
            session_key="a:feishu:oc_group_2:group",
            channel_type="feishu",
            channel_id="ch-feishu",
            channel_chat_type="group",
            channel_subject_id="oc_group_2",
            channel_metadata={"chat_id": "oc_group_2", "chat_type": "group"},
        ),
        "team:feishu:oc_group_team:group": NS(
            session_key="team:feishu:oc_group_team:group",
            channel_type="feishu",
            channel_id="ch-feishu",
            channel_chat_type="group",
            channel_subject_id="oc_group_team",
            channel_metadata={"chat_id": "oc_group_team", "chat_type": "group"},
        ),
        "a:feishu:oc_personal:group": NS(
            session_key="a:feishu:oc_personal:group",
            channel_type="feishu",
            channel_id="ch-personal",
            channel_chat_type="group",
            channel_subject_id="oc_personal",
            channel_metadata={"chat_id": "oc_personal", "chat_type": "group"},
        ),
    }
    s.policy._repos.session_repo = NS(get=sessions.get)
    s.policy._repos.channel_repo = NS(get=channels.get)

    for tid, agent_id, skey in (
        ("g1", "a", "a:feishu:oc_group_1:group"),
        ("g1_topic", "a", "a:feishu:omt_topic_1:group"),
        ("g2", "a", "a:feishu:oc_group_2:group"),
        ("g_team", "team", "team:feishu:oc_group_team:group"),
        ("g_personal", "a", "a:feishu:oc_personal:group"),
    ):
        s.threads[tid] = NS(
            thread_id=tid,
            agent_id=agent_id,
            user_id=1,
            session_key=skey,
            project_path=None,
            project_name=None,
            title=tid,
        )

    # Seed owner's private user and legacy memories.
    s.a._root.save("Owner legacy private secret cobalt")
    owner_private = s.bind(s.a, "a3", "Remember owner personal secret obsidian")
    owner_private.save(
        "owner personal secret obsidian",
        scope="user",
        evidence="owner personal secret obsidian",
    )

    g1_ctx = s.policy.resolve("a", {"thread_id": "g1", "user": "1"})
    assert g1_ctx["default_scope"] == "group"
    assert g1_ctx["recall_scopes"] == ["session", "group", "team"]
    assert g1_ctx["legacy_readable"] is False
    assert "user" not in g1_ctx["scopes"]
    assert g1_ctx["source"]["group_chat_id"] == "oc_group_1"

    # Personal non-colleague Feishu group keeps original personal expert/user scopes.
    personal_ctx = s.policy.resolve("a", {"thread_id": "g_personal", "user": "1"})
    assert personal_ctx["default_scope"] == "expert"
    assert "user" in personal_ctx["scopes"]

    # Group 1 default write stays isolated from Group 2, shared with Group 1 topic thread,
    # and never recalls owner's private user or legacy memories.
    g1_view = s.bind(s.a, "g1", "Group one sprint goal is emerald; team rule is release on Friday")
    g1_view.save("sprint goal is emerald", evidence="sprint goal is emerald")
    g1_view.save(
        "team rule is release on Friday",
        scope="team",
        evidence="team rule is release on Friday",
    )

    g1_topic_view = s.bind(s.a, "g1_topic")
    g2_view = s.bind(s.a, "g2")
    assert g1_topic_view.scope_id == g1_view.scope_id
    assert g2_view.scope_id != g1_view.scope_id
    assert "emerald" in str(g1_topic_view.search("emerald"))
    assert "emerald" not in str(g2_view.search("emerald"))
    assert "release on Friday" in str(g2_view.search("Friday"))
    assert "release on Friday" in g2_view.recall("Friday").rendered
    assert "obsidian" not in str(g1_view.search("obsidian"))
    assert "obsidian" not in g1_view.recall("obsidian").rendered
    assert "cobalt" not in g1_view.recall("cobalt").rendered
    with pytest.raises(PermissionError):
        g1_view.owner.open("legacy", g1_view.context)

    # Team host and its members share the same group and team namespaces in a group room.
    team_member_a = s.policy.resolve("a", {"thread_id": "g_team", "user": "1"})
    team_member_b = s.policy.resolve("b", {"thread_id": "g_team", "user": "1"})
    assert team_member_a["scopes"]["group"] == team_member_b["scopes"]["group"]
    assert team_member_a["scopes"]["team"] == team_member_b["scopes"]["team"]

    # Disabling the channel later still keeps the group thread on group/team scopes in Dashboard.
    channels["ch-feishu"].enabled = 0
    disabled_ctx = s.policy.resolve("a", {"thread_id": "g1", "user": "1"})
    assert disabled_ctx["default_scope"] == "group"
    assert "user" not in disabled_ctx["scopes"]

    # HTTP API accepts group and team scopes cleanly.
    app = FastAPI()
    app.include_router(router, prefix="/api")
    user = NS(id=1, is_admin=True)
    app.dependency_overrides[current_user] = lambda: user
    app.dependency_overrides[get_server] = lambda: NS(
        app_runtime=NS(agent_registry=NS(scoped_memory_operation=s.dashboard.execute))
    )

    @app.exception_handler(OctopError)
    async def handle(_, error):
        return JSONResponse(error.to_envelope(), status_code=error.status)

    with TestClient(app) as client:
        group_res = client.get("/api/agents/a/threads/g1/memory", params={"scope": "group"})
        assert group_res.status_code == 200
        assert group_res.json()["scope"] == "group"
        assert set(group_res.json()["available_scopes"]) == {"session", "group", "team"}
        team_res = client.get("/api/agents/a/threads/g1/memory", params={"scope": "team"})
        assert team_res.status_code == 200
        assert team_res.json()["scope"] == "team"
        assert team_res.json()["total"] == 1


def test_g10_memory_staleness_enrichment_and_scoped_list_columns(system):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from octop.infra.agents.memory.scoped_dashboard import enrich_memory_staleness

    s = system
    one = s.bind(s.a, "a1", "Remember release cadence is weekly")
    one.save("release cadence is weekly", evidence="release cadence is weekly")
    listed = s.dashboard.execute("b", "b1", 1, "list")
    assert len(listed["items"]) == 1
    item = listed["items"][0]
    assert item["fact_type"] in {"preference", "in_progress", "closed", "business_snapshot"}
    assert item["last_verified_at"]
    assert item["staleness_status"] == "valid"

    # Unit check all G10 memory_guard rules on legacy and proactive-annotated items.
    sh = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 12, 0, tzinfo=sh).timestamp())

    fresh_pref = enrich_memory_staleness(
        {"id": "1", "kind": "Preference", "created_at": "2026-12-25T08:00:00+08:00"},
        now=now_ts,
    )
    assert fresh_pref["fact_type"] == "preference"
    assert fresh_pref["staleness_status"] == "valid"

    stale_task = enrich_memory_staleness(
        {"id": "2", "kind": "Task", "created_at": "2026-12-10T08:00:00+08:00"},
        now=now_ts,
    )
    assert stale_task["fact_type"] == "in_progress"
    assert stale_task["staleness_status"] == "needs_verification"

    expired_snap = enrich_memory_staleness(
        {"id": "3", "created_at": "2026-12-27T08:00:00+08:00"},
        proactive_meta={
            "fact_type": "business_snapshot",
            "written_at": now_ts - 86400,
            "last_verified_at": now_ts - 86400,
        },
        now=now_ts,
    )
    assert expired_snap["fact_type"] == "business_snapshot"
    assert expired_snap["staleness_status"] == "expired"

    deprecated = enrich_memory_staleness(
        {
            "id": "4",
            "kind": "Preference",
            "created_at": "2026-12-28T09:00:00+08:00",
            "deprecated_at": "2026-12-28T10:00:00+08:00",
        },
        now=now_ts,
    )
    assert deprecated["staleness_status"] == "expired"


def test_g10_respects_configured_timezone_and_reads_proactive_metadata(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import patch

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from octop.api.deps import current_user, get_server
    from octop.api.routers import memory as memory_router
    from octop.infra.agents.memory.scoped_dashboard import enrich_memory_staleness

    # 2026-12-28 02:00 UTC:
    # - In Asia/Shanghai (UTC+8): 2026-12-28 10:00 (same day as 2026-12-27 22:00 UTC -> 2026-12-28 06:00 -> valid)
    # - In UTC: 2026-12-28 vs 2026-12-27 -> crossed midnight -> expired!
    written_ts = int(datetime(2026, 12, 27, 22, 0, tzinfo=UTC).timestamp())
    now_ts = int(datetime(2026, 12, 28, 2, 0, tzinfo=UTC).timestamp())

    atom_sh = enrich_memory_staleness(
        {
            "id": "tz-1",
            "created_at": "2026-12-27T22:00:00+00:00",
            "metadata": {
                "proactive_fact": {
                    "fact_type": "business_snapshot",
                    "written_at": written_ts,
                    "last_verified_at": written_ts,
                }
            },
        },
        now=now_ts,
        config_source=NS(default_timezone="Asia/Shanghai"),
    )
    assert atom_sh["fact_type"] == "business_snapshot"
    assert atom_sh["staleness_status"] == "valid"

    atom_utc = enrich_memory_staleness(
        {
            "id": "tz-2",
            "created_at": "2026-12-27T22:00:00+00:00",
            "metadata": {
                "proactive_fact": {
                    "fact_type": "business_snapshot",
                    "written_at": written_ts,
                    "last_verified_at": written_ts,
                }
            },
        },
        now=now_ts,
        config_source=NS(default_timezone="UTC"),
    )
    assert atom_utc["staleness_status"] == "expired"

    # Verify memory router POST /agents/{id}/memory/atoms/list reads the REAL hashed
    # MemoryScopePolicy hub proactive store + server OctopConfig timezone end-to-end.
    from octop.config import OctopConfig

    monkeypatch.setenv("OCTOP_HOME", str(tmp_path / "octop-home"))
    cfg = OctopConfig(default_timezone="UTC")
    fake_services = NS(
        config=cfg,
        user_repo=NS(get=lambda uid: NS(id=uid, disabled=False)),
        agent_repo=NS(get=lambda aid: NS(agent_id=aid, user_id=7, is_shared=False)),
        user_brief_repo=NS(
            get_preference=lambda uid, aid: NS(preferences={"brief_hub_mode": True})
        ),
    )
    policy = MemoryScopePolicy(fake_services, None, cfg)
    with policy.open_proactive_memory(7, "hub_agent") as guard:
        fact = guard.capture(
            fact_type="business_snapshot",
            domain="aftersales",
            text="华东仓结案量 112 单",
            source_session_id="sess_1",
            origin="verified_business_summary",
            now=written_ts,
        )
        assert fact is not None

    app = FastAPI()
    app.include_router(memory_router.router, prefix="/api")
    app.dependency_overrides[current_user] = lambda: NS(id=7, is_admin=True)
    app.dependency_overrides[get_server] = lambda: NS(services=fake_services)

    with (
        patch.object(
            memory_router,
            "call_memory_rpc",
            return_value={
                "items": [
                    {
                        "id": fact.memory_id,
                        "assertion": "华东仓结案量 112 单",
                        "created_at": "2026-12-27T22:00:00+00:00",
                    },
                    # Different atom with identical assertion text MUST NOT borrow snapshot meta!
                    {
                        "id": "atom_unrelated_pref",
                        "kind": "Preference",
                        "assertion": "华东仓结案量 112 单",
                        "created_at": "2026-12-28T01:00:00+00:00",
                    },
                ],
                "total": 2,
                "has_more": False,
            },
        ),
        patch("octop.infra.agents.memory.scoped_dashboard.time.time", return_value=now_ts),
        TestClient(app) as client,
    ):
        resp = client.post("/api/agents/hub_agent/memory/atoms/list", json={})
        assert resp.status_code == 200
        rows = resp.json()["items"]
        assert rows[0]["fact_type"] == "business_snapshot"
        assert rows[0]["last_verified_at"] == "2026-12-27T22:00:00+00:00"
        assert rows[0]["staleness_status"] == "expired"
        assert rows[1]["fact_type"] == "preference"
        assert rows[1]["staleness_status"] == "valid"
