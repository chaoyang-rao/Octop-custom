"""Unit tests for enterprise account-scoped cross-device chat sync."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from octop.config import OctopConfig
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.thread_messages import ThreadMessageInput
from octop.infra.db.services import build_shared_services
from octop.infra.enterprise_resources.chat_sync import (
    CHAT_SYNC_PULL_PATH,
    CHAT_SYNC_PUSH_PATH,
    ChatSyncPushRequest,
    EnterpriseChatSyncNode,
    EnterpriseChatSyncStore,
    SyncedMessage,
    SyncedThread,
    restore_synced_checkpoint_messages,
    sanitize_message_wire,
)
from octop.infra.users.manager import UserManager
from octop.infra.utils.paths import PathLayout


def _make_node(tmp_path, name: str):
    paths = PathLayout(tmp_path / name)
    paths.ensure_root()
    pool = SqlitePool(paths.db)
    run_migrations(pool)
    cfg = OctopConfig(enterprise_authority_url="https://company.example")
    services = build_shared_services(db=pool, paths=paths, config=cfg)
    um = UserManager(services)
    server = SimpleNamespace(
        services=services,
        user_manager=um,
        paths=paths,
        config=cfg,
        app_runtime=None,
    )
    return server, pool


def test_sanitize_message_wire_strips_files_and_keeps_text():
    raw = json.dumps(
        {
            "type": "human",
            "data": {
                "id": "m1",
                "content": [
                    {"type": "text", "text": "帮我看下业绩"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                    {"type": "file", "path": "/Users/secret/private.xlsx"},
                ],
                "additional_kwargs": {
                    "checkpoint_ts": 123,
                    "local_file_path": "/Users/secret/private.xlsx",
                },
            },
        }
    )
    cleaned = sanitize_message_wire(raw)
    assert cleaned is not None
    assert "/Users/secret/private.xlsx" not in cleaned
    assert "data:image/png" not in cleaned
    parsed = json.loads(cleaned)
    assert parsed["type"] == "human"
    assert parsed["data"]["content"][0]["text"] == "帮我看下业绩"
    assert parsed["data"]["additional_kwargs"] == {"checkpoint_ts": 123}


def test_chat_sync_store_isolates_members(tmp_path):
    store = EnterpriseChatSyncStore(tmp_path / "sync.db")
    try:
        msg = json.dumps({"type": "human", "data": {"id": "m1", "content": "hello"}})
        req = ChatSyncPushRequest(
            threads=[
                SyncedThread(
                    thread_id="t-1",
                    agent_id="agent-a",
                    title="My chat",
                    created_at=100,
                    last_active=200,
                    updated_at=200,
                    messages=[
                        SyncedMessage(
                            seq=1,
                            message_id="m1",
                            role="user",
                            message_json=msg,
                            created_at=200,
                        )
                    ],
                )
            ]
        )
        res = store.push("sub-alice", req)
        assert res.accepted_threads == 1
        assert res.accepted_messages == 1

        alice_pull = store.pull("sub-alice", since=0)
        bob_pull = store.pull("sub-bob", since=0)
        assert len(alice_pull.threads) == 1
        assert alice_pull.threads[0].title == "My chat"
        assert len(alice_pull.threads[0].messages) == 1
        assert bob_pull.threads == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_cross_device_sync_restores_threads_and_checkpoint_messages(tmp_path, monkeypatch):
    store = EnterpriseChatSyncStore(tmp_path / "center-sync.db")
    node_a, pool_a = _make_node(tmp_path, "device-a")
    node_b, pool_b = _make_node(tmp_path, "device-b")
    try:
        user_a = await node_a.user_manager.create(
            username="alice", password="pass123456", role="user"
        )
        user_b = await node_b.user_manager.create(
            username="alice", password="pass123456", role="user"
        )
        node_a.services.agent_repo.create(
            agent_id="agent-mac",
            user_id=user_a.id,
            name="XiaoTong",
            config_json="{}",
        )
        node_b.services.agent_repo.create(
            agent_id="agent-win",
            user_id=user_b.id,
            name="XiaoTong",
            config_json="{}",
        )
        # Device A writes a conversation with 2 messages
        node_a.services.thread_repo.insert(
            thread_id="thread-roam-1",
            agent_id="agent-mac",
            user_id=user_a.id,
            channel_type="dashboard",
            session_key="dash:1",
            title="Q4 业绩分析",
            last_active=1700000000,
        )
        node_a.services.thread_message_repo.append_legacy_interval(
            "thread-roam-1",
            [
                ThreadMessageInput(
                    message_id="u1",
                    role="user",
                    message_json=json.dumps(
                        {"type": "human", "data": {"id": "u1", "content": "查一下本月营收"}}
                    ),
                    created_at=1700000000,
                ),
                ThreadMessageInput(
                    message_id="a1",
                    role="assistant",
                    message_json=json.dumps(
                        {"type": "ai", "data": {"id": "a1", "content": "本月营收为 1200 万"}}
                    ),
                    created_at=1700000001,
                ),
            ],
        )
        node_a.services.thread_message_repo.mark_projection("thread-roam-1", "ready")

        async def fake_remote(method: str, path: str, *, token: str | None = None, body=None):
            assert token == "ent-token"
            if method == "POST" and path == CHAT_SYNC_PUSH_PATH:
                return store.push("sub-alice", ChatSyncPushRequest.model_validate(body)).model_dump(
                    mode="json"
                )
            if method == "GET" and path.startswith(CHAT_SYNC_PULL_PATH):
                return store.pull("sub-alice", since=0).model_dump(mode="json")
            raise AssertionError(f"unexpected remote call {method} {path}")

        fake_client = SimpleNamespace(
            authority="https://company.example",
            _state=lambda uid: {"subject": "sub-alice", "token": "ent-token"},
            _remote=AsyncMock(side_effect=fake_remote),
        )
        monkeypatch.setattr(
            "octop.infra.enterprise_resources.chat_sync.client_for", lambda srv: fake_client
        )

        # Device A pushes
        res_a = await EnterpriseChatSyncNode(node_a).sync_user(user_a)
        assert res_a["pushed"] == 1

        # Device B pulls (mapped to its own local agent-win)
        res_b = await EnterpriseChatSyncNode(node_b).sync_user(user_b)
        assert res_b["pulled"] == 1
        pulled_row = node_b.services.thread_repo.get("thread-roam-1")
        assert pulled_row is not None
        assert pulled_row.agent_id == "agent-win"
        assert pulled_row.title == "Q4 业绩分析"
        assert node_b.services.thread_message_repo.head("thread-roam-1") == 2

        # Continuing the chat on Device B reconstructs checkpoint messages cleanly
        restored = restore_synced_checkpoint_messages(
            node_b.services.thread_message_repo, "thread-roam-1"
        )
        assert [m.content for m in restored] == ["查一下本月营收", "本月营收为 1200 万"]
    finally:
        store.close()
        pool_a.close()
        pool_b.close()


@pytest.mark.asyncio
async def test_large_sync_resumes_at_last_accepted_message(tmp_path, monkeypatch):
    server, pool = _make_node(tmp_path, "backlog")
    store = EnterpriseChatSyncStore(tmp_path / "remote.db")
    try:
        user = await server.user_manager.create(
            username="alice", password="pass123456", role="user"
        )
        server.services.agent_repo.create(
            agent_id="a", user_id=user.id, name="Test", config_json="{}"
        )
        server.services.thread_repo.insert(
            thread_id="long",
            agent_id="a",
            user_id=user.id,
            channel_type="dashboard",
            session_key="dash:long",
            title="业务分析",
            last_active=100,
        )
        server.services.thread_message_repo.append_legacy_interval(
            "long",
            [
                ThreadMessageInput(
                    message_id=str(i),
                    role="tool",
                    message_json=json.dumps(
                        {
                            "type": "tool",
                            "data": {"content": ('报表"\\' * 2100 if i < 640 else "ok")},
                        },
                        ensure_ascii=False,
                    ),
                    created_at=i,
                )
                for i in range(1, 2003)
            ],
        )
        accepted = []
        fail = True

        async def remote(method, path, *, token, body=None):
            nonlocal fail
            if method == "GET":
                return {"threads": [], "server_ts": 50}
            assert (
                len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
                <= 2_000_000
            )
            if accepted and fail:
                fail = False
                raise OSError("offline")
            response = store.push("subject", ChatSyncPushRequest.model_validate(body))
            accepted.extend(m["seq"] for t in body["threads"] for m in t["messages"])
            return response.model_dump()

        client = SimpleNamespace(
            _state=lambda uid: {"subject": "subject", "token": "test"}, _remote=remote
        )
        monkeypatch.setattr(
            "octop.infra.enterprise_resources.chat_sync.client_for", lambda _: client
        )
        with pytest.raises(OSError, match="offline"):
            await EnterpriseChatSyncNode(server).sync_user(user)
        assert 0 < len(accepted) < 2002
        await EnterpriseChatSyncNode(server).sync_user(user)
        assert accepted == list(range(1, 2003))
        other, other_pool = _make_node(tmp_path, "restored")
        try:
            other_user = await other.user_manager.create(
                username="alice", password="pass123456", role="user"
            )
            other.services.agent_repo.create(
                agent_id="b", user_id=other_user.id, name="Test", config_json="{}"
            )

            async def pull(method, path, *, token):
                assert method == "GET"
                params = parse_qs(urlsplit(path).query)
                return store.pull(
                    "subject",
                    thread_id=params.get("thread_id", [None])[0],
                    after_seq=int(params.get("after_seq", ["0"])[0]),
                ).model_dump()

            client._remote = pull
            await EnterpriseChatSyncNode(other).sync_user(other_user)
            assert other.services.thread_message_repo.head("long") == 2002
            assert not store.pull("other", thread_id="long", after_seq=2000).threads
            client._remote = remote
        finally:
            other_pool.close()
        assert (await EnterpriseChatSyncNode(server).sync_user(user))["pushed"] == 0
    finally:
        store.close()
        pool.close()
