"""Typed, non-executable calculations over a saved board query."""

from __future__ import annotations

import math
import operator
import re
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from octop.i18n import tr
from octop.infra.connectors.board_metrics import METRIC_SOURCES

Label = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
_COMPARISONS = {
    "gt": (">", operator.gt),
    "gte": ("≥", operator.ge),
    "lt": ("<", operator.lt),
    "lte": ("≤", operator.le),
}
_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?")


class Term(BaseModel, extra="forbid"):
    field: str = Field(max_length=512)
    agg: Literal["first", "last", "sum", "avg", "max", "min", "count"]


class Dimension(BaseModel, extra="forbid"):
    field: Label
    value: str = Field(max_length=2048)


class MonitorInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    boardId: Label
    boardName: Label
    cardId: Label
    cardTitle: Label
    name: str = Field(max_length=120, pattern=r"\S")
    definition: str = Field(default="", max_length=2000)
    unit: str = Field(default="", max_length=40)
    metrics: list[str]
    recipe: str | None = Field(default=None, min_length=1, max_length=65536)
    left: Term
    op: Literal["value", "add", "subtract", "multiply", "divide", "percent", "change"]
    right: Term | None = None
    filter: Dimension | None = None
    target: FiniteFloat | None = None
    comparison: Literal["none", "gt", "gte", "lt", "lte"]
    threshold: FiniteFloat | None = None
    consecutive: int = Field(ge=1, strict=True)
    intervalMinutes: int = Field(ge=1, strict=True)
    enabled: bool
    notifyRecovery: bool
    deliveryMode: Literal["immediate", "summary"] = "immediate"
    severity: Literal["normal", "urgent"] = "normal"

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if bool(self.metrics) == bool(self.recipe) or not METRIC_SOURCES.keys() >= set(
            self.metrics
        ):
            raise ValueError("Select one board data source")
        if self.op != "value" and self.right is None:
            raise ValueError("Missing right operand")
        if self.comparison != "none" and self.threshold is None:
            raise ValueError("Missing threshold")
        if self.filter and not self.recipe:
            raise ValueError("Only tables have dimensions")
        for term in (self.left, self.right):
            if term is None:
                continue
            if not term.field and term.agg != "count":
                raise ValueError("Missing field")
            if self.metrics and (
                term.agg != "first" or term.field.removesuffix(".previous") not in self.metrics
            ):
                raise ValueError("Unknown metric")
        return self


class MonitorEvent(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex)
    kind: Literal["alert", "recovery"]
    message: str
    channel: Literal["feishu", "app"] = "app"
    at: datetime
    read: bool = False
    value: FiniteFloat | None = None
    threshold: FiniteFloat | None = None
    comparison: Literal["gt", "gte", "lt", "lte"] | None = None
    unit: str = ""
    delivered: bool = True


class Reading(BaseModel):
    value: FiniteFloat | None = None
    error: str = ""


class BoardMonitor(MonitorInput):
    id: str = Field(default_factory=lambda: uuid4().hex)
    value: FiniteFloat | None = None
    status: Literal["pending", "normal", "warning", "alert", "unavailable"] = "pending"
    streak: int = 0
    checkedAt: datetime | None = None
    error: str = ""
    events: list[MonitorEvent] = Field(default_factory=list)
    # An interrupted read must neither resolve nor re-trigger an open incident.
    incident: bool = False
    lastCountedAt: datetime | None = None

    def observe(self, reading: Reading, now: datetime, locale: str) -> MonitorEvent | None:
        self.checkedAt = now
        self.value, self.error = reading.value, reading.error
        if self.value is None:
            self.streak = 0
            self.status = "unavailable"
            return None
        if self.comparison == "none" or self.threshold is None or not self.enabled:
            self.status = "normal"
            return None
        symbol, compare = _COMPARISONS[self.comparison]
        if compare(self.value, self.threshold):
            if (
                not self.streak
                or not self.lastCountedAt
                or (now - self.lastCountedAt).total_seconds() >= 60 * self.intervalMinutes
            ):
                self.streak += 1
                self.lastCountedAt = now
            self.status = "alert" if self.incident or self.streak >= self.consecutive else "warning"
            if self.incident or self.status != "alert":
                return None
            self.incident = True
            kind: Literal["alert", "recovery"] = "alert"
        else:
            self.streak, self.status = 0, "normal"
            if not self.incident:
                return None
            self.incident = False
            if not self.notifyRecovery:
                return None
            kind = "recovery"

        message = tr(
            "boards.monitor." + kind,
            locale,
            board=self.boardName,
            card=self.cardTitle,
            name=self.name,
            value=f"{self.value:,.12g}",
            unit=self.unit,
            threshold=f"{symbol} {self.threshold:,.12g}{self.unit}",
            count=self.streak,
            time=now.strftime("%Y-%m-%d %H:%M %Z"),
        )
        event = MonitorEvent(
            kind=kind,
            message=message,
            at=now,
            value=self.value,
            threshold=self.threshold,
            comparison=self.comparison,
            unit=self.unit,
            delivered=False,
        )
        self.events = [event, *self.events[:49]]
        return event


def _number(value: object) -> float:
    if isinstance(value, str) and _NUMBER.fullmatch(value.strip()):
        value = float(value.strip().removesuffix("%").replace(",", ""))
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError
    return float(value)


def _aggregate(term: Term, rows: list[dict[str, object]]) -> float:
    if term.agg == "count":
        return float(len(rows))
    if term.agg in ("first", "last"):
        return _number(rows[0 if term.agg == "first" else -1][term.field])
    numbers = [_number(row[term.field]) for row in rows]
    if term.agg == "max":
        return max(numbers)
    if term.agg == "min":
        return min(numbers)
    total = math.fsum(numbers)
    return total / len(rows) if term.agg == "avg" else total


def evaluate(rule: MonitorInput, rows: list[dict[str, object]], locale: str) -> Reading:
    try:
        if rule.filter:
            dim = rule.filter
            rows = [
                r
                for r in rows
                if r[dim.field] is not None
                and (
                    str(r[dim.field]) == dim.value
                    or (
                        isinstance(r[dim.field], (float, int))
                        and _NUMBER.fullmatch(dim.value)
                        and _number(r[dim.field]) == _number(dim.value)
                    )
                )
            ]
        if not rows:
            raise ValueError
        value = _aggregate(rule.left, rows)
        if rule.op != "value" and rule.right:
            rhs = _aggregate(rule.right, rows)
            match rule.op:
                case "add":
                    value += rhs
                case "subtract":
                    value -= rhs
                case "multiply":
                    value *= rhs
                case "divide":
                    value /= rhs
                case "percent":
                    value = value / rhs * 100
                case "change":
                    value = (value - rhs) / abs(rhs) * 100
        return Reading(value=value)
    except ZeroDivisionError:
        return Reading(error=tr("boards.monitor.zero", locale))
    except (ArithmeticError, KeyError, ValueError):
        return Reading(error=tr("boards.monitor.missing", locale))
