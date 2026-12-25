"""Explicit, model-only recovery from a user's own checkpoint or team handoffs."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from octop.i18n import tr
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.gateway.process.usage_record import record_turn_usage, turn_usage_from_messages
from octop.infra.users.resource_policy import assert_token_quota_available
from octop.infra.utils.llm_text import ainvoke_text_with_message

RECOVERABLE = {"partial", "interrupted", "summary_failed", "failed", "limited", "limit", "stopped"}


def unavailable() -> OctopError:
    return OctopError.localized(ErrorCode.RECOVERY_UNAVAILABLE)


def recovery_options(run: dict[str, Any]) -> list[str]:
    if run["outcome"] not in RECOVERABLE:
        return []
    if not run["reports"]:
        return ["continue"] if run["question"].strip() else []
    options = ["summary"] if any(r["state"] == "done" for r in run["reports"]) else []
    if any(r["state"] != "done" for r in run["reports"]):
        options.append("member")
    return options


def checkpoint_context(state: Any) -> list[dict[str, str]]:
    """Take a bounded suffix. Never give model-issued tool calls to a tool runner."""
    if any(getattr(t, "interrupts", ()) for t in getattr(state, "tasks", ())):
        raise unavailable()
    if set(getattr(state, "next", ()) or ()) - {"model", "agent"}:
        raise unavailable()
    evidence = []
    remaining = 16000
    for msg in reversed((getattr(state, "values", {}) or {}).get("messages", [])[-40:]):
        role = getattr(msg, "type", "")
        if role == "human":
            break
        if role not in ("tool", "ai") or not isinstance(msg.content, str) or not msg.content:
            continue
        text = msg.content[: min(4000, remaining)]
        evidence.append({"role": role, "text": text})
        remaining -= len(text)
        if remaining <= 0:
            break
    return list(reversed(evidence))


async def recover(
    runtime: Any,
    repos: Any,
    uid: int,
    thread: Any,
    *,
    run_id: str,
    revision: int,
    action: str,
    job_id: str,
    locale: str,
) -> str:
    ledger = repos.activity_repo
    agents = runtime.agent_registry
    gateway = runtime.gateway
    tid = thread.thread_id
    current = await asyncio.to_thread(ledger.latest, uid, tid)
    if (
        not current
        or thread.archived
        or current["run_id"] != run_id
        or current["revision"] != revision
        or action not in recovery_options(current)
    ):
        raise unavailable()
    reports = current["reports"]
    principal = await asyncio.to_thread(agents.principal_agent_id, thread.agent_id)
    target = principal
    execution = tid
    assignment = ""
    if reports:
        members = await asyncio.to_thread(agents.teams.visible_member_ids, thread.agent_id)
        if any(r["agent_id"] not in members for r in reports):
            raise unavailable()
    if action == "member":
        report = next((r for r in reports if r["job_id"] == job_id and r["state"] != "done"), None)
        if not report:
            raise unavailable()
        target = report["agent_id"]
        assignment = report["assignment"]
        execution = report["execution_thread"]
        if execution:
            peer = await asyncio.to_thread(repos.thread_repo.get, execution)
            if (
                not peer
                or peer.user_id != uid
                or peer.agent_id != target
                or peer.archived
                or (peer.project_path or "") != (thread.project_path or "")
            ):
                raise unavailable()
    elif job_id:
        raise unavailable()
    if not execution:
        raise unavailable()
    for aid, thread_id in {(thread.agent_id, tid), (principal, tid), (target, execution)}:
        row = await asyncio.to_thread(agents.get_row, aid)
        if not row or row.user_id != uid or not row.enabled:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        if (
            gateway.ws_hub.is_turn_active(thread_id)
            or gateway.steer.is_hitl_paused(thread_id)
            or thread_id in agents.active_thread_ids(aid)
        ):
            raise unavailable()
        if thread_id in gateway.processor.hitl_coordinator.store.pending_thread_ids(
            agent_id=aid, user_id=uid
        ):
            raise unavailable()
    with authenticated_vault_actor(uid):
        await agents._authorize_enterprise_owner(target)
        await asyncio.to_thread(
            assert_token_quota_available, repos.user_policy_repo, repos.usage_repo, uid
        )
        executor = agents.get_agent(target)
        model = executor.config.pick_default_model_ref()
        if not model or not await asyncio.to_thread(agents.model_ref_allowed_for_user, uid, model):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        state = await executor.graph.aget_state({"configurable": {"thread_id": execution}})
        evidence = checkpoint_context(state)
        if action == "summary":
            evidence = []
        completed = [
            {
                "expert": r["name"],
                "assignment": r["assignment"][:800],
                "result": r["result"][: max(256, 18000 // len(reports))],
            }
            for r in reports
            if action == "summary" and r["state"] == "done"
        ]
        payload = {
            "question": current["question"],
            "assignment": assignment,
            "completed": completed,
            "missing": [r["name"] for r in reports if r["state"] != "done"],
            "evidence": evidence,
        }
        prompt = [
            SystemMessage(content=tr("recovery." + action, locale)),
            HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
        ]
        if not await asyncio.to_thread(ledger.claim, run_id, uid, revision):
            raise unavailable()
        try:
            llm = executor.model_factory.get(model)
            answer, message = await ainvoke_text_with_message(llm, prompt, timeout=90)
            usage = turn_usage_from_messages([message])
            if usage:
                await asyncio.to_thread(
                    record_turn_usage,
                    repos.usage_repo,
                    agent_id=target,
                    user_id=uid,
                    thread_id=tid,
                    usage={**usage, "model": usage.get("model") or model},
                    source="recovery_" + action,
                )
            if not answer.strip() or getattr(message, "tool_calls", None):
                raise OctopError.localized(ErrorCode.RECOVERY_FAILED)
            outcome = "done"
            if action == "member":
                outcome = (
                    "partial"
                    if any(r["state"] != "done" and r["job_id"] != job_id for r in reports)
                    else "summary_failed"
                )
            elif action == "summary" and payload["missing"]:
                outcome = "partial"
            changed = await asyncio.to_thread(
                ledger.recovered, run_id, revision + 1, outcome, answer, job_id
            )
            if not changed:
                raise unavailable()
        except BaseException as exc:
            await asyncio.to_thread(
                ledger.recovered,
                run_id,
                revision + 1,
                current["outcome"],
                current.get("answer", ""),
            )
            if isinstance(exc, OctopError) or not isinstance(exc, Exception):
                raise
            raise OctopError.localized(ErrorCode.RECOVERY_FAILED) from exc
        await gateway.processor.teams._persist_room_assistant(
            tid, target, answer, wrapup=action == "summary"
        )
        return str(answer)
