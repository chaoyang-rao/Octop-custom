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
