"""Read-only Obsidian synchronization with revocable, knowledge-scoped tokens."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx

from octop.infra.auth.enterprise import EnterpriseClient, center_for
from octop.infra.enterprise_resources.models import canonical, digest
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.knowledge.meeting_graph import GraphDocument, build_note_graph
from octop.infra.knowledge.meetings import meetings_for, user_identity
from octop.infra.users.identity import User

TOKEN_PREFIX = "knowledge.meetings.vault_token."
logger = logging.getLogger(__name__)


async def read_company_meeting_library(
    client: EnterpriseClient, user: User, document_id: str | None = None
) -> dict[str, Any]:
    """Read live from the authorized company vault without storing credentials or documents."""
    issued = await client.meeting_vault_request(user, "token")
    token = issued.get("token")
    if not isinstance(token, str) or not token.startswith("omv_") or len(token) > 100:
        raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE)
    path = "/integrations/obsidian"
    try:
        if document_id is None:
            return await client._remote("GET", path + "/manifest", token=token)
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=False) as http:
                response = await http.get(
                    client.authority + path + "/documents/" + quote(document_id, safe=""),
                    headers={"Authorization": "Bearer " + token},
                )
            if response.status_code in (401, 403):
                raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
            if response.status_code == 404:
                raise OctopError.localized(ErrorCode.KNOWLEDGE_NOT_FOUND)
            response.raise_for_status()
            if not response.headers.get("Content-Type", "").startswith("text/plain"):
                raise ValueError("unexpected meeting document response")
            return {"text": response.text}
        except (httpx.HTTPError, ValueError):
            raise OctopError.localized(ErrorCode.ENTERPRISE_UNAVAILABLE) from None
    finally:
        try:
            await client.meeting_vault_request(user, "revoke", {"token": token})
        except OctopError:
            logger.warning("Could not revoke the temporary meeting read grant.")


class MeetingVault:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.meetings = meetings_for(server)
        self.services = server.services

    def issue(self, user: User) -> dict[str, Any]:
        config = self.meetings.allowed(user)
        token = "omv_" + secrets.token_urlsafe(36)
        expires = int(time.time()) + 30 * 86400
        self.services.settings_repo.set(
            TOKEN_PREFIX + digest(token),
            canonical(
                {
                    "user_id": user.id,
                    "kb_id": config.kb_id,
                    "expires_at": expires,
                    "subject": center_for(self.server).require_employee(user),
                }
            ),
        )
        self.services.audit_repo.write(
            actor=user.username,
            action="knowledge.meetings.vault_token",
            target=config.kb_id,
            payload="read-only; expires in 30 days",
        )
        return {"token": token, "expires_at": expires, "scope": "meeting-vault:read"}

    def revoke(self, user: User, token: str) -> None:
        key = TOKEN_PREFIX + digest(token)
        saved = json.loads(self.services.settings_repo.get(key) or "{}")
        if saved.get("user_id") != user.id:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        self.services.settings_repo.delete(key)

    def principal(self, token: str) -> User:
        if not token.startswith("omv_") or len(token) > 100:
            raise OctopError.localized(ErrorCode.AUTH_FAILED)
        saved = json.loads(self.services.settings_repo.get(TOKEN_PREFIX + digest(token)) or "{}")
        row = self.services.user_repo.get(saved.get("user_id", 0))
        if saved.get("expires_at", 0) <= time.time() or row is None or row.disabled:
            raise OctopError.localized(ErrorCode.AUTH_FAILED)
        user = user_identity(row)
        config = self.meetings.allowed(user)
        if config.kb_id != saved.get("kb_id") or saved.get("subject") != center_for(
            self.server
        ).require_employee(user):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        return user

    def manifest(self, user: User) -> dict[str, Any]:
        config = self.meetings.allowed(user)
        files = []
        for row in self.services.knowledge_repo.list_documents(config.kb_id):
            if row.is_dir or row.content_type != "text/markdown":
                continue
            content = self.meetings.knowledge.read_text_document(
                config.kb_id, row.id, actor_user_id=user.id
            )["text"]
            files.append(
                {
                    "id": row.id,
                    "path": row.path,
                    "sha256": hashlib.sha256(content.encode()).hexdigest(),
                }
            )
        return {
            "vault_id": config.kb_id,
            "name": config.name,
            "revision": digest(files),
            "files": files,
        }

    def document(self, user: User, document_id: str) -> str:
        config = self.meetings.allowed(user)
        try:
            return str(
                self.meetings.knowledge.read_text_document(
                    config.kb_id, document_id, actor_user_id=user.id
                )["text"]
            )
        except LookupError:
            raise OctopError.localized(ErrorCode.KNOWLEDGE_NOT_FOUND) from None

    def graph(self, user: User) -> dict[str, Any]:
        config = self.meetings.allowed(user)

        def documents() -> Iterator[GraphDocument]:
            for row in self.services.knowledge_repo.list_documents(config.kb_id):
                if row.is_dir or row.content_type != "text/markdown":
                    continue
                text = self.meetings.knowledge.read_text_document(
                    config.kb_id, row.id, actor_user_id=user.id
                )["text"]
                yield GraphDocument(id=row.id, path=row.path, text=text)

        # Read the current bodies: edits may precede asynchronous index hashes.
        # Only the small graph is returned, not all note text.
        return build_note_graph(documents(), kb_id=config.kb_id, name=config.name).model_dump()
