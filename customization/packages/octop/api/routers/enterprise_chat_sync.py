"""HTTP routes for enterprise account-scoped cross-device chat history sync."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Response

from octop.api.deps import current_user, extract_raw_token, get_server
from octop.infra.auth.enterprise import center_for, client_for, enterprise_error
from octop.infra.enterprise_resources.chat_sync import (
    ChatSyncPullResponse,
    ChatSyncPushRequest,
    ChatSyncPushResponse,
    chat_sync_for,
    chat_sync_store_for,
)
from octop.infra.errors import ErrorCode
from octop.infra.users.identity import User

center_router = APIRouter()
router = APIRouter()


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@center_router.post(
    "/enterprise/chat-sync/push",
    response_model=ChatSyncPushResponse,
    summary="Push sanitized chat threads and messages for the authenticated member",
)
async def push_chat_sync(
    body: ChatSyncPushRequest,
    response: Response,
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    server: Any = Depends(get_server),
) -> ChatSyncPushResponse:
    _no_store(response)
    profile = await asyncio.to_thread(
        center_for(server).profile,
        extract_raw_token(authorization=authorization) or "",
    )
    return await asyncio.to_thread(
        chat_sync_store_for(server).push,
        str(profile["subject"]),
        body,
    )


@center_router.get(
    "/enterprise/chat-sync/pull",
    response_model=ChatSyncPullResponse,
    summary="Pull sanitized chat threads and messages for the authenticated member",
)
async def pull_chat_sync(
    response: Response,
    since: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    thread_id: str | None = Query(
        default=None,
        min_length=1,
        max_length=128,
        description="Continue a long thread from more_messages.",
    ),
    after_seq: int = Query(default=0, ge=0, description="Last received sequence in that thread."),
    user: User = Depends(current_user),
    authorization: str | None = Header(default=None),
    server: Any = Depends(get_server),
) -> ChatSyncPullResponse:
    _no_store(response)
    profile = await asyncio.to_thread(
        center_for(server).profile,
        extract_raw_token(authorization=authorization) or "",
    )
    return await asyncio.to_thread(
        chat_sync_store_for(server).pull,
        str(profile["subject"]),
        since=since,
        limit=limit,
        thread_id=thread_id,
        after_seq=after_seq,
    )


@router.post(
    "/enterprise/chat-sync/now",
    summary="Trigger an immediate local chat history sync with the enterprise center",
)
async def trigger_chat_sync(
    response: Response,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    _no_store(response)
    if client_for(server) is None:
        raise enterprise_error(ErrorCode.ENTERPRISE_NOT_CONFIGURED)
    return await chat_sync_for(server).sync_user(user)
