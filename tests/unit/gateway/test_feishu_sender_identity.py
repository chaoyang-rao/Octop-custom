"""SDK sender identity, rather than message text, reaches enterprise admission."""

import json
from unittest.mock import Mock

from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.models import MessageEvent


def test_sdk_union_id_and_tenant_survive_message_parsing():
    async def processor(msg):
        yield MessageEvent.completed()

    channel = FeishuChannel(
        processor, FeishuConfig(app_id="test-app", app_secret="synthetic-secret")
    )
    channel._running = True
    channel._add_reaction_async = Mock()
    queued = []
    channel._enqueue_callback = queued.append
    event = P2ImMessageReceiveV1(
        {
            "header": {"create_time": "1000"},
            "event": {
                "sender": {
                    "sender_type": "user",
                    "tenant_key": "company",
                    "sender_id": {"open_id": "ou_sender", "union_id": "on_sender"},
                },
                "message": {
                    "message_id": "om_identity",
                    "message_type": "text",
                    "chat_id": "oc_chat",
                    "chat_type": "p2p",
                    "content": json.dumps({"text": "hello", "sender_union_id": "on_forged"}),
                },
            },
        }
    )
    channel._on_message_event(event)
    assert len(queued) == 1
    msg = channel.parse_inbound(queued[0])
    assert msg.metadata["sender_union_id"] == "on_sender"
    assert msg.metadata["sender_tenant_key"] == "company"
    assert msg.metadata["sender_id"] == "ou_sender"


async def test_gateway_feishu_colleague_mode_enables_default_mention_group_context():
    from unittest.mock import AsyncMock

    from octop.infra.db.repos.channels import ChannelRow
    from octop.infra.gateway.gateway import Gateway

    gateway = object.__new__(Gateway)
    gateway._channel_manager = Mock()
    gateway._channel_manager.add_channel = AsyncMock()
    gateway._channel_manager.get_channel = Mock(return_value=None)
    gateway._processor = AsyncMock()
    gateway._agent_manager = None
    gateway._runtime_status = {}

    colleague_row = ChannelRow(
        id=1,
        channel_id="ch-colleague",
        agent_id="agent-1",
        user_id=1,
        kind="feishu",
        name="feishu",
        config_json=json.dumps({"app_id": "a", "app_secret": "s", "group_colleague_mode": True}),
        enabled=1,
        created_at=0,
        updated_at=0,
    )
    await gateway._register_channel(colleague_row)
    passed_config = gateway._channel_manager.add_channel.await_args.args[1]
    assert passed_config["group_context"] == {
        "enabled": True,
        "visibility": "auto",
        "activation": "mention",
        "history": "recent",
    }

    gateway._channel_manager.add_channel.reset_mock()
    custom_row = ChannelRow(
        id=2,
        channel_id="ch-custom",
        agent_id="agent-1",
        user_id=1,
        kind="feishu",
        name="feishu-custom",
        config_json=json.dumps(
            {
                "app_id": "a",
                "app_secret": "s",
                "group_colleague_mode": True,
                "group_context": {"enabled": False},
            }
        ),
        enabled=1,
        created_at=0,
        updated_at=0,
    )
    await gateway._register_channel(custom_row)
    assert gateway._channel_manager.add_channel.await_args.args[1]["group_context"] == {
        "enabled": False
    }

    gateway._channel_manager.add_channel.reset_mock()
    personal_row = ChannelRow(
        id=3,
        channel_id="ch-personal",
        agent_id="agent-1",
        user_id=1,
        kind="feishu",
        name="feishu-personal",
        config_json=json.dumps({"app_id": "a", "app_secret": "s"}),
        enabled=1,
        created_at=0,
        updated_at=0,
    )
    await gateway._register_channel(personal_row)
    assert "group_context" not in gateway._channel_manager.add_channel.await_args.args[1]
