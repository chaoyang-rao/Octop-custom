"""User-visible collaboration lifecycle, independent of transport/model turns."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from langchain_core.messages import AIMessage, message_to_dict

from octop.i18n import tr
from octop.infra.agents.teams.dialogue import ROUND_KEY, TeamReports, scope_summary_id
from octop.infra.agents.teams.service import is_team_agent
from octop.infra.gateway.process.message_keys import CHECKPOINT_TS_KEY
from octop.infra.history.projection import message_inputs
from octop.infra.history.service import HistoryArchive
from octop.infra.tasks.coordinator import scope_signature
from octop.infra.tasks.models import TERMINAL_STATES
from octop.infra.utils.locale import DEFAULT_LOCALE


async def conversation_statuses(server: Any, user_id: int, thread_ids: list[str]) -> dict[str, Any]:
    service = getattr(getattr(server, "task_manager", None), "_conversations", None)
    return (
        await service.statuses(user_id, thread_ids)
        if isinstance(service, TaskConversations)
        else {}
    )


async def delegation_pending(server: Any, user_id: int, thread_id: str) -> bool:
    service = getattr(getattr(server, "task_manager", None), "_conversations", None)
    return (
        await service.pending_delegation(user_id, thread_id)
        if isinstance(service, TaskConversations)
        else False
    )


async def cancel_conversation(server: Any, user_id: int, thread_id: str) -> None:
    service = getattr(getattr(server, "task_manager", None), "_conversations", None)
    if isinstance(service, TaskConversations):
        await service.cancel(user_id, thread_id)


class TaskConversations:
    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self._last: dict[str, tuple[int, dict[str, Any]]] = {}
        self._starts: dict[tuple[str, int], float] = {}

    async def delivered(self, scope: dict[str, Any], thread_id: str) -> bool:
        from octop.infra.tasks.rooms import _legacy_review_id

        known = await asyncio.to_thread(
            self.manager._repos.thread_message_repo.message_roles,
            thread_id,
            [
                scope_summary_id(
                    scope["scope_id"], scope.get("last_signature") or "", scope.get("summary") or ""
                ),
                _legacy_review_id(scope),
            ],
        )
        if "ai" in known.values():
            return True
        return await asyncio.to_thread(
            self.manager._repos.thread_message_repo.has_scope_reply,
            thread_id,
            str(scope["scope_id"]),
        )

    def inbox_jobs(self, user_id: int, thread_id: str) -> list[Any]:
        harness = getattr(self.manager._agents, "harness_manager", None)
        inbox = getattr(getattr(harness, "team", None), "inbox", None)
        if inbox is None:
            return []
        return [
            job
            for job in inbox.list()
            if str(job.user_id) == str(user_id)
            and job.source_thread_id == thread_id
            and job.status in {"queued", "running", "replying"}
            and not job.metadata.get("octop_team_host_published")
        ]

    async def statuses(self, user_id: int, thread_ids: list[str]) -> dict[str, Any]:
        owned: dict[str, dict[str, Any]] = {}
        threads = {}
        for tid in thread_ids:
            row = await asyncio.to_thread(self.manager._repos.thread_repo.get, tid)
            if row is not None and row.user_id == user_id:
                threads[tid] = row
                owned[tid] = {"active": False, "phase": "idle", "completed": 0, "total": 0}
        scopes = await asyncio.to_thread(
            self.manager._repos.task_coordination_repo.conversation_scopes, user_id, list(owned)
        )
        for scope in scopes:
            if scope.get("parent_task_id") and not await self.manager._room_parent_current(scope):
                continue
            if not scope.get("room_thread_id") and not is_team_agent(
                await asyncio.to_thread(self.manager._agents.get_row, scope["origin_agent_id"])
            ):
                continue
            members = await asyncio.to_thread(
                self.manager._repos.task_coordination_repo.members, scope["scope_id"]
            )
            terminal = sum(item["state"] in TERMINAL_STATES for item in members)
            done = sum(item["state"] == "completed" for item in members)
            complete = (
                scope["state"] == "idle"
                and scope.get("decision") == "ready"
                and scope.get("last_signature") == scope_signature(scope, members)
            )
            for tid in {scope["origin_thread_id"], scope.get("room_thread_id")} & owned.keys():
                if scope["state"] == "stopped":
                    continue
                delivered = False
                if complete:
                    delivered = await self.delivered(scope, tid)
                if complete and delivered:
                    continue
                status = owned[tid]
                status["active"] = True
                status["completed"] += done
                status["total"] += len(members)
                phase = (
                    "waiting_user"
                    if scope["state"] in {"needs_user", "interrupted"}
                    else "working"
                    if terminal < len(members)
                    or self.manager._rooms.has_pending_peers(scope["scope_id"])
                    else "summarizing"
                )
                if status["phase"] != "working":
                    status["phase"] = phase
        for tid, status in owned.items():
            jobs = self.inbox_jobs(user_id, tid)
            if jobs:
                status["active"] = True
                status["phase"] = (
                    "summarizing" if all(job.status == "replying" for job in jobs) else "working"
                )
                harness = self.manager._agents.harness_manager
                reports = getattr(harness.team.inbox, "_octop_team_reports", None)
                collected = reports.read(jobs[0]) if isinstance(reports, TeamReports) else []
                status["total"] += len(
                    {job.id for job in jobs} | {item["job_id"] for item in collected}
                )
                status["completed"] += sum(
                    bool(item.get("result")) and not item.get("error") for item in collected
                )
            pending = getattr(
                getattr(
                    getattr(self.manager._gateway.processor, "hitl_coordinator", None),
                    "store",
                    None,
                ),
                "pending_thread_ids",
                None,
            )
            if (
                status["active"]
                and callable(pending)
                and tid in pending(agent_id=threads[tid].agent_id, user_id=user_id)
            ):
                status["phase"] = "waiting_user"
            status["updated_at"] = int(time.time() * 1000)
        return owned

    async def pending_delegation(self, user_id: int, thread_id: str) -> bool:
        """True while a direct-chat delegated scope still owes its final reply."""
        scopes = await asyncio.to_thread(
            self.manager._repos.task_coordination_repo.conversation_scopes, user_id, [thread_id]
        )
        for scope in scopes:
            if scope.get("origin_thread_id") != thread_id:
                continue
            if scope.get("state") in {"stopped", "needs_user", "interrupted"}:
                continue
            if scope.get("parent_task_id") and not await self.manager._room_parent_current(scope):
                continue
            members = await asyncio.to_thread(
                self.manager._repos.task_coordination_repo.members, scope["scope_id"]
            )
            complete = (
                scope["state"] == "idle"
                and scope.get("decision") == "ready"
                and scope.get("last_signature") == scope_signature(scope, members)
            )
            if complete and await self.delivered(scope, thread_id):
                continue
            return True
        return False

    async def refresh(self, user_id: int, thread_ids: list[str]) -> None:
        for tid, snapshot in (await self.statuses(user_id, thread_ids)).items():
            value = {key: item for key, item in snapshot.items() if key != "updated_at"}
            previous = self._last.get(tid)
            if previous is None and not value["active"]:
                continue
            if previous is not None and previous[1] == value:
                continue
            self._last[tid] = (user_id, value)
            await self.manager._gateway.ws_hub.push_to_thread(
                tid, {"type": "collaboration_status", "thread_id": tid, **snapshot}
            )
            if not value["active"]:
                self._last.pop(tid, None)

    async def publish_progress(
        self, user_id: int, agent_id: str, thread_id: str, message: AIMessage
    ) -> None:
        thread = await asyncio.to_thread(self.manager._repos.thread_repo.get, thread_id)
        if thread is None or thread.user_id != user_id or thread.agent_id != agent_id:
            return
        if not (await self.statuses(user_id, [thread_id])).get(thread_id, {}).get("active"):
            return
        message.additional_kwargs.setdefault(CHECKPOINT_TS_KEY, int(time.time() * 1000))
        archive = getattr(self.manager._agents, "history_archive", None)
        if isinstance(archive, HistoryArchive):
            added = await asyncio.to_thread(
                archive.append_display_message, agent_id, thread_id, message_to_dict(message)
            )
        else:
            added = await asyncio.to_thread(
                self.manager._repos.thread_message_repo.append_if_ready,
                thread_id,
                message_inputs([message]),
            )
        if added:
            publisher = getattr(
                getattr(self.manager._gateway.processor, "teams", None), "_push_room_snapshot", None
            )
            if callable(publisher):
                await publisher(
                    thread_id,
                    str(message.additional_kwargs["speaker_agent_id"]),
                    str(message.content),
                )

    async def observe(self, scope: dict[str, Any], room: dict[str, Any] | None) -> None:
        tids = list({scope["origin_thread_id"], (room or {}).get("thread_id")} - {None, ""})
        await self.refresh(scope["user_id"], tids)
        if scope["state"] in {"stopped", "needs_user", "interrupted"} or not room:
            self._starts.pop((scope["scope_id"], int(scope.get("resume_seq") or 0)), None)
            return
        status = (await self.statuses(scope["user_id"], [room["thread_id"]])).get(room["thread_id"])
        if not status or not status["active"] or status["phase"] == "waiting_user":
            self._starts.pop((scope["scope_id"], int(scope.get("resume_seq") or 0)), None)
            return
        key = (scope["scope_id"], int(scope.get("resume_seq") or 0))
        started = self._starts.setdefault(
            key, float((scope.get("updated_at") if key[1] else scope["created_at"]) or time.time())
        )
        elapsed = time.time() - started
        if elapsed < 180:
            return
        slot = 1 if elapsed < 300 else 2 + int((elapsed - 300) // 300)
        locale = self.manager._locales.get(scope["user_id"], DEFAULT_LOCALE)
        primary = await asyncio.to_thread(
            self.manager._agents.teams.require_primary, scope["user_id"]
        )
        text = tr(
            "teams.progress_summarizing"
            if status["phase"] == "summarizing"
            else "teams.progress_working",
            locale,
            done=status["completed"],
            total=status["total"],
        )
        message = AIMessage(
            id=f"team-progress:{key[0]}:{key[1]}:{slot}",
            content=text,
            additional_kwargs={
                "speaker_agent_id": primary.agent_id,
                "team_final": False,
                "team_progress": True,
            },
        )
        await self.publish_progress(scope["user_id"], room["agent_id"], room["thread_id"], message)

    async def refresh_inbox(self) -> None:
        candidates = {(uid, tid) for tid, (uid, value) in self._last.items() if value["active"]}
        harness = getattr(self.manager._agents, "harness_manager", None)
        inbox = getattr(getattr(harness, "team", None), "inbox", None)
        if inbox is not None:
            for job in inbox.list():
                if str(job.user_id).isdigit() and job.source_thread_id:
                    candidates.add((int(job.user_id), job.source_thread_id))
        for uid, tid in candidates:
            await self.refresh(uid, [tid])
            jobs = self.inbox_jobs(uid, tid)
            if not jobs:
                self._starts = {
                    key: value
                    for key, value in self._starts.items()
                    if not key[0].startswith(f"inbox:{tid}:")
                }
                continue
            thread = await asyncio.to_thread(self.manager._repos.thread_repo.get, tid)
            if thread is None or not is_team_agent(
                await asyncio.to_thread(self.manager._agents.get_row, thread.agent_id)
            ):
                continue
            scopes = await asyncio.to_thread(
                self.manager._repos.task_coordination_repo.conversation_scopes, uid, [tid]
            )
            task_scope_active = False
            for scope in scopes:
                members = await asyncio.to_thread(
                    self.manager._repos.task_coordination_repo.members, scope["scope_id"]
                )
                if scope["state"] != "stopped" and not (
                    scope["state"] == "idle"
                    and scope.get("decision") == "ready"
                    and scope.get("last_signature") == scope_signature(scope, members)
                    and await self.delivered(scope, tid)
                ):
                    task_scope_active = True
                    break
            if task_scope_active:
                continue
            status = (await self.statuses(uid, [tid]))[tid]
            if status["phase"] == "waiting_user":
                continue
            nonce = str(jobs[0].metadata.get(ROUND_KEY) or jobs[0].source_agent_id)
            key = (f"inbox:{tid}:{nonce}", 0)
            start = self._starts.setdefault(key, min(job.created_at.timestamp() for job in jobs))
            elapsed = time.time() - start
            if elapsed < 180:
                continue
            slot = 1 if elapsed < 300 else 2 + int((elapsed - 300) // 300)
            locale = self.manager._locales.get(uid, DEFAULT_LOCALE)
            primary = await asyncio.to_thread(self.manager._agents.teams.require_primary, uid)
            text = tr(
                "teams.progress_summarizing"
                if status["phase"] == "summarizing"
                else "teams.progress_working",
                locale,
                done=status["completed"],
                total=status["total"],
            )
            await self.publish_progress(
                uid,
                thread.agent_id,
                tid,
                AIMessage(
                    id=f"team-progress:{key[0]}:{slot}",
                    content=text,
                    additional_kwargs={
                        "speaker_agent_id": primary.agent_id,
                        "team_final": False,
                        "team_progress": True,
                    },
                ),
            )

    async def cancel(self, user_id: int, thread_id: str) -> None:
        thread = await asyncio.to_thread(self.manager._repos.thread_repo.get, thread_id)
        if thread is None or thread.user_id != user_id:
            return
        scopes = await asyncio.to_thread(
            self.manager._repos.task_coordination_repo.conversation_scopes, user_id, [thread_id]
        )
        for scope in scopes:
            members = await asyncio.to_thread(
                self.manager._repos.task_coordination_repo.members, scope["scope_id"]
            )
            if (
                scope["state"] == "idle"
                and scope.get("decision") == "ready"
                and scope.get("last_signature") == scope_signature(scope, members)
                and await self.delivered(scope, thread_id)
            ):
                continue
            if scope["state"] != "stopped":
                await self.manager._coordinator.stop_scope(scope)
        harness = getattr(self.manager._agents, "harness_manager", None)
        inbox = getattr(getattr(harness, "team", None), "inbox", None)
        if inbox is not None:
            for job in self.inbox_jobs(user_id, thread_id):
                inbox.cancel(job.id)
        await self.refresh(user_id, [thread_id])
