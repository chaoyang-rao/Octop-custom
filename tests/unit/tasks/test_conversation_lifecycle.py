"""The group remains open until an actual final answer is durably delivered."""

import json

from langchain_core.messages import AIMessage
from tests.unit.tasks.test_task_manager import setup as setup
from tests.unit.tasks.test_task_rooms import enqueue, finish
from tests.unit.tasks.test_task_rooms import room_env as room_env

from octop.infra.agents.teams.dialogue import member_summary, scope_summary_id
from octop.infra.tasks.coordinator import scope_signature


async def test_finished_experts_are_still_active_until_host_final_is_delivered(room_env):
    e = room_env
    first = await enqueue(e)
    second = await enqueue(e, "c")
    room = e.repos.task_coordination_repo.room(e.scope_id)
    service = e.manager._conversations
    assert (await service.statuses(e.uid, [room["thread_id"]]))[room["thread_id"]]["active"]
    await finish(e, first)
    await finish(e, second)
    status = (await service.statuses(e.uid, [room["thread_id"]]))[room["thread_id"]]
    assert status["active"] and status["phase"] == "summarizing"
    assert status["completed"] == status["total"] == 2
    scope = e.repos.task_coordination_repo.get(e.scope_id)
    signature = scope_signature(scope, e.repos.task_coordination_repo.members(e.scope_id))
    assert e.repos.task_coordination_repo.claim(e.scope_id, signature)
    assert e.repos.task_coordination_repo.decide(e.scope_id, "ready", "Final answer", "")
    assert e.repos.task_coordination_repo.finish(e.scope_id, signature, "idle", "Final answer")
    assert (await service.statuses(e.uid, [room["thread_id"]]))[room["thread_id"]]["active"]
    scope = e.repos.task_coordination_repo.get(e.scope_id)
    await e.manager._rooms._append(
        scope,
        room["agent_id"],
        room["thread_id"],
        [AIMessage("Final answer", id=scope_summary_id(e.scope_id, signature, "Final answer"))],
    )
    assert not (await service.statuses(e.uid, [room["thread_id"]]))[room["thread_id"]]["active"]
    assert await service.statuses(e.other, [room["thread_id"]]) == {}


async def test_progress_at_three_five_and_ten_minutes_is_truthful_and_deduplicated(
    room_env, monkeypatch
):
    e = room_env
    first = await enqueue(e)
    await enqueue(e, "c")
    await finish(e, first)
    room = e.repos.task_coordination_repo.room(e.scope_id)
    scope = e.repos.task_coordination_repo.get(e.scope_id)
    service = e.manager._conversations
    base = scope["created_at"]
    for delta in [179, 180, 180, 299, 300, 301, 600, 600]:
        monkeypatch.setattr(
            "octop.infra.tasks.conversations.time.time", lambda delta=delta: base + delta
        )
        await service.observe(scope, room)

    def progress_rows():
        return [
            json.loads(item.message_json)["data"]
            for item in e.repos.thread_message_repo.range_rows(room["thread_id"], 0, 100)
            if str(item.message_id).startswith("team-progress:")
        ]

    progress = progress_rows()
    assert len(progress) == 3
    assert all("1/2" in item["content"] and "稍等" in item["content"] for item in progress)
    assert all(item["additional_kwargs"]["team_final"] is False for item in progress)
    assert e.repos.task_coordination_repo.stop(e.scope_id, e.uid)
    scope = e.repos.task_coordination_repo.get(e.scope_id)
    await service.observe(scope, room)
    assert len(progress_rows()) == 3
    assert not (await service.statuses(e.uid, [room["thread_id"]]))[room["thread_id"]]["active"]


async def test_cancel_ends_children_and_ignores_other_users(room_env):
    e = room_env
    first = await enqueue(e)
    second = await enqueue(e, "c")
    await e.manager._conversations.cancel(e.other, e.origin)
    assert e.repos.task_repo.get(first.task_id).state == "queued"
    await e.manager._conversations.cancel(e.uid, e.origin)
    assert (
        e.repos.task_repo.get(first.task_id).state
        == e.repos.task_repo.get(second.task_id).state
        == "cancelled"
    )
    assert not (await e.manager._conversations.statuses(e.uid, [e.origin]))[e.origin]["active"]


def test_public_summary_uses_explicit_sentence_without_private_evidence():
    report = json.dumps(
        {
            "public_summary": "12台设备需补检，清单已核对。",
            "summary": "private full report",
            "evidence": ["private marker", "raw rows"],
        },
        ensure_ascii=False,
    )
    assert member_summary(report) == "12台设备需补检，清单已核对。"
    assert member_summary("12台设备需补检。下面是完整交接清单。") == "12台设备需补检。"
    assert member_summary('{"evidence":["private"]}') == ""
    assert member_summary('{"public_summary":{},"summary":"private"}') == ""
    assert member_summary("1.5万的口径需重新核对。") == "1.5万的口径需重新核对。"
    assert member_summary("```json\n" + report + "\n```") == "12台设备需补检，清单已核对。"
    assert (
        member_summary(
            "已完成逐项核对，结论如下。\n```json\n" + report + "\n```\n以上为内部完整报告。"
        )
        == "12台设备需补检，清单已核对。"
    )
    assert member_summary("报告正文。\n" + report) == "12台设备需补检，清单已核对。"
    assert member_summary('报告正文。\n{"public_summary":{},"summary":"private"}') == ""


async def test_inbox_progress_counts_internal_results(room_env, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop_harness.teams.inbox import InboxMessage

    from octop.infra.agents.teams.dialogue import ROUND_KEY, TeamReports

    e = room_env
    e.repos.agent_repo.create(agent_id="group", user_id=e.uid, name="Group", kind="team")
    tid = await e.gateway.thread_registry.get_or_create(
        agent_id="group", user_id=e.uid, channel_type="dashboard", channel_subject_id="inbox-only"
    )
    e.repos.thread_message_repo.mark_projection(tid, "ready")
    jobs = [
        InboxMessage(
            id=name,
            target_agent_id=name,
            source_agent_id="group",
            source_thread_id=tid,
            user_id=e.uid,
            message="private",
            created_at=datetime.fromtimestamp(1000, UTC),
            metadata={ROUND_KEY: "original-turn"},
        )
        for name in ["b", "c"]
    ]
    reports = TeamReports()
    e.agents.harness_manager = SimpleNamespace(
        team=SimpleNamespace(inbox=SimpleNamespace(list=lambda: jobs, _octop_team_reports=reports))
    )
    publisher = AsyncMock()
    e.processor.teams._push_room_snapshot = publisher
    service = e.manager._conversations
    monkeypatch.setattr("octop.infra.tasks.conversations.time.time", lambda: 1180)
    reports.collect(jobs.pop(0), "full private first result", None)
    for _ in range(2):
        await service.refresh_inbox()
    status = (await service.statuses(e.uid, [tid]))[tid]
    assert status["active"] and status["total"] == 2 and status["completed"] == 1
    publisher.assert_awaited_once()
    assert "1/2" in publisher.await_args.args[2]
    jobs.clear()
    await service.refresh_inbox()
    assert not (await service.statuses(e.uid, [tid]))[tid]["active"]


async def test_single_private_task_has_no_group_lifecycle(room_env):
    e = room_env
    await enqueue(e)
    assert not (await e.manager._conversations.statuses(e.uid, [e.origin]))[e.origin]["active"]
