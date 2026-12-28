"""Crash recovery: replay the durable WAL state and reconcile it with the host.

Formal ``Crash``/``Recover``: the live lease index and ledger are volatile;
on startup they are rebuilt from the durable table (``live = Active``) before
anything is served. Reconciliation then makes every non-terminal row safe:

==========================  ==================================================
Persisted state             Recovery
==========================  ==================================================
PENDING / EVICTING          cancelled (FAILED): the request died with the
                            daemon; it held no charge. An interrupted switch's
                            victims are STOPPING rows and are handled below.
RESERVED                    rolled back (FAILED): nothing was launched.
STARTING, unbound           launch unconfirmed. With a scope-owning driver the
                            workload's deterministic scope is reclaimed (killed
                            and verified empty) before it becomes FAILED; if it
                            cannot be verified empty, recovery is blocked (fail
                            closed: an unrecorded process would hold memory
                            nobody accounts for). With only ``expected_cgroup``
                            a populated cgroup blocks recovery.
launched, breach recorded   a process escaped the scope (Windows): the charge stays held,
                            whatever is left of the scope, until an operator
                            acknowledges it (``ballast state breaches``) or a reboot is
                            proven. Another boot id alone does not prove one.
any bound, other boot       reaped (FAILED; STOPPING -> STOPPED): the process
                            cannot have survived a reboot.
RUNNING, alive              adopted.
STARTING, lease expired     stopped (STOPPED, ``lease.expire`` audited): never resumed.
STARTING, alive, probe      kept STARTING (its charge, startup slot) and its
                            ``[workloads.readiness]`` probe resumes in the
                            background for the rest of ``startup_timeout_s``
                            (:meth:`Orchestrator.resume_start`): serving is not
                            delayed by a slow model load, and the workload
                            becomes RUNNING or is stopped exactly as after a
                            fresh launch.
STARTING, alive, no probe   adopted if readiness passes, else stopped.
liveness unknown            never treated as dead: retried for
                            ``recovery_ready_timeout_s``; a RUNNING row is then
                            kept as is (the reaper re-checks it), a STARTING
                            row blocks recovery.
dead main PID / STOPPING    stopped and drained (orphaned children are killed);
                            credited only after verified release. A dead
                            process whose scope is empty (kernel-only residual)
                            or confirmed removed is credited on the first
                            check, without waiting out the stop grace period.
                            If release cannot be verified the row stays
                            STOPPING and keeps its charge, and the reaper
                            retries.
==========================  ==================================================

Memory reservations are restored into the ledger as they were admitted (no
gate re-run). A reservation from a previous boot, one already past its
deadline, or one that no longer fits the configured topology is dropped and
reported in :attr:`RecoveryReport.dropped_reservations`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ballastd.audit import audit
from ballastd.drivers.protocol import Driver, ScopeOwner
from ballastd.errors import BallastError, LedgerError, UnknownPool
from ballastd.lease import Lease, is_expired
from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import CHARGED_STATES, LAUNCHED_STATES, WorkloadState
from ballastd.orchestrator.attribution import ReservationAttributor
from ballastd.orchestrator.engine import (
    Orchestrator,
    OrchestratorConfig,
    ReadinessCheck,
    audit_reservation,
)
from ballastd.orchestrator.errors import RecoveryBlocked
from ballastd.orchestrator.host_guard import AdmissionGuard
from ballastd.orchestrator.planner import WorkloadPolicy
from ballastd.orchestrator.sweep import SweepSource
from ballastd.probes.protocol import CgroupProbe, ScopeState
from ballastd.reservation import Reservation
from ballastd.reservation import is_expired as reservation_expired
from ballastd.store.migrations import MigrationReport
from ballastd.store.sqlite import ScopeBreach, StateStore, WorkloadRecord
from ballastd.topology import Topology
from ballastd.workload import WorkloadSpec

__all__ = [
    "RecoveryAction",
    "RecoveryOutcome",
    "RecoveryReport",
    "recover",
    "restore_ledger",
]

_S = WorkloadState


class RecoveryOutcome(StrEnum):
    CANCELLED = "cancelled"
    LAUNCH_UNCONFIRMED = "launch_unconfirmed"
    PREVIOUS_BOOT = "reaped_previous_boot"
    ADOPTED = "adopted"
    RESUMED = "readiness_resumed"
    STOPPED = "stopped"
    STOP_UNVERIFIED = "stop_unverified"
    LIVENESS_UNKNOWN = "liveness_unknown"


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    workload_id: str
    previous: WorkloadState
    outcome: RecoveryOutcome
    state: WorkloadState
    """State after recovery."""
    detail: str = ""


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    boot_id: str
    actions: tuple[RecoveryAction, ...]
    migration: MigrationReport | None = None
    restored_reservations: tuple[str, ...] = ()
    dropped_reservations: tuple[tuple[str, str], ...] = ()
    """``(reservation_id, why)`` of reservations discarded during recovery."""

    def outcome(self, workload_id: str) -> RecoveryOutcome:
        for action in self.actions:
            if action.workload_id == workload_id:
                return action.outcome
        raise KeyError(workload_id)


def restore_ledger(
    topology: Topology,
    records: Iterable[WorkloadRecord],
    reservations: Iterable[Reservation] = (),
) -> ChargeLedger:
    """Formal ``Recover``: rebuild the volatile ledger from durable charged rows.

    Entries are restored in their persisted state without re-running the
    admission gate (they were admitted before the crash). Every charge is
    still validated against the current topology; the first sweep applied
    afterwards supplies observations and usage.
    """
    ledger = ChargeLedger(topology)
    for record in sorted(records, key=lambda r: r.workload_id):
        if record.state not in CHARGED_STATES:
            raise LedgerError(f"{record.workload_id} is {record.state.value}; not charged")
        try:
            ledger.restore(record.workload_id, record.state, record.charges)  # formal Recover
        except BallastError as exc:
            raise RecoveryBlocked(
                f"persisted workload {record.workload_id} no longer fits the topology: {exc}"
            ) from exc
    for reservation in sorted(reservations, key=lambda r: r.reservation_id):
        ledger.restore_reservation(
            reservation.reservation_id,
            reservation.pool_id,
            reservation.bytes,
            attributed=reservation.target is not None,
        )
    return ledger


def _recover_reservations(
    store: StateStore, topology: Topology, boot_id: str, now_ns: int
) -> tuple[list[Reservation], list[tuple[str, str]]]:
    """Keep live reservations of this boot; drop (durably) the rest, with the reason.

    Each drop is audited at once, before the first sweep: a recovery that is
    blocked later must not hide it. Its pool telemetry is therefore unknown.
    """
    kept: list[Reservation] = []
    dropped: list[tuple[str, str]] = []
    probe = ChargeLedger(topology)
    for reservation in store.list_reservations():
        rid = reservation.reservation_id
        why = None
        reason = ""  # the audit line's stable code for ``why``
        if reservation.boot_id != boot_id:
            why, reason = f"made in boot {reservation.boot_id}", "previous_boot"
        elif max(reservation.created_at_ns, reservation.renewed_at_ns) > now_ns:
            # The monotonic clock went backwards: a reboot under a constant boot id
            # (fake driver, macOS). Its expiry is meaningless on this clock.
            why, reason = "timestamped in the future (clock reset)", "clock_reset"
        elif reservation_expired(reservation, now_ns=now_ns):
            why = reason = "expired"
        else:
            try:
                probe.check_reservation(rid, reservation.pool_id, reservation.bytes)
            except BallastError as exc:
                why = f"no longer fits the topology: {exc}"
                reason = "unknown_pool" if isinstance(exc, UnknownPool) else "exceeds_pool"
        if why is None:
            kept.append(reservation)
        else:
            store.delete_reservation(rid, owner=None)
            dropped.append((rid, why))
            audit_reservation(
                "reservation.expire" if reason == "expired" else "reservation.release",
                reservation,
                None,
                reason=reason,
            )
    return kept, dropped


async def recover(
    *,
    store: StateStore,
    topology: Topology,
    driver: Driver,
    sweeper: SweepSource,
    cgroups: CgroupProbe,
    specs: Iterable[WorkloadSpec],
    boot_id: str,
    policies: Mapping[str, WorkloadPolicy] | None = None,
    guard: AdmissionGuard | None = None,
    readiness: ReadinessCheck | None = None,
    attributor: ReservationAttributor | None = None,
    config: OrchestratorConfig | None = None,
    clock: Callable[[], int] = time.monotonic_ns,
    expected_cgroup: Callable[[str], str] | None = None,
    migration: MigrationReport | None = None,
) -> tuple[Orchestrator, RecoveryReport]:
    """Reconcile persisted state and return a ready-to-serve orchestrator.

    A driver implementing :class:`~ballastd.drivers.protocol.ScopeOwner` lets
    recovery reclaim the scope of an unbound STARTING row. Otherwise
    ``expected_cgroup(workload_id)`` names the cgroup the driver would have used;
    with it, an unbound STARTING row whose cgroup is still populated blocks
    recovery instead of being silently forgotten.
    """
    actions: list[RecoveryAction] = []
    settings = config or OrchestratorConfig()
    survivors: list[tuple[WorkloadRecord, Lease]] = []
    unbound: list[str] = []
    last_ns = clock()

    def now() -> int:
        nonlocal last_ns
        last_ns = max(last_ns, clock())
        return last_ns

    for record in store.list_workloads():
        state = record.state
        wid = record.workload_id
        if state in (_S.STOPPED, _S.FAILED):
            continue
        lease = store.get_lease_by_workload(wid)
        if state in (_S.PENDING, _S.EVICTING, _S.RESERVED) or lease is None:
            store.finish_workload(wid, _S.FAILED, now_ns=now())
            actions.append(RecoveryAction(wid, state, RecoveryOutcome.CANCELLED, _S.FAILED))
            continue
        process = lease.process
        breach = store.get_breach(wid)
        if breach is not None and not _rebooted(breach, record, lease, boot_id, now()):
            survivors.append((record, lease))
            continue
        if process is None:  # STARTING: crashed between launch and bind
            detail = await _settle_unrecorded(driver, cgroups, expected_cgroup, wid, settings)
            unbound.append(wid)
            actions.append(
                RecoveryAction(wid, state, RecoveryOutcome.LAUNCH_UNCONFIRMED, _S.FAILED, detail)
            )
            continue
        if process.boot_id != boot_id:
            final = _S.STOPPED if state is _S.STOPPING else _S.FAILED
            store.finish_workload(wid, final, now_ns=now())
            actions.append(
                RecoveryAction(
                    wid, state, RecoveryOutcome.PREVIOUS_BOOT, final, f"boot {process.boot_id}"
                )
            )
            continue
        survivors.append((record, lease))

    reservations, dropped = _recover_reservations(store, topology, boot_id, now())
    ledger = restore_ledger(topology, (r for r, _ in survivors), reservations)
    orchestrator = Orchestrator(
        store=store,
        ledger=ledger,
        driver=driver,
        sweeper=sweeper,
        cgroups=cgroups,
        specs=specs,
        boot_id=boot_id,
        policies=policies,
        guard=guard,
        readiness=readiness,
        attributor=attributor,
        config=config,
        clock=now,
    )
    try:
        await orchestrator.sweep()
    except BallastError as exc:
        raise RecoveryBlocked(f"initial probe sweep failed: {exc}") from exc

    # The scope is empty. Keep its durable charge until a fresh sweep also passes.
    for wid in unbound:
        store.finish_workload(wid, _S.FAILED, now_ns=now())

    results = await asyncio.gather(
        *(
            _keep(r) if lease.process is None else _reconcile(orchestrator, r, lease)
            for r, lease in survivors
        )
    )
    unknown = sorted(
        a.workload_id
        for a in results
        if a.outcome is RecoveryOutcome.LIVENESS_UNKNOWN and a.state is _S.STARTING
    )
    if unknown:
        raise RecoveryBlocked(
            f"cannot tell whether starting workload(s) {', '.join(unknown)} are alive; "
            "check the driver and cgroup access, then restart"
        )
    for action in results:
        if action.outcome is RecoveryOutcome.RESUMED:
            orchestrator.resume_start(action.workload_id)
    actions.extend(results)
    actions.sort(key=lambda a: a.workload_id)
    return orchestrator, RecoveryReport(
        boot_id,
        tuple(actions),
        migration,
        restored_reservations=tuple(r.reservation_id for r in reservations),
        dropped_reservations=tuple(dropped),
    )


def _rebooted(
    breach: ScopeBreach, record: WorkloadRecord, lease: Lease, boot_id: str, now_ns: int
) -> bool:
    """Is it proven that the host booted again since the breach?

    Another boot id is not enough: on Windows it changes too if the boot counter cannot be
    read or the wall clock is set. The clock of the records starts again with a boot and
    never goes back otherwise, so one that is behind them is proof. A host that has been up
    for longer than they say proves nothing, and the operator has to acknowledge the breach.
    """
    last = max(record.updated_at_ns, lease.armed_at_ns or 0, lease.last_renewed_at_ns or 0)
    return breach.boot_id != boot_id and now_ns < last


async def _settle_unrecorded(
    driver: Driver,
    cgroups: CgroupProbe,
    expected_cgroup: Callable[[str], str] | None,
    wid: str,
    config: OrchestratorConfig,
) -> str:
    """Make sure an unbound STARTING row left nothing running; raise if it may have."""
    if isinstance(driver, ScopeOwner):
        return await _reclaim_unrecorded(driver, wid, config)
    if expected_cgroup is None:
        raise RecoveryBlocked(f"{wid}: cannot establish the scope of an unbound launch")
    path = expected_cgroup(wid)
    try:
        state = await asyncio.to_thread(cgroups.scope_state, path)
    except (BallastError, OSError) as exc:
        raise RecoveryBlocked(f"{wid}: cannot inspect cgroup {path}: {exc}") from exc
    if state is ScopeState.POPULATED:
        raise RecoveryBlocked(f"{wid}: cgroup {path} holds processes that were never recorded")
    if not state.released:
        raise RecoveryBlocked(f"{wid}: cgroup {path} still pins memory that was never recorded")
    return ""


async def _reclaim_unrecorded(driver: ScopeOwner, wid: str, config: OrchestratorConfig) -> str:
    """Kill and verify empty the scope of a launch that was never recorded."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + config.kill_timeout_s
    attempts = 0
    while True:
        attempts += 1
        error: BallastError | None = None
        try:
            if await asyncio.to_thread(driver.reclaim_scope, wid):
                return "" if attempts == 1 else "reclaimed an unrecorded scope"
        except BallastError as exc:
            error = exc
        if loop.time() >= deadline:
            why = f": {error}" if error is not None else " (still populated)"
            raise RecoveryBlocked(
                f"{wid}: scope {driver.scope_for(wid)} of an unrecorded launch could not be "
                f"verified empty{why}"
            )
        await asyncio.sleep(config.poll_interval_s)


async def _keep(record: WorkloadRecord) -> RecoveryAction:
    """An unbound start whose scope was breached: held until an operator acknowledges it."""
    why = "a process escaped its scope"
    wid, state = record.workload_id, record.state
    return RecoveryAction(wid, state, RecoveryOutcome.STOP_UNVERIFIED, state, why)


async def _reconcile(
    orchestrator: Orchestrator, record: WorkloadRecord, lease: Lease
) -> RecoveryAction:
    wid = record.workload_id
    state = record.state
    process = lease.process
    assert process is not None  # noqa: S101
    assert state in LAUNCHED_STATES  # noqa: S101
    check = await orchestrator.check_release(process)
    if state is not _S.STOPPING and check.alive is None:
        # Unknown is not dead: never stop a workload on a failed inspection.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + orchestrator.config.recovery_ready_timeout_s
        while check.alive is None and loop.time() < deadline:
            await asyncio.sleep(orchestrator.config.poll_interval_s)
            check = await orchestrator.check_release(process)
        if check.alive is None:
            return RecoveryAction(
                wid, state, RecoveryOutcome.LIVENESS_UNKNOWN, state, "liveness unknown; kept"
            )
    expired = state is _S.STARTING and is_expired(lease, now_ns=orchestrator.now_ns())
    if expired and check.alive is True:
        # Its lease ran out while the daemon was down: never resume (or adopt) it.
        audit(
            "lease.expire",
            lease_id=lease.lease_id,
            workload_id=wid,
            owner=lease.owner,
            reason="expired_while_starting",
        )
        detail = "lease expired before the workload became ready"
    elif state is not _S.STOPPING and check.alive is True:
        if state is _S.RUNNING:
            return RecoveryAction(wid, state, RecoveryOutcome.ADOPTED, _S.RUNNING)
        spec = orchestrator.specs.get(record.spec_name)
        if spec is not None and spec.readiness is not None:
            return RecoveryAction(
                wid,
                state,
                RecoveryOutcome.RESUMED,
                _S.STARTING,
                f"probing {spec.readiness.target} in the background",
            )
        ready, why = await orchestrator.check_ready(
            wid, process, orchestrator.config.recovery_ready_timeout_s
        )
        if ready:
            orchestrator.mark_running(wid, timed=False)
            return RecoveryAction(wid, state, RecoveryOutcome.ADOPTED, _S.RUNNING, why)
        detail = why
    else:
        detail = "main process gone" if state is not _S.STOPPING else "stop interrupted"
    final = _S.STOPPED if state is _S.STOPPING or expired else _S.FAILED
    orchestrator.mark_stopping(wid, reason=f"recovery: {detail}")
    if await orchestrator.stop_workload(wid, final):
        return RecoveryAction(wid, state, RecoveryOutcome.STOPPED, final, detail)
    return RecoveryAction(wid, state, RecoveryOutcome.STOP_UNVERIFIED, _S.STOPPING, detail)
