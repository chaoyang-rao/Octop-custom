"""Authorize one dedicated Feishu capture node to submit department meetings."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from octop.i18n import tr
from octop.infra.auth.enterprise import center_for
from octop.infra.enterprise_resources.models import digest
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.knowledge.meetings import NAMESPACE, MeetingSubmission, meetings_for, user_identity
from octop.infra.users.identity import User

GRANT_KEY = "knowledge.meetings.shared_intake.v1"


class SharedMeetingIntakeGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    app_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=80)
    tenant_key: str = Field(min_length=1, max_length=128)
    kb_id: str = Field(min_length=1, max_length=80)
    completed_after: int = Field(gt=0)
    summary_push_after: int = Field(ge=0, default=0)
    bindings: dict[
        Annotated[str, StringConstraints(pattern=r"^ou_[a-f0-9]{32}$")],
        Annotated[str, StringConstraints(pattern=r"^on_[a-f0-9]{32}$")],
    ] = Field(max_length=1000)


class SharedMeetingIntake:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.services = server.services
        self.meetings = meetings_for(server)

    def _grant(self, authorization: str | None) -> SharedMeetingIntakeGrant:
        center_for(self.server).require_enabled()
        token = (authorization or "").removeprefix("Bearer ")
        if re.fullmatch(r"omg_[A-Za-z0-9_-]{43}", token) is None:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        raw = self.services.settings_repo.get(GRANT_KEY)
        if not raw:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        grant = SharedMeetingIntakeGrant.model_validate_json(raw)
        if not secrets.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), grant.token_sha256
        ) or grant.tenant_key != self.services.settings_repo.get("enterprise.tenant_key"):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        return grant

    def _bound_user(self, grant: SharedMeetingIntakeGrant, inviter: str) -> User:
        subject = grant.bindings.get(inviter)
        provider = self.services.sso_repo.get_by_kind("feishu")
        if not subject or provider is None or not provider.enabled:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        row = self.services.user_repo.get_by_sso(provider.id, subject)
        if row is None or row.disabled:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        return user_identity(row)

    def access(self, authorization: str | None) -> dict[str, Any]:
        grant = self._grant(authorization)
        inviters = []
        for inviter in grant.bindings:
            try:
                user = self._bound_user(grant, inviter)
                if self.meetings.allowed(user).kb_id == grant.kb_id:
                    inviters.append(inviter)
            except OctopError as exc:
                if exc.status not in {401, 403, 404}:
                    raise
        return {
            "inviter_open_ids": inviters,
            "kb_id": grant.kb_id,
            "completed_after": grant.completed_after,
            "summary_push_after": grant.summary_push_after,
        }

    def summary_for(
        self, authorization: str | None, meeting_id: str, inviter: str, recipient: str
    ) -> str | None:
        grant = self._grant(authorization)
        if not grant.summary_push_after:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        source_user = self._bound_user(grant, inviter)
        reader = self._bound_user(grant, recipient)
        if any(self.meetings.allowed(user).kb_id != grant.kb_id for user in (source_user, reader)):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        key = digest([grant.tenant_key, grant.kb_id, meeting_id])
        _, state = self.meetings._state(key)
        source_key = digest([source_user.id, grant.agent_id, grant.app_id])
        source = (state.get("sources") or {}).get(source_key)
        if not source or state.get("status") != "ready":
            return None
        raw = self.services.control_file_repo.get(NAMESPACE, key, source["path"])
        record = json.loads(raw or "{}")
        if (
            record.get("app_id") != grant.app_id
            or record.get("meeting_id") != meeting_id
            or record.get("inviter_id") != inviter
            or record.get("status") != "ended"
            or record.get("stopped_at", 0) < max(grant.completed_after, grant.summary_push_after)
        ):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        summary = str(
            self.meetings.knowledge.read_text_document(
                grant.kb_id, state["summary_doc_id"], actor_user_id=reader.id
            )["text"]
        )
        if summary.startswith("---\n"):
            summary = summary.partition("\n---\n")[2]
        for locale in ("zh", "en"):
            summary = summary.partition("\n\n> " + tr("knowledge.meetings.captured_note", locale))[
                0
            ]
            summary = summary.partition(
                "\n\n> " + tr("knowledge.meetings.native.archive_note", locale)
            )[0]
        return summary.strip() or None

    def submit(self, authorization: str | None, submission: MeetingSubmission) -> dict[str, str]:
        grant = self._grant(authorization)
        record = submission.record
        if (
            submission.agent_id != grant.agent_id
            or record.app_id != grant.app_id
            or record.status != "ended"
            or record.stopped_at < grant.completed_after
            or (not record.lines and submission.native is None)
        ):
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        user = self._bound_user(grant, record.inviter_id)
        return self.meetings.submit(user, submission, expected_kb_id=grant.kb_id)
