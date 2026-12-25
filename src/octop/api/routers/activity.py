"""Owner-scoped turn recovery and workspace history."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from octop.api.common.agent import require_agent_row
from octop.api.common.content_disposition import content_disposition
from octop.api.common.workspace import require_agent_workspace, require_running_workspace
from octop.api.deps import current_user, get_server
from octop.infra.agents import recovery, versions
from octop.infra.enterprise_resources.node import workspace_edit
from octop.infra.errors import ErrorCode, OctopError

router = APIRouter()
_THREAD = "/agents/{agent_id}/threads/{thread_id}"


class ReportStatus(BaseModel):
    job_id: str
    agent_id: str
    name: str | None = None
    state: str


class TurnView(BaseModel):
    run_id: str
    revision: int
    outcome: str
    started_at: int
    retry_at: int
    retry_count: int
    tool_calls: int
    failed_calls: int
    duplicate_calls: int
    tokens: int
    reports: list[ReportStatus]
    actions: list[str]
    answer: str = ""


class ResumeRequest(BaseModel):
    run_id: str = Field(min_length=1, max_length=80)
    revision: int = Field(ge=0)
    action: Literal["summary", "member", "continue"]
    job_id: str = Field(default="", max_length=200)


class ResumeResult(BaseModel):
    answer: str


class PendingTurn(BaseModel):
    thread_id: str
    agent_id: str
    name: str
    title: str | None
    outcome: str
    started_at: int


class FileVersion(BaseModel):
    version_id: str
    path: str
    created_at: int
    run_id: str
    action: str
    byte_size: int
    has_before: bool


async def _thread(server: Any, user: Any, agent_id: str, thread_id: str) -> Any:
    await asyncio.to_thread(require_agent_row, agent_id, user=user, server=server, as_user=None)
    row = await asyncio.to_thread(server.services.repos.thread_repo.get, thread_id)
    if row is None or row.agent_id != agent_id or row.user_id != user.id:
        raise OctopError.localized(ErrorCode.NOT_FOUND)
    return row


@router.get(
    "/activity/pending",
    response_model=list[PendingTurn],
    summary="List unfinished conversations owned by this user",
)
async def pending(
    server: Any = Depends(get_server), user: Any = Depends(current_user)
) -> list[PendingTurn]:
    rows = await asyncio.to_thread(server.services.repos.activity_repo.recent, user.id)
    items = []
    for row in rows:
        try:
            await _thread(server, user, row["agent_id"], row["thread_id"])
        except OctopError:
            continue
        items.append(PendingTurn(**row))
    return items


@router.get(
    _THREAD + "/activity",
    response_model=TurnView | None,
    summary="Read latest turn status and available recovery actions",
)
async def activity(
    agent_id: str,
    thread_id: str,
    server: Any = Depends(get_server),
    user: Any = Depends(current_user),
) -> TurnView | None:
    row = await _thread(server, user, agent_id, thread_id)
    run = await asyncio.to_thread(server.services.repos.activity_repo.latest, user.id, thread_id)
    if not run:
        return None
    return TurnView(**run, actions=[] if row.archived else recovery.recovery_options(run))


@router.post(
    _THREAD + "/recover",
    response_model=ResumeResult,
    summary="Continue analysis or summarize saved expert results",
    description="Explicit model-only recovery. Never replays a tool or resolves an approval.",
)
async def recover_turn(
    agent_id: str,
    thread_id: str,
    body: ResumeRequest,
    server: Any = Depends(get_server),
    user: Any = Depends(current_user),
) -> ResumeResult:
    thread = await _thread(server, user, agent_id, thread_id)
    for report in (
        await asyncio.to_thread(server.services.repos.activity_repo.latest, user.id, thread_id)
        or {}
    ).get("reports", []):
        await asyncio.to_thread(
            require_agent_row, report["agent_id"], user=user, server=server, as_user=None
        )
    answer = await recovery.recover(
        server.app_runtime,
        server.services.repos,
        user.id,
        thread,
        **body.model_dump(),
        locale=user.locale or "zh",
    )
    return ResumeResult(answer=answer)


@router.get(
    _THREAD + "/versions",
    response_model=list[FileVersion],
    summary="List captured workspace changes for an owned conversation",
)
async def file_versions(
    agent_id: str,
    thread_id: str,
    server: Any = Depends(get_server),
    user: Any = Depends(current_user),
) -> list[FileVersion]:
    await _thread(server, user, agent_id, thread_id)
    rows = await asyncio.to_thread(
        server.services.repos.activity_repo.versions, user.id, agent_id, thread_id
    )
    return [FileVersion(**r) for r in rows]


@router.get(
    _THREAD + "/versions/{version_id}",
    response_class=Response,
    summary="Download the document before the selected change",
)
async def before_file(
    agent_id: str,
    thread_id: str,
    version_id: str,
    server: Any = Depends(get_server),
    user: Any = Depends(current_user),
) -> Response:
    await _thread(server, user, agent_id, thread_id)
    await require_agent_workspace(agent_id, server=server, user=user, owner_only=True)
    row = await asyncio.to_thread(
        versions.load_version,
        server.services.repos.activity_repo,
        user.id,
        agent_id,
        thread_id,
        version_id,
    )
    return Response(
        content=bytes(row["before_data"]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": content_disposition(row["path"]),
            "Cache-Control": "no-store",
        },
    )


@router.post(
    _THREAD + "/versions/{version_id}/restore",
    status_code=204,
    response_class=Response,
    summary="Restore a file only if the workspace still matches the latest recorded change",
)
async def restore_file(
    agent_id: str,
    thread_id: str,
    version_id: str,
    server: Any = Depends(get_server),
    user: Any = Depends(current_user),
) -> Response:
    await _thread(server, user, agent_id, thread_id)
    ws = await require_running_workspace(
        agent_id, user=user, as_user=None, server=server, owner_only=True
    )
    async with workspace_edit(server, agent_id):
        if server.app_runtime.agent_registry.is_agent_active(agent_id):
            raise OctopError.localized(ErrorCode.THREAD_TURN_ACTIVE)
        await asyncio.to_thread(
            versions.restore,
            server.services.repos.activity_repo,
            ws,
            user.id,
            agent_id,
            thread_id,
            version_id,
        )
    return Response(status_code=204)
