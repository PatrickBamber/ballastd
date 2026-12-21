"""Async orchestrator: admission, eviction, per-pool startup gate, release.

Formal correspondence (``formal/BallastdLedger.tla``):

=====================  =====================================================
Formal action          Engine step
=====================  =====================================================
``Admit``              :meth:`Orchestrator._try_reserve` (ledger ``reserve``
                       + durable ``reserve_workload`` with an armed lease;
                       the model's ``timers`` gain the request here, which
                       for an evicting request happens only after every
                       victim's release was verified)
``BeginSwitch``        :meth:`Orchestrator._begin_eviction`
``Verify``             :meth:`Orchestrator._finalize` after release is verified
``Start``              :meth:`Orchestrator._begin_start`
``FinishStart``        readiness passed: STARTING -> RUNNING
``Close``              owner release, rejection, cancellation and rollback
                       paths (``_rollback``, failed launch/readiness)
``Crash``/``Recover``  daemon exit, then :func:`~ballastd.orchestrator.recovery.recover`
                       rebuilding the live lease index before serving
``PressureChange``     external memory pressure observed by the probe sweep
=====================  =====================================================

Concurrency model
-----------------
All ledger and store mutations are **synchronous critical sections** that run
on the event-loop thread and never ``await``; they are therefore atomic with
respect to every other coroutine, and every one of them is a single store
transaction whose ledger update runs last (so a refused ledger step rolls the
store back). No critical section is ever held across a driver call, a probe
read, a readiness check or a polling sleep: those run in worker threads via
:func:`asyncio.to_thread` or between critical sections. Status reads never
wait, and requests on independent pools proceed concurrently. The startup gate
(``OneStartup``) is the ledger's: at most one STARTING workload per physical
pool, while different discrete GPU pools start in parallel.

If a store commit fails *after* the ledger was updated, memory and disk may
disagree; the engine then marks itself inconsistent and refuses every further
mutation (fail closed) until restarted through crash recovery. The same
happens when a launch failed and the driver cannot prove its scope is empty:
the row stays STARTING (charged) and recovery reconciles the scope.

Usage attribution
-----------------
Observed usage is attributed by *physical pool*, not by domain name: usage a
probe reports in a domain the workload is not charged in (e.g. cgroup ``host``
memory of a GPU-only charge on a unified pool) counts against the workload's
charged domain in the same pool. Usage in a pool the workload has no charge in
is kept as *unattributed* and still blocks release verification, so real
memory is never silently dropped.
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import TypeVar

from ballastd.drivers.protocol import Driver, Finalizer, ScopeOwner
from ballastd.errors import (
    BallastError,
    GateClosed,
    InvalidSweep,
    LaunchRejected,
    LeaseExpired,
    LedgerError,
    ProbeError,
    StaleObservation,
    UnknownDomain,
    UnknownLease,
    UnknownWorkload,
)
from ballastd.lease import Lease, ProcessIdentity, check_release, is_expired
from ballastd.ledger import ChargeLedger, LedgerEntry, PoolHeadroom, ProbeSweep
from ballastd.lifecycle import LAUNCHED_STATES, WorkloadState
from ballastd.orchestrator.errors import (
    AdmissionTimeout,
    EvictionFailed,
    InsufficientMemory,
    OrchestratorInconsistent,
    ShuttingDown,
    StartFailed,
    UnknownSpec,
    WorkloadBusy,
)
from ballastd.orchestrator.planner import (
    EvictionPlan,
    VictimInfo,
    WorkloadPolicy,
    plan_eviction,
)
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.orchestrator.sweep import SweepReading, SweepSource
from ballastd.orchestrator.verify import ReleaseVerifier
from ballastd.probes.protocol import CgroupProbe, ScopeState
from ballastd.store.sqlite import StateStore, WorkloadRecord
from ballastd.topology import DomainId, PoolId, Topology
from ballastd.workload import WorkloadSpec

__all__ = [
    "Orchestrator",
    "OrchestratorConfig",
    "OrchestratorStatus",
    "ReadinessCheck",
    "StartResult",
]

_S = WorkloadState
_T = TypeVar("_T")

#: ``(workload_id, process) -> ready``; synchronous, always called off the event loop.
ReadinessCheck = Callable[[str, ProcessIdentity], bool]


def _positive(name: str, value: float) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number of seconds")


@dataclass(frozen=True, slots=True)
class OrchestratorConfig:
    poll_interval_s: float = 0.25
    """Polling period for release verification, readiness and blocked gates."""
    admission_timeout_s: float = 120.0
    """How long a request may wait on switch locks, pending releases or the startup gate."""
    kill_timeout_s: float = 10.0
    """After SIGKILL, how long to wait for the cgroup to drain."""
    default_stop_grace_s: float = 30.0
    """Grace period for workloads whose spec is no longer configured."""
    recovery_ready_timeout_s: float = 30.0
    """Crash recovery: how long a surviving STARTING workload may take to prove readiness."""

    def __post_init__(self) -> None:
        for name in (
            "poll_interval_s",
            "admission_timeout_s",
            "kill_timeout_s",
            "default_stop_grace_s",
            "recovery_ready_timeout_s",
        ):
            _positive(name, getattr(self, name))


@dataclass(frozen=True, slots=True)
class StartResult:
    workload_id: str
    lease: Lease
    plan: EvictionPlan | None
    """The eviction plan that was executed, if any."""
    evicted: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OrchestratorStatus:
    generation: int
    headroom: Mapping[PoolId, PoolHeadroom]
    workloads: tuple[LedgerEntry, ...]
    starting: Mapping[PoolId, tuple[str, ...]]
    inflight: frozenset[str]
    stopping: frozenset[str]
    inconsistent: str | None = None
    unverified: Mapping[str, str] = field(default_factory=dict)
    """Workloads whose last stop attempt could not verify release, with the reason."""
    unattributed: Mapping[str, int] = field(default_factory=dict)
    """Observed bytes per workload in pools it holds no charge in (blocks release)."""


@dataclass(frozen=True, slots=True)
class _Request:
    workload_id: str
    owner: str
    lease_id: str
    ttl_s: float | None
    idle_ttl_s: float | None


def _retrieve(future: asyncio.Future[None]) -> None:
    """Mark a detached task's outcome as retrieved (its caller may have been cancelled)."""
    if not future.cancelled():
        future.exception()


def _default_id() -> str:
    return uuid.uuid4().hex[:12]


def attribute_usage(
    topology: Topology, charges: Mapping[DomainId, int], observed: Mapping[DomainId, int]
) -> tuple[dict[DomainId, int], int]:
    """Map observed per-domain usage onto charged domains by physical pool.

    Returns ``(usage, unattributed)``: usage keyed only by charged domains (the
    first charged domain of the same pool absorbs usage reported in a sibling
    domain), and the bytes observed in pools the workload has no charge in.
    """
    charged_in: dict[PoolId, DomainId] = {}
    for domain in sorted(charges):
        charged_in.setdefault(topology.pool_of(domain), domain)
    usage: dict[DomainId, int] = {}
    unattributed = 0
    for domain, amount in observed.items():
        try:
            target = domain if domain in charges else charged_in.get(topology.pool_of(domain))
        except UnknownDomain:
            target = None
        if target is None:
            unattributed += amount
        else:
            usage[target] = usage.get(target, 0) + amount
    return usage, unattributed


class Orchestrator:
    """Coordinates ledger, durable store, driver and probes for one host."""

    def __init__(
        self,
        *,
        store: StateStore,
        ledger: ChargeLedger,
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
        new_id: Callable[[], str] = _default_id,
    ) -> None:
        self._store = store
        self._ledger = ledger
        self._driver = driver
        self._sweeper = sweeper
        self._verifier = ReleaseVerifier(driver, cgroups)
        self._specs = {s.name: s for s in specs}
        self._boot_id = boot_id
        self._policies = dict(policies or {})
        self._guard = guard
        self._readiness = readiness
        self.config = config or OrchestratorConfig()
        self._clock = clock
        self._new_id = new_id
        self._scopes = driver if isinstance(driver, ScopeOwner) else None
        self._finalizer = driver if isinstance(driver, Finalizer) else None
        self._last_ns = 0
        self._inflight: set[str] = set()
        self._stops: dict[str, asyncio.Task[bool]] = {}
        self._launches: set[asyncio.Task[None]] = set()
        self._closing = False
        self._unverified: dict[str, str] = {}
        self._unattributed: dict[str, int] = {}
        self._changed = asyncio.Event()
        self._sweep_lock = asyncio.Lock()
        self._in_critical = False
        self._inconsistent: str | None = None

    # -- read side (never waits) ------------------------------------------------------

    @property
    def ledger(self) -> ChargeLedger:
        return self._ledger

    @property
    def store(self) -> StateStore:
        return self._store

    @property
    def driver(self) -> Driver:
        return self._driver

    @property
    def verifier(self) -> ReleaseVerifier:
        return self._verifier

    @property
    def boot_id(self) -> str:
        return self._boot_id

    @property
    def critical_held(self) -> bool:
        """True only while a synchronous state mutation is executing (tests/diagnostics)."""
        return self._in_critical

    def now_ns(self) -> int:
        """Injected clock, made non-decreasing."""
        self._last_ns = max(self._last_ns, self._clock())
        return self._last_ns

    def spec(self, name: str) -> WorkloadSpec:
        try:
            return self._specs[name]
        except KeyError:
            raise UnknownSpec(f"no workload spec named {name!r}") from None

    def is_busy(self, workload_id: str) -> bool:
        """Mid-admission/start, or a stop is in progress."""
        return workload_id in self._inflight or workload_id in self._stops

    def status(self) -> OrchestratorStatus:
        topology = self._ledger.topology
        return OrchestratorStatus(
            generation=self._ledger.generation,
            headroom=self._ledger.headroom(),
            workloads=self._ledger.entries(),
            starting={p: self._ledger.starting_in(p) for p in topology.pool_ids},
            inflight=frozenset(self._inflight),
            stopping=frozenset(self._stops),
            inconsistent=self._inconsistent,
            unverified=dict(self._unverified),
            unattributed={w: b for w, b in self._unattributed.items() if b},
        )

    def plan(self, spec_name: str) -> EvictionPlan:
        """Dry run: what admitting ``spec_name`` now would evict. Mutates nothing."""
        spec = self.spec(spec_name)
        return plan_eviction(self._ledger, spec.charges, self._victim_candidates())

    # -- critical sections ---------------------------------------------------------------

    def _require_consistent(self) -> None:
        if self._inconsistent is not None:
            raise OrchestratorInconsistent(self._inconsistent)

    @contextmanager
    def _critical(self) -> Iterator[None]:
        self._require_consistent()
        if self._in_critical:
            raise RuntimeError("re-entrant orchestrator critical section")
        self._in_critical = True
        try:
            yield
        finally:
            self._in_critical = False

    def _commit(
        self, what: str, store_ops: Callable[[], _T], ledger_op: Callable[[], object]
    ) -> _T:
        """One store transaction with the ledger step last (synchronous, atomic)."""
        with self._critical():
            ledger_done = False
            try:
                with self._store.transaction():
                    result = store_ops()
                    ledger_op()
                    ledger_done = True
            except BaseException as exc:
                if ledger_done:
                    self._inconsistent = f"{what}: store commit failed after ledger update: {exc}"
                raise
        self._notify()
        return result

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def _wait_change(self, timeout_s: float) -> None:
        event = self._changed
        with suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout_s)

    # -- observations ----------------------------------------------------------------

    async def sweep(self, *, verifying: tuple[str, ProcessIdentity] | None = None) -> ProbeSweep:
        """Read every pool and launched workload off-loop, then apply atomically."""
        async with self._sweep_lock:
            observed_at = self.now_ns()
            targets = self._sweep_targets()
            if verifying is not None:
                targets[verifying[0]] = verifying[1]
            reading = await asyncio.to_thread(self._sweeper.read, targets)
            return self._apply_reading(reading, observed_at)

    def _sweep_targets(self) -> dict[str, ProcessIdentity | None]:
        targets: dict[str, ProcessIdentity | None] = {}
        for entry in self._ledger.entries():
            if entry.state in LAUNCHED_STATES:
                lease = self._store.get_lease_by_workload(entry.workload_id)
                targets[entry.workload_id] = None if lease is None else lease.process
        return targets

    def _apply_reading(self, reading: SweepReading, observed_at: int) -> ProbeSweep:
        topology = self._ledger.topology
        with self._critical():
            usage: dict[str, dict[str, int]] = {}
            unattributed: dict[str, int] = {}
            for entry in self._ledger.entries():
                if entry.state not in LAUNCHED_STATES:
                    continue
                raw = reading.usage.get(entry.workload_id)
                if raw is None:
                    # Absence of a reading is not evidence of zero usage.
                    raise ProbeError(f"probe sweep has no usage for {entry.workload_id}")
                usage[entry.workload_id], unattributed[entry.workload_id] = attribute_usage(
                    topology, entry.charges, raw
                )
            try:
                sweep = ProbeSweep(
                    self._ledger.generation + 1, observed_at, dict(reading.available), usage
                )
                self._ledger.apply_sweep(sweep)
            except (InvalidSweep, StaleObservation, TypeError, ValueError) as exc:
                raise ProbeError(f"probe sweep rejected: {exc}") from exc
            self._unattributed = unattributed
        self._notify()
        return sweep

    # -- acquire --------------------------------------------------------------------------

    async def acquire(
        self,
        spec_name: str,
        owner: str,
        *,
        workload_id: str | None = None,
        lease_id: str | None = None,
        ttl_s: float | None = None,
        idle_ttl_s: float | None = None,
    ) -> StartResult:
        """Admit (evicting if needed), start and verify readiness of a workload.

        Before launch, any failure or cancellation rolls the request back: its
        reservation and charge are released, its lease is dropped and the
        startup gate is freed. Once the startup gate admits it, the launch is
        handed over to a task that runs to completion even if the caller is
        cancelled (a process must never be orphaned): it ends RUNNING, or the
        workload is stopped and credited only after *verified* release. If a
        failed launch cannot be proven to have left nothing behind, the charge
        is kept and the engine fails closed until recovery reconciles it.
        """
        spec = self.spec(spec_name)
        await self._check_admission()
        wid = workload_id or f"{spec.name[:48]}-{self._new_id()}"
        lid = lease_id or f"lease-{self._new_id()}"
        now = self.now_ns()
        record = WorkloadRecord(
            workload_id=wid,
            spec_name=spec.name,
            owner=owner,
            state=_S.PENDING,
            charges=spec.charges,
            created_at_ns=now,
            updated_at_ns=now,
        )
        self._commit(
            "admit",
            lambda: self._store.insert_workload(record),
            lambda: self._ledger.admit(wid, spec.charges),
        )
        self._inflight.add(wid)
        handed_over = False
        try:
            lease, plan, evicted = await self._admit(
                _Request(
                    wid,
                    owner,
                    lid,
                    spec.ttl_s if ttl_s is None else ttl_s,
                    spec.idle_ttl_s if idle_ttl_s is None else idle_ttl_s,
                )
            )
            await self._await_startup_gate(wid, lid)
            # From launch on, cancellation of the caller must not orphan a process:
            # the launch phase runs to completion (RUNNING or fully rolled back).
            handed_over = True
            launch = asyncio.ensure_future(self._launch_phase(wid, spec, lease))
            self._launches.add(launch)
            launch.add_done_callback(self._launches.discard)
            launch.add_done_callback(_retrieve)
            await asyncio.shield(launch)
        except BaseException:
            if not handed_over:
                self._rollback(wid)
            raise
        finally:
            if not handed_over:
                self._inflight.discard(wid)
                self._notify()
        current = self._store.get_lease(lid)
        assert current is not None  # noqa: S101 - RUNNING implies a lease
        return StartResult(wid, current, plan, evicted)

    async def _check_admission(self) -> None:
        self._require_open()
        if self._guard is not None:
            await asyncio.to_thread(self._guard.require_admission_safe)
            self._require_open()

    def _require_open(self) -> None:
        self._require_consistent()
        if self._closing:
            raise ShuttingDown("the daemon is shutting down; no new workloads are admitted")

    def _require_unexpired(self, lease_id: str) -> None:
        lease = self._store.get_lease(lease_id)
        if lease is None or is_expired(lease, now_ns=self.now_ns()):
            raise LeaseExpired(f"lease {lease_id} expired before its workload started")

    def _rollback(self, wid: str) -> None:
        """Formal ``Close`` for a request that never launched: drop charge and lease."""
        try:
            entry = self._ledger.entry(wid)
        except UnknownWorkload:
            return
        if entry.state not in (_S.PENDING, _S.EVICTING, _S.RESERVED):
            return
        now = self.now_ns()
        try:
            self._commit(
                "rollback",
                lambda: self._store.finish_workload(wid, _S.FAILED, now_ns=now),
                lambda: self._ledger.transition(wid, _S.FAILED),
            )
        except BallastError as exc:
            if self._inconsistent is None:
                self._inconsistent = f"rollback of {wid} failed: {exc}"

    async def _admit(self, req: _Request) -> tuple[Lease, EvictionPlan | None, tuple[str, ...]]:
        wid = req.workload_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.admission_timeout_s
        while True:
            await self.sweep()
            await self._check_admission()
            lease = self._try_reserve(req)
            if lease is not None:
                return lease, None, ()
            plan = plan_eviction(
                self._ledger,
                self._ledger.entry(wid).charges,
                self._victim_candidates(),
                workload_id=wid,
            )
            if plan.feasible and plan.needs_eviction:
                return await self._evict_then_reserve(req, plan)
            if not plan.reasons and not plan.feasible and not self._relief_pending(wid, plan):
                raise InsufficientMemory(wid, plan)
            if loop.time() >= deadline:
                raise AdmissionTimeout(f"{wid}: admission still blocked: {plan.describe()}")
            await self._wait_change(self.config.poll_interval_s)

    def _relief_pending(self, wid: str, plan: EvictionPlan) -> bool:
        """Will capacity in a short pool change without us? (start/stop in flight)."""
        short = {p.pool_id for p in plan.pools if not p.satisfied}
        for entry in self._ledger.entries():
            if entry.workload_id == wid or entry.state not in (
                _S.RESERVED,
                _S.STARTING,
                _S.STOPPING,
            ):
                continue
            if self._ledger.pools_of(entry.workload_id) & short:
                return True
        return False

    async def _evict_then_reserve(
        self, req: _Request, plan: EvictionPlan
    ) -> tuple[Lease, EvictionPlan, tuple[str, ...]]:
        wid = req.workload_id
        self._begin_eviction(wid, plan.victims)
        tasks = [self.stop_workload(v, _S.STOPPED) for v in plan.victims]
        # Shielded: cancelling this request must not abandon a victim mid-stop.
        results = await asyncio.gather(*(asyncio.shield(t) for t in tasks))
        if not all(results):
            failed = sorted(v for v, ok in zip(plan.victims, results, strict=True) if not ok)
            raise EvictionFailed(f"{wid}: release of {', '.join(failed)} could not be verified")
        # EvictionDone: every victim verified released. Only now may the lease timer start.
        await self.sweep()
        await self._check_admission()
        lease = self._try_reserve(req)
        if lease is None:
            raise GateClosed(self._ledger.admission_gate(wid))
        return lease, plan, plan.victims

    def _try_reserve(self, req: _Request) -> Lease | None:
        """Formal ``Admit``: gate check and durable armed reservation, atomically."""
        wid = req.workload_id
        if not self._ledger.admission_gate(wid).allowed:
            return None
        now = self.now_ns()
        lease = Lease(
            lease_id=req.lease_id,
            workload_id=wid,
            owner=req.owner,
            created_at_ns=now,
            ttl_s=req.ttl_s,
            idle_ttl_s=req.idle_ttl_s,
            armed_at_ns=now,
        )
        self._commit(
            "reserve",
            lambda: self._store.reserve_workload(wid, lease, now_ns=now),
            lambda: self._ledger.reserve(wid),
        )
        return lease

    def _begin_eviction(self, wid: str, victims: tuple[str, ...]) -> None:
        """Formal ``BeginSwitch``: lock the pools, move victims to STOPPING."""
        now = self.now_ns()

        def store_ops() -> None:
            self._store.transition_workload(wid, _S.EVICTING, now_ns=now)
            for victim in sorted(victims):
                record = self._store.get_workload(victim)
                if record is not None and record.state is _S.RUNNING:
                    self._store.transition_workload(victim, _S.STOPPING, now_ns=now)

        self._commit("begin eviction", store_ops, lambda: self._ledger.begin_eviction(wid, victims))

    def _victim_candidates(self) -> list[VictimInfo]:
        out: list[VictimInfo] = []
        for entry in self._ledger.entries():
            wid = entry.workload_id
            if entry.state is not _S.RUNNING or self.is_busy(wid):
                continue
            record = self._store.get_workload(wid)
            lease = self._store.get_lease_by_workload(wid)
            if record is None or lease is None:
                continue
            policy = self._policies.get(record.spec_name, WorkloadPolicy())
            last = lease.last_renewed_at_ns or lease.armed_at_ns or lease.created_at_ns
            out.append(VictimInfo(wid, policy.priority, last, policy.evictable))
        return out

    # -- start ---------------------------------------------------------------------------

    async def _await_startup_gate(self, wid: str, lease_id: str) -> None:
        """Formal ``Start``: wait for OneStartup and headroom >= floor on every pool.

        The reservation's lease is armed, so it is re-checked on every pass: an
        expired reservation is cancelled instead of launched. If the request
        waited since the thrash guard last passed, the guard is consulted again
        right before starting (a verdict must not go stale behind a gate).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.admission_timeout_s
        recheck_guard = False
        while True:
            self._require_open()
            self._require_unexpired(lease_id)
            decision = self._ledger.startup_gate(wid)
            if decision.allowed:
                if recheck_guard and self._guard is not None:
                    await asyncio.to_thread(self._guard.require_admission_safe)
                    recheck_guard = False
                    continue  # the gate may have closed while the guard ran
                self._begin_start(wid)
                return
            if loop.time() >= deadline:
                raise AdmissionTimeout(f"startup gate still closed: {GateClosed(decision)}")
            await self._wait_change(self.config.poll_interval_s)
            recheck_guard = self._guard is not None
            if decision.blocking:
                await self.sweep()

    def _begin_start(self, wid: str) -> None:
        now = self.now_ns()
        self._commit(
            "begin start",
            lambda: self._store.transition_workload(wid, _S.STARTING, now_ns=now),
            lambda: self._ledger.begin_start(wid),
        )

    async def _launch_phase(self, wid: str, spec: WorkloadSpec, lease: Lease) -> None:
        try:
            try:
                process = await asyncio.to_thread(self._driver.launch, wid, spec.launch)
            except Exception as exc:
                # An arbitrary launch error says nothing about surviving workers.
                if isinstance(exc, LaunchRejected) or await self._reclaim_scope(wid):
                    self._finalize(wid, _S.FAILED)
                elif self._inconsistent is None:
                    self._inconsistent = (
                        f"{wid}: launch failed and its scope could not be verified empty"
                    )
                raise StartFailed(f"{wid}: launch failed: {exc}") from exc
            try:
                self._commit(
                    "bind",
                    lambda: self._store.bind_lease(
                        lease.lease_id, owner=lease.owner, process=process
                    ),
                    lambda: None,
                )
            except BallastError as exc:
                await self._abort_unbound(wid, process)
                raise StartFailed(f"{wid}: could not record launched process: {exc}") from exc
            ready, why = await self.check_ready(wid, process, spec.startup_timeout_s)
            expired = False
            if ready:
                current = self._store.get_lease(lease.lease_id)
                expired = current is None or is_expired(current, now_ns=self.now_ns())
                if not expired:
                    self.mark_running(wid)
                    return
            self.mark_stopping(wid)
            await self.stop_workload(wid, _S.STOPPED if expired else _S.FAILED)
            if expired:
                raise LeaseExpired(f"{wid}: lease expired before the workload became ready")
            raise StartFailed(f"{wid}: {why}")
        finally:
            self._inflight.discard(wid)
            self._notify()

    async def _reclaim_scope(self, wid: str) -> bool:
        """Poll the driver's scope reclaim until the scope is verifiably empty."""
        if self._scopes is None:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.kill_timeout_s
        while True:
            try:
                if await asyncio.to_thread(self._scopes.reclaim_scope, wid):
                    await self.sweep()
                    return True
            except (BallastError, OSError):
                pass
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.config.poll_interval_s)

    async def _abort_unbound(self, wid: str, process: ProcessIdentity) -> None:
        with suppress(BallastError):
            await asyncio.to_thread(self._driver.kill, process)
        verified = False
        with suppress(BallastError):
            verified = await self._await_release(wid, process, self.config.kill_timeout_s)
        if verified:
            self._finalize(wid, _S.FAILED)
            await self._release_driver_resources(process)
        elif self._inconsistent is None:
            self._inconsistent = f"{wid}: unrecorded process could not be stopped"

    async def _release_driver_resources(self, process: ProcessIdentity) -> None:
        """Best effort after a verified release: reap the child, remove the empty scope."""
        if self._finalizer is not None:
            with suppress(BallastError):
                await asyncio.to_thread(self._finalizer.finalize, process)

    async def check_ready(  # noqa: PLR0911
        self, wid: str, process: ProcessIdentity, timeout_s: float
    ) -> tuple[bool, str]:
        """Poll liveness and the readiness check until ready, dead or timed out.

        Every awaited check is bounded by the remaining time and a success that
        lands after the deadline is rejected. (A check still running in its
        worker thread cannot be interrupted; drivers bound their own I/O.)
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        detail = "readiness check never passed"

        def timed_out(why: str) -> tuple[bool, str]:
            return False, f"not ready within {timeout_s:g}s ({why})"

        while True:
            if loop.time() >= deadline:
                return timed_out(detail)
            try:
                alive = await asyncio.wait_for(
                    asyncio.to_thread(self._driver.is_alive, process),
                    max(0.0, deadline - loop.time()),
                )
            except TimeoutError:
                return timed_out(f"{detail}, liveness check did not return")
            except (BallastError, OSError) as exc:
                detail = f"liveness check failed: {exc}"
                await asyncio.sleep(min(self.config.poll_interval_s, deadline - loop.time()))
                continue
            if not alive:
                return False, "process exited before becoming ready"
            if self._readiness is None:
                return (True, "alive") if loop.time() <= deadline else timed_out(detail)
            try:
                ready = await asyncio.wait_for(
                    asyncio.to_thread(self._readiness, wid, process),
                    max(0.0, deadline - loop.time()),
                )
            except TimeoutError:
                return timed_out(f"{detail}, readiness check did not return")
            except Exception as exc:  # noqa: BLE001 - a crashing probe means "not ready"
                ready = False
                detail = f"readiness check raised {type(exc).__name__}: {exc}"
            if loop.time() > deadline:
                return timed_out("readiness passed too late" if ready else detail)
            if ready:
                return True, "ready"
            await asyncio.sleep(min(self.config.poll_interval_s, deadline - loop.time()))

    def mark_running(self, wid: str) -> None:
        """Formal ``FinishStart``."""
        now = self.now_ns()
        self._commit(
            "running",
            lambda: self._store.transition_workload(wid, _S.RUNNING, now_ns=now),
            lambda: self._ledger.transition(wid, _S.RUNNING),
        )

    def mark_stopping(self, wid: str) -> None:
        """STARTING/RUNNING -> STOPPING; the charge stays until release is verified."""
        if self._ledger.entry(wid).state is _S.STOPPING:
            return
        now = self.now_ns()
        self._commit(
            "stopping",
            lambda: self._store.transition_workload(wid, _S.STOPPING, now_ns=now),
            lambda: self._ledger.transition(wid, _S.STOPPING),
        )

    # -- stop / release --------------------------------------------------------------------

    def stop_workload(self, wid: str, final: WorkloadState) -> asyncio.Task[bool]:
        """Stop a STOPPING workload and verify its release; one shared task per workload.

        The task resolves to ``True`` once the release was verified and credited,
        ``False`` if it could not be verified (the workload then stays STOPPING
        and keeps its charge; the reaper retries).
        """
        task = self._stops.get(wid)
        if task is None:
            task = asyncio.ensure_future(self._stop(wid, final))
            self._stops[wid] = task

            def _done(t: asyncio.Task[bool]) -> None:
                if self._stops.get(wid) is t:
                    del self._stops[wid]
                self._notify()

            task.add_done_callback(_done)
        return task

    async def _stop(self, wid: str, final: WorkloadState) -> bool:
        try:
            return await self._stop_inner(wid, final)
        except BallastError as exc:
            self._unverified[wid] = f"{type(exc).__name__}: {exc}"
            return False

    async def _stop_inner(self, wid: str, final: WorkloadState) -> bool:
        try:
            entry = self._ledger.entry(wid)
        except UnknownWorkload:
            return True  # already released
        if entry.state is not _S.STOPPING:
            raise LedgerError(f"{wid} is {entry.state.value}; mark it stopping first")
        lease = self._store.get_lease_by_workload(wid)
        if lease is None or lease.process is None:
            raise LedgerError(f"{wid} has no bound process to stop")
        process = lease.process
        record = self._store.get_workload(wid)
        spec = self._specs.get(record.spec_name) if record is not None else None
        grace = spec.stop_grace_s if spec is not None else self.config.default_stop_grace_s

        if not await self._await_release(wid, process, 0.0):
            check = await asyncio.to_thread(self._verifier.check, process)
            if check.alive is False and check.drained is True and check.scope is ScopeState.PINNED:
                # No process is left to signal: a grace period and kill would only
                # stall recovery, the reaper and shutdown. Keep the charge (fail
                # closed); the reaper re-checks once the pinned pages are freed.
                self._unverified[wid] = f"release not verified: {check}"
                return False
            with suppress(BallastError):
                await asyncio.to_thread(self._driver.request_stop, process)
            if not await self._await_release(wid, process, grace):
                with suppress(BallastError):
                    await asyncio.to_thread(self._driver.kill, process)
                if not await self._await_release(wid, process, self.config.kill_timeout_s):
                    check = await asyncio.to_thread(self._verifier.check, process)
                    self._unverified[wid] = f"release not verified: {check}"
                    return False
        self._finalize(wid, final)
        self._unverified.pop(wid, None)
        await self._release_driver_resources(process)
        return True

    async def _await_release(self, wid: str, process: ProcessIdentity, timeout_s: float) -> bool:
        """Driver + cgroup say drained *and* a fresh sweep attributes zero usage."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            check = await asyncio.to_thread(self._verifier.check, process)
            if check.verified:
                await self.sweep(verifying=(wid, process))
                usage = self._ledger.entry(wid).usage
                if not any(usage.values()) and not self._unattributed.get(wid):
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.config.poll_interval_s)

    def _finalize(self, wid: str, final: WorkloadState) -> None:
        """Formal ``Verify``: credit the release and drop the lease, atomically."""
        now = self.now_ns()
        self._commit(
            "release",
            lambda: self._store.finish_workload(wid, final, now_ns=now),
            lambda: self._ledger.verify_release(wid, final, now),
        )

    async def release(self, lease_id: str, owner: str, *, wait: bool = True) -> WorkloadRecord:
        """Owner releases a lease. Never gated by the thrash guard."""
        self._require_consistent()
        lease = self._store.get_lease(lease_id)
        if lease is None:
            raise UnknownLease(lease_id)
        check_release(lease, owner=owner)
        wid = lease.workload_id
        if wid in self._inflight:
            raise WorkloadBusy(f"{wid} is being admitted or started; retry shortly")
        entry = self._ledger.entry(wid)
        now = self.now_ns()
        if entry.state is _S.RESERVED:
            return self._commit(
                "cancel reservation",
                lambda: self._store.request_release(
                    lease_id, owner=owner, workload_id=wid, now_ns=now
                ),
                lambda: self._ledger.transition(wid, _S.STOPPED),
            )
        if entry.state is not _S.STOPPING:
            self._commit(
                "release",
                lambda: self._store.request_release(
                    lease_id, owner=owner, workload_id=wid, now_ns=now
                ),
                lambda: self._ledger.transition(wid, _S.STOPPING),
            )
        task = self.stop_workload(wid, _S.STOPPED)
        if wait:
            await asyncio.shield(task)
        record = self._store.get_workload(wid)
        assert record is not None  # noqa: S101 - workloads are never deleted
        return record

    def renew(self, lease_id: str, owner: str) -> Lease:
        """Owner-checked renewal (resets the idle timer)."""
        with self._critical():
            return self._store.renew_lease(
                lease_id, owner=owner, now_ns=self.now_ns(), boot_id=self._boot_id
            )

    def begin_reap(self, wid: str, final: WorkloadState) -> asyncio.Task[bool] | None:
        """Reaper hook: move a RUNNING workload to STOPPING and stop it, or retry a stop."""
        if self.is_busy(wid):
            return None
        try:
            state = self._ledger.entry(wid).state
        except UnknownWorkload:
            return None
        if state is _S.RUNNING:
            self.mark_stopping(wid)
        elif state is not _S.STOPPING:
            return None
        return self.stop_workload(wid, final)

    def begin_shutdown(self) -> None:
        """Refuse new admissions; in-progress launches and stops still settle."""
        self._closing = True
        self._notify()

    @property
    def closing(self) -> bool:
        return self._closing

    async def drain(self) -> None:
        """Wait for every in-progress launch and stop to settle.

        Uses :func:`asyncio.wait`, so cancelling the drain (e.g. a shutdown
        timeout) never cancels the launches or stops themselves.
        """
        while self._stops or self._launches or self._inflight:
            if self._stops or self._launches:
                await asyncio.wait({*self._stops.values(), *self._launches})
            else:
                await self._wait_change(self.config.poll_interval_s)
