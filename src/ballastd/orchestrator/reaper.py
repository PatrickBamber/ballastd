"""Idle/TTL and orphan lease reaper.

Each pass inspects every launched workload that is not busy (mid-admission,
mid-start or already being stopped):

* **Orphans** (final state FAILED): the bound process belongs to a previous
  boot, its PID is gone, its PID was recycled by a different process (start
  time differs), or it escaped its cgroup. Liveness comes from an injectable
  :class:`~ballastd.orchestrator.liveness.ProcessLiveness`; an ``UNKNOWN``
  answer never reaps anything.
* **Expired leases** (final state STOPPED): the hard TTL or the idle TTL
  elapsed. Expiry is re-checked synchronously right before the workload is
  moved to STOPPING, so a renewal that lands during the scan wins.
* **Stuck stops** (final state STOPPED): STOPPING rows whose previous stop
  attempt could not verify release are retried.
* **Abandoned starts** (final state FAILED, or STOPPED if the lease of a launched
  process expired): STARTING rows that no task looks after, because the store failed
  while the start ended (:meth:`Orchestrator.start_abandoned`). They hold the startup
  slot of their pools, so they are ended without waiting for a timer.
* **Expired memory reservations** are dropped (their bytes stop counting
  against headroom); see :meth:`Reaper.expire_reservations`.

Reaping always goes through the orchestrator's stop path: graceful stop, kill
after the grace period, cgroup-drain verification and a fresh sweep before
the memory is credited back to the ledger.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from enum import StrEnum

from ballastd.audit import audit
from ballastd.errors import UnknownWorkload
from ballastd.lease import Lease, is_expired
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator.engine import Orchestrator
from ballastd.orchestrator.liveness import DriverLiveness, ProcessLiveness, ProcessStatus
from ballastd.reservation import Reservation

__all__ = ["ReapDecision", "ReapReason", "ReapResult", "Reaper", "expiry_reason"]

_S = WorkloadState


class ReapReason(StrEnum):
    TTL_EXPIRED = "ttl_expired"
    IDLE_EXPIRED = "idle_expired"
    PREVIOUS_BOOT = "orphan_previous_boot"
    PROCESS_DEAD = "orphan_process_dead"
    PID_RECYCLED = "orphan_pid_recycled"
    CGROUP_ESCAPED = "orphan_cgroup_escaped"
    STOP_RETRY = "stop_retry"
    START_FAILED = "start_failed"


_ORPHAN = {
    ProcessStatus.PREVIOUS_BOOT: ReapReason.PREVIOUS_BOOT,
    ProcessStatus.DEAD: ReapReason.PROCESS_DEAD,
    ProcessStatus.RECYCLED: ReapReason.PID_RECYCLED,
    ProcessStatus.ESCAPED: ReapReason.CGROUP_ESCAPED,
}


@dataclass(frozen=True, slots=True)
class ReapDecision:
    workload_id: str
    lease_id: str
    reason: ReapReason

    @property
    def final_state(self) -> WorkloadState:
        if self.reason is ReapReason.START_FAILED or self.reason in _ORPHAN.values():
            return _S.FAILED
        return _S.STOPPED


@dataclass(frozen=True, slots=True)
class ReapResult:
    decision: ReapDecision
    released: bool
    """Release verified and credited; ``False`` leaves the workload STOPPING (a start
    without a process on record: STARTING), with its charge."""


def expiry_reason(lease: Lease, now_ns: int) -> ReapReason | None:
    """Which timer expired at ``now_ns`` (hard TTL wins ties), or ``None``."""
    if not is_expired(lease, now_ns=now_ns) or lease.armed_at_ns is None:
        return None
    if lease.ttl_s is not None and now_ns >= lease.armed_at_ns + max(1, round(lease.ttl_s * 1e9)):
        return ReapReason.TTL_EXPIRED
    return ReapReason.IDLE_EXPIRED


class Reaper:
    def __init__(self, orchestrator: Orchestrator, liveness: ProcessLiveness | None = None) -> None:
        self._orch = orchestrator
        self._liveness = liveness or DriverLiveness(orchestrator.driver, orchestrator.boot_id)
        self.expired_reservations: tuple[Reservation, ...] = ()
        """Reservations dropped by the most recent pass."""

    async def scan(self) -> tuple[ReapDecision, ...]:
        """Decide what to reap (no state changes)."""
        store = self._orch.store
        decisions: list[ReapDecision] = []
        for lease in store.list_leases():
            wid = lease.workload_id
            if self._orch.is_busy(wid):
                continue
            record = store.get_workload(wid)
            if record is None:
                continue
            if record.state is _S.STOPPING:
                decisions.append(ReapDecision(wid, lease.lease_id, ReapReason.STOP_RETRY))
                continue
            if self._orch.start_abandoned(wid):
                bound = lease.process is not None
                expired = expiry_reason(lease, self._orch.now_ns()) if bound else None
                decisions.append(
                    ReapDecision(wid, lease.lease_id, expired or ReapReason.START_FAILED)
                )
                continue
            if record.state is not _S.RUNNING or lease.process is None:
                continue
            status = await asyncio.to_thread(self._liveness.status, lease.process)
            if status in _ORPHAN:
                decisions.append(ReapDecision(wid, lease.lease_id, _ORPHAN[status]))
                continue
            if status is ProcessStatus.ALIVE:
                reason = expiry_reason(lease, self._orch.now_ns())
                if reason is not None:
                    decisions.append(ReapDecision(wid, lease.lease_id, reason))
        return tuple(sorted(decisions, key=lambda d: d.workload_id))

    def expire_reservations(self) -> tuple[Reservation, ...]:
        """Drop every memory reservation whose TTL elapsed; return what was dropped."""
        expired = self._orch.expire_reservations()
        self.expired_reservations = expired
        return expired

    async def reap_once(self) -> tuple[ReapResult, ...]:
        """Expire reservations, then reap workloads (results cover workloads only)."""
        self.expire_reservations()
        decisions = await self.scan()
        started: list[tuple[ReapDecision, asyncio.Task[bool]]] = []
        for decision in decisions:
            if not self._still_due(decision):
                continue
            # Synchronous from here to begin_reap: what we read is what it acts on. Only a
            # non-busy RUNNING or abandoned one is moved to STOPPING by this reap; anything else
            # (released, evicted or stopped since the scan) must not be audited as expired.
            expiring = decision.reason in (
                ReapReason.TTL_EXPIRED,
                ReapReason.IDLE_EXPIRED,
            ) and self._transitions(decision.workload_id)
            owner = self._owner(decision.lease_id)
            task = self._orch.begin_reap(
                decision.workload_id, decision.final_state, reason=decision.reason.value
            )
            if task is None:
                continue
            if expiring:
                audit(
                    "lease.expire",
                    lease_id=decision.lease_id,
                    workload_id=decision.workload_id,
                    owner=owner,
                    reason=decision.reason.value,
                )
            started.append((decision, task))
        results = await asyncio.gather(*(asyncio.shield(t) for _, t in started))
        return tuple(ReapResult(d, ok) for (d, _), ok in zip(started, results, strict=True))

    def _transitions(self, wid: str) -> bool:
        """Would :meth:`Orchestrator.begin_reap` move ``wid`` to STOPPING now?"""
        if self._orch.is_busy(wid):
            return False
        if self._orch.start_abandoned(wid):
            return True
        try:
            return self._orch.ledger.entry(wid).state is _S.RUNNING
        except UnknownWorkload:
            return False

    def _owner(self, lease_id: str) -> str | None:
        lease = self._orch.store.get_lease(lease_id)
        return None if lease is None else lease.owner

    def _still_due(self, decision: ReapDecision) -> bool:
        """Synchronous re-check right before acting (a renewal may have landed)."""
        if decision.reason is ReapReason.START_FAILED:
            return self._orch.start_abandoned(decision.workload_id)
        if decision.reason not in (ReapReason.TTL_EXPIRED, ReapReason.IDLE_EXPIRED):
            return True
        lease = self._orch.store.get_lease(decision.lease_id)
        return lease is not None and expiry_reason(lease, self._orch.now_ns()) is not None

    async def run(self, interval_s: float, stop: asyncio.Event) -> None:
        """Reap every ``interval_s`` until ``stop`` is set."""
        if isinstance(interval_s, bool) or not math.isfinite(interval_s) or interval_s <= 0:
            raise ValueError("interval_s must be a positive finite number")
        while not stop.is_set():
            await self.reap_once()
            try:
                await asyncio.wait_for(stop.wait(), interval_s)
            except TimeoutError:
                continue
