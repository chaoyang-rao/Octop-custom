"""tests/unit/test_gateway_push.py"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from octop_gateway.models import ChannelSubject

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.sessions import SessionRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.gateway.feishu_delivery import FeishuCardPush
from octop.infra.gateway.gateway import Gateway
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.gateway.ws import WS_CHANNEL_ID


@pytest.fixture
def gateway(tmp_path: Path) -> Gateway:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    UserRepo(db).create(username="u", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="a1", user_id=1, name="Agent 1")
    AgentRepo(db).create(agent_id="other", user_id=1, name="Other")
    repos = MagicMock()
    repos.session_repo = SessionRepo(db)
    repos.thread_repo = ThreadRepo(db)
    repos.channel_repo = MagicMock()
    agent_manager = MagicMock()
    gw = Gateway(agent_manager=agent_manager, repos=repos)
    gw._channel_manager = MagicMock()
    gw._channel_manager.channel_ids = ["ch-1"]
    gw._channel_manager.push_text = AsyncMock()
    gw._channel_manager.get_channel = MagicMock(return_value=None)

    async def run_in_session(_channel_id, _session_key, operation):
        await operation()

    gw._channel_manager.run_in_session = run_in_session
    return gw


@pytest.mark.asyncio
async def test_push_to_session_im_delegates_to_channel_manager(gateway: Gateway) -> None:
    sk = ThreadRegistry.make_key(agent_id="a1", channel_type="feishu", channel_subject_id="ou_1")
    gateway.thread_registry._threads.insert(
        thread_id="thr_im",
        agent_id="a1",
        user_id=1,
        channel_type="feishu",
        session_key=sk,
    )
    gateway.thread_registry._sessions.upsert(
        session_key=sk,
        agent_id="a1",
        user_id=1,
        channel_type="feishu",
        chat_type="dm",
        thread_id="thr_im",
        channel_subject_id="ou_1",
        channel_chat_type="dm",
        channel_metadata={"channel_type": "feishu", "user_id": 1},
        channel_id="ch-1",
    )

    await gateway.push_text_from_session("a1", sk, "hello")
    gateway._channel_manager.push_text.assert_awaited_once()
    args = gateway._channel_manager.push_text.await_args
    assert args.args[0] == "ch-1"
    assert args.args[2] == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chat_type, channel_chat_type, subject_id, route",
    [
        ("dm", "p2p", "ou_1", "ou_1"),
        ("group", "group", "ou_1", "ou_1"),
        ("dm", "topic_group", "ou_1", "ou_1"),
        ("dm", "p2p", "oc_group", "ou_1"),
        ("dm", "p2p", "ou_1", "omt_topic"),
    ],
)
async def test_push_card_from_verified_feishu_session(
    gateway: Gateway, chat_type: str, channel_chat_type: str, subject_id: str, route: str
) -> None:
    sk = ThreadRegistry.make_key(agent_id="a1", channel_type="feishu", channel_subject_id="ou_1")
    gateway.thread_registry._threads.insert(
        thread_id="thr_im", agent_id="a1", user_id=1, channel_type="feishu", session_key=sk
    )
    gateway.thread_registry._sessions.upsert(
        session_key=sk,
        agent_id="a1",
        user_id=1,
        channel_type="feishu",
        chat_type=chat_type,
        thread_id="thr_im",
        channel_subject_id=subject_id,
        channel_chat_type=channel_chat_type,
        channel_metadata={"to_handle": route, "chat_id": "oc_legitimate_p2p"},
        channel_id="ch-1",
    )
    adapter = MagicMock(channel_type="feishu")
    adapter._acquire_rate_slot = AsyncMock()
    adapter._send_message = AsyncMock(return_value={"code": 0})
    gateway._channel_manager.get_channel.return_value = adapter
    gateway._channel_manager.run_in_session = AsyncMock(
        side_effect=gateway._channel_manager.run_in_session
    )

    card = {"header": {"template": "orange"}, "elements": []}
    push = FeishuCardPush("ou_1", card, "早报")
    if (chat_type, channel_chat_type, subject_id, route) != ("dm", "p2p", "ou_1", "ou_1"):
        with pytest.raises(ValueError, match="requires a private Feishu session"):
            await gateway.push_text_from_session("a1", sk, "早报", feishu_card=push)
        adapter._send_message.assert_not_awaited()
        return

    await gateway.push_text_from_session("a1", sk, "### 早报", feishu_card=push)

    assert gateway._channel_manager.run_in_session.await_args.args[:2] == ("ch-1", sk)
    adapter._send_message.assert_awaited_once()
    payload = adapter._send_message.await_args.kwargs
    assert payload["receive_id"] == "ou_1"
    assert payload["receive_id_type"] == "open_id"
    assert payload["msg_type"] == "interactive"
    assert json.loads(payload["content"]) == card
    gateway._channel_manager.push_text.assert_not_awaited()

    check = MagicMock(side_effect=[True, False])
    adapter._send_message.reset_mock()
    adapter._send_message.return_value = {"code": 230001}
    with pytest.raises(RuntimeError, match="lease lost"):
        await gateway.push_text_from_session(
            "a1", sk, "早报", feishu_card=push, pre_send_check=check
        )
    adapter._send_message.assert_awaited_once()
    assert adapter._send_message.await_args.kwargs["msg_type"] == "interactive"


@pytest.mark.asyncio
async def test_rebind_repairs_stale_session_agent_id(gateway: Gateway) -> None:
    sk = ThreadRegistry.dashboard_key(agent_id="a1", user_id=1)
    gateway.thread_registry._threads.insert(
        thread_id="thr_stale",
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        session_key=sk,
    )
    gateway.thread_registry._sessions.upsert(
        session_key=sk,
        agent_id="other",
        user_id=1,
        channel_type="dashboard",
        chat_type="dm",
        thread_id="thr_stale",
    )

    await gateway.thread_registry.rebind(session_key=sk, thread_id="thr_stale", agent_id="a1")
    row = gateway.thread_registry.get_session(sk)
    assert row is not None
    assert row.agent_id == "a1"


@pytest.mark.asyncio
async def test_push_text_strips_thinking_when_disabled(gateway: Gateway) -> None:
    subject = ChannelSubject(subject_id="ou_1", chat_type="dm", metadata={})
    channel = SimpleNamespace(
        constraints=SimpleNamespace(
            show_thinking=False,
            thinking_template="💭 Thinking: {content}",
        )
    )
    gateway._channel_manager.get_channel = MagicMock(return_value=channel)

    await gateway.push_text(
        "feishu",
        "ch-1",
        subject,
        "<think>secret</think>\n可见回复",
    )

    gateway._channel_manager.push_text.assert_awaited_once_with("ch-1", subject, "可见回复")


@pytest.mark.asyncio
async def test_push_text_formats_thinking_when_enabled(gateway: Gateway) -> None:
    subject = ChannelSubject(subject_id="ou_1", chat_type="dm", metadata={})
    channel = SimpleNamespace(
        constraints=SimpleNamespace(
            show_thinking=True,
            thinking_template="💭 Thinking: {content}",
        )
    )
    gateway._channel_manager.get_channel = MagicMock(return_value=channel)

    await gateway.push_text(
        "feishu",
        "ch-1",
        subject,
        "<think>secret</think>\n可见回复",
    )

    gateway._channel_manager.push_text.assert_awaited_once()
    assert gateway._channel_manager.push_text.await_args.args[2] == (
        "💭 Thinking: secret\n\n可见回复"
    )


@pytest.mark.asyncio
async def test_push_text_delegates_to_channel_manager(gateway: Gateway) -> None:
    subject = ChannelSubject(subject_id="ou_1", chat_type="dm", metadata={})

    await gateway.push_text("feishu", "ch-1", subject, "ping")

    gateway._channel_manager.push_text.assert_awaited_once_with("ch-1", subject, "ping")


@pytest.mark.asyncio
async def test_push_text_from_session_im_preserves_subject(gateway: Gateway) -> None:
    sk = ThreadRegistry.make_key(
        agent_id="a1",
        channel_type="qq",
        channel_subject_id="openid_1",
        channel_chat_type="dm",
    )
    gateway.thread_registry._threads.insert(
        thread_id="thr_qq",
        agent_id="a1",
        user_id=1,
        channel_type="qq",
        session_key=sk,
    )
    gateway.thread_registry._sessions.upsert(
        session_key=sk,
        agent_id="a1",
        user_id=1,
        channel_type="qq",
        chat_type="dm",
        thread_id="thr_qq",
        channel_subject_id="openid_1",
        channel_chat_type="dm",
        channel_metadata={"channel_type": "qq"},
        channel_id="ch-1",
    )

    await gateway.push_text_from_session("a1", sk, "cron ping")
    gateway._channel_manager.push_text.assert_awaited_once()
    args = gateway._channel_manager.push_text.await_args
    subject = args.args[1]
    assert subject.subject_id == "openid_1"
    assert subject.chat_type == "dm"
    assert args.args[2] == "cron ping"


@pytest.mark.asyncio
async def test_push_text_from_qq_group_session_preserves_proactive_routing(
    gateway: Gateway,
) -> None:
    sk = ThreadRegistry.make_key(
        agent_id="a1",
        channel_type="qq",
        channel_subject_id="group-openid-1",
        channel_chat_type="group",
    )
    gateway.thread_registry._threads.insert(
        thread_id="thr_qq_group",
        agent_id="a1",
        user_id=1,
        channel_type="qq",
        session_key=sk,
    )
    gateway.thread_registry._sessions.upsert(
        session_key=sk,
        agent_id="a1",
        user_id=1,
        channel_type="qq",
        chat_type="group",
        thread_id="thr_qq_group",
        channel_subject_id="group-openid-1",
        channel_chat_type="group",
        channel_metadata={
            "channel_type": "qq",
            "msg_type": "group",
            "group_openid": "group-openid-1",
        },
        channel_id="ch-1",
    )

    await gateway.push_text_from_session("a1", sk, "proactive group message")

    args = gateway._channel_manager.push_text.await_args
    assert args.args[0] == "ch-1"
    subject = args.args[1]
    assert subject.subject_id == "group-openid-1"
    assert subject.chat_type == "group"
    assert subject.metadata["msg_type"] == "group"
    assert subject.metadata["group_openid"] == "group-openid-1"
    assert args.args[2] == "proactive group message"


def _insert_dashboard_session(gateway: Gateway, *, thread_id: str = "thr_dash") -> str:
    sk = ThreadRegistry.dashboard_key(agent_id="a1", user_id=1)
    gateway.thread_registry._threads.insert(
        thread_id=thread_id,
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        session_key=sk,
    )
    gateway.thread_registry._sessions.upsert(
        session_key=sk,
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        chat_type="dm",
        thread_id=thread_id,
        channel_metadata={"ws_connection_id": "conn-1"},
    )
    return sk


@pytest.mark.asyncio
async def test_push_text_from_session_dashboard_injects_thread_id(gateway: Gateway) -> None:
    sk = _insert_dashboard_session(gateway)
    await gateway.push_text_from_session("a1", sk, "记得喝水")
    row = gateway.thread_registry.get_session(sk)
    assert row is not None
    assert row.unread_count == 1
    thread = gateway.thread_registry.get_thread("thr_dash")
    assert thread is not None
    assert thread.title == "记得喝水"
    gateway._channel_manager.push_text.assert_awaited_once()
    args = gateway._channel_manager.push_text.await_args
    assert args.args[0] == WS_CHANNEL_ID
    subject = args.args[1]
    assert subject.metadata["thread_id"] == "thr_dash"
    assert args.args[2] == "记得喝水"


@pytest.mark.asyncio
async def test_dashboard_push_titles_thread_when_channel_push_fails(gateway: Gateway) -> None:
    sk = _insert_dashboard_session(gateway)
    gateway._channel_manager.push_text = AsyncMock(side_effect=RuntimeError("channel down"))

    with pytest.raises(RuntimeError, match="channel down"):
        await gateway.push_text_from_session("a1", sk, "记得喝水")

    thread = gateway.thread_registry.get_thread("thr_dash")
    assert thread is not None
    assert thread.title == "记得喝水"


@pytest.mark.asyncio
async def test_push_text_from_session_dashboard_notifies_user(gateway: Gateway) -> None:
    sk = _insert_dashboard_session(gateway)
    frames: list[dict[str, object]] = []

    async def capture(frame: dict[str, object]) -> None:
        frames.append(frame)

    gateway.ws_hub.register("n1", capture, user_id=1)
    gateway._agent_manager.get_row.return_value = SimpleNamespace(name="Agent 1")

    await gateway.push_text_from_session("a1", sk, "记得喝水")

    assert len(frames) == 1
    frame = frames[0]
    assert frame["type"] == "dashboard_push"
    assert frame["agent_id"] == "a1"
    assert frame["thread_id"] == "thr_dash"
    assert frame["text"] == "记得喝水"
    assert frame["agent_name"] == "Agent 1"


@pytest.mark.asyncio
async def test_push_text_from_session_does_not_project_history(gateway: Gateway) -> None:
    sk = _insert_dashboard_session(gateway, thread_id="thr_text")
    await gateway.push_text_from_session("a1", sk, "记得喝水")
    gateway._repos.thread_message_repo.append_if_ready.assert_not_called()
