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
STARTING, unbound           launch unconfirmed: FAILED, unless the expected
                            cgroup is still populated (fail closed: an unknown
                            process would hold memory nobody accounts for).
any bound, other boot       reaped (FAILED; STOPPING -> STOPPED): the process
                            cannot have survived a reboot.
RUNNING, alive              adopted.
STARTING, alive             adopted if readiness passes, else stopped.
dead main PID / STOPPING    stopped and drained (orphaned children are killed);
                            credited only after verified release. If release
                            cannot be verified the row stays STOPPING and keeps
                            its charge, and the reaper retries.
==========================  ==================================================
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from ballastd.drivers.protocol import Driver
from ballastd.errors import BallastError, LedgerError
from ballastd.lease import Lease
from ballastd.ledger import ChargeLedger, LedgerEntry
from ballastd.lifecycle import CHARGED_STATES, LAUNCHED_STATES, WorkloadState
from ballastd.orchestrator.engine import Orchestrator, OrchestratorConfig, ReadinessCheck
from ballastd.orchestrator.errors import RecoveryBlocked
from ballastd.orchestrator.planner import WorkloadPolicy
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.orchestrator.sweep import SweepSource
from ballastd.probes.protocol import CgroupProbe
from ballastd.store.migrations import MigrationReport
from ballastd.store.sqlite import StateStore, WorkloadRecord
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
    STOPPED = "stopped"
    STOP_UNVERIFIED = "stop_unverified"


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

    def outcome(self, workload_id: str) -> RecoveryOutcome:
        for action in self.actions:
            if action.workload_id == workload_id:
                return action.outcome
        raise KeyError(workload_id)


def restore_ledger(topology: Topology, records: Iterable[WorkloadRecord]) -> ChargeLedger:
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
            pending = ledger.admit(record.workload_id, record.charges)
        except BallastError as exc:
            raise RecoveryBlocked(
                f"persisted workload {record.workload_id} no longer fits the topology: {exc}"
            ) from exc
        ledger._entries[record.workload_id] = LedgerEntry(  # formal Recover
            record.workload_id, record.state, pending.charges
        )
    return ledger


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
    guard: ThrashGuard | None = None,
    readiness: ReadinessCheck | None = None,
    config: OrchestratorConfig | None = None,
    clock: Callable[[], int] = time.monotonic_ns,
    expected_cgroup: Callable[[str], str] | None = None,
    migration: MigrationReport | None = None,
) -> tuple[Orchestrator, RecoveryReport]:
    """Reconcile persisted state and return a ready-to-serve orchestrator.

    ``expected_cgroup(workload_id)`` names the cgroup the driver would have used;
    with it, an unbound STARTING row whose cgroup is still populated blocks
    recovery instead of being silently forgotten.
    """
    actions: list[RecoveryAction] = []
    survivors: list[tuple[WorkloadRecord, Lease]] = []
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
        if process is None:  # STARTING: crashed between launch and bind
            if expected_cgroup is not None:
                path = expected_cgroup(wid)
                try:
                    populated = await asyncio.to_thread(cgroups.is_populated, path)
                except (BallastError, OSError) as exc:
                    raise RecoveryBlocked(f"{wid}: cannot inspect cgroup {path}: {exc}") from exc
                if populated:
                    raise RecoveryBlocked(
                        f"{wid}: cgroup {path} holds processes that were never recorded"
                    )
            store.finish_workload(wid, _S.FAILED, now_ns=now())
            actions.append(
                RecoveryAction(wid, state, RecoveryOutcome.LAUNCH_UNCONFIRMED, _S.FAILED)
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

    ledger = restore_ledger(topology, (r for r, _ in survivors))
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
        config=config,
        clock=now,
    )
    try:
        await orchestrator.sweep()
    except BallastError as exc:
        raise RecoveryBlocked(f"initial probe sweep failed: {exc}") from exc

    results = await asyncio.gather(*(_reconcile(orchestrator, r, lease) for r, lease in survivors))
    actions.extend(results)
    actions.sort(key=lambda a: a.workload_id)
    return orchestrator, RecoveryReport(boot_id, tuple(actions), migration)


async def _reconcile(
    orchestrator: Orchestrator, record: WorkloadRecord, lease: Lease
) -> RecoveryAction:
    wid = record.workload_id
    state = record.state
    process = lease.process
    assert process is not None  # noqa: S101 - survivors are bound
    assert state in LAUNCHED_STATES  # noqa: S101
    check = await asyncio.to_thread(orchestrator.verifier.check, process)
    if state is not _S.STOPPING and check.alive is True:
        if state is _S.RUNNING:
            return RecoveryAction(wid, state, RecoveryOutcome.ADOPTED, _S.RUNNING)
        ready, why = await orchestrator.check_ready(
            wid, process, orchestrator.config.recovery_ready_timeout_s
        )
        if ready:
            orchestrator.mark_running(wid)
            return RecoveryAction(wid, state, RecoveryOutcome.ADOPTED, _S.RUNNING, why)
        detail = why
    else:
        detail = "main process gone" if state is not _S.STOPPING else "stop interrupted"
    final = _S.STOPPED if state is _S.STOPPING else _S.FAILED
    orchestrator.mark_stopping(wid)
    if await orchestrator.stop_workload(wid, final):
        return RecoveryAction(wid, state, RecoveryOutcome.STOPPED, final, detail)
    return RecoveryAction(wid, state, RecoveryOutcome.STOP_UNVERIFIED, _S.STOPPING, detail)
