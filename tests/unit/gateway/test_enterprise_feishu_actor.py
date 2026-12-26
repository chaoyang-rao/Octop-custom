"""Feishu verified ingress remains scoped through turns, resumes and cancellation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from octop_gateway.models import InboundMessage, MessageEvent, TextContent

from octop.infra.connectors.accounts.actor import current_vault_actor
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.gateway.gateway import Gateway
from octop.infra.gateway.process.processor import GlobalProcessor


@pytest.mark.parametrize("kind", ["events", "chunks"])
@pytest.mark.parametrize("text", ["yesterday report", "/approve", "continue"])
async def test_verified_sender_scope_covers_every_step_and_is_restored(kind, text):
    resolver = AsyncMock(return_value=7)
    processor = object.__new__(GlobalProcessor)
    processor._agent_repo = SimpleNamespace(get=Mock(return_value=SimpleNamespace(user_id=7)))
    processor._im_actor_resolver = resolver
    seen = []

    async def turn(msg):
        seen.append(current_vault_actor())
        yield MessageEvent.completed() if kind == "events" else {"type": "done"}
        seen.append(current_vault_actor())

    processor._handle_message = turn
    processor._iter_turn_chunks = turn
    msg = InboundMessage(
        channel_type="feishu", channel_id="ch", tenant_id="expert", content=[TextContent(text=text)]
    )
    stream = processor(msg) if kind == "events" else processor.iter_turn_chunks(msg)
    async for _ in stream:
        assert current_vault_actor() == (False, None)
    assert seen == [(True, 7), (True, 7)]
    resolver.assert_awaited_once_with(msg, 7)


@pytest.mark.parametrize("kind", ["events", "chunks"])
async def test_unverified_sender_cannot_reach_history_commands_or_engine(kind):
    processor = object.__new__(GlobalProcessor)
    processor._agent_repo = SimpleNamespace(get=Mock(return_value=SimpleNamespace(user_id=7)))
    processor._user_repo = SimpleNamespace(get=Mock(return_value=None))
    processor._im_actor_resolver = AsyncMock(
        side_effect=OctopError.localized(ErrorCode.ENTERPRISE_FEISHU_SENDER_MISMATCH)
    )
    processor._handle_message = Mock(side_effect=AssertionError("turn must not start"))
    processor._iter_turn_chunks = Mock(side_effect=AssertionError("turn must not start"))
    msg = InboundMessage(
        channel_type="feishu",
        channel_id="ch",
        tenant_id="expert",
        content=[TextContent(text="/approve")],
    )
    stream = processor(msg) if kind == "events" else processor.iter_turn_chunks(msg)
    result = [item async for item in stream]
    assert len(result) == 2
    assert "ENTERPRISE_FEISHU_SENDER_MISMATCH" in str(result)
    assert current_vault_actor() == (False, None)


async def test_legacy_external_sender_remains_untrusted():
    processor = object.__new__(GlobalProcessor)
    processor._agent_repo = SimpleNamespace(get=Mock(return_value=SimpleNamespace(user_id=7)))
    processor._im_actor_resolver = None
    msg = InboundMessage(channel_type="feishu", channel_id="ch", tenant_id="expert", content=[])
    assert await processor.resolve_ingress_actor(msg) is None


@pytest.mark.parametrize("allowed", [True, False])
async def test_unverified_stop_cannot_cancel_the_owners_turn(allowed):
    gateway = object.__new__(Gateway)
    gateway._shared_feishu_meetings = None
    gateway._repos = SimpleNamespace(
        agent_repo=SimpleNamespace(get=Mock(return_value=SimpleNamespace(user_id=7)))
    )
    gateway._im_actor_resolver = AsyncMock(return_value=7)
    if not allowed:
        gateway._im_actor_resolver.side_effect = OctopError.localized(
            ErrorCode.ENTERPRISE_FEISHU_SENDER_MISMATCH
        )
    gateway._thread_registry = SimpleNamespace(get_bound_thread_id=Mock(return_value="thread"))
    gateway._agent_manager = SimpleNamespace(cancel_stream=Mock())
    msg = InboundMessage(
        channel_type="feishu",
        channel_id="ch",
        tenant_id="expert",
        content=[TextContent(text="/stop")],
    )
    await gateway._preempt_cancel_on_stop("ch", msg)
    assert gateway._agent_manager.cancel_stream.call_count == int(allowed)
