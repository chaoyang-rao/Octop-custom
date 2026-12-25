"""Direct-expert (non-team) delegated scopes stay pending until the final AI reply lands."""

from __future__ import annotations

import json

from tests.unit.tasks.test_task_manager import setup as setup
from tests.unit.tasks.test_task_rooms import enqueue, finish
from tests.unit.tasks.test_task_rooms import room_env as room_env

from octop.infra.db.repos.thread_messages import ThreadMessageInput
from octop.infra.tasks.coordinator import scope_signature


async def test_direct_expert_delegated_scope_lifecycle(room_env) -> None:
    e = room_env
    task = await enqueue(e)
    service = e.manager._conversations
    origin = e.origin
    scope_id = e.scope_id
    msg_repo = e.repos.thread_message_repo
    msg_repo.mark_projection(origin, "ready")

    # Non-team expert keeps group collaboration inactive, while delegation_pending is True.
    assert not (await service.statuses(e.uid, [origin]))[origin]["active"]
    assert await service.pending_delegation(e.uid, origin) is True

    # Raw worker return message alone does not complete delivery.
    await finish(e, task)
    msg_repo.append_if_ready(
        origin,
        [
            ThreadMessageInput(
                message_id=f"task-return:{task.task_id}:1",
                role="ai",
                message_json=json.dumps(
                    {"type": "ai", "data": {"content": "raw worker dump", "additional_kwargs": {}}}
                ),
                created_at=2,
            )
        ],
    )
    assert await service.pending_delegation(e.uid, origin) is True

    # Even once scope is idle/ready, an empty tool-call AI message does not close it.
    scope = e.repos.task_coordination_repo.get(scope_id)
    members = e.repos.task_coordination_repo.members(scope_id)
    signature = scope_signature(scope, members)
    assert e.repos.task_coordination_repo.claim(scope_id, signature)
    assert e.repos.task_coordination_repo.decide(scope_id, "ready", "B端净质退率 2.67%。", "")
    assert e.repos.task_coordination_repo.finish(scope_id, signature, "idle", "B端净质退率 2.67%。")
    msg_repo.append_if_ready(
        origin,
        [
            ThreadMessageInput(
                message_id="lc_run--tool",
                role="ai",
                message_json=json.dumps(
                    {
                        "type": "ai",
                        "data": {
                            "content": "",
                            "additional_kwargs": {"octop_task_scope_id": scope_id},
                        },
                    }
                ),
                created_at=3,
            )
        ],
    )
    assert await service.pending_delegation(e.uid, origin) is True

    # Final non-empty AI summary carrying octop_task_scope_id clears delegation_pending.
    msg_repo.append_if_ready(
        origin,
        [
            ThreadMessageInput(
                message_id="lc_run--final",
                role="ai",
                message_json=json.dumps(
                    {
                        "type": "ai",
                        "data": {
                            "content": "B端净质退率 2.67%。",
                            "additional_kwargs": {"octop_task_scope_id": scope_id},
                        },
                    }
                ),
                created_at=4,
            )
        ],
    )
    assert await service.pending_delegation(e.uid, origin) is False
    assert not (await service.statuses(e.uid, [origin]))[origin]["active"]
