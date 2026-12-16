"""Durable, member-scoped board metrics and background alert checks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel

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


class Inbox(BaseModel):
    count: int
    latest: MonitorEvent | None


class _Rule(BaseModel):
    monitor: BoardMonitor
    bindings: list[str]


class _State(BaseModel):
    owner: str
    rules: dict[str, _Rule] = {}

    def get(self, mid: str) -> BoardMonitor:
        if mid not in self.rules:
            raise OctopError.localized(ErrorCode.NOT_FOUND)
        return self.rules[mid].monitor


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
        return [r.monitor for r in state.rules.values()]

    async def list_rules(self, user: User) -> list[BoardMonitor]:
        rules = await asyncio.to_thread(self._visible, user)
        # Do not surface the fallback during a pending Feishu receipt, even on reconnect.
        if self._sending:
            for m in rules:
                m.events = [e for e in m.events if e.id not in self._sending]
        return rules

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
            return (event, subject) if event else None

        result = await asyncio.to_thread(self._change, uid, record)
        if not result:
            return
        # Commit before delivery so a restart cannot cause the same Feishu push twice.
        event, subject = result
        self._sending.add(event.id)
        try:
            if await send_private_alert(self.server, uid, subject, event.message):

                def sent(state: _State) -> None:
                    if snapshot.id in state.rules:
                        for item in state.get(snapshot.id).events:
                            if item.id == event.id:
                                item.channel = "feishu"

                await asyncio.to_thread(self._change, uid, sent)
                return
        finally:
            self._sending.discard(event.id)
        await notify_app(self.server, uid)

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
            if groups:
                user = await asyncio.to_thread(self.server.user_manager.get_by_id, uid)
                if user:
                    await asyncio.gather(*(self._check_group(user, g) for g in groups.values()))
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
