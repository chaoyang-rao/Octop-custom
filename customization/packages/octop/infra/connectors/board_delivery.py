"""Private Feishu delivery with an acknowledged result, or a dashboard notice."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from octop.infra.auth.enterprise import client_for

logger = logging.getLogger(__name__)


async def send_private_alert(server: Any, uid: int, subject: str, message: str) -> bool:
    """Never send to a saved chat, last session, shared agent, or user-selected recipient."""
    gateway = getattr(server.app_runtime, "gateway", None)
    if not gateway or not gateway.channel_manager:
        return False

    def owned_channels() -> list[str]:
        services = server.services
        user = services.user_repo.get(uid)
        if not user or user.disabled:
            return []
        primary = server.app_runtime.agent_registry.teams.primary_expert_for_user(uid)
        agents = services.agent_repo.list_by_user(uid, include_disabled=False)
        return [
            row.channel_id
            for agent in sorted(
                agents, key=lambda a: primary is None or a.agent_id != primary.agent_id
            )
            for row in services.repos.channel_repo.list_by_agent(
                agent.agent_id, include_disabled=False
            )
            if row.kind == "feishu" and row.user_id == uid
        ]

    try:
        async with asyncio.timeout(20):
            channels = await asyncio.to_thread(owned_channels)
            for cid in channels:
                status = gateway.get_runtime_status(cid)
                if not status or not status.connected:
                    continue
                client = client_for(server)
                recipient = await client.board_recipient(uid, subject) if client else None
                if not recipient or cid not in await asyncio.to_thread(owned_channels):
                    return False
                channel = gateway.channel_manager.get_channel(cid)
                if not channel or channel.channel_type != "feishu":
                    return False
                # The generic push_text discards the API result even for a rejected
                # message. Use the existing Feishu adapter's acknowledged send.
                result = await channel._send_message(
                    receive_id=recipient,
                    receive_id_type="union_id",
                    msg_type="text",
                    content=json.dumps({"text": message}, ensure_ascii=False),
                )
                return bool(result.get("code") == 0)
    except Exception as exc:
        logger.warning("Private board delivery unavailable (%s)", type(exc).__name__)
    return False


async def notify_app(server: Any, uid: int) -> None:
    # Never place business data on a socket. Fetch unread items with current grants.
    gateway = getattr(server.app_runtime, "gateway", None)
    if gateway:
        try:
            await gateway.ws_hub.push_to_user(uid, {"type": "board_notice"})
        except Exception as exc:
            logger.warning("Board notification deferred until reconnect (%s)", type(exc).__name__)
