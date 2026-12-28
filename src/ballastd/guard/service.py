"""The guard inside the daemon: its settings, its loop, and what HTTP and MCP ask of it.

The engine works in threads; what it asks of the ledger and the store is read on the event
loop first, as neither may be read from another thread.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from ballastd.audit import audit
from ballastd.errors import BallastError, StateStoreError
from ballastd.guard.engine import GuardEngine
from ballastd.guard.model import GuardHost, Relief
from ballastd.guard.settings import SETTINGS, GuardBook, GuardSettings, SettingValue
from ballastd.guard.wire import (
    GuardLogResponse,
    GuardSettingsResponse,
    GuardSettingView,
    GuardStatus,
    TicketAnswer,
    TicketRenewal,
    TicketRequest,
    TicketView,
)
from ballastd.orchestrator.engine import Orchestrator
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.store import StateStore
from ballastd.strict import StrictModel
from ballastd.topology import PoolKind

__all__ = ["GuardService"]

log = logging.getLogger("ballastd")


class Relieves(Protocol):
    async def relieve(self) -> bool: ...


def _plain(value: object) -> SettingValue:
    if isinstance(value, tuple):
        return tuple(str(each) for each in value)
    if isinstance(value, bool | int | float):
        return value
    return str(value)


class GuardService:
    def __init__(
        self,
        configured: GuardSettings,
        state_dir: Path,
        host: GuardHost | None,
        orchestrator: Orchestrator,
        store: StateStore,
        thrash: ThrashGuard | None,
    ) -> None:
        self.book = GuardBook(configured, state_dir)
        if self.book.problem is not None:
            log.warning("guard: %s; the configuration is used instead", self.book.problem)
        self._orchestrator = orchestrator
        self._store = store
        self._thrash = thrash
        self._owed = 0
        self._pids: tuple[int, ...] = ()
        self._stop = asyncio.Event()
        self._changing = asyncio.Lock()
        self._loop: asyncio.Task[None] | None = None
        self._relieving: asyncio.Task[None] | None = None
        self.engine = GuardEngine(
            host,
            self.book.current,
            state_dir,
            workload_pids=lambda: self._pids,
            owed=lambda: self._owed,
        )
        self._set_thrash_limits(self.book.current)

    def _set_thrash_limits(self, settings: GuardSettings) -> None:
        if self._thrash is None:
            return
        value = settings.start_psi_percent
        self._thrash.thresholds = replace(
            self._thrash.thresholds,
            some_avg10=value,
            some_avg60=0.6 * value,
            full_avg10=0.4 * value,
            full_avg60=0.2 * value,
        )

    def _snapshot(self) -> None:
        """What the ledger still owes in host memory, and the processes of the leases."""
        topology = self._orchestrator.ledger.topology
        host_pools = {pool.id for pool in topology.pools if pool.kind is not PoolKind.VRAM}
        try:
            self._owed = sum(
                found.debt + found.reservation_debt
                for pool, found in self._orchestrator.ledger.headroom().items()
                if pool in host_pools
            )
            self._pids = tuple(
                lease.process.pid
                for lease in self._store.list_leases()
                if lease.process is not None
            )
        except (BallastError, StateStoreError, ValueError) as exc:
            log.warning("guard: the ledger cannot be read (%s)", type(exc).__name__)

    async def start(self, idle: Relieves, least: Relieves) -> None:
        """Undo what an earlier daemon left held, then watch."""
        try:
            await asyncio.to_thread(self.engine.recover)
        except Exception:
            log.exception("guard: recovery failed")
        self._loop = asyncio.create_task(self._run(idle, least), name="ballastd-guard")

    async def _run(self, idle: Relieves, least: Relieves) -> None:
        while not self._stop.is_set():
            try:
                self._snapshot()
                relief = await asyncio.to_thread(self.engine.step)
                if relief is not None and (self._relieving is None or self._relieving.done()):
                    self._relieving = asyncio.create_task(self._relieve(relief, idle, least))
            except Exception:
                log.exception("guard: a step failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self.engine.settings.interval_s)

    async def _relieve(self, relief: Relief, idle: Relieves, least: Relieves) -> None:
        try:
            if not await idle.relieve() and relief == "stop":
                await least.relieve()
        except Exception:
            log.exception("guard: making room failed")

    async def close(self) -> None:
        """End the loop, then resume and restore everything."""
        self._stop.set()
        if self._loop is not None:
            await self._loop
            self._loop = None
        if self._relieving is not None:
            self._relieving.cancel()
            with suppress(asyncio.CancelledError):
                await self._relieving
        try:
            await asyncio.to_thread(self.engine.close)
        except Exception:
            log.exception("guard: closing failed")

    async def status(self) -> GuardStatus:
        return await asyncio.to_thread(self.engine.status)

    async def log_entries(self, limit: int) -> GuardLogResponse:
        return GuardLogResponse(entries=await asyncio.to_thread(self.engine.entries, limit))

    async def request(self, request: TicketRequest) -> TicketAnswer:
        self._snapshot()
        return await asyncio.to_thread(self.engine.request, request)

    async def renew(self, ticket_id: str, renewal: TicketRenewal) -> TicketView:
        self._snapshot()
        return await asyncio.to_thread(self.engine.renew, ticket_id, renewal)

    async def end(self, ticket_id: str) -> None:
        await asyncio.to_thread(self.engine.end, ticket_id)

    def settings_view(self) -> GuardSettingsResponse:
        book = self.book
        current = book.current.model_dump()
        configured = book.configured.model_dump()
        return GuardSettingsResponse(
            settings=tuple(
                GuardSettingView(
                    name=name,
                    group=each.group,
                    label=each.label,
                    help=each.help,
                    unit=each.unit,
                    value=_plain(current[name]),
                    source=book.source(name),
                    fallback=_plain(configured[name]),
                    default=each.default,
                    minimum=each.low if each.unit not in ("switch", "choice", "names") else None,
                    maximum=each.high if each.unit not in ("switch", "choice", "names") else None,
                    choices=each.choices,
                )
                for name, each in SETTINGS.items()
            ),
            problem=book.problem,
        )

    async def change_settings(self, change: StrictModel) -> GuardSettingsResponse:
        """Saved, and in force at once."""
        async with self._changing:
            settings = self.book.change(change)
            self._set_thrash_limits(settings)
            await asyncio.to_thread(self.engine.configure, settings)
        asked = change.model_dump(mode="json", exclude_unset=True)
        audit(
            "settings.guard",
            **{k: ",".join(v) if isinstance(v, list) else v for k, v in asked.items()},
        )
        return self.settings_view()
