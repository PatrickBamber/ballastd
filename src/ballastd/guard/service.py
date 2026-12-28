"""The guard inside the daemon: its settings, its loop, and what HTTP and MCP ask of it.

The engine works in threads; what it asks of the ledger and the store is read on the event
loop first, as neither may be read from another thread.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ballastd.errors import BallastError, ProbeError, ScopeGone, StateStoreError
from ballastd.guard.engine import GuardEngine
from ballastd.guard.model import GuardHost, ProcessKey, Relief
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
from ballastd.orchestrator.optimise import OptimisePlan
from ballastd.reservation import CgroupTarget, PidTarget
from ballastd.store import StateStore
from ballastd.strict import StrictModel
from ballastd.topology import PoolKind

__all__ = ["GuardService"]

log = logging.getLogger("ballastd")


Scopes = Callable[[str], tuple[int, ...]]
"""Every PID in a cgroup scope and below it; none, or :class:`ScopeGone`, only if it is gone
for sure. Any other error says that nobody knows who is in it."""


@dataclass(frozen=True, slots=True)
class _Accounted:
    """What the ledger accounts for in processes."""

    processes: frozenset[tuple[int, int, str]] = frozenset()
    """PID, start time and boot, as it recorded them."""
    groups: frozenset[str] = frozenset()


class Reclaims(Protocol):
    """What the guard uses of the optimiser."""

    def plan(self) -> OptimisePlan: ...

    async def apply(self, plan_id: str) -> object: ...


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
        *,
        scopes: Scopes | None = None,
        recover: bool = True,
    ) -> None:
        self.book = GuardBook(configured, state_dir)
        if self.book.problem is not None:
            log.warning("guard: %s; the configuration is used instead", self.book.problem)
        self._host = host
        self._orchestrator = orchestrator
        self._store = store
        self._scopes = scopes
        self._recover = recover
        self._owed = 0
        self._accounted: _Accounted | None = _Accounted()
        """``None`` while the ledger cannot be read."""
        self._unmatched: frozenset[int] = frozenset()
        """Members of a scope that the system did not know at the last walk: they have ended
        since, or this user may not see them."""
        self._asked: Relief | None = None
        self._stop = asyncio.Event()
        self._changing = asyncio.Lock()
        self._loop: asyncio.Task[None] | None = None
        self._relieving: asyncio.Task[None] | None = None
        self.engine = GuardEngine(
            host,
            self.book.current,
            state_dir,
            workload_pids=self._workload_pids,
            unmatched_pids=lambda: self._unmatched,
            owed=lambda: self._owed,
        )

    def _scope_pids(self, group: str) -> tuple[int, ...]:
        """None for a scope that is gone: its processes have ended.

        Raises :class:`ProbeError` for one that cannot be listed. Any process may then be of
        it, so the engine must not take the others for all there are."""
        if self._scopes is None:
            return ()
        try:
            return self._scopes(group)
        except ScopeGone:
            return ()
        except (BallastError, OSError, ValueError) as exc:
            raise ProbeError(
                "who belongs to a declared workload or a reservation cannot be told "
                f"({type(exc).__name__})"
            ) from exc

    def _workload_pids(self) -> tuple[ProcessKey, ...]:
        """Walks the scopes, so it runs in the engine's thread, at each look anew.

        The ledger names a process with its start time, and only that one counts: its PID may
        belong to a later process by now. A scope names whoever is in it at this moment.

        Raises :class:`ProbeError` if that is not known; the engine then changes nothing but
        to undo a change."""
        if self._accounted is None:
            raise ProbeError("what the ledger accounts for cannot be read")
        if self._host is None:
            return ()
        table = self._host.table
        found = {table.recorded(*each) for each in self._accounted.processes}
        pids = {pid for group in self._accounted.groups for pid in self._scope_pids(group)}
        members = {pid: table.key_of(pid) for pid in pids}
        self._unmatched = frozenset(pid for pid, key in members.items() if key is None)
        found.update(members.values())
        return tuple(sorted(each for each in found if each is not None))

    def _snapshot(self) -> None:
        """What the ledger still owes in host memory, and what it accounts for: processes and
        scopes. Only what has to be read on the event loop is read here.

        Those are the workloads of the leases and the targets of reservations: the guard
        shows them and never changes them.
        """
        topology = self._orchestrator.ledger.topology
        host_pools = {pool.id for pool in topology.pools if pool.kind is not PoolKind.VRAM}
        try:
            self._owed = sum(
                found.debt + found.reservation_debt
                for pool, found in self._orchestrator.ledger.headroom().items()
                if pool in host_pools
            )
            leased = [
                each.process for each in self._store.list_leases() if each.process is not None
            ]
            reservations = self._store.list_reservations()
        except (BallastError, StateStoreError, ValueError) as exc:
            log.warning("guard: the ledger cannot be read (%s)", type(exc).__name__)
            self._accounted = None
            return
        processes = {(each.pid, each.start_time_ticks, each.boot_id) for each in leased}
        groups = {each.cgroup_path for each in leased}
        for each in reservations:
            match each.target:
                case PidTarget(pid=pid, start_time_ticks=ticks):
                    processes.add((pid, ticks, each.boot_id))
                case CgroupTarget(cgroup_path=path):
                    groups.add(path)
        self._accounted = _Accounted(frozenset(processes), frozenset(groups))

    def start(self, optimiser: Reclaims) -> None:
        """Watch in the background, after undoing what an earlier daemon left held."""
        self._loop = asyncio.create_task(self._run(optimiser), name="ballastd-guard")

    async def _run(self, optimiser: Reclaims) -> None:
        if self._recover:
            try:
                await asyncio.to_thread(self.engine.recover)
            except Exception:
                log.exception("guard: recovery failed")
        while not self._stop.is_set():
            try:
                self._snapshot()
                self._asked = await asyncio.to_thread(self.engine.step)
                idle = self._relieving is None or self._relieving.done()
                if self._asked == "idle" and idle:
                    self._relieving = asyncio.create_task(self._relieve(optimiser))
            except Exception:
                log.exception("guard: a step failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self.engine.settings.interval_s)

    async def _relieve(self, optimiser: Reclaims) -> None:
        """Stops what ``ballast optimise`` would, if that is still asked."""
        try:
            plan = optimiser.plan()
            asked = self._asked == "idle" and self.engine.settings.declared_action == "idle"
            if plan.plan_id is not None and asked and not self._stop.is_set():
                await optimiser.apply(plan.plan_id)
        except Exception:
            log.exception("guard: making room failed")

    async def close(self, timeout_s: float) -> None:
        """End the loop, then resume and restore everything, in ``timeout_s`` at most."""
        self._stop.set()
        ending = asyncio.create_task(self._close(), name="ballastd-guard-close")
        done, _ = await asyncio.wait({ending}, timeout=timeout_s)
        if not done:
            log.warning("guard: closing takes too long; it is left behind")

    async def _close(self) -> None:
        if self._relieving is not None:
            self._relieving.cancel()
        try:
            await asyncio.to_thread(self.engine.close)
        except Exception:
            log.exception("guard: closing failed")
        pending = {each for each in (self._relieving, self._loop) if each is not None}
        if pending:
            await asyncio.wait(pending)
        self._loop = None

    async def status(self) -> GuardStatus:
        return await asyncio.to_thread(self.engine.status)

    async def log_entries(self, limit: int) -> GuardLogResponse:
        return GuardLogResponse(entries=await asyncio.to_thread(self.engine.entries, limit))

    async def request(self, request: TicketRequest) -> TicketAnswer:
        self._snapshot()
        return await asyncio.to_thread(self.engine.request, request)

    async def renew(self, ticket_id: str, renewal: TicketRenewal) -> TicketView:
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
            settings = await asyncio.to_thread(self.book.change, change)
            await asyncio.to_thread(self.engine.configure, settings)
        names = ", ".join(sorted(change.model_fields_set))
        log.info("guard: settings changed: %s", names or "none")
        return self.settings_view()
