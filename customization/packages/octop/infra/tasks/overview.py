"""Shared real-time evidence followed by genuine, owner-scoped expert discussion."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from octop.i18n import tr
from octop.infra.agents.teams.dialogue import member_summary
from octop.infra.tasks.handoff import brief, dumps
from octop.infra.tasks.models import TaskCreate, TaskOptions

REVIEW_MARKER = "[shared overview review]"


def review_evidence(row: Any) -> dict[str, Any] | None:
    try:
        prompt = json.loads(row.prompt)
        if not isinstance(prompt, dict):
            return None
        if REVIEW_MARKER not in prompt.get("constraints", []):
            return None
        evidence = json.loads(prompt["materials"][0])
        if not isinstance(evidence, dict) or not isinstance(evidence.get("source"), dict):
            return None
        if evidence["source"].get("agent_id") != row.agent_id:
            return None
        return evidence
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        return None


def shared_scope(manager: Any, scope_id: str) -> bool:
    return any(
        review_evidence(row) is not None
        for member in manager._repos.task_coordination_repo.members(scope_id)
        if (row := manager._repo.get(member["task_id"])) is not None
    )


def review_options() -> TaskOptions:
    return TaskOptions(mcp_servers=[], skills=[], knowledge_base_ids=[])


def pending_first_review(manager: Any, scope_id: str) -> Any:
    for member in manager._repos.task_coordination_repo.members(scope_id):
        if member["state"] not in {"queued", "running", "waiting", "paused"}:
            continue
        row = manager._repo.get(member["task_id"])
        evidence = review_evidence(row) if row is not None else None
        if evidence is not None and evidence.get("stage") == "review":
            return row
    return None


def review_prompt(evidence: dict[str, Any], *, goal: str, locale: str, reply: str = "") -> str:
    materials = [dumps(evidence)]
    if reply:
        materials.append(reply)
    fields: dict[str, Any] = {
        "goal": goal,
        "constraints": [
            REVIEW_MARKER,
            tr("teams.overview.discussion_readonly", locale),
            tr(
                "teams.overview.discussion_reply" if reply else "teams.overview.discussion_review",
                locale,
            ),
        ],
        "acceptance": [tr("teams.overview.discussion_acceptance", locale)],
        "materials": materials,
    }
    encoded = dumps(fields)
    if json.loads(brief(encoded, source={"task_id": "x" * 100}))["source_required"]:
        source = evidence["source"]
        fields["materials"][0] = dumps(
            {
                **evidence,
                "source": {
                    "agent_id": source["agent_id"],
                    "source": source.get("source", ""),
                    "status": "unavailable",
                    "metrics": {},
                    "warnings": [tr("teams.overview.output_limit", locale)],
                },
            }
        )
        encoded = dumps(fields)
        if json.loads(brief(encoded, source={"task_id": "x" * 100}))["source_required"]:
            raise ValueError("Shared discussion requires an untruncated task brief")
    return encoded


def reply_task(
    manager: Any, scope_id: str, agent_id: str, prompt: str, locale: str
) -> tuple[str, TaskOptions] | None:
    try:
        request = json.loads(prompt)
    except (ValueError, RecursionError):
        return None
    if not isinstance(request, dict) or request.get("kind") != "overview_reply":
        return None
    if not isinstance(request.get("question"), str) or not request["question"].strip():
        return None
    members = manager._repos.task_coordination_repo.members(scope_id)
    quote: dict[str, Any] = {"role": "moderator"}
    for member in members:
        if member["state"] != "completed":
            continue
        actor = manager._repos.agent_repo.get(member["agent_id"])
        if actor is not None and request.get("reply_to") in {actor.agent_id, actor.name}:
            statement = member_summary(str(member.get("result") or ""))
            if not statement:
                continue
            quote = {
                "agent_id": actor.agent_id,
                "name": actor.name,
                "public_statement": statement,
            }
    question = dumps({"question": request["question"], "reply_to": quote})
    for member in reversed(members):
        if member["agent_id"] != agent_id:
            continue
        row = manager._repo.get(member["task_id"])
        evidence = review_evidence(row) if row is not None else None
        if evidence is not None:
            return (
                review_prompt(
                    {**evidence, "stage": "reply"},
                    goal=tr("teams.overview.discussion_reply_goal", locale),
                    locale=locale,
                    reply=question,
                ),
                review_options(),
            )
    return None


async def start_discussion(
    manager: Any,
    *,
    user_id: int,
    team_id: str,
    primary_id: str,
    thread_id: str,
    coordination: dict[str, Any],
    locale: str,
) -> dict[str, Any]:
    async with manager._mutation_locks.setdefault(
        f"overview:{user_id}:{thread_id}", asyncio.Lock()
    ):
        return await _start_discussion(
            manager,
            user_id=user_id,
            team_id=team_id,
            primary_id=primary_id,
            thread_id=thread_id,
            coordination=coordination,
            locale=locale,
        )


async def _start_discussion(
    manager: Any,
    *,
    user_id: int,
    team_id: str,
    primary_id: str,
    thread_id: str,
    coordination: dict[str, Any],
    locale: str,
) -> dict[str, Any]:
    origin = await asyncio.to_thread(manager._origin_thread, user_id, thread_id)
    team = await asyncio.to_thread(manager._owned_agent, team_id, user_id)
    if origin is None or origin.agent_id != team_id or team.kind != "team" or not team.enabled:
        raise manager._error("agent_not_owned", user_id=user_id, status=403)

    def existing() -> dict[str, Any] | None:
        repo = manager._repos.task_coordination_repo
        same_turn = repo.get(coordination["scope_id"])
        scope = same_turn or repo.scope_for_room(user_id, thread_id)
        if scope is None:
            return None
        if scope["user_id"] != user_id:
            raise manager._error("dispatch_context", user_id=user_id, status=403)
        if same_turn is None and scope["state"] in {"idle", "stopped", "interrupted"}:
            return None
        members = manager._repos.task_coordination_repo.members(scope["scope_id"])
        if not members:
            return None
        result = response(scope["scope_id"], members)
        if scope["state"] in {"idle", "stopped", "interrupted"}:
            result.update(
                status="complete" if scope["state"] == "idle" else scope["state"],
                summary=scope.get("summary", ""),
            )
        return result

    def response(scope_id: str, members: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "mode": "interactive_team_overview",
            "status": "pending",
            "scope_id": scope_id,
            "tasks": [
                {key: item[key] for key in ("task_id", "agent_id", "state")} for item in members
            ],
            "guidance": tr("teams.overview.discussion_pending", locale),
        }

    previous = await asyncio.to_thread(existing)
    if previous is not None:
        return previous
    bundle = await manager.read_team_overview(user_id, team_id, locale)
    if not isinstance(bundle, dict):
        raise ValueError("Invalid shared overview response")
    if bundle.get("mode") != "realtime_team_overview":
        return bundle

    def reviewers() -> list[Any]:
        team = manager._owned_agent(team_id, user_id)
        if team.kind != "team" or not team.enabled:
            raise manager._error("agent_not_owned", user_id=user_id, status=403)
        return [
            row
            for aid in manager._agents.teams.visible_member_ids(team_id)
            if aid != primary_id
            and (row := manager._repos.agent_repo.get(aid)) is not None
            and row.user_id == user_id
            and row.enabled
            and not row.is_shared
        ]

    members = await asyncio.to_thread(reviewers)
    if not members:
        raise manager._error("agent_not_owned", user_id=user_id, status=403)
    for member in members:
        await asyncio.to_thread(
            manager._validate_task_policy, user_id, member.agent_id, None, review_options()
        )
    source_by_agent = {s["agent_id"]: s for s in bundle["sources"]}
    roster = [{"agent_id": m.agent_id, "name": m.name} for m in members]
    scope = {
        **coordination,
        "fresh_overview": True,
        "goal_text": coordination["goal_text"]
        + "\n\n"
        + tr("teams.overview.discussion_goal", locale),
    }
    prepared = []
    for member in members:
        source = source_by_agent.get(
            member.agent_id,
            {
                "agent_id": member.agent_id,
                "status": "unavailable",
                "metrics": {},
                "warnings": [tr("teams.overview.discussion_no_source", locale)],
            },
        )
        evidence = {
            "stage": "review",
            "source": source,
            "roster": roster,
            "question": coordination["goal_text"],
        }
        try:
            prompt = review_prompt(
                evidence, goal=tr("teams.overview.discussion_review_goal", locale), locale=locale
            )
        except ValueError:
            return {
                "status": "unavailable",
                "fallback_to_experts": True,
                "message": tr("teams.overview.output_limit", locale),
            }
        prepared.append(
            (
                member,
                TaskCreate(
                    agent_id=member.agent_id,
                    title=tr("teams.overview.discussion_title", locale, name=member.name),
                    prompt=prompt,
                    origin_thread_id=thread_id,
                    options=review_options(),
                ),
            )
        )
    started = []
    for member, task_input in prepared:
        if member.agent_id not in {m.agent_id for m in await asyncio.to_thread(reviewers)}:
            raise manager._error("agent_not_owned", user_id=user_id, status=403)
        key = hashlib.sha256(
            dumps([user_id, team_id, thread_id, scope["scope_id"], member.agent_id]).encode()
        ).hexdigest()
        task = await manager.enqueue(
            user_id,
            task_input,
            request_key=key,
            coordination=scope,
        )
        started.append({"task_id": task.task_id, "agent_id": task.agent_id, "state": task.state})
    return response(scope["scope_id"], started)
