"""Durable, member-scoped board metrics and background alert checks."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from typing import Any, Literal, TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from octop.i18n import tr
from octop.infra.connectors.accounts.actor import authenticated_vault_actor
from octop.infra.connectors.board_delivery import notify_app, send_private_alert
from octop.infra.connectors.board_formula import (
    BoardMonitor,
    MonitorEvent,
    MonitorInput,
    Reading,
    evaluate,
)
from octop.infra.connectors.board_metrics import _ENTRIES, METRIC_SOURCES, read_board_metrics
from octop.infra.connectors.board_plan import BoardPlanner
from octop.infra.connectors.enterprise_mcp_sync import sync_for
from octop.infra.crypto.fernet import decrypt_json, encrypt_json
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User

logger = logging.getLogger(__name__)
_PREFIX = "boards.monitors."
_PURPOSE = "board_monitors_fernet"
_T = TypeVar("_T")
Rows = list[dict[str, object]]
SUMMARY_WINDOW_SECONDS = 90
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Inbox(BaseModel):
    count: int
    latest: MonitorEvent | None


class DeliverySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quietStart: str | None = Field(default=None, max_length=5)
    quietEnd: str | None = Field(default=None, max_length=5)

    @model_validator(mode="after")
    def check_quiet(self) -> DeliverySettings:
        start, end = self.quietStart, self.quietEnd
        if start is None and end is None:
            return self
        if not start or not end or not _CLOCK.fullmatch(start) or not _CLOCK.fullmatch(end):
            raise ValueError("Quiet hours need a start and end time")
        if start == end:
            raise ValueError("Quiet hours cannot cover the whole day")
        return self


class _Rule(BaseModel):
    monitor: BoardMonitor
    bindings: list[str]


class _Pending(BaseModel):
    eventId: str
    monitorId: str
    kind: Literal["alert", "recovery"]
    queuedAt: datetime
    mergeKey: str
    urgent: bool = False
    summary: bool = False


class _State(BaseModel):
    owner: str
    rules: dict[str, _Rule] = {}
    pending: list[_Pending] = []
    quietStart: str | None = None
    quietEnd: str | None = None

    def get(self, mid: str) -> BoardMonitor:
        if mid not in self.rules:
            raise OctopError.localized(ErrorCode.NOT_FOUND)
        return self.rules[mid].monitor


def _period_key(monitor: BoardMonitor) -> str:
    source = monitor.recipe or ",".join(monitor.metrics)
    filt = f"{monitor.filter.field}={monitor.filter.value}" if monitor.filter else ""
    return f"{monitor.boardId}\0{source}\0{filt}"


def _in_quiet(now: datetime, start: str | None, end: str | None) -> bool:
    if not start or not end:
        return False
    clock = now.strftime("%H:%M")
    if start < end:
        return start <= clock < end
    return clock >= start or clock < end


def _event(monitor: BoardMonitor, event_id: str) -> MonitorEvent | None:
    return next((item for item in monitor.events if item.id == event_id), None)


class BoardMonitors:
    def __init__(self, server: Any):
        self.server = server
        self.sync = sync_for(server)
        self._task: asyncio.Task[None] | None = None
        self._checking: set[tuple[int, str]] = set()
        self._sending: set[str] = set()
        self._slots = asyncio.Semaphore(3)

    def _owner(self, uid: int) -> str:
        return self.sync.store.server_name("board-monitor", user_id=uid)

    def _load(self, uid: int) -> tuple[str | None, _State]:
        services = self.server.services
        raw = services.settings_repo.get(_PREFIX + str(uid))
        owner = self._owner(uid)
        if raw:
            data = decrypt_json(services.secret_repo, _PURPOSE, raw.encode("ascii"))
            state = _State.model_validate(data)
            if state.owner == owner:
                return raw, state
        return raw, _State(owner=owner)

    def _change(self, uid: int, action: Callable[[_State], _T]) -> _T:
        services = self.server.services
        for _ in range(5):
            raw, state = self._load(uid)
            result = action(state)
            if self._owner(uid) != state.owner:
                raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
            encoded = encrypt_json(services.secret_repo, _PURPOSE, state.model_dump(mode="json"))
            if services.settings_repo.compare_and_set(
                _PREFIX + str(uid), raw, encoded.decode("ascii")
            ):
                return result
        raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_CONFLICT)

    def _visible(self, user: User) -> list[BoardMonitor]:
        _, state = self._load(user.id)
        if not state.rules:
            return []
        active = self.sync.store.runtime_bindings(user.id)
        for rule in state.rules.values():
            if not active.keys() >= set(rule.bindings):
                m = rule.monitor
                m.value, m.events, m.status = None, [], "unavailable"
                m.error = tr("boards.monitor.unavailable", user.locale)
        for rule in state.rules.values():
            rule.monitor.events = [e for e in rule.monitor.events if e.delivered]
        return [r.monitor for r in state.rules.values()]

    async def list_rules(self, user: User) -> list[BoardMonitor]:
        rules = await asyncio.to_thread(self._visible, user)
        # Do not surface the fallback during a pending Feishu receipt, even on reconnect.
        if self._sending:
            for m in rules:
                m.events = [e for e in m.events if e.id not in self._sending]
        return rules

    async def settings(self, user: User) -> DeliverySettings:
        _, state = await asyncio.to_thread(self._load, user.id)
        return DeliverySettings(quietStart=state.quietStart, quietEnd=state.quietEnd)

    async def save_settings(self, user: User, body: DeliverySettings) -> DeliverySettings:
        uid = user.id
        owner = await asyncio.to_thread(self._owner, uid)

        def update(state: _State) -> DeliverySettings:
            if state.owner != owner:
                raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
            state.quietStart, state.quietEnd = body.quietStart, body.quietEnd
            return body

        return await asyncio.to_thread(self._change, uid, update)

    async def inbox(self, user: User) -> Inbox:
        events = [
            event
            for m in await self.list_rules(user)
            for event in m.events
            if event.channel == "app" and not event.read
        ]
        return Inbox(count=len(events), latest=max(events, key=lambda e: e.at, default=None))

    async def save(
        self,
        user: User,
        body: MonitorInput,
        mid: str | None = None,
        *,
        previous: MonitorInput | None = None,
    ) -> BoardMonitor:
        uid = user.id
        owner = await asyncio.to_thread(self._owner, uid)
        if body.recipe:
            definition = await BoardPlanner(self.sync, uid, user.locale)._unseal(body.recipe)
            bindings = [definition.owner]
        else:
            bindings = await asyncio.to_thread(
                lambda: [
                    self.sync.store.server_name(_ENTRIES[src], user_id=uid)
                    for src in sorted({METRIC_SOURCES[m] for m in body.metrics})
                ]
            )

        def update(state: _State) -> BoardMonitor:
            if state.owner != owner or not self.sync.store.runtime_bindings(uid).keys() >= set(
                bindings
            ):
                raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
            m = BoardMonitor(**body.model_dump())
            if mid is not None:
                old = state.get(mid)
                if previous is not None and any(
                    getattr(old, k) != getattr(previous, k) for k in MonitorInput.model_fields
                ):
                    raise OctopError.localized(ErrorCode.ENTERPRISE_RESOURCE_CONFLICT)
                m.id = old.id
                same_formula = all(
                    getattr(old, k) == getattr(m, k)
                    for k in ("recipe", "metrics", "left", "right", "filter", "op")
                )
                if same_formula:
                    m.events = old.events
                    # Cosmetic edits must not re-arm an active alert.
                    if all(
                        getattr(old, k) == getattr(m, k)
                        for k in ("comparison", "threshold", "consecutive", "enabled")
                    ):
                        m = old.model_copy(
                            update={k: getattr(body, k) for k in MonitorInput.model_fields}
                        )
            state.rules[m.id] = _Rule(monitor=m, bindings=bindings)
            return m

        return await asyncio.to_thread(self._change, uid, update)

    async def toggle(self, user: User, mid: str, enabled: bool) -> BoardMonitor:
        def change(state: _State) -> BoardMonitor:
            m = state.get(mid)
            if m.enabled != enabled:
                m.enabled = enabled
                m.incident = False
                m.checkedAt, m.lastCountedAt, m.value = None, None, None
                m.status, m.streak, m.error = "pending", 0, ""
            return m

        await asyncio.to_thread(self._change, user.id, change)
        return await self._current(user, mid)

    async def read(self, user: User, mid: str) -> None:
        def mark(state: _State) -> None:
            for e in state.get(mid).events:
                e.read = True

        await asyncio.to_thread(self._change, user.id, mark)

    async def remove(self, user: User, mid: str) -> None:
        def delete(state: _State) -> None:
            state.get(mid)
            del state.rules[mid]

        await asyncio.to_thread(self._change, user.id, delete)

    async def _sample(self, user: User, body: MonitorInput) -> Rows:
        with authenticated_vault_actor(user.id):
            if body.recipe:
                card = await BoardPlanner(self.sync, user.id, user.locale).refresh(body.recipe)
                if len(set(card.columns)) != len(card.columns):
                    raise ValueError
                return await asyncio.to_thread(
                    lambda: [dict(zip(card.columns, row, strict=True)) for row in card.rows]
                )
            sources = list(dict.fromkeys(METRIC_SOURCES[m] for m in body.metrics))
            result = await read_board_metrics(self.sync, user.id, sources, user.locale)
            row: dict[str, object] = {}
            for source in result.sources:
                if (
                    source.status == "unavailable"
                    or tr("boards.incomplete", user.locale) in source.warnings
                ):
                    raise ValueError
                for metric in source.metrics:
                    row[metric.id] = metric.value
                    row[metric.id + ".previous"] = metric.previous
            return [row]

    async def _rows(self, user: User, body: MonitorInput) -> Rows | None:
        try:
            async with self._slots:
                return await self._sample(user, body)
        except Exception as exc:
            logger.info("Board monitor read unavailable (%s)", type(exc).__name__)
            return None

    async def _evaluate(self, user: User, body: MonitorInput, rows: Rows | None) -> Reading:
        if rows is None:
            return Reading(error=tr("boards.monitor.unavailable", user.locale))
        return await asyncio.to_thread(evaluate, body, rows, user.locale)

    async def preview(self, user: User, body: MonitorInput) -> Reading:
        return await self._evaluate(user, body, await self._rows(user, body))

    async def _current(self, user: User, mid: str) -> BoardMonitor:
        for m in await self.list_rules(user):
            if m.id == mid:
                return m
        raise OctopError.localized(ErrorCode.NOT_FOUND)

    async def check(self, user: User, mid: str) -> BoardMonitor:
        await self._check_group(user, [await self._current(user, mid)])
        return await self._current(user, mid)

    async def _check_group(self, user: User, group: list[BoardMonitor]) -> None:
        # A manual check and the timer may overlap. Only the first reserves the sample.
        uid = user.id
        batch = [m for m in group if (uid, m.id) not in self._checking and m.enabled]
        if not batch:
            return
        self._checking.update((uid, m.id) for m in batch)
        try:
            rows = await self._rows(user, batch[0])
            for m in batch:
                reading = await self._evaluate(user, m, rows)
                await self._record(user, m, reading)
        finally:
            self._checking.difference_update((uid, m.id) for m in batch)

    async def _record(self, user: User, snapshot: BoardMonitor, reading: Reading) -> None:
        uid = user.id
        now = datetime.now(ZoneInfo(self.server.services.config.default_timezone))

        def record(state: _State) -> tuple[MonitorEvent, str] | None:
            rule = state.rules.get(snapshot.id)
            if not rule:
                return None
            m = rule.monitor
            # Re-read after MCP I/O. A delete, pause, edit or other worker wins.
            if m.checkedAt != snapshot.checkedAt or any(
                getattr(m, k) != getattr(snapshot, k) for k in MonitorInput.model_fields
            ):
                return None
            subject = str(self.sync.store.state(uid)["subject"])
            if not self.sync.store.runtime_bindings(uid).keys() >= set(rule.bindings):
                m.observe(
                    Reading(error=tr("boards.monitor.unavailable", user.locale)), now, user.locale
                )
                return None
            event = m.observe(reading, now, user.locale)
            if event and event.kind == "recovery":
                held = [
                    item
                    for item in state.pending
                    if item.monitorId == m.id and item.kind == "alert"
                ]
                if held:
                    ids = {item.eventId for item in held}
                    state.pending = [item for item in state.pending if item.eventId not in ids]
                    for item in m.events:
                        if item.id in ids or item.id == event.id:
                            item.delivered = True
                            item.read = True
                    return None
            if not event:
                return None
            hold = m.severity != "urgent" and (
                _in_quiet(now, state.quietStart, state.quietEnd)
                or (m.deliveryMode == "summary" and event.kind == "alert")
            )
            if hold:
                state.pending.append(
                    _Pending(
                        eventId=event.id,
                        monitorId=m.id,
                        kind=event.kind,
                        queuedAt=now,
                        mergeKey=_period_key(m),
                        urgent=m.severity == "urgent",
                        summary=m.deliveryMode == "summary",
                    )
                )
                return None
            event.delivered = True
            return (event, subject)

        result = await asyncio.to_thread(self._change, uid, record)
        if result:
            # Commit before delivery so a restart cannot cause the same Feishu push twice.
            event, subject = result
            await self._deliver(user, subject, [event], event.message)
        await self._flush(user)

    async def _deliver(
        self, user: User, subject: str, events: list[MonitorEvent], message: str
    ) -> None:
        uid = user.id
        ids = [event.id for event in events]
        monitor_ids = []
        _, state = await asyncio.to_thread(self._load, uid)
        for rule in state.rules.values():
            if any(item.id in ids for item in rule.monitor.events):
                monitor_ids.append(rule.monitor.id)
        if not await asyncio.to_thread(self._authorized_sync, uid, monitor_ids):
            return
        self._sending.update(ids)
        try:
            if await send_private_alert(self.server, uid, subject, message):

                def sent(state: _State) -> None:
                    for rule in state.rules.values():
                        for item in rule.monitor.events:
                            if item.id in ids:
                                item.channel = "feishu"
                                item.delivered = True

                await asyncio.to_thread(self._change, uid, sent)
                return
        finally:
            self._sending.difference_update(ids)
        if await asyncio.to_thread(self._authorized_sync, uid, monitor_ids):
            await notify_app(self.server, uid)

    def _authorized_sync(self, uid: int, monitor_ids: list[str]) -> bool:
        _, state = self._load(uid)
        if not monitor_ids or state.owner != self._owner(uid):
            return False
        active = self.sync.store.runtime_bindings(uid)
        for mid in monitor_ids:
            rule = state.rules.get(mid)
            if not rule or not rule.monitor.enabled or not active.keys() >= set(rule.bindings):
                return False
        return True

    def _summary_message(
        self, items: list[tuple[BoardMonitor, MonitorEvent]], locale: str, now: datetime
    ) -> str:
        first = items[0][0]
        lines = [
            tr(
                "boards.monitor.summaryItem",
                locale,
                card=monitor.cardTitle,
                name=monitor.name,
                value=f"{(event.value if event.value is not None else monitor.value) or 0:,.12g}",
                unit=event.unit or monitor.unit,
                threshold=(
                    f"{event.threshold:,.12g}{event.unit or monitor.unit}"
                    if event.threshold is not None
                    else ""
                ),
            )
            for monitor, event in items
        ]
        return tr(
            "boards.monitor.summary",
            locale,
            board=first.boardName,
            items="\n".join(lines),
            time=now.strftime("%Y-%m-%d %H:%M %Z"),
        )

    async def _flush(self, user: User) -> None:
        uid = user.id
        now = datetime.now(ZoneInfo(self.server.services.config.default_timezone))

        _, preview = await asyncio.to_thread(self._load, uid)
        if not preview.pending or _in_quiet(now, preview.quietStart, preview.quietEnd):
            return
        if not any(
            not p.summary
            or p.kind != "alert"
            or (now - p.queuedAt).total_seconds() >= SUMMARY_WINDOW_SECONDS
            for p in preview.pending
        ):
            return
        # Re-fetch grants before exposing held events. A failed refresh keeps them pending.
        try:
            await self.sync.sync(user)
        except OctopError:
            return

        def claim(state: _State) -> tuple[str, list[tuple[list[str], list[str], str]]] | None:
            if not state.pending:
                return None
            quiet = _in_quiet(now, state.quietStart, state.quietEnd)
            ready: list[_Pending] = []
            kept: list[_Pending] = []
            for item in state.pending:
                rule = state.rules.get(item.monitorId)
                event = _event(rule.monitor, item.eventId) if rule else None
                if not rule or not rule.monitor.enabled or not event or event.delivered:
                    continue
                if item.kind == "alert" and not rule.monitor.incident:
                    event.delivered = True
                    event.read = True
                    continue
                wait = (
                    item.summary
                    and item.kind == "alert"
                    and not item.urgent
                    and (now - item.queuedAt).total_seconds() < SUMMARY_WINDOW_SECONDS
                )
                if item.urgent or (not quiet and not wait):
                    ready.append(item)
                else:
                    kept.append(item)
            state.pending = kept
            if not ready:
                return None
            subject = str(self.sync.store.state(uid)["subject"])
            batches: list[tuple[list[str], list[str], str]] = []
            grouped: dict[str, list[_Pending]] = {}
            singles: list[_Pending] = []
            for item in ready:
                if item.summary and item.kind == "alert" and not item.urgent:
                    grouped.setdefault(item.mergeKey, []).append(item)
                else:
                    singles.append(item)
            for item in singles:
                rule = state.rules[item.monitorId]
                event = _event(rule.monitor, item.eventId)
                if not event:
                    continue
                if not self.sync.store.runtime_bindings(uid).keys() >= set(rule.bindings):
                    event.delivered = True
                    event.read = True
                    continue
                event.delivered = True
                batches.append(([event.id], [item.monitorId], event.message))
            for group in grouped.values():
                pairs: list[tuple[BoardMonitor, MonitorEvent]] = []
                ids: list[str] = []
                mids: list[str] = []
                allowed = True
                for item in group:
                    rule = state.rules[item.monitorId]
                    event = _event(rule.monitor, item.eventId)
                    if not event:
                        continue
                    if not self.sync.store.runtime_bindings(uid).keys() >= set(rule.bindings):
                        allowed = False
                    event.delivered = True
                    pairs.append((rule.monitor, event))
                    ids.append(event.id)
                    mids.append(item.monitorId)
                if not pairs:
                    continue
                if not allowed:
                    for _, event in pairs:
                        event.read = True
                    continue
                message = (
                    pairs[0][1].message
                    if len(pairs) == 1
                    else self._summary_message(pairs, user.locale, now)
                )
                batches.append((ids, mids, message))
            return subject, batches

        claimed = await asyncio.to_thread(self._change, uid, claim)
        if not claimed:
            return
        subject, batches = claimed
        for ids, mids, message in batches:
            if not await asyncio.to_thread(self._authorized_sync, uid, mids):
                continue
            _, state = await asyncio.to_thread(self._load, uid)
            events = [
                event
                for rule in state.rules.values()
                for event in rule.monitor.events
                if event.id in ids
            ]
            if len(events) == len(ids):
                await self._deliver(user, subject, events, message)

    async def _due(self, uid: int) -> None:
        try:
            _, state = await asyncio.to_thread(self._load, uid)
            now = datetime.now(ZoneInfo(self.server.services.config.default_timezone))
            groups: dict[tuple[str, ...], list[BoardMonitor]] = {}
            for rule in state.rules.values():
                m = rule.monitor
                if m.enabled and (
                    not m.checkedAt or (now - m.checkedAt).total_seconds() >= 60 * m.intervalMinutes
                ):
                    groups.setdefault((m.recipe or "", *rule.bindings), []).append(m)
            user = await asyncio.to_thread(self.server.user_manager.get_by_id, uid)
            if user:
                await self._flush(user)
                if groups:
                    await asyncio.gather(*(self._check_group(user, g) for g in groups.values()))
                    await self._flush(user)
        except Exception as exc:
            logger.warning("Board monitor cycle skipped (%s)", type(exc).__name__)

    async def tick(self) -> None:
        keys = await asyncio.to_thread(self.server.services.settings_repo.keys_with_prefix, _PREFIX)
        await asyncio.gather(
            *(self._due(int(k[len(_PREFIX) :])) for k in keys if k[len(_PREFIX) :].isdigit())
        )

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:
                logger.warning("Board monitor scheduler unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(10)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="board-monitors")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None


def monitors_for(server: Any) -> BoardMonitors:
    instance: BoardMonitors | None = getattr(server, "_board_monitors", None)
    if instance is None:
        instance = BoardMonitors(server)
        server._board_monitors = instance
    return instance
