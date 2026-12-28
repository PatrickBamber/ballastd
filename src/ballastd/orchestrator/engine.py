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
``LoadUse``            a sweep measuring a STARTING (or RUNNING) workload
``FinishStart``        readiness passed: STARTING -> RUNNING (the workload's
                       ``[workloads.readiness]`` probe, else liveness; a
                       surviving STARTING row resumes probing after ``Recover``)
``Close``              owner release, rejection, cancellation and rollback
                       paths (``_rollback``, failed launch/readiness)
``Crash``/``Recover``  daemon exit, then :func:`~ballastd.orchestrator.recovery.recover`
                       rebuilding the live lease index before serving
``Reserve``            :meth:`Orchestrator.reserve` committing a reservation
                       (durable row and ledger entry, owed in full)
``Attribute``          :meth:`Orchestrator.attribute_reservation`, or a target
                       named in the reservation request
``HoldUse``            a sweep measuring the reservation's target (``held``)
``Unreserve``          reservation release, expiry or drain
``PressureChange``     external memory pressure observed by the probe sweep
``Ended``              the evicted instance is verified gone: its cooldown runs from now
``CoolDown``           the cooldown of an evicted profile ends (``cooling``)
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

Memory reservations
-------------------
A reservation (:mod:`ballastd.reservation`) holds bytes of one pool for work
ballastd does not launch. :meth:`Orchestrator.reserve` admits it through the
same loop as a workload: fresh sweep, atomic gate check plus durable insert,
otherwise an eviction plan whose victims are stopped and verified released
before the reservation is committed (the reservation holds the pool's
eviction switch meanwhile, so nothing else can take the freed memory).
A reservation's target (:mod:`ballastd.orchestrator.attribution`) is named when
it is made or once afterwards (:meth:`Orchestrator.attribute_reservation`);
sweeps then measure it and only the unused rest stays owed.
Expired reservations are dropped on every sweep and by the reaper, so they
stop counting as soon as their deadline passes.

:meth:`Orchestrator.drain_all` is the operator's clean teardown: it refuses new
admissions, releases every reservation and stops every leased workload with
verified release, and reports anything it could not release.

Queue order
-----------
Every request that is being admitted has a ticket (:mod:`ballastd.orchestrator.queue`).
Under a policy that orders the queue, the gate and the eviction plan are asked only for a
request whose turn it is, in the same synchronous step. The order never changes what fits or
what may be evicted. By default there is no order, and whoever fits first goes first.

Audit log
---------
Every decision (admission, eviction, lease and reservation transitions,
workload lifecycle transitions, drain) emits one structured INFO line on
``ballastd.audit`` (:mod:`ballastd.audit`), from the same code path that
commits it, right after the commit.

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
import contextvars
import logging
import math
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Literal, TypeVar

from ballastd.audit import AuditEvent, AuditValue, audit
from ballastd.drivers.protocol import Driver, Finalizer, OutputReader, ScopeOwner
from ballastd.errors import (
    BallastError,
    GateClosed,
    InvalidSweep,
    LaunchRejected,
    LeaseExpired,
    LeaseOwnerMismatch,
    LedgerError,
    ProbeError,
    ReservationInvalid,
    StaleObservation,
    StateStoreError,
    UnknownDomain,
    UnknownLease,
    UnknownReservation,
    UnknownWorkload,
)
from ballastd.history import WorkloadHistory
from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.lease import (
    Lease,
    ProcessIdentity,
    TimerChoice,
    check_release,
    expires_at_ns,
    is_expired,
    resolve_timer,
)
from ballastd.ledger import ChargeLedger, CommitGuard, LedgerEntry, PoolHeadroom, ProbeSweep
from ballastd.lifecycle import LAUNCHED_STATES, WorkloadState
from ballastd.metrics import VLLM_DEFAULT_SHARE, is_vllm_command, vllm_memory_share
from ballastd.orchestrator.attribution import (
    AttributedHold,
    Claim,
    ReservationAttributor,
    conflict,
)
from ballastd.orchestrator.errors import (
    AdmissionTimeout,
    Draining,
    DrainNotApproved,
    EvictionFailed,
    EvictionNotApproved,
    InsufficientMemory,
    LeaseEvicted,
    OrchestratorInconsistent,
    QueuedBehind,
    RecentlyEvicted,
    Shortage,
    ShuttingDown,
    StartFailed,
    ThrashDetected,
    UnknownSpec,
    WorkloadBusy,
)
from ballastd.orchestrator.evictions import ENDED_BY_US, OPERATOR, Cause, Evicted, Evictions
from ballastd.orchestrator.host_guard import AdmissionGuard
from ballastd.orchestrator.planner import (
    EvictionPlan,
    VictimInfo,
    WorkloadPolicy,
    plan_eviction,
    plan_reservation,
)
from ballastd.orchestrator.queue import AdmissionQueue, QueueState, Ticket
from ballastd.orchestrator.swapwatch import SwapState, SwapWatch
from ballastd.orchestrator.sweep import MemorySplit, SweepReading, SweepSource
from ballastd.orchestrator.verify import ReleaseCheck, ReleaseVerifier
from ballastd.ownership import CLAIMS, OwnerIdentity, share_key
from ballastd.probes.protocol import CgroupProbe, ScopeState
from ballastd.queuepolicy import Rules
from ballastd.readiness import ProbeOutcome, run_probe
from ballastd.reservation import CgroupTarget, PidTarget, Reservation
from ballastd.reservation import is_expired as reservation_expired
from ballastd.store.sqlite import ScopeBreach, StateStore, WorkloadRecord
from ballastd.topology import DomainId, DomainKind, PoolId, Topology
from ballastd.workload import WorkloadSpec

__all__ = [
    "DrainFailure",
    "DrainReport",
    "Orchestrator",
    "OrchestratorConfig",
    "OrchestratorStatus",
    "ReadinessCheck",
    "ReserveResult",
    "StartResult",
]

_S = WorkloadState
_T = TypeVar("_T")
log = logging.getLogger("ballastd")

_BREACHED = (
    "release not verified: a process escaped its scope. End what is left of it, stop ballastd "
    "and run `ballast state breaches --acknowledge`"
)

#: ``(workload_id, process) -> ready``; synchronous, always called off the event loop.
ReadinessCheck = Callable[[str, ProcessIdentity], bool]

#: Why readiness probing of a STARTING workload stopped before it passed or timed out:
#: the daemon is shutting down (leave it STARTING for the next start to resume),
#: someone else moved it on (release/stop/drain: their stop task owns it), or its
#: lease expired (stop it, STOPPED).
ReadyInterrupt = Literal["shutdown", "stopped", "expired"]

RESUME_RETRY_S = 2.0
"""Pause before a resumed start tries again to write its result down."""


@dataclass(frozen=True, slots=True)
class _ReadyResult:
    ready: bool
    detail: str
    interrupt: ReadyInterrupt | None = None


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
    eviction_cooldown_s: float = 60.0
    """After its eviction a profile may not evict others for this long, doubled each time in a
    row. 0 turns it off."""

    def __post_init__(self) -> None:
        for name in (
            "poll_interval_s",
            "admission_timeout_s",
            "kill_timeout_s",
            "default_stop_grace_s",
            "recovery_ready_timeout_s",
        ):
            _positive(name, getattr(self, name))
        if not (math.isfinite(self.eviction_cooldown_s) and self.eviction_cooldown_s >= 0):
            raise ValueError("eviction_cooldown_s must be zero or more")


@dataclass(frozen=True, slots=True)
class StartResult:
    workload_id: str
    lease: Lease
    plan: EvictionPlan | None
    """The eviction plan that was executed, if any."""
    evicted: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReserveResult:
    reservation: Reservation
    plan: EvictionPlan | None
    """The eviction plan that was executed, if any."""
    evicted: tuple[str, ...] = ()
    queue_wait_ns: int = 0
    """From the first wait for room or the begin of its own eviction; 0 without either."""


@dataclass(frozen=True, slots=True)
class DrainFailure:
    kind: str
    """``lease`` or ``reservation``."""
    id: str
    code: str
    message: str
    workload_id: str | None = None


@dataclass(frozen=True, slots=True)
class DrainReport:
    released_leases: tuple[Lease, ...]
    """Leases whose workload was cancelled or stopped with verified release."""
    released_reservations: tuple[Reservation, ...]
    stopped_workloads: tuple[str, ...]
    """Workloads that were running and whose release was verified."""
    errors: tuple[DrainFailure, ...]

    @property
    def ok(self) -> bool:
        return not self.errors


Outcome = Literal["stopped", "evicted", "failed"]


@dataclass(frozen=True, slots=True)
class Ending:
    """How a workload ended. In memory only, and only the last one per profile."""

    workload_id: str
    outcome: Outcome
    reason: str | None
    at_ns: int
    cause: Cause | None = None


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
    reserving: frozenset[str] = frozenset()
    """Memory reservations still being admitted (possibly evicting), without those that only
    wait for room: these change nothing."""
    draining: bool = False
    readiness: Mapping[str, str] = field(default_factory=dict)
    """Last readiness result of each STARTING workload still being probed."""


@dataclass(frozen=True, slots=True)
class _Request:
    workload_id: str
    spec_name: str
    owner: str
    lease_id: str
    ttl_s: float | None
    idle_ttl_s: float | None
    approved_victims: frozenset[str] | None = None
    until: float | None = None
    """When it stops waiting (time of the loop). ``None``: it does not wait."""


@dataclass(eq=False, slots=True)
class _DrainWait:
    """A drain that waits for the requests under way until ``deadline`` (time of the loop)."""

    deadline: float
    late: tuple[DrainFailure, ...] = ()


@dataclass(frozen=True, slots=True)
class _NoVerdict:
    """The admission guard did not answer in time, which refuses like any failed look."""

    reason: str = "the memory pressure of this host could not be read in time"


@dataclass(eq=False, slots=True)
class _GuardLook:
    """Asks the admission guard, never more than one call at a time.

    A call cannot be interrupted. It runs on a daemon thread of its own, so one that hangs
    takes no worker of the default executor and holds up no end of the process. Whoever stops
    waiting leaves it outstanding: until it has returned, no other one begins.
    """

    running: asyncio.Future[None] | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    """Set when a call has returned, or when ``still_open`` may answer differently."""

    async def ask(self, guard: AdmissionGuard, still_open: Callable[[], None]) -> None:
        """Returns if a call that began after this one was asked for admits, else raises.
        One caller at a time. ``still_open`` raises once there is no reason to wait."""
        await self._over(still_open)
        call = self._begin(guard)
        await self._over(still_open)
        call.result()

    async def _over(self, still_open: Callable[[], None]) -> None:
        while self.running is not None and not self.running.done():
            self.changed.clear()
            await self.changed.wait()
            still_open()

    def _begin(self, guard: AdmissionGuard) -> asyncio.Future[None]:
        loop = asyncio.get_running_loop()
        call: asyncio.Future[None] = loop.create_future()
        call.add_done_callback(_retrieve)

        def finish(refusal: Exception | None) -> None:
            if refusal is None:
                call.set_result(None)
            else:
                call.set_exception(refusal)
            self.changed.set()

        def work() -> None:
            refusal: Exception | None = ThrashDetected(_NoVerdict())
            try:
                guard.require_admission_safe()
                refusal = None
            except Exception as exc:  # noqa: BLE001
                refusal = exc
            finally:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(finish, refusal)

        context = contextvars.copy_context()
        threading.Thread(
            target=context.run, args=(work,), name="ballastd-guard", daemon=True
        ).start()
        self.running = call
        return call


@dataclass(eq=False, slots=True)
class _PressureWait:
    """What the requests share that wait for memory pressure on the host to pass."""

    admission: asyncio.Lock = field(default_factory=asyncio.Lock)
    """Held from the look of the guard to the end of the admission that rests on it."""
    look: _GuardLook = field(default_factory=_GuardLook)
    patient: bool = False
    """Whether who holds ``admission`` has a wait, which a drain ends."""
    waiting: set[str] = field(default_factory=set)
    look_again_at: float = 0.0
    """Not before then is the guard asked for them again (time of the loop)."""


def _until(wait_s: float | None) -> float | None:
    """The one deadline of a request for all that it waits for (``None``: it does not wait)."""
    return asyncio.get_running_loop().time() + wait_s if wait_s and wait_s > 0 else None


def _left(until: float | None) -> float:
    return 0.0 if until is None else until - asyncio.get_running_loop().time()


def _retrieve(future: asyncio.Future[None]) -> None:
    """Mark a detached task's outcome as retrieved (its caller may have been cancelled)."""
    if not future.cancelled():
        future.exception()


def _succeeded(task: asyncio.Task[bool]) -> bool:
    return not task.cancelled() and task.exception() is None and task.result()


def _default_id() -> str:
    return uuid.uuid4().hex[:12]


def _per_pool(values: Mapping[str, int | None]) -> str:
    """``pool:bytes,...`` for audit fields (``-`` for an unknown amount)."""
    return ",".join(f"{p}:{'-' if v is None else v}" for p, v in sorted(values.items())) or "-"


LAST_LOOK_S = 1.0
"""How long the guard may take before the start of a workload that got its memory in time, but
whose turn to start came after its wait. Nothing else is decided after a deadline."""
GUARD_LIMIT_S = 30.0
"""How long a request without a wait stays for a guard that does not answer."""

RESERVE_RETRY_AFTER_S = 1.0
"""After how long a client may ask again for a reservation that did not fit."""

#: :class:`PoolHeadroom` amounts logged with every ``reservation.*`` audit line.
_POOL_TELEMETRY = (
    "observed_available",
    "debt",
    "reserved",
    "reservation_debt",
    "observed_headroom",
    "headroom",
    "floor",
)


def audit_reservation(
    event: AuditEvent,
    reservation: Reservation,
    telemetry: PoolHeadroom | None,
    **fields: AuditValue,
) -> None:
    """A ``reservation.*`` audit line with its pool's telemetry (``None``: unknown, ``-``)."""
    pool, ph = reservation.pool_id, telemetry
    audit(
        event,
        reservation_id=reservation.reservation_id,
        owner=reservation.owner,
        pool=pool,
        bytes=reservation.bytes,
        attribution=reservation.attribution,
        **_claims(reservation),
        **fields,
        **{f: _per_pool({pool: None if ph is None else getattr(ph, f)}) for f in _POOL_TELEMETRY},
    )


def _claims(reservation: Reservation) -> dict[str, AuditValue]:
    """Who the reservation is for, as far as its caller said so."""
    who = reservation.identity
    return {} if who is None else {n: v for n in CLAIMS if (v := getattr(who, n)) is not None}


def _target_text(reservation: Reservation) -> str | None:
    target = reservation.target
    if isinstance(target, PidTarget):
        return str(target.pid)
    return None if target is None else target.cgroup_path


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


def _is_vllm(spec: WorkloadSpec) -> bool:
    says_so = spec.metrics is not None and spec.metrics.kind == "vllm"
    return says_so or is_vllm_command(spec.launch.argv)


@dataclass(slots=True)
class ReservationCounts:
    """Reservations made since the daemon started."""

    created: int = 0
    identified: int = 0
    """Those that name a thread, a run or a job."""
    attributed: int = 0
    """Those whose cgroup or process was verified, at the start or later."""


@dataclass(slots=True)
class ReservationNotes:
    """What the daemon knows of its reservations besides the ledger and the store."""

    counts: ReservationCounts = field(default_factory=ReservationCounts)
    pid_groups: dict[str, str | None] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)
    """Why the cgroup or process that its holder named was not accepted."""


def _since(began_ns: int | None) -> int:
    """Elapsed time, unaffected by changes of the wall clock."""
    return 0 if began_ns is None else time.perf_counter_ns() - began_ns


class Orchestrator:
    """Coordinates ledger, durable store, driver and probes for one host."""

    _drain_waits: tuple[_DrainWait, ...] = ()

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
        guard: AdmissionGuard | None = None,
        readiness: ReadinessCheck | None = None,
        attributor: ReservationAttributor | None = None,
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
        self._attributor = attributor
        self.config = config or OrchestratorConfig()
        self._clock = clock
        self._new_id = new_id
        self._scopes = driver if isinstance(driver, ScopeOwner) else None
        self._finalizer = driver if isinstance(driver, Finalizer) else None
        self._output = driver if isinstance(driver, OutputReader) else None
        self.keep_output: Callable[[str, str], str] | None = None
        """Stores what a failed start printed: profile and text -> where it is."""
        self._last_ns = 0
        self._last_sweep_at: float | None = None
        self._last_sweep_error: str | None = None
        self._inflight: set[str] = set()
        #: Bound STARTING workloads whose readiness is being probed. Not busy: an
        #: owner release, operator stop, drain or lease expiry stops them at once.
        self._readying: set[str] = set()
        self._reserving: set[str] = set()
        self._queue = AdmissionQueue(self.now_ns, self._held_by_owner, self._commit_room)
        #: The cgroup each reserved process was in when last looked at, by reservation
        #: id. Every stored process target has an entry once a request resolved its
        #: own target, so :meth:`_check_claim` can run without any I/O.
        self._held = ReservationNotes()
        self._draining, self._cut_off = 0, set[str]()
        self._stops: dict[str, asyncio.Task[bool]] = {}
        self._launches: set[asyncio.Task[None]] = set()
        self._closing = False
        self._unverified: dict[str, str] = {}
        self._unattributed: dict[str, int] = {}
        self._probing: dict[str, str] = {}
        self._split: Mapping[str, MemorySplit] = {}
        self._measurement_problem: str | None = None
        self._file_cache: Mapping[PoolId, int] = {}
        self._swapped: dict[str, dict[DomainId, int]] = {}
        self._swap = SwapWatch()
        self._changed = asyncio.Event()
        self._sweep_lock, self._pressure = asyncio.Lock(), _PressureWait()
        self._in_critical = False
        self._inconsistent: str | None = None
        self._end_reasons: dict[str, tuple[str | None, bool]] = {}
        self._endings: dict[str, Ending] = {}
        self._evictions = Evictions(self.config.eviction_cooldown_s)
        self._causes: dict[str, Cause] = {}
        """For whom a workload is being stopped, until it has ended."""
        self.history = WorkloadHistory()
        """For people only: no decision reads it."""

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

    @property
    def last_sweep_at(self) -> float | None:
        """Wall-clock time (Unix seconds) the last *applied* sweep was taken, whoever asked."""
        return self._last_sweep_at

    @property
    def last_sweep_error(self) -> str | None:
        """Why the most recent sweep failed, whoever asked (``None``: it succeeded)."""
        return self._last_sweep_error

    @property
    def measurement_problem(self) -> str | None:
        """Why the last applied sweep may have missed unified-memory GPU usage."""
        return self._measurement_problem

    @property
    def file_cache(self) -> Mapping[PoolId, int]:
        """File cache within each pool's available memory, for people only."""
        return self._file_cache

    def memory_split(self, workload_id: str) -> MemorySplit | None:
        """Where its measured memory was in the last sweep, for people only."""
        return self._split.get(workload_id)

    @property
    def swap(self) -> SwapState | None:
        """Swap of the whole host in the last sweep, for people only."""
        return self._swap.state

    def usage_with_swap(
        self, workload_id: str, measured: Mapping[DomainId, int]
    ) -> dict[DomainId, int]:
        """``measured`` and what the workload has in swap, for people only.

        The ledger never counts swap as usage: that memory comes back as soon as it is used,
        so its room stays owed."""
        usage = dict(measured)
        for domain, amount in self._swapped.get(workload_id, {}).items():
            if usage:
                usage[domain] = usage.get(domain, 0) + amount
        return usage

    def sweep_age_s(self) -> float | None:
        """Seconds since that sweep on the monotonic clock (``None`` before the first)."""
        observed = self._ledger.observed_at_ns
        return None if observed is None else max(0, self.now_ns() - observed) / 1e9

    @property
    def specs(self) -> Mapping[str, WorkloadSpec]:
        """Configured workload profiles by name."""
        return dict(self._specs)

    def spec(self, name: str) -> WorkloadSpec:
        try:
            return self._specs[name]
        except KeyError:
            raise UnknownSpec(f"no workload spec named {name!r}") from None

    def is_busy(self, workload_id: str) -> bool:
        """Mid-admission/launch, or a stop is in progress.

        A launched workload whose readiness is being probed is *not* busy: it
        can be released, stopped or drained while it starts.
        """
        return workload_id in self._inflight or workload_id in self._stops

    def start_abandoned(self, workload_id: str) -> bool:
        """A STARTING workload that no task looks after: a store error ended its start.

        Its caller was told that the start failed (:meth:`resume_start` has none, and tries
        again instead), so the reaper ends it, whatever its timers say. Never one that a
        shutdown left for the next start to resume, and none while the store is
        inconsistent, which only recovery settles.
        """
        if self.is_busy(workload_id) or workload_id in self._readying:
            return False
        if self._closing or self._inconsistent is not None:
            return False
        try:
            return self._ledger.entry(workload_id).state is _S.STARTING
        except UnknownWorkload:
            return False

    def _unbound_start(self, wid: str) -> bool:
        """A start that is over and left no process on record: the row stays STARTING, with
        its charge, until :meth:`stop_workload` proved its scope empty."""
        if wid in self._inflight or self._ledger.entry(wid).state is not _S.STARTING:
            return False
        lease = self._store.get_lease_by_workload(wid)
        return lease is None or lease.process is None

    def status(self) -> OrchestratorStatus:
        topology = self._ledger.topology
        return OrchestratorStatus(
            generation=self._ledger.generation,
            headroom=self._ledger.headroom(),
            workloads=self._ledger.entries(),
            starting={p: self._ledger.starting_in(p) for p in topology.pool_ids},
            inflight=frozenset(self._inflight - self._queue.asleep),
            stopping=frozenset(self._stops),
            inconsistent=self._inconsistent,
            unverified=dict(self._unverified),
            unattributed={w: b for w, b in self._unattributed.items() if b},
            reserving=frozenset(self._reserving - self._queue.asleep),
            draining=self._refusing,
            readiness=dict(self._probing),
        )

    def _charge_by_pool(self, charges: Mapping[DomainId, int]) -> str:
        return _per_pool(dict(self._ledger.topology.aggregate_by_pool(charges)))

    def _headroom_by_pool(self, pools: Iterable[PoolId] | None = None) -> str:
        headroom = self._ledger.headroom()
        wanted = headroom.keys() if pools is None else pools
        return _per_pool({p: headroom[p].headroom for p in wanted})

    def _audit_reservation(
        self, event: AuditEvent, reservation: Reservation, **fields: AuditValue
    ) -> None:
        """A reservation audit line with its pool's telemetry after the committed decision.

        Observed amounts are those of the last applied sweep; no new sweep is made.
        """
        telemetry = self._ledger.pool_headroom(reservation.pool_id)
        audit_reservation(event, reservation, telemetry, **fields)

    def _audit_workload(self, event: AuditEvent, wid: str, **fields: AuditValue) -> None:
        """A workload lifecycle audit line with its spec, owner and per-pool charge."""
        record = self._store.get_workload(wid)
        if record is not None and fields.get("launched") is not False:
            self._note_ending(event, record, fields.get("reason"))
        reason = fields.get("reason")
        self.history.happened(
            wid,
            event.removeprefix("workload."),
            None if reason is None else str(reason),
            self.now_ns(),
        )
        base: dict[str, AuditValue] = {"workload_id": wid}
        if record is not None:
            base |= {
                "spec": record.spec_name,
                "owner": record.owner,
                "charge": self._charge_by_pool(record.charges),
            }
        audit(event, **base, **fields)

    def readiness_detail(self, wid: str) -> str | None:
        """The last readiness probe result of a STARTING workload still being probed."""
        return self._probing.get(wid)

    def acquire_budget_s(self, spec_name: str) -> float:
        """Upper bound on how long :meth:`acquire` of ``spec_name`` can take.

        Admission (``admission_timeout_s``), stopping eviction victims (their
        grace period plus kill and drain), the startup gate (another
        ``admission_timeout_s``), ``startup_timeout_s`` of readiness, and
        stopping the workload again if it never became ready, plus a margin.
        """
        spec = self.spec(spec_name)
        cfg = self.config
        grace = max([cfg.default_stop_grace_s, *(s.stop_grace_s for s in self._specs.values())])
        stop = grace + 2 * cfg.kill_timeout_s
        return 2 * cfg.admission_timeout_s + 2 * stop + spec.startup_timeout_s + 30.0

    def plan(self, spec_name: str) -> EvictionPlan:
        """Dry run: what admitting ``spec_name`` now would evict. Mutates nothing."""
        spec = self.spec(spec_name)
        return plan_eviction(
            self._ledger,
            spec.charges,
            self._victim_candidates(),
            priority=self._priority(spec_name),
        )

    def startup_warning(self, spec: WorkloadSpec, victims: Iterable[str] = ()) -> str | None:
        """vLLM's own demand on free memory, if less will be free. Never refuses a start: not
        every version of vLLM checks this."""
        share = named = vllm_memory_share(spec.launch.argv)
        if share is None and _is_vllm(spec):
            share = VLLM_DEFAULT_SHARE
        topology = self._ledger.topology
        devices = {d.id for d in topology.domains if d.kind is DomainKind.DEVICE}
        pools = {topology.pool_of(domain) for domain in spec.charges if domain in devices}
        if share is None or len(pools) != 1:
            return None
        (pool,) = pools
        figures = self._ledger.headroom()[pool]
        if figures.observed_available is None:
            return None
        freed = sum(
            used
            for wid in victims
            for domain, used in self._ledger.entry(wid).usage.items()
            if topology.pool_of(domain) == pool
        )
        needed, free = round(share * figures.capacity), figures.observed_available + freed
        if needed <= free:
            return None
        told = (
            f"vLLM is told to use {share:.0%} of the memory (--gpu-memory-utilization), so it may "
            if named is not None
            else f"the command does not set --gpu-memory-utilization, and vLLM's default is "
            f"{share:.0%} of the memory. Without a fixed KV cache, recent versions take all that "
            "is free instead. So it may take memory that others need, or "
        )
        return (
            f"{told}stop unless {needed / 2**30:.1f} GiB is free at the start. About "
            f"{free / 2**30:.1f} GiB will be. A share of {int(100 * free / figures.capacity)}% or "
            "less avoids that"
        )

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
        self._queue.changed()
        self._pressure.look.changed.set()
        self._changed.set()
        self._changed = asyncio.Event()

    async def _wait_change(self, timeout_s: float) -> None:
        event = self._changed
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                await event.wait()

    # -- observations ----------------------------------------------------------------

    async def sweep(self, *, verifying: tuple[str, ProcessIdentity] | None = None) -> ProbeSweep:
        """Read every pool and launched workload off-loop, then apply atomically.

        :attr:`last_sweep_error` tells how the most recent one ended.
        """
        try:
            sweep = await self._sweep(verifying)
        except Exception as exc:
            self._last_sweep_error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self._record_breaches()
        self._last_sweep_error = None
        return sweep

    async def _sweep(self, verifying: tuple[str, ProcessIdentity] | None) -> ProbeSweep:
        """Whoever gives up leaves the read to end by itself. Its result is thrown away, and no
        other one begins before that, so it never takes more than one worker."""
        await self._sweep_lock.acquire()
        call: asyncio.Future[SweepReading] | None = None
        try:
            observed_at = self.now_ns()
            wall = time.time()
            targets = self._sweep_targets()
            if verifying is not None:
                targets[verifying[0]] = verifying[1]
            call = asyncio.ensure_future(
                asyncio.to_thread(self._sweeper.read, targets, self._attributed())
            )
            reading = await asyncio.shield(call)
            sweep = self._apply_reading(reading, observed_at, targets.keys())
            self._last_sweep_at = wall
        finally:
            if call is None or call.done():
                self._sweep_lock.release()
            else:
                call.add_done_callback(self._abandoned_read_ended)
        self.expire_reservations()
        return sweep

    def _abandoned_read_ended(self, call: asyncio.Future[SweepReading]) -> None:
        if not call.cancelled():
            call.exception()
        self._sweep_lock.release()

    async def glance(self, workload_ids: Collection[str]) -> None:
        """Measure only these workloads, between two sweeps, for their history alone. No
        figure that a decision uses changes. What cannot be read now is left to the sweep."""
        async with self._sweep_lock:
            targets = {
                wid: process
                for wid, process in self._sweep_targets().items()
                if wid in workload_ids and process is not None
            }
            if not targets:
                return
            at = self.now_ns()
            try:
                reading = await asyncio.to_thread(self._sweeper.read, targets)
            except ProbeError:
                return
        topology = self._ledger.topology
        for entry in self._ledger.entries():
            raw = reading.usage.get(entry.workload_id)
            if raw is None or entry.state is not _S.RUNNING:
                continue
            measured, _ = attribute_usage(topology, entry.charges, raw)
            usage = self.usage_with_swap(entry.workload_id, measured)
            pools = topology.aggregate_by_pool(usage)
            self.history.used(entry.workload_id, usage, at, pools=pools)

    def _attributed(self) -> dict[str, AttributedHold]:
        return {
            r.reservation_id: AttributedHold(r.pool_id, r.target)
            for r in self._store.list_reservations()
            if r.target is not None
        }

    def _sweep_targets(self) -> dict[str, ProcessIdentity | None]:
        targets: dict[str, ProcessIdentity | None] = {}
        for entry in self._ledger.entries():
            if entry.state in LAUNCHED_STATES:
                lease = self._store.get_lease_by_workload(entry.workload_id)
                targets[entry.workload_id] = None if lease is None else lease.process
        return targets

    def _apply_reading(
        self, reading: SweepReading, observed_at: int, asked: Collection[str]
    ) -> ProbeSweep:
        """``asked``: the workloads that ``reading`` was to measure. One that was launched
        since has no figure in it, which is no failure: it owes its full charge."""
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
                    if entry.workload_id in asked:
                        raise ProbeError(f"probe sweep has no usage for {entry.workload_id}")
                    raw = {}
                if entry.state is _S.STARTING and reading.file_pages_in_usage:
                    raw = {}
                usage[entry.workload_id], unattributed[entry.workload_id] = attribute_usage(
                    topology, entry.charges, raw
                )
            try:
                sweep = ProbeSweep(
                    self._ledger.generation + 1,
                    observed_at,
                    dict(reading.available),
                    usage,
                    dict(reading.held),
                    reading.commit,
                )
                self._ledger.apply_sweep(sweep)
            except (InvalidSweep, StaleObservation, TypeError, ValueError) as exc:
                raise ProbeError(f"probe sweep rejected: {exc}") from exc
            self._unattributed = unattributed
            self._split = {w: reading.split[w] for w in usage if w in reading.split}
            self._measurement_problem = reading.problem
            self._file_cache = dict(reading.cache)
            self._swap.note(reading.swap, observed_at)
            self._swapped = {
                entry.workload_id: attribute_usage(
                    topology, entry.charges, {"host": split.swapped_bytes}
                )[0]
                for entry in self._ledger.entries()
                if (split := self._split.get(entry.workload_id)) and split.swapped_bytes
            }
        self.history.keep_only({entry.workload_id for entry in self._ledger.entries()})
        for workload_id, measured in usage.items():
            seen = self.usage_with_swap(workload_id, measured)
            pools = topology.aggregate_by_pool(seen)
            self.history.used(workload_id, seen, observed_at, pools=pools)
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
        ttl_s: TimerChoice = None,
        idle_ttl_s: TimerChoice = None,
        approved_victims: Iterable[str] | None = None,
        wait_s: float | None = None,
        estimate_s: float | None = None,
    ) -> StartResult:
        """Admit (evicting if needed), start and verify readiness of a workload.

        ``ttl_s``/``idle_ttl_s``: ``None`` takes the profile's default,
        ``"never"`` disables that timer (a standing lease), seconds set it.

        ``approved_victims``: the only workloads this request may evict. If making
        room needs any other, :class:`EvictionNotApproved` is raised before anything
        is stopped. ``None`` leaves the choice to the eviction policy.

        ``wait_s``: how long it may stay in the queue for room, and for memory pressure on
        the host to pass, instead of failing at once.
        ``estimate_s``: how long the work will take, which only the queue policy looks at.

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
        until = _until(wait_s)
        await self._check_on_arrival(until)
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
            launch=LaunchFingerprint.of(spec.launch),
        )
        self._commit(
            "admit",
            lambda: self._store.insert_workload(record),
            lambda: self._ledger.admit(wid, spec.charges),
        )
        self._inflight.add(wid)
        handed_over = False
        request = _Request(
            wid,
            spec.name,
            owner,
            lid,
            resolve_timer(ttl_s, spec.ttl_s),
            resolve_timer(idle_ttl_s, spec.idle_ttl_s),
            None if approved_victims is None else frozenset(approved_victims),
            until,
        )
        ticket = Ticket(
            id=wid,
            kind="workload",
            owner=owner,
            pools=self._ledger.pools_of(wid),
            amount=sum(spec.charges.values()),
            since_ns=self._queue.arrival_ns(),
            fits=lambda: self._could_admit(request),
            name=spec.name,
            priority=self._priority(spec.name),
            estimate_s=estimate_s,
            wait_s=wait_s or None,
        )
        try:
            self._queue.join(ticket)
            lease, plan, evicted = await self._admit(request)
            self._queue.join(ticket)
            self._queue.starts(wid, lambda: self._ledger.startup_gate(wid).allowed)
            await self._await_startup_gate(wid, lid, until)
            self._queue.leave(wid)
            # From launch on, cancellation of the caller must not orphan a process:
            # the launch phase runs to completion (RUNNING or fully rolled back).
            handed_over = True
            launch = asyncio.ensure_future(self._launch_phase(wid, spec, lease))
            self._launches.add(launch)
            launch.add_done_callback(self._launches.discard)
            launch.add_done_callback(_retrieve)
            await asyncio.shield(launch)
        except BaseException as exc:
            if not handed_over:
                self._rollback(wid, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self._queue.leave(wid)
            if not handed_over:
                self._settled(wid)
        current = self._store.get_lease(lid)
        assert current is not None  # noqa: S101 - RUNNING implies a lease
        return StartResult(wid, current, plan, evicted)

    async def _check_admission(self) -> None:
        """The end of the daemon ends this at once, also while the guard hangs. A drain does
        so for a request with a wait, and gives any other one time to settle."""

        def still_open() -> None:
            if self._pressure.patient or self._closing:
                self._require_open()

        self._require_open()
        if self._guard is not None:
            await self._pressure.look.ask(self._guard, still_open)
            self._require_open()

    async def _check_on_arrival(self, until: float | None) -> None:
        """Pressure refuses at once only who does not wait; others take their place first."""
        if until is None:
            async with self._admitting(None):
                pass
        else:
            self._require_open()

    @asynccontextmanager
    async def _admitting(
        self,
        until: float | None,
        refusal: ThrashDetected | None = None,
        *,
        last_look: bool = False,
    ) -> AsyncIterator[None]:
        """Entered once the guard admits. The body must not await: what it decides then goes
        with that verdict.

        Requests do this one after the other, so each has a verdict from after the admission
        before it. Neither that turn nor the guard holds them for ever: without a verdict in
        time they are refused. A verdict that comes after ``until`` admits nobody. ``refusal``:
        what the guard said of this request before, which is what it is told then.
        ``last_look``: it has no deadline any more, see ``LAST_LOOK_S``.
        """
        if until is None or self._guard is None:
            limit_s = LAST_LOOK_S if last_look else GUARD_LIMIT_S
            latest = asyncio.get_running_loop().time() + limit_s
        else:
            latest = until
        self._require_in_time(until, refusal)
        try:
            async with asyncio.timeout_at(latest), self._pressure.admission:
                self._pressure.patient = until is not None
                await self._check_admission()
                self._require_in_time(until, refusal)
                yield
        except TimeoutError:
            raise ThrashDetected(_NoVerdict()) from None

    def _too_late(self, until: float | None) -> bool:
        """Whether the wait is over, so that no verdict of the guard can admit it any more."""
        return self._guard is not None and until is not None and _left(until) <= 0

    def _require_in_time(self, until: float | None, refusal: ThrashDetected | None) -> None:
        if self._too_late(until):
            raise refusal or ThrashDetected(_NoVerdict())

    async def _sweep_in_time(self, until: float | None, refusal: ThrashDetected | None) -> None:
        """A sweep, which is awaited no longer than ``until`` if there is a guard to ask next."""
        self._require_in_time(until, refusal)
        limit = asyncio.timeout_at(None if self._guard is None else until)
        try:
            async with limit:
                await self.sweep()
        except TimeoutError:
            if not limit.expired():
                raise
            raise refusal or ThrashDetected(_NoVerdict()) from None

    async def _attempt(
        self,
        request_id: str,
        until: float | None,
        reserve: Callable[[], _T],
        *,
        queued: bool = True,
    ) -> tuple[_T, int | None]:
        """A fresh sweep, the guard, then ``reserve`` in one step with its verdict.

        Under memory pressure it waits until ``until`` and then does all of that again, but
        nothing of it later than that. Also returns since when it waited for that, if it did.
        """
        since: int | None = None
        refusal: ThrashDetected | None = None
        while True:
            await self._sweep_in_time(until, refusal)
            try:
                async with self._admitting(until, refusal):
                    self._require_figures()
                    return reserve(), since
            except ThrashDetected as exc:
                if until is None or _left(until) <= 0:
                    raise
                refusal = exc
            since = since or time.perf_counter_ns()
            refusal = await self._wait_for_calm(request_id, until, refusal, queued=queued)
            self._require_open()

    async def _attempt_in_turn(
        self, request_id: str, until: float | None, reserve: Callable[[], _T | None]
    ) -> tuple[bool, _T | None, int | None]:
        """:meth:`_attempt`, if it is the turn of this request, which it also returns. After
        ``until`` nothing is attempted: the caller then only says what was in the way."""
        if self._too_late(until):
            self._require_open()
            return self._queue.is_turn(request_id), None, None

        def in_turn() -> tuple[bool, _T | None]:
            return (True, reserve()) if self._queue.is_turn(request_id) else (False, None)

        (is_turn, made), since = await self._attempt(request_id, until, in_turn)
        return is_turn, made, since

    async def _wait_for_calm(
        self, request_id: str, until: float, refusal: ThrashDetected, *, queued: bool
    ) -> ThrashDetected:
        """Until the guard would admit it or admission closes. Returns the last ``refusal``,
        and raises it when the time is up.

        Only the guard is asked, once per ``poll_interval_s`` for all that wait, by whoever
        came first among those whose turn it is. So they go on one by one, and nobody sweeps
        meanwhile. A guard that cannot read its figures refuses, so that is waited out too.
        ``queued``: it holds nothing yet, so it holds up nothing else in the daemon.
        """
        loop = asyncio.get_running_loop()
        pause = self.config.poll_interval_s
        if self._pressure.look_again_at <= loop.time():
            self._pressure.look_again_at = loop.time() + pause
        self._pressure.waiting.add(request_id)
        if queued:
            self._queue.asleep.add(request_id)
        try:
            while (left := until - loop.time()) > 0:
                if self._closing or self._refusing or self._inconsistent is not None:
                    return refusal
                due = self._pressure.look_again_at - loop.time()
                if due <= 0 and self._queue.is_first(request_id, self._pressure.waiting):
                    try:
                        async with self._admitting(until, refusal):
                            return refusal
                    except ThrashDetected as exc:
                        refusal = exc
                        self._pressure.look_again_at = loop.time() + pause
                    continue
                await self._wait_change(min(left, due if due > 0 else pause))
            raise refusal
        finally:
            self._pressure.waiting.discard(request_id)
            self._queue.asleep.discard(request_id)

    def _require_figures(self) -> None:
        """Another sweep may have failed while the guard looked: what is known is then old."""
        if self._last_sweep_error is not None:
            raise ProbeError(f"the last look at the memory failed: {self._last_sweep_error}")

    @property
    def _refusing(self) -> bool:
        """A drain runs, or one failed and what outlasted it (``_cut_off``) is still under way."""
        return self._draining > 0 or bool(self._cut_off)

    def _require_open(self) -> None:
        self._require_consistent()
        if self._closing:
            raise ShuttingDown("the daemon is shutting down; no new workloads are admitted")
        if self._refusing:
            raise Draining("a drain is in progress; no new leases or reservations are admitted")

    def _settled(self, request_id: str) -> None:
        """The admission or launch of this request is over, however it ended."""
        self._cut_off_late()
        self._inflight.discard(request_id)
        self._reserving.discard(request_id)
        self._cut_off.discard(request_id)
        self._notify()

    def _require_unexpired(self, lease_id: str) -> None:
        lease = self._store.get_lease(lease_id)
        if lease is None or is_expired(lease, now_ns=self.now_ns()):
            raise LeaseExpired(f"lease {lease_id} expired before its workload started")

    def _rollback(self, wid: str, why: str) -> None:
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
            return
        self._audit_workload(
            "workload.failed", wid, previous=entry.state.value, launched=False, reason=why
        )

    async def _admit(self, req: _Request) -> tuple[Lease, EvictionPlan | None, tuple[str, ...]]:
        wid = req.workload_id
        loop = asyncio.get_running_loop()
        deadline = max(loop.time() + self.config.admission_timeout_s, req.until or 0.0)
        while True:
            is_turn, lease, _ = await self._attempt_in_turn(
                wid, req.until, lambda: self._try_reserve(req)
            )
            late = self._too_late(req.until)
            if lease is not None:
                return lease, None, ()
            plan = self._plan_request(req)
            if is_turn and plan.feasible and plan.needs_eviction and not late:
                if req.approved_victims is not None:
                    unapproved = set(plan.victims) - req.approved_victims
                    if unapproved:
                        raise EvictionNotApproved(wid, unapproved)
                if (evicted := self.cooling(req.spec_name)) is not None:
                    raise RecentlyEvicted(evicted, plan.victims, self.now_ns())
                self._queue.leave(wid)
                return await self._evict_then_reserve(req, plan)
            short = not plan.reasons and not plan.feasible and not self._relief_pending(wid, plan)
            if short or not is_turn:
                if (left := _left(req.until)) > 0:
                    await self._wait_for_room(wid, lambda: self._could_admit(req), left)
                    continue
                if short:
                    raise InsufficientMemory(wid, plan)
                raise self._queued_behind(wid)
            if late:
                raise ThrashDetected(_NoVerdict())
            if loop.time() >= deadline:
                raise AdmissionTimeout(f"{wid}: admission still blocked: {plan.describe()}")
            await self._wait_change(self.config.poll_interval_s)

    def _plan_request(self, req: _Request) -> EvictionPlan:
        return plan_eviction(
            self._ledger,
            self._ledger.entry(req.workload_id).charges,
            self._victim_candidates(),
            workload_id=req.workload_id,
            priority=self._priority(req.spec_name),
        )

    def _could_admit(self, req: _Request) -> bool:
        """Whether it is worth a sweep and an attempt: it fits, or may evict what is in the way."""
        if self._ledger.admission_gate(req.workload_id).allowed:
            return True
        plan = self._plan_request(req)
        if not (plan.feasible and plan.needs_eviction) or self.cooling(req.spec_name) is not None:
            return False
        return req.approved_victims is None or req.approved_victims.issuperset(plan.victims)

    def _queued_behind(self, request_id: str) -> QueuedBehind:
        return QueuedBehind(request_id, self._queue.rules.policy, self._queue.ahead(request_id))

    def _commit_room(self) -> int | None:
        commit = self._ledger.commit_headroom()
        if commit is None or not commit.enforced:
            return None
        return commit.limit - commit.floor

    def _held_by_owner(self) -> Mapping[str, int]:
        """Bytes that the work of each owner holds. Only the queue policy looks at it."""
        held: dict[str, int] = {}
        for lease in self._store.list_leases():
            record = self._store.get_workload(lease.workload_id)
            if record is not None:
                amount = sum(record.charges.values())
                held[lease.owner] = held.get(lease.owner, 0) + amount
        for reservation in self._store.list_reservations():
            owner = share_key(reservation.owner, reservation.identity)
            held[owner] = held.get(owner, 0) + reservation.bytes
        return held

    def set_queue_rules(self, rules: Rules) -> None:
        """In force at once: whoever waits looks again."""
        self._queue.configure(rules)
        self._notify()

    def queue_state(self) -> QueueState:
        """Who waits, in the order in which they are asked."""
        return self._queue.state()

    def _relief_pending(self, wid: str, plan: EvictionPlan) -> bool:
        """Will capacity in a short pool change without us? (start/stop in flight)."""
        short = {p.pool_id for p in plan.pools if not p.satisfied}
        commit_short = plan.commit is not None and not plan.commit.satisfied
        if plan.commit is not None and commit_short:
            found = self._ledger.commit_headroom()
            if found is not None and plan.commit.required > found.limit:
                return False
        for entry in self._ledger.entries():
            if entry.workload_id == wid or entry.state not in (
                _S.RESERVED,
                _S.STARTING,
                _S.STOPPING,
            ):
                continue
            if commit_short or self._ledger.pools_of(entry.workload_id) & short:
                return True
        return False

    async def _evict_then_reserve(
        self, req: _Request, plan: EvictionPlan
    ) -> tuple[Lease, EvictionPlan, tuple[str, ...]]:
        wid = req.workload_id
        self._begin_eviction(wid, plan)
        tasks = [self.stop_workload(v, _S.STOPPED) for v in plan.victims]
        # Shielded: cancelling this request must not abandon a victim mid-stop.
        results = await asyncio.gather(*(asyncio.shield(t) for t in tasks))
        if not all(results):
            failed = sorted(v for v, ok in zip(plan.victims, results, strict=True) if not ok)
            raise EvictionFailed(f"{wid}: release of {', '.join(failed)} could not be verified")
        # EvictionDone: every victim verified released. Only now may the lease timer start.
        lease, _ = await self._attempt(wid, req.until, lambda: self._try_reserve(req), queued=False)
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
        self._queue.served(req.owner)
        pools = self._ledger.pools_of(wid)
        audit(
            "lease.acquire",
            lease_id=lease.lease_id,
            workload_id=wid,
            spec=req.spec_name,
            owner=req.owner,
            mode="new",
            ttl_s=req.ttl_s,
            idle_ttl_s=req.idle_ttl_s,
        )
        self._audit_workload("workload.reserved", wid, headroom=self._headroom_by_pool(pools))
        return lease

    def _begin_eviction(self, wid: str, plan: EvictionPlan) -> None:
        """Formal ``BeginSwitch``: lock the pools, move victims to STOPPING."""
        victims = plan.victims
        now = self.now_ns()

        def store_ops() -> None:
            self._store.transition_workload(wid, _S.EVICTING, now_ns=now)
            for victim in sorted(victims):
                record = self._store.get_workload(victim)
                if record is not None and record.state is _S.RUNNING:
                    self._store.transition_workload(victim, _S.STOPPING, now_ns=now)

        self._commit("begin eviction", store_ops, lambda: self._ledger.begin_eviction(wid, victims))
        self._audit_evictions(Cause("workload", wid, self._spec_name(wid)), "admission", plan)

    def _spec_name(self, wid: str) -> str | None:
        record = self._store.get_workload(wid)
        return None if record is None else record.spec_name

    def _audit_evictions(self, cause: Cause, reason: str, plan: EvictionPlan) -> None:
        """One ``eviction`` line per victim, with the plan's per-pool context."""
        context: dict[str, AuditValue] = {
            "requester": cause.id,
            "reason": reason,
            "required": _per_pool({p.pool_id: p.required for p in plan.pools}),
            "headroom": _per_pool({p.pool_id: p.headroom for p in plan.pools}),
            "recovered": _per_pool({p.pool_id: p.recovered for p in plan.pools}),
        }
        for victim in sorted(plan.victims):
            record = self._store.get_workload(victim)
            audit(
                "eviction",
                victim=victim,
                victim_spec=None if record is None else record.spec_name,
                victim_owner=None if record is None else record.owner,
                charge=None if record is None else self._charge_by_pool(record.charges),
                **context,
            )
            if record is not None and record.state is _S.STOPPING:
                self._causes.setdefault(victim, cause)
                self._audit_workload(
                    "workload.stopping", victim, previous=_S.RUNNING.value, reason="evicted"
                )

    def _priority(self, spec_name: str) -> int:
        return self._policies.get(spec_name, WorkloadPolicy()).priority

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

    # -- memory reservations ---------------------------------------------------------------

    def resolve_pool(self, pool_id: str | None) -> str:
        """The named pool (must exist), or the only pool of a single-pool topology."""
        topology = self._ledger.topology
        if pool_id is not None:
            topology.pool(pool_id)  # UnknownPool
            return pool_id
        if len(topology.pool_ids) != 1:
            raise ReservationInvalid(
                f"this host has {len(topology.pool_ids)} memory pools "
                f"({', '.join(topology.pool_ids)}); name one with `pool`"
            )
        return topology.pool_ids[0]

    async def reserve(
        self,
        nbytes: int,
        owner: str,
        *,
        pool_id: str | None = None,
        ttl_s: float,
        label: str | None = None,
        evict: bool = True,
        reservation_id: str | None = None,
        cgroup: str | None = None,
        pid: int | None = None,
        boot_id: str | None = None,
        pid_start: int | None = None,
        wait_s: float | None = None,
        identity: OwnerIdentity | None = None,
        queue_priority: int = 0,
        estimate_s: float | None = None,
    ) -> ReserveResult:
        """Reserve ``nbytes`` of a pool for ``owner`` (external / one-shot work).

        Admitted like a workload: a fresh sweep, then an atomic gate check and
        durable insert. If the pool is short and ``evict`` is set, evictable
        RUNNING workloads are stopped and their release verified first. A
        reservation counts as priority 0, so only workloads of priority 0 or
        lower are stopped (pinned workloads, the safety floor and other
        reservations are never touched). Raises :class:`InsufficientMemory` when it cannot
        fit, with ``wait_s`` only once that time has passed without room for it. It waits as
        long for memory pressure on the host to pass, else :class:`ThrashDetected`.

        ``cgroup`` or ``pid`` attributes it from the start (see
        :meth:`attribute_reservation`). Admission still needs room for all of
        ``nbytes``: usage only counts once a sweep measured it.

        ``queue_priority`` and ``estimate_s`` are only for the order of the queue. For an
        eviction it stays priority 0.
        """
        until = _until(wait_s)
        pool = self.resolve_pool(pool_id)
        rid = reservation_id or f"rsv-{self._new_id()}"
        self._ledger.check_reservation(rid, pool, nbytes)  # never-satisfiable sizes fail fast
        claim: Claim | None = None
        if cgroup is not None or pid is not None:
            claim = await self._resolve_target(
                pool, cgroup=cgroup, pid=pid, boot_id=boot_id, pid_start=pid_start
            )
        await self._check_on_arrival(until)
        if rid in self._reserving:
            raise ReservationInvalid(f"reservation {rid} is already being admitted")
        self._reserving.add(rid)
        ticket = Ticket(
            id=rid,
            kind="reservation",
            owner=share_key(owner, identity),
            pools=frozenset({pool}),
            amount=nbytes,
            since_ns=self._queue.arrival_ns(),
            fits=lambda: self._could_reserve(rid, pool, nbytes, evict),
            name=label,
            priority=queue_priority,
            estimate_s=estimate_s,
            wait_s=wait_s or None,
        )
        try:
            self._queue.join(ticket)
            return await self._admit_reservation(
                rid,
                pool,
                nbytes,
                owner,
                ttl_s=ttl_s,
                label=label,
                evict=evict,
                claim=claim,
                until=until,
                identity=identity,
            )
        except BaseException:
            self._abandon_reservation_switch(rid)
            raise
        finally:
            self._queue.leave(rid)
            self._settled(rid)

    async def _admit_reservation(
        self,
        rid: str,
        pool: str,
        nbytes: int,
        owner: str,
        *,
        ttl_s: float,
        label: str | None,
        evict: bool,
        claim: Claim | None,
        until: float | None,
        identity: OwnerIdentity | None,
    ) -> ReserveResult:
        loop = asyncio.get_running_loop()
        began = loop.time()
        deadline = max(began + self.config.admission_timeout_s, until or 0.0)

        waiting_since: int | None = None

        def build() -> Reservation:
            return Reservation.create(
                reservation_id=rid,
                pool_id=pool,
                bytes_=nbytes,
                owner=owner,
                boot_id=self._boot_id,
                ttl_s=ttl_s,
                now_ns=self.now_ns(),
                label=label,
                target=None if claim is None else claim.target,
                identity=identity,
            )

        while True:
            is_turn, reservation, pressed_since = await self._attempt_in_turn(
                rid, until, lambda: self._try_reserve_memory(build, claim)
            )
            late = self._too_late(until)
            waiting_since = waiting_since or pressed_since
            if reservation is not None:
                return ReserveResult(reservation, None, queue_wait_ns=_since(waiting_since))
            candidates = self._victim_candidates()
            plan = plan_reservation(
                self._ledger, pool, nbytes, candidates if evict else (), reservation_id=rid
            )
            if is_turn and plan.feasible and plan.needs_eviction and not late:
                self._queue.leave(rid)
                waiting_since = waiting_since or time.perf_counter_ns()
                result = await self._evict_then_reserve_memory(rid, plan, build, claim, until)
                return replace(result, queue_wait_ns=_since(waiting_since))
            short = not plan.reasons and not plan.feasible and not self._relief_pending(rid, plan)
            if short or not is_turn:
                if (left := _left(until)) > 0:
                    waiting_since = waiting_since or time.perf_counter_ns()
                    await self._wait_for_room(
                        rid, lambda: self._could_reserve(rid, pool, nbytes, evict), left
                    )
                    continue
                if not short:
                    raise self._queued_behind(rid)
                detail = None
                if not evict:
                    could = plan_reservation(
                        self._ledger, pool, nbytes, candidates, reservation_id=rid
                    )
                    if could.feasible:
                        detail = f"{could.describe()}, but eviction is disabled (evict=false)"
                shortage = Shortage(
                    pool=pool,
                    requested_bytes=nbytes,
                    admissible_bytes=self._admissible(pool),
                    waited_s=0.0 if until is None else round(loop.time() - began, 3),
                    retry_after_s=RESERVE_RETRY_AFTER_S,
                )
                raise InsufficientMemory(rid, plan, detail=detail, shortage=shortage)
            if late:
                raise ThrashDetected(_NoVerdict())
            if loop.time() >= deadline:
                raise AdmissionTimeout(f"{rid}: reservation still blocked: {plan.describe()}")
            waiting_since = waiting_since or time.perf_counter_ns()
            await self._wait_change(self.config.poll_interval_s)

    def _admissible(self, pool: str) -> int | None:
        """The largest reservation of ``pool`` that fits without an eviction (``None``: unknown)."""
        if self._ledger.commit_unobserved(1):
            return None
        found = self._ledger.pool_headroom(pool).admissible
        commit = self._ledger.commit_headroom()
        if found is None or commit is None or not commit.enforced:
            return found
        return min(found, commit.admissible)

    def set_commit_guard(self, guard: CommitGuard) -> None:
        """In force at once: whoever waits for room looks again."""
        self._ledger.set_commit_guard(guard)
        self._notify()

    def _could_reserve(self, rid: str, pool: str, nbytes: int, evict: bool) -> bool:
        """Whether it is worth a sweep and an attempt. Without an order of the queue, only room
        ends the wait; with one, its turn can also come while an eviction would make room."""
        if self._ledger.reservation_gate(rid, pool, nbytes).allowed:
            return True
        if not evict or not self._queue.holds_back:
            return False
        plan = plan_reservation(
            self._ledger, pool, nbytes, self._victim_candidates(), reservation_id=rid
        )
        return plan.feasible and plan.needs_eviction

    async def _wait_for_room(
        self, request_id: str, ready: Callable[[], bool], timeout_s: float
    ) -> None:
        """Until it is its turn and ``ready``, admission closes, or the time is up.

        Waiting measures nothing itself: releases and the daemon's regular sweeps change
        the ledger. The caller sweeps before it decides.
        """
        loop = asyncio.get_running_loop()
        until = loop.time() + timeout_s
        self._queue.asleep.add(request_id)
        try:
            while (left := until - loop.time()) > 0:
                if self._closing or self._refusing or self._inconsistent is not None:
                    return
                if self._queue.is_turn(request_id) and ready():
                    return
                ages = self._queue.ages_in_s(request_id)
                await self._wait_change(left if ages is None else min(left, ages))
        finally:
            self._queue.asleep.discard(request_id)

    def _try_reserve_memory(
        self, build: Callable[[], Reservation], claim: Claim | None
    ) -> Reservation | None:
        """Claim and gate check and durable insert of an active reservation, atomically."""
        reservation = build()
        rid, pool, nbytes = reservation.reservation_id, reservation.pool_id, reservation.bytes
        if claim is not None:  # others may have claimed its target since it was resolved
            self._check_claim(rid, claim)
        if not self._ledger.reservation_gate(rid, pool, nbytes).allowed:
            return None
        created = self._commit(
            "reserve memory",
            lambda: self._store.insert_reservation(reservation),
            lambda: self._ledger.reserve_memory(
                rid, pool, nbytes, attributed=reservation.target is not None
            ),
        )
        self._queue.served(share_key(reservation.owner, reservation.identity))
        counts = self._held.counts
        counts.created += 1
        counts.identified += created.identity is not None and created.identity.identified
        if claim is not None:
            self._record_claim(rid, claim)
            counts.attributed += 1
        self._audit_reservation(
            "reservation.create",
            created,
            ttl_s=created.ttl_s,
            label=created.label,
            target=_target_text(created),
        )
        return created

    async def _evict_then_reserve_memory(
        self,
        rid: str,
        plan: EvictionPlan,
        build: Callable[[], Reservation],
        claim: Claim | None,
        until: float | None,
    ) -> ReserveResult:
        pool = plan.pools[0].pool_id
        nbytes = plan.pools[0].required - self._ledger.topology.pool(pool).floor_bytes
        now = self.now_ns()

        def store_ops() -> None:
            for victim in sorted(plan.victims):
                record = self._store.get_workload(victim)
                if record is not None and record.state is _S.RUNNING:
                    self._store.transition_workload(victim, _S.STOPPING, now_ns=now)

        self._commit(
            "begin reservation eviction",
            store_ops,
            lambda: self._ledger.begin_reservation_eviction(rid, pool, nbytes, plan.victims),
        )
        self._audit_evictions(Cause("reservation", rid), "reservation", plan)
        tasks = [self.stop_workload(v, _S.STOPPED) for v in plan.victims]
        # Shielded: cancelling this request must not abandon a victim mid-stop.
        results = await asyncio.gather(*(asyncio.shield(t) for t in tasks))
        if not all(results):
            failed = sorted(v for v, ok in zip(plan.victims, results, strict=True) if not ok)
            raise EvictionFailed(f"{rid}: release of {', '.join(failed)} could not be verified")
        reservation, _ = await self._attempt(
            rid, until, lambda: self._try_reserve_memory(build, claim), queued=False
        )
        if reservation is None:
            raise GateClosed(self._ledger.reservation_gate(rid, pool, nbytes))
        return ReserveResult(reservation, plan, plan.victims)

    def _abandon_reservation_switch(self, rid: str) -> None:
        """A failed/cancelled reservation request gives up its eviction switch (if any)."""
        try:
            entry = self._ledger.reservation(rid)
        except BallastError:
            return
        if entry.active:
            return
        with self._critical():
            self._ledger.cancel_reservation(rid)
        self._notify()

    async def _resolve_target(
        self,
        pool_id: PoolId,
        *,
        cgroup: str | None,
        pid: int | None,
        boot_id: str | None,
        pid_start: int | None = None,
    ) -> Claim:
        """Verify a client's cgroup or PID and see which cgroup it belongs to.

        This awaits I/O, so whoever records the claim must call
        :meth:`_check_claim` in the same synchronous step.
        """
        attributor = self._attributor
        if attributor is None:
            raise ReservationInvalid("this daemon cannot measure a reservation's cgroup or process")
        if boot_id is not None and boot_id != self._boot_id:
            raise ReservationInvalid("the cgroup or process is on another host (boot id differs)")
        target: CgroupTarget | PidTarget
        if cgroup is not None and pid is None:
            target = await asyncio.to_thread(attributor.resolve_cgroup, cgroup)
        elif pid is not None and cgroup is None:
            target = await asyncio.to_thread(attributor.resolve_pid, pid)
        else:
            raise ReservationInvalid("name either a cgroup or a pid")
        if (
            pid_start is not None
            and isinstance(target, PidTarget)
            and target.start_time_ticks != pid_start
        ):
            raise ReservationInvalid(
                f"process {pid} is another one now: it did not start when the request says"
            )
        claim = Claim(target, await asyncio.to_thread(attributor.group_of, target), pool_id)
        processes = {
            r.reservation_id: r.target
            for r in self._store.list_reservations()
            if isinstance(r.target, PidTarget)
        }
        groups = await asyncio.to_thread(
            lambda: {rid: attributor.group_of(t) for rid, t in processes.items()}
        )
        # Keep what was recorded meanwhile, drop what was released.
        stored = {r.reservation_id for r in self._store.list_reservations()}
        self._held.pid_groups = {
            rid: group
            for rid, group in {**self._held.pid_groups, **groups}.items()
            if rid in stored
        }
        return claim

    def _check_claim(self, rid: str, claim: Claim) -> None:
        """Refuse a target whose memory a workload or another reservation accounts for."""
        scopes = [x.process.cgroup_path for x in self._store.list_leases() if x.process is not None]
        others = [
            Claim(
                r.target,
                r.target.cgroup_path
                if isinstance(r.target, CgroupTarget)
                else self._held.pid_groups.get(r.reservation_id),
                r.pool_id,
            )
            for r in self._store.list_reservations()
            if r.target is not None and r.reservation_id != rid
        ]
        if (why := conflict(claim, scopes, others)) is not None:
            raise ReservationInvalid(f"its memory would be counted twice: {why}")

    def _record_claim(self, rid: str, claim: Claim) -> None:
        if isinstance(claim.target, PidTarget):
            self._held.pid_groups[rid] = claim.group

    async def attribute_reservation(
        self,
        rid: str,
        owner: str,
        *,
        cgroup: str | None = None,
        pid: int | None = None,
        boot_id: str | None = None,
        pid_start: int | None = None,
    ) -> Reservation:
        """Name what uses a reservation's memory (owner-checked, once).

        For a job that can only start after its reservation exists. From the
        next sweep on the reservation owes ``max(0, bytes - usage)``.

        Nothing may be awaited between the check of the claim and the commit:
        another one could take the same memory in between.
        """
        self._require_consistent()
        before = self._store.get_reservation(rid)
        pool = "" if before is None else before.pool_id
        try:
            claim = await self._resolve_target(
                pool, cgroup=cgroup, pid=pid, boot_id=boot_id, pid_start=pid_start
            )
            self._check_claim(rid, claim)
        except ReservationInvalid as exc:
            self._refuse_target(rid, owner, str(exc))
            raise
        updated = self._commit(
            "attribute reservation",
            lambda: self._store.attribute_reservation(
                rid, claim.target, owner=owner, now_ns=self.now_ns(), boot_id=self._boot_id
            ),
            lambda: self._ledger.attribute_reservation(rid),
        )
        self._record_claim(rid, claim)
        self._held.refused.pop(rid, None)
        if before is not None and before.target is None:
            self._held.counts.attributed += 1
        self._audit_reservation("reservation.attribute", updated, target=_target_text(updated))
        return updated

    @property
    def reservation_counts(self) -> ReservationCounts:
        return self._held.counts

    def _refuse_target(self, rid: str, owner: str, why: str) -> None:
        """Keep why the reservation stays held in full, if its own holder asked."""
        current = self._store.get_reservation(rid)
        if current is None or current.owner != owner or current.target is not None:
            return
        self._held.refused[rid] = why
        self._audit_reservation("reservation.attribute_refused", current, reason=why)

    def attribution_problem(self, reservation: Reservation) -> str | None:
        """Why a requested attribution failed, if any."""
        rid = reservation.reservation_id
        if reservation.target is None:
            refused = self._held.refused.get(rid)
            return None if refused is None else f"refused: {refused}"
        try:
            measured = self._ledger.reservation(rid).usage is not None
        except UnknownReservation:
            return None
        return None if measured else "not measured in the last sweep"

    def renew_reservation(self, rid: str, owner: str, *, ttl_s: float | None = None) -> Reservation:
        """Owner-checked renewal: the reservation now expires ``ttl_s`` from now."""
        with self._critical():
            renewed = self._store.renew_reservation(
                rid, owner=owner, now_ns=self.now_ns(), boot_id=self._boot_id, ttl_s=ttl_s
            )
        self._audit_reservation("reservation.renew", renewed, ttl_s=renewed.ttl_s)
        return renewed

    def release_reservation(
        self, rid: str, owner: str | None, *, reason: str = "owner"
    ) -> Reservation:
        """Release a reservation (``owner=None``: daemon-privileged), freeing its bytes."""
        released = self._commit(
            "release reservation",
            lambda: self._store.delete_reservation(rid, owner=owner),
            lambda: self._ledger.cancel_reservation(rid),
        )
        self._held.refused.pop(rid, None)
        self._audit_reservation(
            "reservation.expire" if reason == "expired" else "reservation.release",
            released,
            reason=reason,
        )
        return released

    def expire_reservations(self) -> tuple[Reservation, ...]:
        """Drop every reservation whose deadline passed (sweeps and the reaper call this)."""
        if self._inconsistent is not None:
            return ()
        now = self.now_ns()
        expired = [r for r in self._store.list_reservations() if reservation_expired(r, now_ns=now)]
        return tuple(
            self.release_reservation(r.reservation_id, None, reason="expired") for r in expired
        )

    # -- drain -------------------------------------------------------------------------------

    async def drain_all(
        self, *, close: bool = False, approved: Collection[str] | None = None
    ) -> DrainReport:
        """Release every reservation and stop every leased workload (operator teardown).

        New leases and reservations are refused while it runs. With ``close``
        a *clean* drain (no errors) also keeps refusing them until the daemon
        restarts; a failed drain does not, so a daemon whose teardown was
        aborted (e.g. ``service uninstall --drain`` failing closed) keeps
        serving. Every stop goes through the
        verified-release path; anything that could not be released is
        reported in :attr:`DrainReport.errors` (and keeps its charge).

        Requests already being admitted are given ``admission_timeout_s`` to settle. If
        one has not by then, the drain fails and ends nothing. That request can only fail
        from then on: it gets no reservation, and what it launched is stopped. Until it
        has settled, admission stays refused.

        ``approved``: the lease and reservation ids that may end. If anything else is held
        once no more can be admitted, nothing ends (:class:`DrainNotApproved`).
        """
        self._require_consistent()
        self._draining += 1
        self._notify()
        try:
            audit("drain.begin", close=close)
            if failures := await self._settle_admissions():
                self._audit_drain_end((), (), (), failures, close=close)
                return DrainReport((), (), (), failures)
            if approved is not None and (others := self._holders() - set(approved)):
                audit("drain.end", ok=False, close=close, closed=self._closing, errors=1)
                raise DrainNotApproved(others)
            errors: list[DrainFailure] = []
            reservations = self._drain_reservations(errors)
            leases, stopped = await self._drain_leases(errors)
            if close and not errors:
                self.begin_shutdown()
            self._audit_drain_end(leases, reservations, stopped, errors, close=close)
            return DrainReport(leases, reservations, stopped, tuple(errors))
        finally:
            self._draining -= 1
            self._notify()

    def _audit_drain_end(
        self,
        leases: Collection[Lease],
        reservations: Collection[Reservation],
        stopped: Collection[str],
        errors: Collection[DrainFailure],
        *,
        close: bool,
    ) -> None:
        audit(
            "drain.end",
            ok=not errors,
            close=close,
            closed=self._closing,
            released_leases=len(leases),
            released_reservations=len(reservations),
            stopped=",".join(stopped) or None,
            errors=len(errors),
            failed=",".join(f"{e.kind}:{e.id}:{e.code}" for e in errors) or None,
        )

    def _holders(self) -> set[str]:
        """The id of everything that a drain ends."""
        leases = {lease.lease_id for lease in self._store.list_leases()}
        return leases | {r.reservation_id for r in self._store.list_reservations()}

    def _unsettled(self, request_id: str) -> DrainFailure:
        if request_id in self._reserving:
            return DrainFailure(
                "reservation", request_id, "reservation_busy", "still being admitted"
            )
        lease = None
        with suppress(StateStoreError):
            lease = self._store.get_lease_by_workload(request_id)
        holder = request_id if lease is None else lease.lease_id
        return DrainFailure("lease", holder, "workload_busy", "still starting", request_id)

    def _cut_off_late(self) -> None:
        """Cut off what is still under way although the deadline of a drain has passed.

        Asked whenever a request settles or a launch completes, before that counts, and by
        the drain itself. So the time decides, and not who gets to run first after the event
        loop was blocked.
        """
        for wait in self._drain_waits:
            if not wait.late and asyncio.get_running_loop().time() >= wait.deadline:
                left = self._inflight | self._reserving
                self._cut_off |= left
                wait.late = tuple(self._unsettled(each) for each in sorted(left))

    async def _settle_admissions(self) -> tuple[DrainFailure, ...]:
        """Wait for what is being admitted or launched; what had not settled by the deadline."""
        loop = asyncio.get_running_loop()
        wait = _DrainWait(loop.time() + self.config.admission_timeout_s)
        self._drain_waits = (*self._drain_waits, wait)
        try:
            while (self._inflight or self._reserving) and not wait.late:
                left = max(0.0, wait.deadline - loop.time())
                await self._wait_change(min(self.config.poll_interval_s, left))
                self._cut_off_late()
        finally:
            self._drain_waits = tuple(each for each in self._drain_waits if each is not wait)
        return wait.late

    def _drain_reservations(self, errors: list[DrainFailure]) -> tuple[Reservation, ...]:
        released: list[Reservation] = []
        for reservation in self._store.list_reservations():
            rid = reservation.reservation_id
            try:
                released.append(self.release_reservation(rid, None, reason="drain"))
            except BallastError as exc:
                errors.append(DrainFailure("reservation", rid, exc.code, str(exc)))
        return tuple(released)

    async def _drain_leases(
        self, errors: list[DrainFailure]
    ) -> tuple[tuple[Lease, ...], tuple[str, ...]]:
        released: list[Lease] = []
        stopping: list[tuple[Lease, asyncio.Task[bool]]] = []
        for lease in self._store.list_leases():
            wid = lease.workload_id
            try:
                state = self._ledger.entry(wid).state
                if state is _S.RESERVED:
                    self._cancel_unlaunched(wid)
                    released.append(lease)
                    continue
                if state in (_S.STARTING, _S.RUNNING):
                    self.mark_stopping(wid, reason="drain")
                stopping.append((lease, self.stop_workload(wid, _S.STOPPED)))
            except BallastError as exc:
                errors.append(DrainFailure("lease", lease.lease_id, exc.code, str(exc), wid))
        results = await asyncio.gather(*(asyncio.shield(t) for _, t in stopping))
        stopped: list[str] = []
        for (lease, _), ok in zip(stopping, results, strict=True):
            wid = lease.workload_id
            if ok:
                released.append(lease)
                stopped.append(wid)
            else:
                why = self._unverified.get(wid, "release could not be verified")
                errors.append(DrainFailure("lease", lease.lease_id, "release_unverified", why, wid))
        return tuple(released), tuple(stopped)

    def _cancel_unlaunched(self, wid: str) -> None:
        """Formal ``Close`` of a RESERVED workload: nothing was launched, drop the charge."""
        now = self.now_ns()
        self._commit(
            "cancel reservation",
            lambda: self._store.finish_workload(wid, _S.STOPPED, now_ns=now),
            lambda: self._ledger.transition(wid, _S.STOPPED),
        )
        self._audit_workload(
            "workload.stopped", wid, previous=_S.RESERVED.value, launched=False, reason="drain"
        )

    # -- start ---------------------------------------------------------------------------

    async def _await_startup_gate(
        self, wid: str, lease_id: str, until: float | None = None
    ) -> None:
        """Formal ``Start``: wait for OneStartup and headroom >= floor on every pool.

        The reservation's lease is armed, so it is re-checked on every pass: an
        expired reservation is cancelled instead of launched. After a wait, or if a
        sweep failed since, a fresh one has to succeed before the start, or it fails.
        Whatever it waited for, a sweep too, makes the verdict of the thrash guard stale:
        the guard is then consulted again, last of all, and the start is one step with
        that verdict. Until ``until`` it waits for memory pressure on the host to pass. It
        has its memory already, so a turn that comes later than that is no reason to fail: it
        then starts if the guard says so at once. What the guard refused before gets nothing
        after ``until``.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.admission_timeout_s
        recheck_guard = False
        waited = False
        last_look = False
        refusal: ThrashDetected | None = None
        while True:
            self._require_open()
            self._require_unexpired(lease_id)
            if refusal is not None:
                self._require_in_time(until, refusal)
            elif self._too_late(until):
                until, last_look = None, True
            decision = self._ledger.startup_gate(wid)
            is_turn = self._queue.is_turn(wid)
            if decision.allowed and is_turn:
                if waited or self._last_sweep_error is not None:
                    await self._sweep_in_time(None if refusal is None else until, refusal)
                    waited = False
                    recheck_guard = self._guard is not None
                    continue
                if not recheck_guard:
                    self._begin_start(wid)
                    return
                try:
                    async with self._admitting(until, refusal, last_look=last_look):
                        self._require_unexpired(lease_id)
                        if (
                            self._last_sweep_error is None
                            and self._ledger.startup_gate(wid).allowed
                            and self._queue.is_turn(wid)
                        ):
                            self._begin_start(wid)
                            return
                        refusal = None
                except ThrashDetected as exc:
                    if until is None or _left(until) <= 0:
                        raise
                    refusal = await self._wait_for_calm(wid, until, exc, queued=False)
                    waited = True
                continue
            if loop.time() >= deadline:
                if decision.allowed:
                    raise self._queued_behind(wid)
                raise AdmissionTimeout(f"startup gate still closed: {GateClosed(decision)}")
            await self._wait_change(self.config.poll_interval_s)
            recheck_guard = self._guard is not None
            waited = True
            commit_short = decision.commit is not None and not decision.commit.ok
            if decision.blocking or commit_short:
                await self._sweep_in_time(None if refusal is None else until, refusal)

    def _begin_start(self, wid: str) -> None:
        now = self.now_ns()
        self._commit(
            "begin start",
            lambda: self._store.transition_workload(wid, _S.STARTING, now_ns=now),
            lambda: self._ledger.begin_start(wid),
        )
        probe = self._spec_of(wid)
        self._audit_workload(
            "workload.starting",
            wid,
            readiness=None if probe is None or probe.readiness is None else probe.readiness.target,
            headroom=self._headroom_by_pool(self._ledger.pools_of(wid)),
        )

    def _spec_of(self, wid: str) -> WorkloadSpec | None:
        """The configured spec of a workload (``None`` if its profile was removed)."""
        record = self._store.get_workload(wid)
        return None if record is None else self._specs.get(record.spec_name)

    async def _launch_phase(self, wid: str, spec: WorkloadSpec, lease: Lease) -> None:
        warning = self.startup_warning(spec)
        try:
            try:
                process = await asyncio.to_thread(self._driver.launch, wid, spec.launch)
            except Exception as exc:
                why = f"launch failed: {exc}"
                self._audit_workload("workload.start_failed", wid, reason=why)
                # An arbitrary launch error says nothing about surviving workers.
                if isinstance(exc, LaunchRejected) or await self._reclaim_scope(wid):
                    self._finalize(wid, _S.FAILED)
                elif self._inconsistent is None:
                    self._inconsistent = (
                        f"{wid}: launch failed and its scope could not be verified empty"
                    )
                raise StartFailed(f"{wid}: {why}") from exc
            try:
                self._commit(
                    "bind",
                    lambda: self._store.bind_lease(
                        lease.lease_id, owner=lease.owner, process=process
                    ),
                    lambda: None,
                )
            except BallastError as exc:
                why = f"could not record launched process: {exc}"
                self._audit_workload("workload.start_failed", wid, reason=why, pid=process.pid)
                await self._abort_unbound(wid, process)
                raise StartFailed(f"{wid}: {why}") from exc
            self._cut_off_late()
            if wid in self._cut_off:
                why = "a drain ended before the launch did"
                self._audit_workload("workload.start_failed", wid, reason=why, pid=process.pid)
                self.mark_stopping(wid, reason="drain")
                await self.stop_workload(wid, _S.FAILED)
                raise StartFailed(f"{wid}: {why}")
            await self._ready_phase(
                wid, lease.lease_id, process, spec.startup_timeout_s, warning=warning
            )
        finally:
            self._settled(wid)

    async def _ready_phase(
        self,
        wid: str,
        lease_id: str,
        process: ProcessIdentity,
        timeout_s: float,
        *,
        timed: bool = True,
        warning: str | None = None,
    ) -> None:
        """Formal ``FinishStart`` once ready; otherwise stop with verified release and raise.

        While probing, the workload is *readying*, not busy (see
        :meth:`is_busy`): a release, operator stop or drain moves it to
        STOPPING and the probe gives way to their stop. A lease that expires
        meanwhile stops it (STOPPED, :class:`LeaseExpired`). On daemon shutdown
        it is left STARTING, process untouched, for the next start to resume.
        ``timed``: its time to readiness is kept as a start of its profile.
        """
        self._readying.add(wid)
        self._inflight.discard(wid)
        self._notify()
        try:
            result = await self._probe_until_ready(wid, process, timeout_s, lease_id)
        finally:
            self._readying.discard(wid)
            self._probing.pop(wid, None)
        interrupt, why = result.interrupt, result.detail
        if result.ready:
            if not self._lease_expired(lease_id):
                self.mark_running(wid, timed=timed)
                return
            interrupt = "expired"
        if interrupt == "shutdown":
            raise ShuttingDown(
                f"{wid}: the daemon is shutting down; it stays starting and its readiness "
                "probe resumes on the next start"
            )
        if interrupt == "stopped":
            task = self._stops.get(wid)
            if task is not None:
                await asyncio.shield(task)
            raise StartFailed(f"{wid}: stopped before it became ready")
        if interrupt == "expired":
            why = "lease expired before the workload became ready"
        elif warning is not None:
            why = f"{why}. A likely cause: {warning}"
        self._audit_workload("workload.start_failed", wid, reason=why, pid=process.pid)
        self.mark_stopping(wid, reason="lease_expired" if interrupt else "start_failed")
        if interrupt:
            self._audit_lease_expired(lease_id, wid, "expired_while_starting")
        await self.stop_workload(wid, _S.STOPPED if interrupt else _S.FAILED)
        if interrupt:
            raise LeaseExpired(f"{wid}: {why}")
        raise StartFailed(f"{wid}: {why}")

    def _lease_expired(self, lease_id: str) -> bool:
        lease = self._store.get_lease(lease_id)
        return lease is not None and is_expired(lease, now_ns=self.now_ns())

    def _audit_lease_expired(self, lease_id: str, wid: str, reason: str) -> None:
        lease = self._store.get_lease(lease_id)
        audit(
            "lease.expire",
            lease_id=lease_id,
            workload_id=wid,
            owner=None if lease is None else lease.owner,
            reason=reason,
        )

    def _ready_interrupt(self, wid: str, lease_id: str | None) -> ReadyInterrupt | None:
        """Should probing stop now (checked on every wake-up, never waits)?"""
        if self._closing:
            return "shutdown"
        try:
            if self._ledger.entry(wid).state is not _S.STARTING:
                return "stopped"
        except UnknownWorkload:
            return "stopped"
        if lease_id is not None:
            lease = self._store.get_lease(lease_id)
            if lease is None:
                return "stopped"
            if is_expired(lease, now_ns=self.now_ns()):
                return "expired"
        return None

    def _until_expiry_s(self, lease_id: str | None) -> float:
        lease = None if lease_id is None else self._store.get_lease(lease_id)
        deadline = None if lease is None else expires_at_ns(lease)
        return math.inf if deadline is None else max(0.0, (deadline - self.now_ns()) / 1e9)

    async def _pause(self, wid: str, lease_id: str | None, seconds: float) -> ReadyInterrupt | None:
        """Wait ``seconds`` between attempts, waking early for an interrupt (any change)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + min(seconds, self._until_expiry_s(lease_id))
        while (interrupt := self._ready_interrupt(wid, lease_id)) is None:
            left = end - loop.time()
            if left <= 0:
                return None
            await self._wait_change(left)
        return interrupt

    def resume_start(self, wid: str) -> bool:
        """Recovery: keep probing a surviving STARTING workload, in the background.

        The workload stays STARTING (it owes what it does not use yet, and keeps
        the pool's startup slot)
        while its readiness probe runs for the rest of its
        ``startup_timeout_s`` (counted from when it entered STARTING, and at
        least ``recovery_ready_timeout_s``), then becomes RUNNING or is stopped
        with verified release, exactly like a fresh launch. If the store fails when the
        result is written, it probes again after :data:`RESUME_RETRY_S`: the owner still
        relies on the lease. Returns ``False`` if there is nothing to resume (no
        STARTING row, lease or process).
        """
        record = self._store.get_workload(wid)
        lease = self._store.get_lease_by_workload(wid)
        if record is None or record.state is not _S.STARTING or lease is None:
            return False
        process = lease.process
        if process is None or wid in self._inflight or wid in self._readying:
            return False
        spec = self._specs.get(record.spec_name)
        budget = spec.startup_timeout_s if spec is not None else 0.0
        elapsed = max(0, self.now_ns() - record.updated_at_ns) / 1e9
        timeout_s = max(budget - elapsed, self.config.recovery_ready_timeout_s)
        self._readying.add(wid)

        async def resume() -> None:
            interrupt: ReadyInterrupt | None = None
            try:
                while interrupt is None or interrupt == "expired":
                    try:
                        await self._ready_phase(
                            wid, lease.lease_id, process, timeout_s, timed=False
                        )
                        return
                    except StateStoreError as exc:
                        if self._closing or self._inconsistent is not None:
                            raise
                        log.warning("resuming %s failed, trying again: %s", wid, exc)
                    self._readying.add(wid)
                    await asyncio.sleep(RESUME_RETRY_S)
                    interrupt = self._ready_interrupt(wid, lease.lease_id)
            finally:
                self._readying.discard(wid)
                self._notify()

        task = asyncio.ensure_future(resume())
        self._launches.add(task)
        task.add_done_callback(self._launches.discard)
        task.add_done_callback(_retrieve)
        return True

    async def _reclaim_scope(self, wid: str) -> bool:
        """Poll the driver's scope reclaim until the scope is verifiably empty.

        Only briefly if an earlier attempt failed, so that a scope that stays occupied
        does not hold up every pass of the reaper."""
        if self._scopes is None:
            return False
        loop = asyncio.get_running_loop()
        again = wid in self._unverified
        deadline = loop.time() + (
            self.config.poll_interval_s if again else self.config.kill_timeout_s
        )
        while True:
            try:
                if await asyncio.to_thread(self._scopes.reclaim_scope, wid):
                    await self.sweep()
                    return not self._breached(wid)
            except (BallastError, OSError):
                pass
            if self._breached(wid):
                return False
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.config.poll_interval_s)

    def _note_ending(self, event: AuditEvent, record: WorkloadRecord, reason: AuditValue) -> None:
        """A stop that is retried ends as ``STOPPED``, so what began it is kept until then."""
        wid = record.workload_id
        why, failing = self._end_reasons.get(wid, (None if reason is None else str(reason), False))
        if event == "workload.start_failed":
            self._end_reasons[wid] = (why, failing)
        elif event == "workload.stopping":
            began = str(reason)
            if began == "operator_stop":
                self._causes.setdefault(wid, OPERATOR)
            lease = self._store.get_lease_by_workload(wid) if began in ENDED_BY_US else None
            if lease is not None:
                self._evictions.began(
                    wid,
                    record.spec_name,
                    lease.lease_id,
                    began,
                    self.now_ns(),
                    owner=lease.owner,
                    cause=self._causes.get(wid),
                )
            failing = began == "start_failed" or began.startswith("orphan_")
            self._end_reasons[wid] = (why, failing)
        elif event in ("workload.stopped", "workload.failed"):
            self._end_reasons.pop(wid, None)
            cause = self._causes.pop(wid, None)
            self._evictions.ended(wid, self.now_ns())
            outcome: Outcome = "stopped"
            if event == "workload.failed" or failing:
                outcome = "failed"
            elif why in ("evicted", "operator_stop", "idle_reclaimed"):
                outcome = "evicted"
            self._endings[record.spec_name] = Ending(wid, outcome, why, self.now_ns(), cause)

    def cooling(self, spec_name: str) -> Evicted | None:
        """The eviction because of which this profile may not evict others now."""
        return self._evictions.cooling(spec_name, self.now_ns())

    def _require_not_evicted(self, lease_id: str, owner: str) -> None:
        """Only the owner learns what became of the lease."""
        now = self.now_ns()
        if (evicted := self._evictions.of_lease(lease_id, now)) is not None:
            if evicted.owner != owner:
                raise LeaseOwnerMismatch(f"lease {lease_id} is not owned by {owner!r}")
            raise LeaseEvicted(evicted, now, self.cooling(evicted.spec_name))

    @property
    def endings(self) -> Mapping[str, Ending]:
        """The last :class:`Ending` of each profile that had one since the daemon started."""
        return dict(self._endings)

    def _scope_of(self, wid: str) -> str | None:
        lease = self._store.get_lease_by_workload(wid)
        if lease is not None and lease.process is not None:
            return lease.process.cgroup_path
        return None if self._scopes is None else self._scopes.scope_for(wid)

    def _record_breaches(self) -> None:
        """Store whose scope a process escaped from: the probe forgets it with the daemon.

        If the store fails, the probe still holds the scope, and the next sweep tries again.
        """
        breached = self._verifier.breached_scopes()
        if not breached:
            return
        for entry in self._ledger.entries():
            wid = entry.workload_id
            if entry.state not in LAUNCHED_STATES:
                continue
            try:
                scope = self._scope_of(wid)
                if scope not in breached or self._store.get_breach(wid) is not None:
                    continue
                self._store.record_breach(
                    ScopeBreach(workload_id=wid, boot_id=self._boot_id, scope=scope)
                )
            except StateStoreError as exc:
                log.error("the breach of %s could not be stored: %s", wid, exc)
                continue
            self._audit_workload("workload.breached", wid)

    def _breached(self, wid: str) -> bool:
        """Whether an empty or missing scope proves nothing about this workload."""
        self._record_breaches()
        return self._store.get_breach(wid) is not None

    async def check_release(self, process: ProcessIdentity) -> ReleaseCheck:
        """Look at the process and its scope, and store at once if that found a breach."""
        try:
            return await asyncio.to_thread(self._verifier.check, process)
        finally:
            self._record_breaches()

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

    def _readiness_attempt(
        self, wid: str, process: ProcessIdentity, deadline: float
    ) -> tuple[Callable[[], ProbeOutcome], float] | None:
        """``(one blocking attempt, pause between attempts)``, or ``None`` for liveness only.

        The workload's configured ``readiness`` probe wins; otherwise the
        orchestrator-wide :data:`ReadinessCheck` (tests, embedding), if any.
        """
        spec = self._spec_of(wid)
        probe = None if spec is None else spec.readiness
        if probe is not None:
            loop = asyncio.get_running_loop()

            def attempt() -> ProbeOutcome:
                remaining = max(0.05, deadline - loop.time())
                outcome = run_probe(probe, min(probe.timeout_s, remaining))
                return ProbeOutcome(
                    outcome.ready, f"readiness probe {probe.target}: {outcome.detail}"
                )

            return attempt, probe.interval_s
        check = self._readiness
        if check is None:
            return None

        def legacy() -> ProbeOutcome:
            ready = check(wid, process)
            return ProbeOutcome(ready, "ready" if ready else "readiness check never passed")

        return legacy, self.config.poll_interval_s

    async def check_ready(
        self, wid: str, process: ProcessIdentity, timeout_s: float
    ) -> tuple[bool, str]:
        """Poll liveness and the readiness probe until ready, dead or timed out.

        Every awaited check is bounded by the remaining time and a success that
        lands after the deadline is rejected. (A check still running in its
        worker thread cannot be interrupted; probes and drivers bound their own
        I/O.) While probing, the last result is visible in :meth:`status`.
        """
        try:
            result = await self._probe_until_ready(wid, process, timeout_s, None)
        finally:
            self._probing.pop(wid, None)
        return result.ready, result.detail

    async def _probe_until_ready(
        self, wid: str, process: ProcessIdentity, timeout_s: float, lease_id: str | None
    ) -> _ReadyResult:
        """Probe until ready, dead, timed out or interrupted (:data:`ReadyInterrupt`).

        Pauses wake on every orchestrator change, so shutdown, a stop by
        someone else or lease expiry end probing within one attempt.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        readiness = self._readiness_attempt(wid, process, deadline)
        detail = "readiness check never passed"
        while True:
            # Interrupts are honoured between attempts (in _pause), never before the
            # first: a workload without a probe is ready as soon as it is alive.
            step = await self._check_once(process, readiness, deadline, detail, timeout_s)
            if isinstance(step, _ReadyResult):
                if step.ready:
                    return step
                where = await self._kept_output(wid, process)
                late = self._ready_interrupt(wid, lease_id)
                return _ReadyResult(False, step.detail + where, late)
            detail, wait = step
            if self._probing.get(wid) != detail:
                log.debug("readiness %s: %s", wid, detail)
            self._probing[wid] = detail
            if (interrupt := await self._pause(wid, lease_id, wait)) is not None:
                return _ReadyResult(False, detail, interrupt)

    async def _kept_output(self, wid: str, process: ProcessIdentity) -> str:
        """Best effort: its output goes to a private file only, as it can hold secrets."""
        record = self._store.get_workload(wid)
        if self._output is None or self.keep_output is None or record is None:
            return ""
        try:
            text = await asyncio.to_thread(self._output.output, process)
            if not text:
                return ""
            return f". Its last output is in {self.keep_output(record.spec_name, text)}"
        except (BallastError, OSError) as exc:
            log.warning("keeping the output of %s failed: %s", wid, exc)
            return ""

    async def _check_once(  # noqa: PLR0911 - one return per outcome
        self,
        process: ProcessIdentity,
        readiness: tuple[Callable[[], ProbeOutcome], float] | None,
        deadline: float,
        detail: str,
        timeout_s: float,
    ) -> _ReadyResult | tuple[str, float]:
        """One liveness + readiness check: a final result, or ``(detail, pause)`` to retry."""
        loop = asyncio.get_running_loop()

        def timed_out(why: str) -> _ReadyResult:
            return _ReadyResult(False, f"not ready within {timeout_s:g}s ({why})")

        def left() -> float:
            return max(0.0, deadline - loop.time())

        if loop.time() >= deadline:
            return timed_out(detail)
        try:
            alive = await asyncio.wait_for(
                asyncio.to_thread(self._driver.is_alive, process), left()
            )
        except TimeoutError:
            return timed_out(f"{detail}, liveness check did not return")
        except (BallastError, OSError) as exc:
            return f"liveness check failed: {exc}", min(self.config.poll_interval_s, left())
        if not alive:
            return _ReadyResult(
                False, f"process exited before becoming ready. Last check before that: {detail}"
            )
        if readiness is None:
            return _ReadyResult(True, "alive") if loop.time() <= deadline else timed_out(detail)
        attempt, pause = readiness
        try:
            outcome = await asyncio.wait_for(asyncio.to_thread(attempt), left())
            ready, detail = outcome.ready, outcome.detail
        except TimeoutError:
            return timed_out(f"{detail}, readiness check did not return")
        except Exception as exc:  # noqa: BLE001 - a crashing probe means "not ready"
            ready = False
            detail = f"readiness check raised {type(exc).__name__}: {exc}"
        if loop.time() > deadline:
            return timed_out("readiness passed too late" if ready else detail)
        if ready:
            return _ReadyResult(True, detail)
        return detail, min(pause, left())

    def mark_running(self, wid: str, *, timed: bool = True) -> None:
        """Formal ``FinishStart``. The time a readiness probe took to pass is kept for the
        profile, unless ``timed`` is off: after a restart of the daemon it is not known."""
        now = self.now_ns()
        record = self._store.get_workload(wid)
        since = record.updated_at_ns if record is not None else now  # entered STARTING
        spec = None if record is None else self._specs.get(record.spec_name)
        probed = self._readiness is not None or (spec is not None and spec.readiness is not None)

        def store_ops() -> None:
            self._store.transition_workload(wid, _S.RUNNING, now_ns=now)
            if timed and probed and record is not None:
                self._store.add_start_time(record.spec_name, max(0, now - since))

        self._commit("running", store_ops, lambda: self._ledger.transition(wid, _S.RUNNING))
        lease = self._store.get_lease_by_workload(wid)
        self._audit_workload(
            "workload.ready",
            wid,
            lease_id=None if lease is None else lease.lease_id,
            pid=None if lease is None or lease.process is None else lease.process.pid,
            elapsed_s=max(0, now - since) / 1e9,
            readiness="alive" if spec is None or spec.readiness is None else spec.readiness.target,
        )

    def mark_stopping(self, wid: str, *, reason: str = "stop") -> None:
        """STARTING/RUNNING -> STOPPING; the charge stays until release is verified.

        A start without a process on record is left as it is: it has nothing to signal."""
        previous = self._ledger.entry(wid).state
        if previous is _S.STOPPING or self._unbound_start(wid):
            return
        now = self.now_ns()
        self._commit(
            "stopping",
            lambda: self._store.transition_workload(wid, _S.STOPPING, now_ns=now),
            lambda: self._ledger.transition(wid, _S.STOPPING),
        )
        self._audit_workload("workload.stopping", wid, previous=previous.value, reason=reason)

    # -- stop / release --------------------------------------------------------------------

    def stop_workload(self, wid: str, final: WorkloadState) -> asyncio.Task[bool]:
        """Stop a STOPPING workload and verify its release; one shared task per workload.

        The task resolves to ``True`` once the release was verified and credited,
        ``False`` if it could not be verified (the workload then stays STOPPING
        and keeps its charge; the reaper retries). A start without a process on
        record has its scope reclaimed instead, and always ends FAILED.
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
        if self._unbound_start(wid):
            return await self._settle_unbound(wid)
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
            check = await self.check_release(process)
            if check.verified and self._breached(wid):
                self._unverified[wid] = _BREACHED
                return False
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
                    check = await self.check_release(process)
                    self._unverified[wid] = (
                        _BREACHED if self._breached(wid) else f"release not verified: {check}"
                    )
                    return False
        self._finalize(wid, final)
        self._unverified.pop(wid, None)
        await self._release_driver_resources(process)
        return True

    async def _settle_unbound(self, wid: str) -> bool:
        """End a start without a process on record, once its scope is proven empty."""
        if not await self._reclaim_scope(wid):
            self._unverified[wid] = (
                _BREACHED
                if self._breached(wid)
                else "release not verified: the scope of a launch without a recorded process "
                "could not be proven empty"
            )
            return False
        self._finalize(wid, _S.FAILED)
        self._unverified.pop(wid, None)
        return True

    async def _await_release(self, wid: str, process: ProcessIdentity, timeout_s: float) -> bool:
        """Driver + cgroup say drained *and* a fresh sweep attributes zero usage. Never true
        of a workload whose scope was breached."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            check = await self.check_release(process)
            if check.verified and not self._breached(wid):
                await self.sweep(verifying=(wid, process))
                usage = self._ledger.entry(wid).usage
                if not any(usage.values()) and not self._unattributed.get(wid):
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.config.poll_interval_s)

    def _finalize(self, wid: str, final: WorkloadState) -> None:
        """Formal ``Verify``: credit the release and drop the lease, atomically."""
        if self._breached(wid):
            raise LedgerError(f"{wid}: {_BREACHED}")
        now = self.now_ns()
        previous = self._ledger.entry(wid).state
        pools = self._ledger.pools_of(wid)
        self._commit(
            "release",
            lambda: self._store.finish_workload(wid, final, now_ns=now),
            lambda: self._ledger.verify_release(wid, final, now),
        )
        self._audit_workload(
            "workload.stopped" if final is _S.STOPPED else "workload.failed",
            wid,
            previous=previous.value,
            launched=True,
            release="verified",
            headroom=self._headroom_by_pool(pools),
        )

    async def release(self, lease_id: str, owner: str, *, wait: bool = True) -> WorkloadRecord:
        """Owner releases a lease. Never gated by the thrash guard.

        A start without a process on record has already failed: nothing is committed or
        audited before its scope is proven empty, and then it ends FAILED. If that cannot
        be proven, nothing was released (:class:`WorkloadBusy`) and the reaper retries."""
        self._require_consistent()
        lease = self._store.get_lease(lease_id)
        if lease is None:
            self._require_not_evicted(lease_id, owner)
            raise UnknownLease(lease_id)
        check_release(lease, owner=owner)
        wid = lease.workload_id
        if wid in self._inflight:
            raise WorkloadBusy(f"{wid} is being admitted or started; retry shortly")
        entry = self._ledger.entry(wid)
        now = self.now_ns()

        def audit_release() -> None:  # only once the release was committed
            audit(
                "lease.release",
                lease_id=lease_id,
                workload_id=wid,
                owner=owner,
                state=entry.state.value,
                wait=wait,
            )

        if entry.state is _S.RESERVED:
            cancelled = self._commit(
                "cancel reservation",
                lambda: self._store.request_release(
                    lease_id, owner=owner, workload_id=wid, now_ns=now
                ),
                lambda: self._ledger.transition(wid, _S.STOPPED),
            )
            audit_release()
            self._audit_workload(
                "workload.stopped",
                wid,
                previous=_S.RESERVED.value,
                launched=False,
                reason="lease_released",
            )
            return cancelled
        unbound = self._unbound_start(wid)
        if entry.state is not _S.STOPPING and not unbound:
            self._commit(
                "release",
                lambda: self._store.request_release(
                    lease_id, owner=owner, workload_id=wid, now_ns=now
                ),
                lambda: self._ledger.transition(wid, _S.STOPPING),
            )
            audit_release()
            self._audit_workload(
                "workload.stopping", wid, previous=entry.state.value, reason="lease_released"
            )
        begins = unbound and wid not in self._stops
        task = self.stop_workload(wid, _S.STOPPED)
        if begins:
            task.add_done_callback(lambda done: audit_release() if _succeeded(done) else None)
        if wait and not await asyncio.shield(task) and unbound:
            why = self._unverified.get(wid, "release could not be verified")
            raise WorkloadBusy(f"{wid}: its start failed and still holds its charge: {why}")
        record = self._store.get_workload(wid)
        assert record is not None  # noqa: S101 - workloads are never deleted
        return record

    def renew(self, lease_id: str, owner: str) -> Lease:
        """Owner-checked renewal (resets the idle timer). Refused as soon as an eviction begins."""
        self._require_consistent()
        self._require_not_evicted(lease_id, owner)
        with self._critical():
            now = self.now_ns()
            lease = self._store.renew_lease(
                lease_id, owner=owner, now_ns=now, boot_id=self._boot_id
            )
        deadline = expires_at_ns(lease)
        audit(
            "lease.renew",
            lease_id=lease_id,
            workload_id=lease.workload_id,
            owner=owner,
            expires_in_s=None if deadline is None else (deadline - now) / 1e9,
        )
        return lease

    def begin_reap(
        self, wid: str, final: WorkloadState, *, reason: str = "operator_stop"
    ) -> asyncio.Task[bool] | None:
        """Move a RUNNING (or readiness-probing STARTING) workload to STOPPING and stop it.

        Also retries the stop of a STOPPING one, and ends an abandoned start
        (:meth:`start_abandoned`). ``None`` if it is busy or in another state
        (nothing changed)."""
        if self.is_busy(wid):
            return None
        try:
            state = self._ledger.entry(wid).state
        except UnknownWorkload:
            return None
        if state is _S.RUNNING or wid in self._readying or self.start_abandoned(wid):
            self.mark_stopping(wid, reason=reason)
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
        """Wait for every in-progress launch, stop, reservation admission and drain to settle.

        Uses :func:`asyncio.wait`, so cancelling the drain (e.g. a shutdown
        timeout) never cancels the launches or stops themselves. Reservation
        admissions and ``drain_all`` calls are waited for too, so the runtime
        never closes the store underneath them.
        """
        while self._stops or self._launches or self._inflight or self._reserving or self._draining:
            if self._stops or self._launches:
                await asyncio.wait({*self._stops.values(), *self._launches})
            else:
                await self._wait_change(self.config.poll_interval_s)
