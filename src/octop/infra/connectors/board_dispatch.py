"""Personal Feishu reports. A pending preview never sends itself after a restart."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from octop.infra.connectors.board_delivery import send_private_alert
from octop.infra.connectors.enterprise_mcp_sync import sync_for
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User


class ReportPreview(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=5000, pattern=r"\S")
    owner: int


class ReportReceipt(BaseModel):
    ticket: str
    status: Literal["pending", "cancelled", "accepted", "unknown", "expired"]
    at: int


@dataclass(frozen=True)
class _FrozenReport:
    text: str
    ticket: str
    valid_until: float


class ReportDispatch:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.pending: dict[tuple[int, str], _FrozenReport] = {}

    def _subject(self, user: User) -> str:
        subject = sync_for(self.server).store.state(user.id).get("subject")
        if not isinstance(subject, str) or not subject:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        return subject

    async def _record(self, user: User, subject: str, receipt: ReportReceipt) -> ReportReceipt:
        await asyncio.to_thread(
            self.server.services.audit_repo.write,
            actor=user.username,
            action="board.private_report",
            target=f"{user.id}:{subject}",
            payload=receipt.model_dump_json(),
        )
        return receipt

    async def prepare(self, user: User, body: ReportPreview) -> ReportReceipt:
        if user.id != body.owner:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        subject = await asyncio.to_thread(self._subject, user)
        key = (user.id, subject)
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v.valid_until > now}
        if key in self.pending:
            raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_CONFLICT)
        ticket = uuid4().hex
        self.pending[key] = _FrozenReport(body.text, ticket, now + 65)

        def expire() -> None:
            existing = self.pending.get(key)
            if existing and existing.ticket == ticket:
                del self.pending[key]

        asyncio.get_running_loop().call_later(65, expire)
        return await self._record(
            user, subject, ReportReceipt(ticket=ticket, status="pending", at=int(time.time()))
        )

    async def finish(self, user: User, ticket: str, send: bool) -> ReportReceipt:
        subject = await asyncio.to_thread(self._subject, user)
        key = (user.id, subject)
        report = self.pending.get(key)
        if not report or report.ticket != ticket:
            raise OctopError.localized(ErrorCode.NOT_FOUND)
        # Consume before yielding. Double-clicks and transport retries cannot re-send.
        del self.pending[key]
        result = ReportReceipt(ticket=ticket, status="cancelled", at=int(time.time()))
        if time.monotonic() >= report.valid_until:
            result.status = "expired"
        elif send:
            acknowledged = await send_private_alert(self.server, user.id, subject, report.text)
            result.status = "accepted" if acknowledged else "unknown"
        return await self._record(user, subject, result)

    def history(self, user: User) -> list[ReportReceipt]:
        subject = self._subject(user)
        rows = self.server.services.audit_repo.query(
            actor=user.username, action="board.private_report", limit=50
        )
        receipts: dict[str, ReportReceipt] = {}
        for row in rows:
            if row.target == f"{user.id}:{subject}" and row.payload:
                item = ReportReceipt.model_validate(json.loads(row.payload))
                if item.ticket not in receipts or item.status != "pending":
                    if item.status == "pending" and time.time() - item.at > 65:
                        item.status = "unknown"
                    receipts[item.ticket] = item
        return list(receipts.values())[:10]


def dispatch_for(server: Any) -> ReportDispatch:
    service: ReportDispatch | None = getattr(server, "_report_dispatch", None)
    if service is None:
        service = server._report_dispatch = ReportDispatch(server)
    return service
