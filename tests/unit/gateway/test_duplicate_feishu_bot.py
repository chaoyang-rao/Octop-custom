"""A duplicated Feishu app must not route messages to two local account owners."""

import json
from unittest.mock import AsyncMock

import pytest
from tests.unit.gateway.test_gateway_runtime_status import _make_gateway, _seed_channel

from octop.infra.errors import ErrorCode, OctopError


async def test_existing_duplicate_apps_do_not_open_two_receiver_connections(tmp_path):
    gateway = _make_gateway(tmp_path)
    _seed_channel(gateway, "old")
    _seed_channel(gateway, "current")
    gateway._claim_channels = True
    gateway._register_channel = AsyncMock()
    try:
        for row in gateway._repos.channel_repo.list_all():
            await gateway._safe_register_channel(row)
            assert gateway.get_runtime_status(row.channel_id).reason == "duplicate_bot"
        gateway._register_channel.assert_not_awaited()
        gateway._repos.channel_repo.update("old", enabled=False)
        await gateway._safe_register_channel(gateway._repos.channel_repo.get("current"))
        gateway._register_channel.assert_awaited_once()
        assert not gateway._repos.channel_repo.get("old").enabled
        assert json.loads(gateway._repos.channel_repo.get("old").config_json)["app_secret"] == "y"
    finally:
        gateway._repos.user_repo._db.close()


async def test_duplicate_enable_fails_before_modifying_the_old_account(tmp_path):
    gateway = _make_gateway(tmp_path)
    _seed_channel(gateway, "old")
    _seed_channel(gateway, "current")
    gateway._repos.channel_repo.update("old", enabled=False)
    try:
        with pytest.raises(OctopError) as error:
            await gateway.update_channel("old", enabled=1)
        assert error.value.code == ErrorCode.CHANNEL_BOT_ALREADY_BOUND
        assert error.value.status == 409
        assert not gateway._repos.channel_repo.get("old").enabled
    finally:
        gateway._repos.user_repo._db.close()
