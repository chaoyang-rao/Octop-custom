"""Product-specific coordinator instructions for durable expert tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from deepagents.middleware._utils import append_to_system_message
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from octop_harness.middleware.runtime import runtime_config

from octop.i18n import tr
from octop.infra.agents.teams.primary import current_primary_room, request_user_id
from octop.infra.tasks.handoff import excerpt
from octop.infra.tasks.scope import current_coordinator_scope
from octop.infra.utils.locale import DEFAULT_LOCALE


class TaskDispatchMiddleware(AgentMiddleware[Any, Any]):
    def __init__(self, teams: Any, manager_for: Callable[[], Any]) -> None:
        self._teams = teams
        self._manager_for = manager_for

    def _with_briefing(self, request: ModelRequest) -> ModelRequest:
        cfg = runtime_config(request).get("configurable") or {}
        quick = (
            _quick_overview_messages(request)
            if current_coordinator_scope() is None
            and cfg.get("conversation_mode") not in {"ask", "plan"}
            else None
        )
        if quick is not None:
            return request.override(
                messages=quick,
                tools=[],
                tool_choice=None,
                system_message=append_to_system_message(
                    request.system_message,
                    tr("teams.overview.final_briefing", str(cfg.get("locale") or DEFAULT_LOCALE)),
                ),
            )
        user_id = request_user_id({"configurable": cfg})
        if user_id is None:
            return request
        manager = self._manager_for()
        room = current_primary_room()
        actor = str(cfg.get("agent_id") or "")
        owner = (
            room.team_id
            if room
            and room.primary_id == actor
            and room.thread_id == str(cfg.get("thread_id") or "")
            else actor
        )
        coordination = current_coordinator_scope()
        if (
            coordination is not None
            and coordination.user_id == user_id
            and coordination.origin_agent_id == owner
            and coordination.origin_thread_id == str(cfg.get("thread_id") or "")
        ):
            from octop.infra.tasks.overview import shared_scope

            if manager is not None and shared_scope(manager, coordination.scope_id):
                scope = manager._repos.task_coordination_repo.get(coordination.scope_id)
                return request.override(
                    messages=_discussion_round_messages(
                        request.messages,
                        coordination,
                        str((scope or {}).get("source_message_id") or ""),
                    ),
                    system_message=append_to_system_message(
                        request.system_message,
                        tr(
                            "teams.overview.discussion_moderator",
                            str(cfg.get("locale") or DEFAULT_LOCALE),
                        ),
                    ),
                )
            return request
        overview_enabled = False
        if (
            manager is not None
            and room is not None
            and room.user_id == user_id
            and room.primary_id == actor
            and cfg.get("conversation_mode") not in {"ask", "plan"}
        ):
            team = manager._repos.agent_repo.get(room.team_id)
            if (
                team is not None
                and team.user_id == user_id
                and team.kind == "team"
                and team.enabled
            ):
                try:
                    overview = json.loads(team.config_json or "{}").get("quick_overview")
                except (TypeError, ValueError):
                    overview = None
                overview_enabled = isinstance(overview, dict) and overview.get("enabled") is True
        if not overview_enabled:
            request = request.override(
                tools=[
                    tool for tool in request.tools if getattr(tool, "name", None) != "team_overview"
                ]
            )
        task = (
            manager.bound_task(owner, user_id, str(cfg.get("thread_id") or ""))
            if manager is not None
            else None
        )
        if task is not None:
            from octop.infra.tasks.overview import review_evidence

            if review_evidence(task) is not None:
                question = next(
                    (m for m in reversed(request.messages) if isinstance(m, HumanMessage)), None
                )
                return request.override(
                    messages=[question] if question is not None else request.messages,
                    tools=[],
                    tool_choice=None,
                    system_message=append_to_system_message(
                        request.system_message,
                        tr("tasks.handoff_briefing", str(cfg.get("locale") or DEFAULT_LOCALE))
                        + "\n\n"
                        + tr(
                            "teams.overview.discussion_execution",
                            str(cfg.get("locale") or DEFAULT_LOCALE),
                        ),
                    ),
                )
            text = tr("tasks.execution_briefing", str(cfg.get("locale") or DEFAULT_LOCALE))
            text += "\n\n" + tr("tasks.handoff_briefing", str(cfg.get("locale") or DEFAULT_LOCALE))
            dispatch = manager._repos.task_dispatch_repo.get(task.task_id)
            binding = (
                manager._repos.task_coordination_repo.room(dispatch["scope_id"])
                if dispatch and dispatch.get("scope_id")
                else None
            )
            if binding and binding.get("agent_id") and binding.get("thread_id"):
                text += "\n\n" + tr(
                    "teams.discussion_member_briefing", str(cfg.get("locale") or DEFAULT_LOCALE)
                )
                text += "\n\n" + tr(
                    "tasks.rooms.executor_briefing",
                    str(cfg.get("locale") or DEFAULT_LOCALE),
                    agent_id=binding["agent_id"],
                    thread_id=binding["thread_id"],
                )
            return request.override(
                system_message=append_to_system_message(request.system_message, text)
            )
        if manager is not None:
            peer_goal = manager._repos.task_coordination_repo.scope_for_peer_thread(
                user_id, str(cfg.get("thread_id") or ""), include_closed=True
            )
            if peer_goal is not None:
                text = tr(
                    "tasks.rooms.consultant_briefing", str(cfg.get("locale") or DEFAULT_LOCALE)
                )
                text += "\n\n" + tr(
                    "teams.discussion_member_briefing", str(cfg.get("locale") or DEFAULT_LOCALE)
                )
                binding = manager._repos.task_coordination_repo.room(peer_goal["scope_id"])
                if binding and binding.get("agent_id") and binding.get("thread_id"):
                    text += "\n\n" + tr(
                        "tasks.rooms.executor_briefing",
                        str(cfg.get("locale") or DEFAULT_LOCALE),
                        agent_id=binding["agent_id"],
                        thread_id=binding["thread_id"],
                    )
                return request.override(
                    system_message=append_to_system_message(request.system_message, text)
                )
        primary = self._teams.primary_expert_for_user(user_id)
        if primary is None or primary.agent_id != cfg.get("agent_id"):
            return request
        text = tr("tasks.dispatch_briefing", str(cfg.get("locale") or DEFAULT_LOCALE))
        text += "\n\n" + tr("tasks.handoff_briefing", str(cfg.get("locale") or DEFAULT_LOCALE))
        if room is None and not cfg.get("octop_team_id"):
            text += "\n\n" + tr(
                "teams.discussion_host_briefing", str(cfg.get("locale") or DEFAULT_LOCALE)
            )
        if manager is not None:
            goal = manager._repos.task_coordination_repo.scope_for_room(
                user_id, str(cfg.get("thread_id") or ""), include_stopped=True
            )
            if goal is not None:
                members = manager._repos.task_coordination_repo.members(goal["scope_id"])
                text += (
                    "\n\n"
                    + tr("tasks.rooms.group_briefing", str(cfg.get("locale") or DEFAULT_LOCALE))
                    + "\n"
                    + json.dumps(
                        {
                            "scope_id": goal["scope_id"],
                            "state": goal["state"],
                            "original_user_goal": excerpt(str(goal["goal_text"]), 6000),
                            "user_followup": excerpt(str(goal.get("user_input") or ""), 2000),
                            "original_conversation": {
                                "agent_id": goal["origin_agent_id"],
                                "thread_id": goal["origin_thread_id"],
                            },
                            "tasks": [
                                {
                                    key: item[key]
                                    for key in ("task_id", "agent_id", "title", "state", "attempt")
                                }
                                for item in members[:32]
                            ],
                            "omitted_tasks_count": max(0, len(members) - 32),
                        },
                        ensure_ascii=False,
                    ).replace("<", "\\u003c")
                )
                if goal["state"] in {"pending", "running", "needs_user"}:
                    from octop.infra.tasks.overview import shared_scope

                    if shared_scope(manager, goal["scope_id"]):
                        text += "\n\n" + tr(
                            "teams.overview.discussion_moderator",
                            str(cfg.get("locale") or DEFAULT_LOCALE),
                        )
            if overview_enabled:
                text += "\n\n" + tr(
                    "teams.overview.routing", str(cfg.get("locale") or DEFAULT_LOCALE)
                )
        return request.override(
            system_message=append_to_system_message(request.system_message, text)
        )

    def wrap_model_call(self, request: ModelRequest, handler: Any) -> ModelResponse:
        return self._tag_review(request, handler(self._with_briefing(request)))

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> ModelResponse:
        enriched = await asyncio.to_thread(self._with_briefing, request)
        return self._tag_review(request, await handler(enriched))

    def _tag_review(self, request: ModelRequest, response: ModelResponse) -> ModelResponse:
        context = current_coordinator_scope()
        cfg = runtime_config(request).get("configurable") or {}
        room = current_primary_room()
        actor = str(cfg.get("agent_id") or "")
        owner = (
            room.team_id
            if room
            and room.primary_id == actor
            and room.thread_id == str(cfg.get("thread_id") or "")
            else actor
        )
        if (
            context is None
            or context.user_id != request_user_id({"configurable": cfg})
            or context.origin_agent_id != owner
            or context.origin_thread_id != str(cfg.get("thread_id") or "")
        ):
            return response
        return replace(
            response,
            result=[
                message.model_copy(
                    update={
                        "additional_kwargs": {
                            **message.additional_kwargs,
                            "octop_task_scope_id": context.scope_id,
                        }
                    }
                )
                for message in response.result
            ],
        )


def _discussion_round_messages(
    messages: list[Any], context: Any, source_message_id: str
) -> list[Any]:
    """Keep this authenticated review event, replies and user input; archive stays intact."""
    identity = hashlib.sha256(
        json.dumps(
            [context.scope_id, context.active_signature, context.system_prompt], ensure_ascii=False
        ).encode()
    ).hexdigest()
    marker = "coordinator-system:" + identity
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            isinstance(message, SystemMessage)
            and message.id == marker
            and message.additional_kwargs.get("octop_coordinator_scope_id") == context.scope_id
        ):
            source = next(
                (
                    i
                    for i, m in enumerate(messages[:index])
                    if isinstance(m, HumanMessage) and m.id == source_message_id
                ),
                None,
            )
            humans = (
                [m for m in messages[source:index] if isinstance(m, HumanMessage)]
                if source is not None
                else [m for m in messages[:index] if isinstance(m, HumanMessage)][-1:]
            )
            return [*humans, *messages[index:]]
    return messages


def _quick_overview_messages(request: ModelRequest) -> list[Any] | None:
    """Project only this trusted, single-tool overview step; never alter history."""
    messages = request.messages
    if len(messages) < 3 or not isinstance(messages[-1], ToolMessage):
        return None
    result = messages[-1]
    call = messages[-2]
    if result.name != "team_overview" or not isinstance(result.content, str):
        return None
    if not isinstance(call, AIMessage) or len(call.tool_calls) != 1:
        return None
    tool = call.tool_calls[0]
    if tool.get("name") != "team_overview" or tool.get("id") != result.tool_call_id:
        return None
    try:
        payload = json.loads(result.content)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("mode") != "realtime_team_overview":
        return None
    user = next((m for m in reversed(messages[:-2]) if isinstance(m, HumanMessage)), None)
    return [user, call, result] if user is not None else None
