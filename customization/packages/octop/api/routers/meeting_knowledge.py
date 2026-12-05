"""Department intake, administration and purpose-limited Obsidian downloads."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from octop.api.deps import current_user, get_server
from octop.infra.auth.enterprise import client_for
from octop.infra.knowledge.meeting_obsidian import plugin_archive
from octop.infra.knowledge.meeting_vault import MeetingVault, read_company_meeting_library
from octop.infra.knowledge.meetings import MeetingConfig, MeetingSubmission, meetings_for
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
