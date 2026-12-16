"""Convert personal board reads to data-free layouts and bind them for another member."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from octop.infra.connectors.board_metrics import _ENTRIES, METRIC_SOURCES
from octop.infra.connectors.board_plan import (
    BoardPlanner,
    View,
    _Projection,
    _Query,
    _Recipe,
    _resolve,
)
from octop.infra.connectors.board_projection import _PRIVATE_VALUE, _public
from octop.infra.connectors.board_tools import BoardTool, _validate_args
from octop.infra.enterprise_resources.models import StrictModel
from octop.infra.errors import OctopError


def _label(value: str) -> str:
    if (
        not value.strip()
        or _PRIVATE_VALUE.search(value)
        or re.search(
            r"[\x00-\x1f<>{}]|://|(?:token|password|secret|api[_-]?key|密钥|密码)\s*[:=： ]",
            value,
            re.I,
        )
    ):
        raise ValueError("Private or invalid label")
    return value


Label = Annotated[str, Field(min_length=1, max_length=60), AfterValidator(_label)]
Interval = Literal[0, 5, 15, 30, 60]


class CardStyle(StrictModel):
    type: View
    width: Literal[1, 2, 3]
    title: Label | None = None
    metrics: list[str]

    @model_validator(mode="after")
    def known_metrics(self) -> CardStyle:
        if not set(self.metrics) <= METRIC_SOURCES.keys():
            raise ValueError("Unknown board metric")
        return self


class PersonalCard(CardStyle):
    recipe: str | None = Field(default=None, min_length=1, max_length=65536, repr=False)

    @model_validator(mode="after")
    def one_kind(self) -> PersonalCard:
        if bool(self.recipe) == bool(self.metrics):
            raise ValueError("Expected either a recipe or metrics")
        return self


class PortableRead(StrictModel):
    source: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    tool: str = Field(pattern=r"^[\w.-]{1,128}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    arguments: dict[str, str | int]
    path: str = Field(max_length=300)
    fields: dict[str, Label] = Field(min_length=1)
    limit: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def public_projection(self) -> PortableRead:
        if any(not _public(key) for key in self.fields) or (
            self.path and not all(_public(key) for key in self.path.split("."))
        ):
            raise ValueError("Private board projection")
        # Never remove a private filter and thereby broaden a query. Skip the entire
        # card unless every argument is a portable date, window or display limit.
        for key, value in self.arguments.items():
            name = key.replace("_", "").lower()
            if (
                name
                in {
                    "startdate",
                    "enddate",
                    "datestart",
                    "dateend",
                    "since",
                    "until",
                    "start",
                    "end",
                    "date",
                    "from",
                    "to",
                    "fromdate",
                    "todate",
                }
                and isinstance(value, str)
                and re.fullmatch(
                    r"@(today|week|month|lastMonth)([+-]\d{1,4})?|\d{4}-\d{2}-\d{2}", value
                )
            ):
                continue
            if (
                name in {"days", "lastdays", "limit", "top", "topn", "pagesize"}
                and isinstance(value, int)
                and 0 < value < 100000
            ):
                continue
            raise ValueError("Non-portable board argument")
        return self


class PortableCard(CardStyle):
    read: PortableRead | None = None

    @model_validator(mode="after")
    def one_kind(self) -> PortableCard:
        if bool(self.read) == bool(self.metrics) or (self.read and not self.title):
            raise ValueError("Expected either a named read or metrics")
        return self

    def sources(self) -> set[str]:
        if self.read:
            return {self.read.source}
        return {_ENTRIES[METRIC_SOURCES[m]] for m in self.metrics}


async def portable_cards(planner: BoardPlanner, cards: list[PersonalCard]) -> list[PortableCard]:
    result = []
    for card in cards:
        if not card.recipe:
            result.append(PortableCard(**card.model_dump(exclude={"recipe"})))
            continue
        try:
            definition = await planner._unseal(card.recipe)
            read = PortableRead(
                **definition.query.model_dump(),
                fingerprint=definition.fingerprint,
                **definition.view.model_dump(include={"path", "fields", "limit"}),
            )
            result.append(
                PortableCard(
                    title=card.title or definition.view.title,
                    type=card.type,
                    width=card.width,
                    metrics=[],
                    read=read,
                )
            )
        except (OctopError, ValueError):
            continue
    return result


async def personal_cards(
    planner: BoardPlanner, cards: list[PortableCard]
) -> tuple[list[PersonalCard], list[str]]:
    """Discover once per MCP. No data reads or model calls occur during import."""
    sources = {source for card in cards for source in card.sources()}
    try:
        # Standalone installations without a center may still copy preset layouts.
        available = (
            set(await planner.tools.entries()) if planner.sync.enabled else set(_ENTRIES.values())
        )
    except (OctopError, RuntimeError, TimeoutError, ValueError):
        available = set()
    catalogs: dict[str, dict[str, BoardTool]] = {}
    result = []
    missing = sources - available
    for card in cards:
        if card.sources() - available:
            continue
        style = card.model_dump(exclude={"read"})
        read = card.read
        if not read:
            result.append(PersonalCard(**style))
            continue
        try:
            if read.source not in catalogs:
                catalogs[read.source] = {}
                tools = await planner.tools.tools(read.source)
                catalogs[read.source] = {tool.name: tool for tool in tools}
            tool = catalogs[read.source].get(read.tool)
            if not tool or tool.fingerprint != read.fingerprint:
                raise ValueError("MCP contract unavailable")
            _validate_args(tool.schema, _resolve(read.arguments, planner.today))
            definition = _Recipe(
                owner=await planner._owner(read.source),
                fingerprint=tool.fingerprint,
                query=_Query(source=read.source, tool=tool.name, arguments=read.arguments),
                view=_Projection(
                    title=card.title or tool.name,
                    type=card.type,
                    path=read.path,
                    fields=read.fields,
                    limit=read.limit,
                ),
            )
            result.append(PersonalCard(**style, recipe=await planner._seal(definition)))
        except (OctopError, RuntimeError, TimeoutError, ValueError):
            missing.add(read.source)
    return result, sorted(missing)
