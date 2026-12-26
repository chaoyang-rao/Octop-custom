"""Deliver ready summaries to permitted attendees with durable send receipts."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any

from octop_gateway.channels.feishu import FeishuChannel, FeishuConfig
from octop_gateway.channels.feishu_minutes_card import (
    build_meeting_minutes_card,
    strip_meeting_source_markers,
)
from octop_gateway.channels.feishu_shared_meetings import verified_meeting_people
from octop_gateway.models import InboundMessage, MessageEvent

from octop.infra.enterprise_resources.models import canonical, digest

if TYPE_CHECKING:
    from octop.config import SharedFeishuMeetingsConfig
    from octop.infra.auth.enterprise import EnterpriseClient
    from octop.infra.db.repos.settings import SettingsRepo

logger = logging.getLogger(__name__)
_PREFIX = "knowledge.meetings.summary_push."
# Keep retries inside Feishu's one-hour send deduplication window.
_MAX_RETRY_AGE = 50 * 60
_RETRY_DELAY = 30


def _card(summary: str, topic: str, people: dict[str, dict[str, str]]) -> dict[str, Any]:
    text = re.sub(r"\[([^\]\n]+)\]\(https?://[^)\n]+\)", r"\1", summary.strip())
    structured = build_meeting_minutes_card(text, people=people)
    if structured is not None:
        return structured
    return {
        "schema": "2.0",
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": (topic or "会议摘要")[:100]},
        },
        "body": {
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "plain_text",
                        "content": strip_meeting_source_markers(text)[:6000],
                    },
                }
            ]
        },
    }


def meeting_bot(channel_config: dict[str, Any]) -> FeishuChannel:
    """Use the configured app for REST requests without opening another event socket."""

    async def unused_processor(_message: InboundMessage) -> AsyncIterator[MessageEvent]:
        events: tuple[MessageEvent, ...] = ()
        for event in events:
            yield event

    return FeishuChannel(unused_processor, FeishuConfig.from_dict(channel_config))


class SharedFeishuSummaryPush:
    def __init__(
        self,
        group: SharedFeishuMeetingsConfig,
        channel_config: dict[str, Any],
        settings: SettingsRepo,
        client: EnterpriseClient,
        token: str,
    ) -> None:
        self.settings = settings
        self.client = client
        self.token = token
        self.group = group

        self.bot = meeting_bot(channel_config)

    async def deliver(self, record: dict[str, Any], authorized: list[str]) -> None:
        meeting_id = record["meeting_id"]
        meeting_key = [self.group.tenant_key, self.group.app_id, meeting_id]
        completed = _PREFIX + "done." + digest(meeting_key)
        if await asyncio.to_thread(self.settings.get, completed):
            return
        roster = await self.bot.finished_meeting_attendees(meeting_id)
        if roster is None:
            return
        recipients = roster.intersection(authorized)
        people: dict[str, dict[str, str]] | None = None

        async def build_card(summary: str) -> dict[str, Any]:
            nonlocal people
            # Resolve once, only when an authorized recipient has a ready summary.
            if people is None and re.search(
                r"(?:负责人|责任人|Owner)(?:\*\*)?[:：]", summary, re.I
            ):
                people = await verified_meeting_people(
                    self.bot, record, roster, directory_ids=set(authorized)
                )
            return _card(summary, record.get("topic") or "", people or {})

        complete = True
        for recipient in sorted(recipients):
            try:
                receipt = digest([*meeting_key, recipient])
                if not await self._deliver_one(record, recipient, receipt, build_card):
                    complete = False
            except Exception:
                complete = False
                logger.warning(
                    "Feishu meeting summary delivery deferred: meeting_id=%s", meeting_id
                )
        if complete:
            await asyncio.to_thread(self.settings.set, completed, "1")

    async def _deliver_one(
        self,
        record: dict[str, Any],
        recipient: str,
        receipt: str,
        build_card: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> bool:
        key = _PREFIX + "sent." + receipt
        previous = await asyncio.to_thread(self.settings.get, key)
        state = json.loads(previous or "{}")
        now = int(time.time())
        if state.get("status") in {"sent", "unavailable", "uncertain"}:
            return True
        if now - state.get("last_attempt", 0) < _RETRY_DELAY:
            return False
        first_attempt = state.get("first_attempt", now)
        if now - first_attempt >= _MAX_RETRY_AGE:
            terminal = canonical(dict(state, status="uncertain"))
            return await asyncio.to_thread(self.settings.compare_and_set, key, previous, terminal)
        allowed = await self.client.shared_meeting_summary(
            self.token, record["meeting_id"], record["inviter_id"], recipient
        )
        summary = allowed.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return False
        card = await build_card(summary)
        attempt = {"status": "pending", "first_attempt": first_attempt, "last_attempt": now}
        claimed = canonical(attempt)
        if not await asyncio.to_thread(self.settings.compare_and_set, key, previous, claimed):
            return False
        async with asyncio.timeout(20):
            result = await self.bot.send_meeting_summary(
                recipient,
                card,
                delivery_key=receipt[:40],
            )
        if result.get("code") == 0:
            attempt["status"] = "sent"
        elif result.get("code") == 230013:
            attempt["status"] = "unavailable"
        else:
            return False
        return await asyncio.to_thread(
            self.settings.compare_and_set, key, claimed, canonical(attempt)
        )

    async def close(self) -> None:
        await self.bot._close_http()
