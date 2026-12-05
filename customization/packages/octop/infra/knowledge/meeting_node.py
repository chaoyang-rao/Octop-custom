"""Private durable outbox for gateway transcript snapshots on member devices."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import Any
from urllib.parse import quote

from octop.i18n import tr
from octop.infra.auth.enterprise import client_for
from octop.infra.enterprise_resources.models import canonical, digest
from octop.infra.knowledge.meetings import MeetingSubmission, meetings_for, user_identity

logger = logging.getLogger(__name__)
NAMESPACE = "meeting_transcript_outbox"
_RECORD = re.compile(r"^feishu-meetings/[0-9a-f]{24}/[0-9a-f]{24}/[0-9]{1,40}/record\.json$")


class MeetingNode:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.services = server.services
        self.files = self.services.control_file_repo
        self._task: asyncio.Task[None] | None = None

    async def capture(self, agent_id: str, data: bytes, key: str) -> None:
        if not _RECORD.fullmatch(key):
            return
        submission = MeetingSubmission.model_validate(
            {"agent_id": agent_id, "record": json.loads(data)}
        )
        if not submission.record.lines:
            return
        row = await asyncio.to_thread(self.services.agent_repo.get, agent_id)
        if row is None:
            return
        payload = canonical(
            {"user_id": row.user_id, "submission": submission.model_dump()}
        ).encode()
        owner = digest(
            [row.user_id, agent_id, submission.record.app_id, submission.record.meeting_id]
        )
        await asyncio.to_thread(
            self.files.replace_tree, NAMESPACE, owner, [("submission.json", payload)]
        )

    async def flush_once(self) -> None:
        for owner in await asyncio.to_thread(self.files.owners, NAMESPACE):
            data = await asyncio.to_thread(self.files.get, NAMESPACE, owner, "submission.json")
            if not data:
                continue
            try:
                saved = json.loads(data)
                ack = await asyncio.to_thread(self.files.get, NAMESPACE, owner, "ack.json")
                if ack and json.loads(ack).get("digest") == digest(saved):
                    continue
                row = await asyncio.to_thread(self.services.user_repo.get, saved["user_id"])
                if row is None or row.disabled:
                    continue
                user = user_identity(row)
                submission = MeetingSubmission.model_validate(saved["submission"])
                client = client_for(self.server)
                if client is not None:
                    await client.submit_meeting_record(user, submission.model_dump())
                elif self.services.config.enterprise_center_enabled:
                    await asyncio.to_thread(meetings_for(self.server).submit, user, submission)
                else:
                    continue
                # Keep the newest snapshot: a later callback can arrive during the HTTP call.
                if (
                    await asyncio.to_thread(self.files.get, NAMESPACE, owner, "submission.json")
                    == data
                ):
                    await asyncio.to_thread(
                        self.files.upsert_file,
                        NAMESPACE,
                        owner,
                        "ack.json",
                        canonical({"digest": digest(saved)}).encode(),
                    )
            except Exception:
                logger.warning("Meeting transcript delivery deferred: %s", owner)

    async def search(self, user_id: int, query: str) -> str:
        row = await asyncio.to_thread(self.services.user_repo.get, user_id)
        if row is None or row.disabled:
            raise PermissionError("department meeting access is unavailable")
        user = user_identity(row)
        client = client_for(self.server)
        if client is not None:
            result = await client.meeting_vault_request(user, "search", {"query": query})
            context = str(result.get("context") or "")
            if context:
                context += (
                    "\n\n"
                    + client.authority
                    + "/enterprise/knowledge?kb="
                    + quote(str(result["kb_id"]), safe="")
                )
        else:
            result = await meetings_for(self.server).search(user, query)
            context = result["context"]
        return context or tr("knowledge.meetings.search_empty", user.locale)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._serve())

    async def _serve(self) -> None:
        while True:
            try:
                await self.flush_once()
            except Exception:
                logger.exception("Meeting transcript outbox deferred")
            await asyncio.sleep(30)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


def meeting_node_for(server: Any) -> MeetingNode:
    node = getattr(server, "_meeting_transcript_node", None)
    if node is None:
        node = MeetingNode(server)
        server._meeting_transcript_node = node
    return node
