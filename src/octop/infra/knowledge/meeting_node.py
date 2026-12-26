"""Private durable outbox for gateway transcript snapshots on member devices."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any
from urllib.parse import quote

from octop_gateway.channels.feishu_transcripts import MeetingTranscriptArchive

from octop.i18n import tr
from octop.infra.auth.enterprise import SHARED_MEETING_INTAKE_SECRET, client_for
from octop.infra.enterprise_resources.models import canonical, digest
from octop.infra.knowledge.meeting_materials import (
    NATIVE_WAIT_SECONDS,
    MeetingSupplement,
    needs_native_materials,
    read_supplement,
)
from octop.infra.knowledge.meetings import MeetingSubmission, meetings_for, user_identity
from octop.infra.knowledge.shared_feishu_meetings import SharedMeetingArchiveBackend
from octop.infra.knowledge.shared_feishu_summary_push import SharedFeishuSummaryPush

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
            {"user_id": row.user_id, "submission": submission.model_dump(exclude_none=True)}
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
                    await client.submit_meeting_record(
                        user, submission.model_dump(exclude_none=True)
                    )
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

        await self._flush_shared_archive()

    async def _flush_shared_archive(self, *, summaries_only: bool = False) -> None:
        group = self.services.config.shared_feishu_meetings
        if group is None:
            return
        secret = await asyncio.to_thread(
            self.services.secret_repo.get, SHARED_MEETING_INTAKE_SECRET
        )
        if not secret and group.knowledge_intake is None:
            return
        intake = group.knowledge_intake
        client = client_for(self.server)
        channel = await asyncio.to_thread(self.services.repos.channel_repo.get, group.channel_id)
        if client is None or channel is None or not channel.enabled or channel.kind != "feishu":
            return
        channel_config = json.loads(channel.config_json)
        if (
            channel_config.get("app_id") != group.app_id
            or channel_config.get("shared_meeting_only") is not True
        ):
            return
        push_after = 0
        token = ""
        if secret:
            token = secret.decode()
            access = await client.shared_meeting_intake(token)
            inviters = access["inviter_open_ids"]
            destination = access["kb_id"]
            completed_after = access["completed_after"]
            push_after = access.get("summary_push_after") or 0
            send = partial(client.submit_shared_meeting_record, token)
        elif intake is not None:
            row = await asyncio.to_thread(self.services.user_repo.get, channel.user_id)
            if row is None or row.disabled:
                return
            inviters = [intake.inviter_open_id]
            destination = intake.enterprise_subject
            completed_after = intake.completed_after
            send = partial(
                client.submit_meeting_record,
                user_identity(row),
                expected_subject=intake.enterprise_subject,
            )
        else:
            return
        if not inviters:
            return
        push = SharedFeishuSummaryPush(
            group, channel_config, self.services.settings_repo, client, token
        )
        try:
            await self._process_shared_records(
                channel.agent_id,
                destination,
                inviters,
                completed_after,
                push_after,
                send,
                push,
                summaries_only=summaries_only,
            )
        finally:
            await push.close()

    async def _process_shared_records(
        self,
        agent_id: str,
        destination: str,
        inviters: list[str],
        completed_after: int,
        push_after: int,
        send: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        push: SharedFeishuSummaryPush,
        *,
        summaries_only: bool,
    ) -> None:
        archive = MeetingTranscriptArchive(push.group.app_id)
        backend = SharedMeetingArchiveBackend(self.files, push.group)
        for key in await backend.keys():
            if _RECORD.fullmatch(key) is None:
                continue
            meeting_id = key.split("/")[-2]
            inviter = next(
                (
                    actor
                    for actor in inviters
                    if key == archive.key(actor, meeting_id, "record.json")
                ),
                None,
            )
            if inviter is None:
                continue
            try:
                record = await archive.load(backend, inviter, meeting_id)
                if (
                    not record
                    or record.get("status") not in {"ended", "stopped"}
                    or record.get("admitted") is not True
                    or record["stopped_at"] < completed_after
                ):
                    continue
                submission = MeetingSubmission.model_validate(
                    {"agent_id": agent_id, "record": record}
                ).model_dump(exclude_none=True)
                fingerprint = digest([destination, submission]).encode()
                ack_key = archive.key(inviter, meeting_id, "knowledge-ack")
                ack = await backend.read(ack_key) if await backend.exists(ack_key) else None
                if ack != fingerprint:
                    if summaries_only:
                        continue
                    if needs_native_materials(record):
                        if record["status"] == "stopped" and (
                            not push_after or record["stopped_at"] < push_after
                        ):
                            continue
                        native = await self._supplement(record, push, fingerprint)
                        if native is None:
                            continue
                        submission["native"] = native.model_dump()
                        if record["status"] == "stopped":
                            # The capture stopped early. Feishu independently confirmed the end.
                            submission["record"].update(status="ended", stopped_at=native.ended_at)
                        submission = MeetingSubmission.model_validate(submission).model_dump()
                        if await archive.load(backend, inviter, meeting_id) != record:
                            continue
                    await send(submission)
                    await backend.save(fingerprint, ack_key)
                if push_after and record["stopped_at"] >= push_after:
                    await push.deliver(record, inviters)
            except Exception:
                logger.warning("Shared Feishu meeting knowledge delivery deferred: %s", meeting_id)

    async def _supplement(
        self, record: dict[str, Any], push: SharedFeishuSummaryPush, fingerprint: bytes
    ) -> MeetingSupplement | None:
        # Use the capture fingerprint to share retries across restarts and workers.
        key = "knowledge.meetings.native.retry." + fingerprint.decode()
        settings = self.services.settings_repo
        prior = await asyncio.to_thread(settings.get, key)
        now = time.time()
        if prior and float(prior) > now:
            return None
        deadline = record["stopped_at"] + NATIVE_WAIT_SECONDS
        next_try = min(now + 60, deadline) if now < deadline else now + 60
        if not await asyncio.to_thread(settings.compare_and_set, key, prior, str(next_try)):
            return None
        mid = record["meeting_id"]
        selected = await read_supplement(push.bot, record, now)
        if not selected:
            logger.info("Awaiting Feishu materials for incomplete meeting %s", mid)
        return selected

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
