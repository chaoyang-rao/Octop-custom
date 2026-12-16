"""Member-published, versioned board layouts. Samples and private recipes stay on the node."""

from __future__ import annotations

import asyncio
import time
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from octop.infra.auth.enterprise import center_for, client_for
from octop.infra.connectors.board_plan import BoardPlanner
from octop.infra.connectors.board_portable import (
    Interval,
    Label,
    PersonalCard,
    PortableCard,
    personal_cards,
    portable_cards,
)
from octop.infra.connectors.enterprise_mcp_sync import sync_for
from octop.infra.enterprise_resources.member_access import access_for
from octop.infra.enterprise_resources.models import StrictModel, conflict, digest, invalid
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User
from octop.infra.users.permissions import user_has_permission
from octop.infra.utils.ulid import new_ulid

TemplateId = Annotated[str, Field(pattern=r"^[0-9A-Z]{26}$")]
MemberId = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Revision = Annotated[int, Field(ge=1)]


class Member(StrictModel):
    id: MemberId
    name: str


class _Visibility(StrictModel):
    name: Label
    audience: Literal["all", "selected"]
    member_ids: list[MemberId] = Field(
        description="Opaque directory IDs. An empty selection is visible only to its author."
    )

    @model_validator(mode="after")
    def audience_matches(self) -> _Visibility:
        if (self.audience == "all" and self.member_ids) or len(self.member_ids) != len(
            set(self.member_ids)
        ):
            raise ValueError("Invalid audience")
        return self


class TemplateInput(_Visibility):
    refreshMinutes: Interval
    cards: list[PersonalCard] = Field(min_length=1)
    revision: Revision | None = Field(default=None, description="Required for updates only.")


class Layout(_Visibility):
    refreshMinutes: Interval
    cards: list[PortableCard] = Field(min_length=1)


class TemplateVersion(StrictModel):
    id: TemplateId
    revision: Revision


class Publication(StrictModel):
    layout: Layout
    target: TemplateVersion | None = None


class Template(_Visibility, TemplateVersion):
    updated_at: int
    owner: str
    mine: bool
    card_count: int
    sources: list[str]


class TemplateLibrary(StrictModel):
    mode: Literal["enterprise", "local", "unsupported", "unavailable"]
    templates: list[Template] = Field(default_factory=list)
    members: list[Member] = Field(default_factory=list)


class PublishedTemplate(StrictModel):
    template: Template
    skipped: int


class Snapshot(StrictModel):
    template: Template
    refreshMinutes: Interval
    cards: list[PortableCard]


class TemplateCopy(StrictModel):
    template: Template
    refreshMinutes: Interval
    cards: list[PersonalCard]
    missing_sources: list[str]


class _Record(TemplateVersion):
    owner_id: MemberId
    updated_at: int
    layout: Layout


class _Document(StrictModel):
    records: dict[TemplateId, _Record] = Field(default_factory=dict)


class BoardCatalog:
    """One synchronous operation. Recheck active members and identity on every request."""

    def __init__(self, server: Any, user: User, *, enterprise: bool) -> None:
        self.services = server.services
        self.user = user
        self.enterprise = enterprise
        self.key = "boards.templates.v1." + ("company" if enterprise else "local")
        self.members: dict[str, str] = {}
        self.actor = ""
        client = client_for(server)
        if enterprise:
            center_for(server).require_enabled()
        if client is not None:
            # On an employee's computer, explicit local previews are private to that
            # installation, account and binding, even if another employee signs in.
            state = client._state(user.id)
            self.actor = digest([client.authority, user.id, state["subject"]])
            self.members[self.actor] = user.label
            self.key += "." + self.actor
        else:
            self._directory(server)
        if not self.actor:
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        self.raw = self.services.settings_repo.get(self.key)
        try:
            self.document = (
                _Document.model_validate_json(self.raw) if self.raw is not None else _Document()
            )
        except ValueError:
            raise invalid() from None

    def _directory(self, server: Any) -> None:
        center = center_for(server)
        access = access_for(server) if self.enterprise else None
        for row in self.services.user_repo.list(include_disabled=False):
            candidate = server.user_manager.get_by_id(row.id)
            if not candidate:
                continue
            subject = ""
            if self.enterprise:
                try:
                    subject = center.require_employee(candidate)
                except OctopError as exc:
                    if exc.code == ErrorCode.ENTERPRISE_FEISHU_REQUIRED:
                        continue
                    raise
            if not user_has_permission(candidate, "connector_enabled") and not (
                access and access.configured and access.status(candidate)["mcp_ids"]
            ):
                continue
            member_id = digest(["boards", row.id, subject])
            self.members[member_id] = candidate.label
            if row.id == self.user.id:
                self.actor = member_id

    def _visible(self, record: _Record) -> bool:
        return record.owner_id in self.members and (
            record.owner_id == self.actor
            or record.layout.audience == "all"
            or self.actor in record.layout.member_ids
        )

    def _summary(self, record: _Record) -> Template:
        layout = record.layout
        mine = record.owner_id == self.actor
        return Template(
            id=record.id,
            name=layout.name,
            owner=self.members[record.owner_id],
            mine=mine,
            revision=record.revision,
            updated_at=record.updated_at,
            audience=layout.audience,
            member_ids=layout.member_ids if mine else [],
            card_count=len(layout.cards),
            sources=sorted({source for card in layout.cards for source in card.sources()}),
        )

    def catalog(self) -> TemplateLibrary:
        records = sorted(
            self.document.records.values(), key=lambda r: (r.updated_at, r.id), reverse=True
        )
        return TemplateLibrary(
            mode="enterprise" if self.enterprise else "local",
            members=[Member(id=k, name=v) for k, v in self.members.items() if k != self.actor],
            templates=[self._summary(r) for r in records if self._visible(r)],
        )

    def _get(self, version: TemplateVersion, *, write: bool = False) -> _Record:
        record = self.document.records.get(version.id)
        if not record or not self._visible(record):
            raise OctopError.localized(ErrorCode.NOT_FOUND)
        if write and record.owner_id != self.actor:
            raise OctopError.localized(ErrorCode.FORBIDDEN)
        if record.revision != version.revision:
            raise conflict()
        return record

    def _save(self, record: _Record, action: str) -> None:
        # Preserve the order of projection columns in the serialized document.
        value = self.document.model_dump_json()
        if not self.services.settings_repo.compare_and_set(self.key, self.raw, value):
            raise conflict()
        self.services.audit_repo.write(
            actor=self.user.username,
            action="boards.templates." + action,
            target=record.id,
            payload=str(record.revision),
        )

    def publish(self, body: Publication) -> Template:
        if (
            self.actor in body.layout.member_ids
            or set(body.layout.member_ids) - self.members.keys()
        ):
            raise invalid()
        previous = self._get(body.target, write=True) if body.target else None
        record = _Record(
            id=previous.id if previous else new_ulid(),
            revision=previous.revision + 1 if previous else 1,
            owner_id=self.actor,
            updated_at=int(time.time()),
            layout=body.layout,
        )
        self.document.records[record.id] = record
        self._save(record, "update" if previous else "publish")
        return self._summary(record)

    def withdraw(self, version: TemplateVersion) -> None:
        record = self._get(version, write=True)
        del self.document.records[record.id]
        self._save(record, "withdraw")

    def copy(self, version: TemplateVersion) -> Snapshot:
        record = self._get(version)
        return Snapshot(
            template=self._summary(record),
            refreshMinutes=record.layout.refreshMinutes,
            cards=record.layout.cards,
        )


class BoardTemplates:
    """Node adapter. Never fall back to a private store during a remote write."""

    def __init__(self, server: Any, user: User, *, local: bool):
        self.server = server
        self.user = user
        self.client = None if local else client_for(server)

    async def _local(self) -> BoardCatalog:
        return await asyncio.to_thread(BoardCatalog, self.server, self.user, enterprise=False)

    def _planner(self) -> BoardPlanner:
        return BoardPlanner(sync_for(self.server), self.user.id, self.user.locale or "zh")

    async def catalog(self) -> TemplateLibrary:
        if not self.client:
            return (await self._local()).catalog()
        try:
            payload = await self.client.board_templates(self.user, "catalog")
            library = TemplateLibrary.model_validate(payload)
            if library.mode not in ("enterprise", "unsupported"):
                raise invalid()
            return library
        except OctopError as exc:
            if exc.code != ErrorCode.ENTERPRISE_UNAVAILABLE:
                raise
            return TemplateLibrary(mode="unavailable")

    async def publish(
        self, body: TemplateInput, template_id: str | None = None
    ) -> PublishedTemplate:
        if bool(template_id) != bool(body.revision):
            raise invalid()
        cards = await portable_cards(self._planner(), body.cards)
        if not cards:
            raise invalid()
        draft = Publication(
            layout=Layout(**body.model_dump(exclude={"revision", "cards"}), cards=cards),
            target=TemplateVersion(id=template_id, revision=body.revision)
            if template_id and body.revision
            else None,
        )
        if self.client:
            payload = await self.client.board_templates(self.user, "publish", draft.model_dump())
            template = Template.model_validate(payload)
        else:
            template = await asyncio.to_thread((await self._local()).publish, draft)
        return PublishedTemplate(template=template, skipped=len(body.cards) - len(cards))

    async def withdraw(self, version: TemplateVersion) -> None:
        if self.client:
            await self.client.board_templates(self.user, "withdraw", version.model_dump())
        else:
            await asyncio.to_thread((await self._local()).withdraw, version)

    async def copy(self, version: TemplateVersion) -> TemplateCopy:
        if self.client:
            payload = await self.client.board_templates(self.user, "copy", version.model_dump())
            snapshot = Snapshot.model_validate(payload)
        else:
            snapshot = (await self._local()).copy(version)
        cards, missing = await personal_cards(self._planner(), snapshot.cards)
        return TemplateCopy(
            template=snapshot.template,
            refreshMinutes=snapshot.refreshMinutes,
            cards=cards,
            missing_sources=missing,
        )
