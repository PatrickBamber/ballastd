"""Async orchestrator: admission, eviction, per-pool startup gate, release.

Formal correspondence (``formal/BallastdLedger.tla``):

=====================  =====================================================
Formal action          Engine step
=====================  =====================================================
``Admit``              :meth:`Orchestrator._try_reserve` (ledger ``reserve``
                       + durable ``reserve_workload`` with an armed lease)
``BeginSwitch``        :meth:`Orchestrator._begin_eviction`
``Verify``             :meth:`Orchestrator._finalize` after release is verified
``StartTimer``         the lease is created armed at ``Admit``, which for an
                       evicting request happens only after *every* victim's
                       release was verified (``EvictionDone``)
``Start``              :meth:`Orchestrator._begin_start`
``FinishStart``        readiness passed: STARTING -> RUNNING
``Close``              rollback paths (``_rollback``, failed launch/readiness)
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
mutation (fail closed) until restarted through crash recovery.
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

from ballastd.drivers.protocol import Driver
from ballastd.errors import (
    BallastError,
    GateClosed,
    InvalidSweep,
    LedgerError,
    ProbeError,
    StaleObservation,
    UnknownLease,
    UnknownWorkload,
)
from ballastd.lease import Lease, ProcessIdentity, check_release
from ballastd.ledger import ChargeLedger, LedgerEntry, PoolHeadroom, ProbeSweep
from ballastd.lifecycle import LAUNCHED_STATES, WorkloadState
from ballastd.orchestrator.errors import (
    AdmissionTimeout,
    EvictionFailed,
    InsufficientMemory,
    OrchestratorInconsistent,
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
from ballastd.probes.protocol import CgroupProbe
from ballastd.store.sqlite import StateStore, WorkloadRecord
from ballastd.topology import PoolId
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
        self._last_ns = 0
        self._inflight: set[str] = set()
        self._stops: dict[str, asyncio.Task[bool]] = {}
        self._unverified: dict[str, str] = {}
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

    async def sweep(self) -> ProbeSweep:
        """Read every pool and launched workload off-loop, then apply atomically."""
        async with self._sweep_lock:
            observed_at = self.now_ns()
            targets = self._sweep_targets()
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
        with self._critical():
            usage: dict[str, dict[str, int]] = {}
            for entry in self._ledger.entries():
                if entry.state in LAUNCHED_STATES:
                    raw = reading.usage.get(entry.workload_id, {})
                    usage[entry.workload_id] = {d: b for d, b in raw.items() if d in entry.charges}
            try:
                sweep = ProbeSweep(
                    self._ledger.generation + 1, observed_at, dict(reading.available), usage
                )
                self._ledger.apply_sweep(sweep)
            except (InvalidSweep, StaleObservation, TypeError, ValueError) as exc:
                raise ProbeError(f"probe sweep rejected: {exc}") from exc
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

        On any failure the request is rolled back: its reservation and charge
        are released, its lease is dropped and the startup gate is freed.
        """
        spec = self.spec(spec_name)
        self._require_consistent()
        if self._guard is not None:
            await asyncio.to_thread(self._guard.require_admission_safe)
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
            await self._await_startup_gate(wid)
            # From launch on, cancellation of the caller must not orphan a process:
            # the launch phase runs to completion (RUNNING or fully rolled back).
            handed_over = True
            launch = asyncio.ensure_future(self._launch_phase(wid, spec, lease))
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

    async def _await_startup_gate(self, wid: str) -> None:
        """Formal ``Start``: wait for OneStartup and headroom >= floor on every pool."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.admission_timeout_s
        while True:
            decision = self._ledger.startup_gate(wid)
            if decision.allowed:
                self._begin_start(wid)
                return
            if loop.time() >= deadline:
                raise AdmissionTimeout(f"startup gate still closed: {GateClosed(decision)}")
            await self._wait_change(self.config.poll_interval_s)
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
                # Nothing confirmed launched and no usage observed: no credit is granted.
                self._finalize(wid, _S.FAILED)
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
            if ready:
                self.mark_running(wid)
                return
            self.mark_stopping(wid)
            await self.stop_workload(wid, _S.FAILED)
            raise StartFailed(f"{wid}: {why}")
        finally:
            self._inflight.discard(wid)
            self._notify()

    async def _abort_unbound(self, wid: str, process: ProcessIdentity) -> None:
        with suppress(BallastError):
            await asyncio.to_thread(self._driver.kill, process)
        if await self._await_release(wid, process, self.config.kill_timeout_s):
            self._finalize(wid, _S.FAILED)
        elif self._inconsistent is None:
            self._inconsistent = f"{wid}: unrecorded process could not be stopped"

    async def check_ready(
        self, wid: str, process: ProcessIdentity, timeout_s: float
    ) -> tuple[bool, str]:
        """Poll liveness and the readiness check until ready, dead or timed out."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        detail = "readiness check never passed"
        while True:
            try:
                alive = await asyncio.to_thread(self._driver.is_alive, process)
            except BallastError:
                alive = False
            if not alive:
                return False, "process exited before becoming ready"
            if self._readiness is None:
                return True, "alive"
            try:
                ready = await asyncio.to_thread(self._readiness, wid, process)
            except Exception as exc:  # noqa: BLE001 - a crashing probe means "not ready"
                ready = False
                detail = f"readiness check raised {type(exc).__name__}: {exc}"
            if ready:
                return True, "ready"
            if loop.time() >= deadline:
                return False, f"not ready within {timeout_s:g}s ({detail})"
            await asyncio.sleep(self.config.poll_interval_s)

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
        return True

    async def _await_release(self, wid: str, process: ProcessIdentity, timeout_s: float) -> bool:
        """Driver + cgroup say drained *and* a fresh sweep attributes zero usage."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            check = await asyncio.to_thread(self._verifier.check, process)
            if check.verified:
                await self.sweep()
                if not any(self._ledger.entry(wid).usage.values()):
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

    async def drain(self) -> None:
        """Wait for every in-progress stop to settle."""
        while self._stops:
            await asyncio.gather(*list(self._stops.values()), return_exceptions=True)
