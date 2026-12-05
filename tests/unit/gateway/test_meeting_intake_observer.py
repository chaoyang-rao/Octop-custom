"""Channel media adapters must observe startup's late-registered intake sink."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from octop.infra.gateway.process.agent_resolve import media_backend_for_agent


@pytest.mark.asyncio
async def test_sink_registered_after_channel_construction_is_used():
    workspace = SimpleNamespace(aupload_bytes=AsyncMock())
    manager = SimpleNamespace(
        get_agent=lambda _: SimpleNamespace(workspace=workspace),
        octop_config=SimpleNamespace(max_upload_bytes=1000),
        meeting_transcript_sink=None,
    )
    backend = media_backend_for_agent(manager, "expert")
    sink = AsyncMock()
    manager.meeting_transcript_sink = sink
    await backend.save(b"{}", "record.json")
    sink.assert_awaited_once_with("expert", b"{}", "record.json")


@pytest.mark.asyncio
async def test_removed_sink_is_not_retained_by_an_existing_channel():
    workspace = SimpleNamespace(aupload_bytes=AsyncMock())
    sink = AsyncMock()
    manager = SimpleNamespace(
        get_agent=lambda _: SimpleNamespace(workspace=workspace),
        octop_config=SimpleNamespace(max_upload_bytes=1000),
        meeting_transcript_sink=sink,
    )
    backend = media_backend_for_agent(manager, "expert")
    manager.meeting_transcript_sink = None
    await backend.save(b"{}", "record.json")
    sink.assert_not_awaited()
