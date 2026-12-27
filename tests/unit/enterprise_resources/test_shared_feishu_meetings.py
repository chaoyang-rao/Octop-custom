"""The host config binds the service and gives it a private archive."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from octop.config import SharedFeishuMeetingsConfig, load_config
from octop.infra.errors import OctopError
from octop.infra.gateway.gateway import Gateway
from octop.infra.knowledge.shared_feishu_meetings import shared_meeting_options

SHARED = SharedFeishuMeetingsConfig("channel-1", "cli_shared", "company", "minutes/default")


def test_shared_bot_explicitly_bound_to_one_channel(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    assert load_config(path).shared_feishu_meetings is None

    path.write_text(json.dumps({"shared_feishu_meetings": dict(SHARED.__dict__)}), encoding="utf-8")
    assert load_config(path).shared_feishu_meetings == SHARED

    path.write_text(
        json.dumps({"shared_feishu_meetings": {"channel_id": "channel-1"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="requires channel_id"):
        load_config(path)


@pytest.mark.asyncio
async def test_shared_archive_is_scoped_to_bot_and_organization(company):
    repos = company.center.services.repos
    other = SharedFeishuMeetingsConfig(
        "channel-1", "cli_shared", "other-company", "minutes/default"
    )
    first = shared_meeting_options(repos, SHARED).archive_backend
    second = shared_meeting_options(repos, other).archive_backend
    await first.save(b"meeting transcript", "record.json")
    assert not await second.exists("record.json")
    assert (
        await shared_meeting_options(repos, SHARED).archive_backend.read("record.json")
        == b"meeting transcript"
    )
    assert not repos.control_file_repo.owners("meeting_transcript_outbox")


@pytest.mark.asyncio
async def test_saved_shared_app_cannot_be_started_in_personal_mode_by_probe():
    gateway = object.__new__(Gateway)
    gateway._shared_feishu_meetings = SHARED
    gateway._channel_manager = AsyncMock()
    response = await gateway.probe_config(
        agent_id="personal-agent",
        kind="feishu",
        config={"app_id": "cli_shared", "app_secret": "test-only"},
    )
    assert response["ok"] is False
    gateway._channel_manager.probe_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_unrelated_channel_cannot_reuse_shared_app(company):
    gateway = object.__new__(Gateway)
    gateway._shared_feishu_meetings = SHARED
    gateway._repos = company.center.services.repos
    gateway._processor = AsyncMock()
    gateway._channel_manager = AsyncMock()
    row = SimpleNamespace(
        channel_id="personal-channel", kind="feishu", config_json='{"app_id": "cli_shared"}'
    )
    with pytest.raises(OctopError):
        await gateway._register_channel(row)
    gateway._channel_manager.add_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabling_server_config_does_not_turn_group_bot_into_personal_bot(company):
    gateway = object.__new__(Gateway)
    gateway._shared_feishu_meetings = None
    gateway._repos = company.center.services.repos
    gateway._processor = AsyncMock()
    gateway._channel_manager = AsyncMock()
    row = SimpleNamespace(
        channel_id="channel-1",
        kind="feishu",
        config_json='{"app_id": "cli_shared", "shared_meeting_only": true}',
    )
    with pytest.raises(OctopError):
        await gateway._register_channel(row)
    gateway._channel_manager.add_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_matching_channel_receives_shared_options_without_the_personal_backend(company):
    from unittest.mock import MagicMock

    gateway = object.__new__(Gateway)
    gateway._shared_feishu_meetings = SHARED
    gateway._repos = company.center.services.repos
    gateway._agent_manager = None
    gateway._processor = AsyncMock()
    gateway._brief_card_handler = None
    gateway._channel_manager = MagicMock()
    gateway._channel_manager.add_channel = AsyncMock()
    gateway._set_runtime_status = MagicMock()
    row = SimpleNamespace(
        channel_id="channel-1",
        kind="feishu",
        agent_id="host-agent",
        config_json='{"app_id": "cli_shared", "shared_meeting_only": true}',
    )
    await gateway._register_channel(row)
    configured = gateway._channel_manager.add_channel.await_args.kwargs["shared_meeting_options"]
    assert configured.tenant_key == "company"
    gateway._channel_manager.get_channel.return_value.set_media_backend.assert_not_called()
