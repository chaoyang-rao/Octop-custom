"""Department intake, administration and purpose-limited Obsidian downloads."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from octop.api.deps import current_user, get_server
from octop.infra.auth.enterprise import (
    SHARED_MEETING_INTAKE_PATH,
    SHARED_MEETING_SUMMARY_PATH,
    client_for,
)
from octop.infra.knowledge.meeting_graph import NoteGraph
from octop.infra.knowledge.meeting_obsidian import plugin_archive
from octop.infra.knowledge.meeting_todos import meeting_todos_for
from octop.infra.knowledge.meeting_vault import MeetingVault, read_company_meeting_library
from octop.infra.knowledge.meetings import MeetingConfig, MeetingSubmission, meetings_for
from octop.infra.knowledge.shared_feishu_intake import SharedMeetingIntake
from octop.infra.users.identity import User

router = APIRouter()
vault_router = APIRouter()


class ConfigUpdate(BaseModel):
    config: MeetingConfig
    expected_etag: str = Field(pattern=r"^[0-9a-f]{64}$")


class MeetingView(BaseModel):
    id: str
    meeting_id: str
    status: str
    updated_at: int
    sentence_count: int | None = None
    source_count: int
    error: str | None = None
    summary_doc_id: str | None = None
    transcript_doc_id: str | None = None


class AdminState(BaseModel):
    etag: str
    config: MeetingConfig
    meetings: list[MeetingView]


class IntakeResult(BaseModel):
    id: str
    status: str


class SharedMeetingIntakeAccess(BaseModel):
    inviter_open_ids: list[str]
    kb_id: str
    completed_after: int
    summary_push_after: int = 0


class SharedMeetingSummaryRequest(BaseModel):
    meeting_id: str = Field(pattern=r"^[0-9]{1,40}$")
    inviter_open_id: str = Field(pattern=r"^ou_[a-f0-9]{32}$")
    recipient_open_id: str = Field(pattern=r"^ou_[a-f0-9]{32}$")


class SharedMeetingSummary(BaseModel):
    summary: str | None = None


@router.get(
    SHARED_MEETING_INTAKE_PATH.removeprefix("/api"),
    response_model=SharedMeetingIntakeAccess,
    summary="Check department meeting intake for a dedicated Feishu capture node",
    description="Requires the capture node's meeting-only bearer credential.",
)
async def shared_intake_access(
    response: Response,
    authorization: str | None = Header(None),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await asyncio.to_thread(SharedMeetingIntake(server).access, authorization)


@router.post(
    SHARED_MEETING_INTAKE_PATH.removeprefix("/api"),
    response_model=IntakeResult,
    summary="Submit a finished recording from a dedicated Feishu capture node",
    description="Requires a meeting-only credential bound to the app and department. Rechecks the inviter's department access.",
)
async def submit_shared_intake(
    body: MeetingSubmission,
    authorization: str | None = Header(None),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return await asyncio.to_thread(SharedMeetingIntake(server).submit, authorization, body)


@router.post(
    SHARED_MEETING_SUMMARY_PATH.removeprefix("/api"),
    response_model=SharedMeetingSummary,
    summary="Read the ready meeting summary for an authorized recipient",
    description="Requires the capture node credential and checks the inviter and recipient against the current meeting-library permissions.",
)
async def shared_intake_summary(
    body: SharedMeetingSummaryRequest,
    response: Response,
    authorization: str | None = Header(None),
    server: Any = Depends(get_server),
) -> dict[str, str | None]:
    response.headers["Cache-Control"] = "no-store"
    summary = await asyncio.to_thread(
        SharedMeetingIntake(server).summary_for,
        authorization,
        body.meeting_id,
        body.inviter_open_id,
        body.recipient_open_id,
    )
    return {"summary": summary}


class MeetingQuery(BaseModel):
    query: str = Field(min_length=1, max_length=2000)


class MeetingSearchResult(BaseModel):
    kb_id: str
    context: str


@router.post(
    "/enterprise/meeting-knowledge/search",
    response_model=MeetingSearchResult,
    summary="Search indexed department meeting passages with the member's live access",
)
async def search(
    body: MeetingQuery, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, str]:
    return await meetings_for(server).search(user, body.query)


class VaultToken(BaseModel):
    token: str = Field(min_length=10, max_length=100, repr=False)
    expires_at: int
    scope: str


class RevokeToken(BaseModel):
    token: str = Field(min_length=10, max_length=100, repr=False)


class VaultFile(BaseModel):
    id: str
    path: str
    sha256: str


class VaultManifest(BaseModel):
    vault_id: str
    name: str
    revision: str
    files: list[VaultFile]


class MeetingAccess(BaseModel):
    enabled: bool
    kb_id: str
    name: str


class MeetingDocument(BaseModel):
    text: str


@router.get(
    "/enterprise/meeting-knowledge/graph",
    response_model=NoteGraph,
    summary="Read the current note graph of the authorized meeting library",
    description="Connects visible Markdown notes using wiki links, relative note links, tags and shared meeting identifiers. Rechecks member access on each read and does not return note bodies.",
)
async def meeting_graph(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    client = client_for(server)
    if client is not None:
        return await client.meeting_vault_request(user, "graph")
    return await asyncio.to_thread(MeetingVault(server).graph, user)


class TodoExtract(BaseModel):
    document_id: str | None = Field(default=None, max_length=80)
    text: str | None = Field(default=None, max_length=20000)


class TodoDraft(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    owner: str = Field(default="", max_length=80)
    due_date: str = Field(min_length=8, max_length=32)
    meeting_id: str = Field(default="paste", max_length=80)
    source_doc_id: str = Field(default="", max_length=80)
    excerpt: str = Field(default="", max_length=400)


class TodoConfirm(BaseModel):
    items: list[TodoDraft] = Field(min_length=1, max_length=50)


class TodoPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    owner: str | None = Field(default=None, max_length=80)
    due_date: str | None = Field(default=None, max_length=32)
    status: str | None = Field(default=None, pattern=r"^(open|done)$")
    postpone_days: int | None = Field(default=None, ge=1, le=365)


class TodoAck(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=100)


@router.get(
    "/enterprise/meeting-knowledge/library",
    response_model=VaultManifest,
    summary="List the department meeting documents visible to the signed-in member",
)
async def meeting_library(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    client = client_for(server)
    if client is not None:
        return await read_company_meeting_library(client, user)
    return await asyncio.to_thread(MeetingVault(server).manifest, user)


@router.get(
    "/enterprise/meeting-knowledge/library/{document_id}",
    response_model=MeetingDocument,
    summary="Read an authorized department meeting document",
)
async def meeting_library_document(
    document_id: str,
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    client = client_for(server)
    if client is not None:
        return await read_company_meeting_library(client, user, document_id)
    return {"text": await asyncio.to_thread(MeetingVault(server).document, user, document_id)}


@router.get(
    "/enterprise/meeting-knowledge/access",
    response_model=MeetingAccess,
    summary="Verify this member's department knowledge access",
)
async def access(
    user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    client = client_for(server)
    if client is not None:
        return await client.meeting_vault_request(user, "access")
    config = await asyncio.to_thread(meetings_for(server).allowed, user)
    return {"enabled": config.enabled, "kb_id": config.kb_id, "name": config.name}


@router.get(
    "/enterprise/meeting-knowledge/todos",
    summary="List the signed-in member's personal meeting todos",
    description="Regular department members only. Rechecks live meeting access and returns no titles or excerpts after revocation.",
)
async def list_todos(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await meeting_todos_for(server).list_items(user)


@router.get(
    "/enterprise/meeting-knowledge/todos/summaries",
    summary="List meeting summaries the signed-in member may read",
)
async def list_todo_summaries(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await meeting_todos_for(server).list_summaries(user)


@router.post(
    "/enterprise/meeting-knowledge/todos/extract",
    summary="Extract editable todo candidates from a readable summary or pasted minutes",
    description="Does not create todos for other members and does not send reminders outside Octop.",
)
async def extract_todos(
    body: TodoExtract, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return await meeting_todos_for(server).extract(
        user, document_id=body.document_id, text=body.text
    )


@router.post(
    "/enterprise/meeting-knowledge/todos",
    summary="Confirm personal meeting todos after the member edits title, owner and due date",
)
async def confirm_todos(
    body: TodoConfirm, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return await meeting_todos_for(server).confirm(user, [item.model_dump() for item in body.items])


@router.patch(
    "/enterprise/meeting-knowledge/todos/{todo_id}",
    summary="Postpone, complete or edit one personal meeting todo",
)
async def patch_todo(
    todo_id: str,
    body: TodoPatch,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return await meeting_todos_for(server).update(
        user,
        todo_id,
        title=body.title,
        owner=body.owner,
        due_date=body.due_date,
        status=body.status,
        postpone_days=body.postpone_days,
    )


@router.get(
    "/enterprise/meeting-knowledge/todos/reminders",
    summary="List in-app upcoming, due and overdue meeting-todo reminders",
    description="Uses the server timezone. The same todo is omitted after it has been acknowledged on that calendar day.",
)
async def list_todo_reminders(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await meeting_todos_for(server).reminders(user)


@router.post(
    "/enterprise/meeting-knowledge/todos/reminders/ack",
    summary="Acknowledge today's in-app meeting-todo reminders",
)
async def ack_todo_reminders(
    body: TodoAck, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return await meeting_todos_for(server).ack_reminders(user, body.ids)


@router.get(
    "/enterprise/meeting-knowledge/obsidian-plugin",
    response_class=Response,
    summary="Download the credential-free Obsidian meeting vault plugin",
)
async def plugin(user: User = Depends(current_user), server: Any = Depends(get_server)) -> Response:
    await access(user, server)
    return Response(
        plugin_archive(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="octop-meeting-vault.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/enterprise/meeting-knowledge/admin",
    response_model=AdminState,
    summary="Read department meeting settings and processing status",
)
async def admin(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await asyncio.to_thread(meetings_for(server).admin, user)


@router.put(
    "/enterprise/meeting-knowledge/admin",
    response_model=AdminState,
    summary="Select the department members, groups and destination knowledge base",
    description="Company web administrator only. Uses an etag, grants only the chosen department scope, and never distributes personal business credentials.",
)
async def configure(
    body: ConfigUpdate, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return await asyncio.to_thread(
        meetings_for(server).save_config, user, body.config, body.expected_etag
    )


@router.post(
    "/enterprise/meeting-knowledge/transcripts",
    response_model=IntakeResult,
    summary="Submit a captured transcript under the current member's identity",
    description="Enabled department members only. Merges source snapshots by meeting and sentence; receiving a transcript does not claim that indexing succeeded.",
)
async def submit(
    body: MeetingSubmission, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, str]:
    return await asyncio.to_thread(meetings_for(server).submit, user, body)


@router.post(
    "/enterprise/meeting-knowledge/admin/{meeting_id}/retry",
    response_model=IntakeResult,
    summary="Retry a retained meeting after a processing failure",
)
async def retry(
    meeting_id: str, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, str]:
    return await asyncio.to_thread(meetings_for(server).retry, user, meeting_id)


@router.post(
    "/enterprise/meeting-knowledge/vault-token",
    response_model=VaultToken,
    summary="Create a 30-day read-only token for the department Markdown vault",
    description="Returns the token once. It works only on the Obsidian integration routes, and rechecks membership on every request.",
)
async def vault_token(
    response: Response, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    client = client_for(server)
    if client is not None:
        return await client.meeting_vault_request(user, "token")
    return await asyncio.to_thread(MeetingVault(server).issue, user)


@router.post(
    "/enterprise/meeting-knowledge/vault-token/revoke",
    response_model=dict[str, bool],
    summary="Revoke an Obsidian vault token owned by the signed-in member",
)
async def revoke(
    body: RevokeToken, user: User = Depends(current_user), server: Any = Depends(get_server)
) -> dict[str, bool]:
    client = client_for(server)
    if client is not None:
        await client.meeting_vault_request(user, "revoke", {"token": body.token})
        return {"revoked": True}
    await asyncio.to_thread(MeetingVault(server).revoke, user, body.token)
    return {"revoked": True}


async def vault_user(
    authorization: str = Header(default=""), server: Any = Depends(get_server)
) -> User:
    token = authorization.removeprefix("Bearer ")
    return await asyncio.to_thread(MeetingVault(server).principal, token)


@vault_router.get(
    "/manifest", response_model=VaultManifest, summary="Read an authorized Obsidian vault manifest"
)
async def manifest(
    response: Response, user: User = Depends(vault_user), server: Any = Depends(get_server)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return await asyncio.to_thread(MeetingVault(server).manifest, user)


@vault_router.get(
    "/documents/{document_id}",
    response_class=PlainTextResponse,
    summary="Read one Markdown document using a vault-scoped token",
)
async def document(
    document_id: str, user: User = Depends(vault_user), server: Any = Depends(get_server)
) -> PlainTextResponse:
    text = await asyncio.to_thread(MeetingVault(server).document, user, document_id)
    return PlainTextResponse(text, headers={"Cache-Control": "no-store"})
