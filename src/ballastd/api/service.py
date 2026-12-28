"""Service layer shared by the HTTP routes and the in-process MCP backend.

Every method runs on the daemon's event loop (the SQLite connection is bound
to that thread) and returns a strict response model. Domain failures surface
as :class:`~ballastd.errors.BallastError` subclasses; the HTTP layer maps them
to status codes and MCP to tool errors.
"""

from __future__ import annotations

import asyncio
import platform
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from ballastd import __version__, hostos
from ballastd.advancedsettings import SETTINGS as ADVANCED_SETTINGS
from ballastd.advancedsettings import AdvancedSettingsChange
from ballastd.api.activity import ActivityMonitor
from ballastd.api.auth import Scope
from ballastd.api.bench import Benchmarks, kept_result
from ballastd.api.runtime import Components, DaemonRuntime
from ballastd.api.schemas import (
    AboutResponse,
    AcquireResponse,
    ActivityResponse,
    AdvancedSettingsResponse,
    AdvancedSettingView,
    AdviceView,
    AutoSettingsResponse,
    AutoSettingView,
    CheckView,
    CommitPlanView,
    CommitView,
    DrainedLeaseView,
    DrainErrorView,
    DrainResponse,
    EndingView,
    EvictedForView,
    GuardSignalView,
    HeadroomRequest,
    HeadroomResponse,
    KeptView,
    LeaseView,
    LinkListenerView,
    MemorySampleView,
    MemorySplitView,
    OptimiseApplyResponse,
    OptimisePlanResponse,
    OwnershipResponse,
    PlanResponse,
    PoolHeadroomView,
    PoolPlanView,
    PressureGuardView,
    ProfileView,
    ProgramView,
    PsiView,
    QueuedView,
    QueueView,
    RateSampleView,
    ReadyResponse,
    ReclaimView,
    RecoveryActionView,
    ReservationAttributeBody,
    ReservationCoverage,
    ReservationView,
    ReserveRequest,
    ReserveResponse,
    ReusableInstance,
    ShareView,
    StatusResponse,
    SwapView,
    TuneApplyRequest,
    TuneApplyResponse,
    TunePlanRequest,
    UseView,
    WorkloadDetail,
    WorkloadEventView,
    WorkloadSummary,
)
from ballastd.autosettings import SETTINGS, AutoSettingsChange, Number, Setting, Value
from ballastd.bench.result import BenchResult
from ballastd.bench.tune import TunePlan, configured_pools, propose
from ballastd.buildinfo import build_commit
from ballastd.errors import (
    BallastError,
    OwnerIdentityRequired,
    ProbeError,
    TuningChanged,
    UnknownReservation,
    UnknownWorkload,
)
from ballastd.headroom import (
    GuardReading,
    GuardState,
    HeadroomSnapshot,
    LimitingFactor,
    Room,
    recommend,
)
from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.lease import Lease, TimerChoice, expires_at_ns, is_expired
from ballastd.ledger import ReservationEntry
from ballastd.lifecycle import CHARGED_STATES, TERMINAL_STATES, WorkloadState
from ballastd.masking import homeless, masked
from ballastd.metrics import kv_cache_reservation, vllm_max_requests
from ballastd.orchestrator import EvictionPlan, RecentlyEvicted, UnknownSpec, WorkloadBusy
from ballastd.orchestrator.advice import (
    AdvisedPool,
    AdvisedWorkload,
    SeenCache,
    advise,
    pool_level,
    worst_level,
)
from ballastd.orchestrator.bounded import Bounded
from ballastd.orchestrator.evictions import Cause
from ballastd.orchestrator.host_guard import HostGuard, HostVerdict
from ballastd.orchestrator.optimise import Kept, metrics_sources
from ballastd.orchestrator.psi_guard import ThrashVerdict
from ballastd.ownership import OwnershipChange, OwnershipSettings
from ballastd.probes.activity import read_host_counters
from ballastd.probes.protocol import HostSignal, SystemPressureProbe
from ballastd.queuepolicy import DEFAULT_POLICY
from ballastd.reservation import CgroupTarget, PidTarget, Reservation
from ballastd.store import DB_FILENAME, WorkloadRecord
from ballastd.topology import DomainKind, PoolKind
from ballastd.usage import Idle, InUse, Unknown

__all__ = ["BallastService"]

_NS = 1_000_000_000
_MAPPED_WORTH_KEEPING = 2**30
"""A workload with more file pages mapped than this may need them in memory, such as a model
that runs from its file. They are not in its usage, so that justifies no smaller size."""

Access = Literal["open", "read", "control"]


def _host_os() -> str:
    return f"{platform.system()} {platform.release()} ({platform.machine()})"


def plan_view(name: str, plan: EvictionPlan) -> PlanResponse:
    note = plan.priority_note()
    return PlanResponse(
        workload=name,
        feasible=plan.feasible,
        needs_eviction=plan.needs_eviction,
        victims=plan.victims,
        reasons=plan.reasons if note is None else (*plan.reasons, note),
        pools=tuple(
            PoolPlanView(
                pool=p.pool_id,
                required_bytes=p.required,
                headroom_bytes=p.headroom,
                recovered_bytes=p.recovered,
                projected_bytes=p.projected,
                satisfied=p.satisfied,
            )
            for p in plan.pools
        ),
        summary=plan.describe(),
        commit=None
        if plan.commit is None
        else CommitPlanView(
            required_bytes=plan.commit.required,
            headroom_bytes=plan.commit.headroom,
            recovered_bytes=plan.commit.recovered,
            projected_bytes=plan.commit.projected,
            satisfied=plan.commit.satisfied,
        ),
    )


def _shown(value: Value) -> Value:
    """A folder in the home of this user starts with ``~``, which the setting takes as well. Any
    other path stays, as the shown value has to lead to the same folder."""
    if not isinstance(value, str) or not value or value.startswith("~"):
        return value
    try:
        inside = Path(value).relative_to(Path.home())
    except (ValueError, RuntimeError):
        return value
    return str("~" / inside) if inside.parts else "~/"


def _limits(each: Setting) -> tuple[Value | None, Value | None]:
    if each.unit == "switch":
        return False, True
    return (None, None) if each.unit in ("folder", "choice") else (each.low, each.high)


def _evicted_for(cause: Cause | None) -> EvictedForView | None:
    if cause is None:
        return None
    return EvictedForView(kind=cause.kind, id=cause.id, spec_name=cause.spec_name)


def _kept(found: Iterable[Kept]) -> tuple[KeptView, ...]:
    return tuple(KeptView(workload_id=k.workload_id, reason=k.reason, code=k.code) for k in found)


_SIGNAL_FACTORS: tuple[tuple[HostSignal, LimitingFactor], ...] = (
    ("level", LimitingFactor.MEMORY_PRESSURE),
    ("segments", LimitingFactor.MEMORY_PRESSURE),
    ("swap", LimitingFactor.SWAP),
    ("swapfiles", LimitingFactor.SWAP),
    ("swapouts", LimitingFactor.SWAP),
    ("disk", LimitingFactor.SWAP),
    ("processes", LimitingFactor.GUARD_ACTIVE),
)
"""What each signal of the macOS guard stands for in ``GET /headroom``, the first one first."""


def _of_host_guard(verdict: HostVerdict) -> GuardReading:
    if not verdict.refusing:
        return GuardReading()
    refusing = {s.name for s in verdict.signals if s.state == "refusing"}
    factor = next((factor for name, factor in _SIGNAL_FACTORS if name in refusing), None)
    said = "; ".join(
        s.detail or s.label if s.state == "refusing" else f"{s.label}: cannot be read"
        for s in verdict.signals
        if s.refuses
    )
    if factor is None:
        return GuardReading(GuardState.UNREADABLE, detail=said)
    pressure = verdict.pressure
    critical = "level" in refusing and pressure is not None and pressure.level == "critical"
    return GuardReading(GuardState.REFUSING, factor, critical, said)


def _of_thrash_guard(verdict: ThrashVerdict) -> GuardReading:
    if not verdict.thrashing:
        return GuardReading()
    if not verdict.signals:
        said = "the pressure or refault figures of the system cannot be read"
        return GuardReading(GuardState.UNREADABLE, detail=said)
    critical = any(s.metric.startswith("psi.full") for s in verdict.signals)
    factor = LimitingFactor.MEMORY_PRESSURE
    said = replace(verdict, errors=()).reason
    return GuardReading(GuardState.REFUSING, factor, critical, said)


def _of_system(components: Components) -> GuardReading:
    """The pressure level of the system, where there is no guard."""
    if components.pressure is None:
        return GuardReading()
    try:
        level = components.pressure.read_system_pressure().level
    except ProbeError:
        said = "the system does not say how short of memory it is"
        return GuardReading(GuardState.UNREADABLE, detail=said)
    if level not in ("warning", "critical"):
        return GuardReading()
    said = f"the system reports memory pressure ({level})"
    factor = LimitingFactor.MEMORY_PRESSURE
    return GuardReading(GuardState.REFUSING, factor, level == "critical", said)


def _read_guard(components: Components | None) -> GuardReading:
    """What the admission guard would say now, or without one the system itself. Blocks, and
    leaves no trace in the guard."""
    if components is None:
        return GuardReading(GuardState.UNREADABLE, detail="the daemon has not started")
    guard = components.guard
    if isinstance(guard, HostGuard):
        return _of_host_guard(guard.check(details=False, peek=True))
    if guard is not None:
        return _of_thrash_guard(guard.check(peek=True))
    return _of_system(components)


class BallastService:
    def __init__(self, runtime: DaemonRuntime) -> None:
        self.runtime = runtime
        self._commit = build_commit()
        self._doctor_calls = Bounded("the doctor", runtime.config.advanced.probe_timeout_s)
        self.benchmarks = Benchmarks()
        runtime.on_shutdown.append(self.benchmarks.close)
        runtime.on_shutdown.append(self._doctor_calls.close)
        made_up = runtime.settings.driver == "fake"
        self._activity = ActivityMonitor(
            read_host=None if made_up else read_host_counters,
            read_source=runtime.settings.read_metrics,
        )

    # -- helpers ---------------------------------------------------------------------

    def _lease_view(self, lease: Lease, record: WorkloadRecord | None = None) -> LeaseView:
        """``record``: the row of its workload, if the caller has just read it."""
        orch = self.runtime.orchestrator
        record = orch.store.get_workload(lease.workload_id) if record is None else record
        state = record.state if record is not None else WorkloadState.FAILED
        deadline = expires_at_ns(lease)
        return LeaseView(
            lease_id=lease.lease_id,
            workload_id=lease.workload_id,
            owner=lease.owner,
            state=state,
            armed_at_ns=lease.armed_at_ns,
            expires_at_ns=deadline,
            expires_in_s=None if deadline is None else (deadline - orch.now_ns()) / _NS,
            ttl_s=lease.ttl_s,
            idle_ttl_s=lease.idle_ttl_s,
            pid=None if lease.process is None else lease.process.pid,
        )

    def _reservation_view(self, reservation: Reservation) -> ReservationView:
        orch = self.runtime.orchestrator
        now = orch.now_ns()
        target = reservation.target
        entry: ReservationEntry | None
        try:
            entry = orch.ledger.reservation(reservation.reservation_id)
        except UnknownReservation:  # just released
            entry = None
        return ReservationView(
            reservation_id=reservation.reservation_id,
            pool=reservation.pool_id,
            bytes=reservation.bytes,
            owner=reservation.owner,
            label=reservation.label,
            ttl_s=reservation.ttl_s,
            created_at_ns=reservation.created_at_ns,
            renewed_at_ns=reservation.renewed_at_ns,
            expires_at_ns=reservation.expires_at_ns,
            expires_in_s=(reservation.expires_at_ns - now) / _NS,
            attribution=reservation.attribution,
            cgroup=target.cgroup_path if isinstance(target, CgroupTarget) else None,
            pid=target.pid if isinstance(target, PidTarget) else None,
            usage_bytes=None if entry is None else entry.usage,
            debt_bytes=None if entry is None else entry.debt,
            attribution_problem=orch.attribution_problem(reservation),
            identity=reservation.identity,
            identified=reservation.identity is not None and reservation.identity.identified,
        )

    def _coverage(self, held: Sequence[ReservationView]) -> ReservationCoverage:
        counts = self.runtime.orchestrator.reservation_counts
        return ReservationCoverage(
            active=len(held),
            identified=sum(each.identified for each in held),
            attributed=sum(each.attribution != "unattributed" for each in held),
            measured=sum(each.usage_bytes is not None for each in held),
            created_since_start=counts.created,
            identified_since_start=counts.identified,
            attributed_since_start=counts.attributed,
        )

    def _users(self) -> Mapping[str, tuple[str, ...]]:
        """For each profile, the active workloads that use it (``depends_on``)."""
        orch = self.runtime.orchestrator
        specs = {name: spec for name, spec in orch.specs.items() if spec.depends_on}
        found: dict[str, list[str]] = {}
        for entry in orch.ledger.entries() if specs else ():
            record = orch.store.get_workload(entry.workload_id)
            if record is None or record.state not in CHARGED_STATES:
                continue
            for name in specs[record.spec_name].depends_on if record.spec_name in specs else ():
                found.setdefault(name, []).append(record.workload_id)
        return {name: tuple(sorted(users)) for name, users in found.items()}

    def _typical_start_s(self, spec_name: str) -> float | None:
        times = self.runtime.orchestrator.store.start_times(spec_name)
        return statistics.median(times) / _NS if times else None

    def _memory(self, record: WorkloadRecord) -> MemorySplitView | None:
        if record.state not in CHARGED_STATES:
            return None
        orch = self.runtime.orchestrator
        split = orch.memory_split(record.workload_id)
        spec = orch.specs.get(record.spec_name)
        view = MemorySplitView(
            gpu_bytes=None if split is None else split.gpu_bytes,
            host_bytes=None if split is None else split.host_bytes,
            swapped_bytes=None if split is None else split.swapped_bytes,
            kv_cache_bytes=None if spec is None else kv_cache_reservation(spec.launch.argv),
        )
        return None if view == MemorySplitView() else view

    def _pools(self) -> tuple[AdvisedPool, ...]:
        """Every pool with how full it is, for people."""
        orch = self.runtime.orchestrator
        st = orch.status()
        complete = orch.measurement_problem is None
        found = []
        for pool in orch.ledger.topology.pools:
            headroom = st.headroom[pool.id]
            graphics = pool.kind is PoolKind.VRAM
            level = pool_level(
                headroom, starting=bool(st.starting[pool.id]), complete=graphics or complete
            )
            found.append(AdvisedPool(headroom, level, graphics, orch.file_cache.get(pool.id)))
        return tuple(found)

    def _advised(self) -> tuple[AdvisedWorkload, ...]:
        """What the advice needs to know of each launched workload.

        On macOS a workload's figure is its largest process alone, so it justifies no cut.
        """
        orch = self.runtime.orchestrator
        topology = orch.ledger.topology
        now = orch.now_ns()
        devices = {d.id for d in topology.domains if d.kind in (DomainKind.DEVICE, DomainKind.GTT)}
        partial = hostos.is_macos() and self.runtime.settings.driver == "process"
        found = []
        for entry in orch.ledger.entries():
            record = orch.store.get_workload(entry.workload_id)
            if record is None or entry.state not in (WorkloadState.STARTING, WorkloadState.RUNNING):
                continue
            seen = orch.history.of(entry.workload_id)
            split = orch.memory_split(entry.workload_id)
            gpu_seen = split is not None and bool(split.gpu_bytes)
            mapped = 0 if split is None else split.mapped_file_bytes
            running = entry.state is WorkloadState.RUNNING
            since = seen.memory[0].at_ns if seen.memory else now
            debt: dict[str, int] = {}
            for domain in entry.charges:
                pool = topology.pool_of(domain)
                debt[pool] = debt.get(pool, 0) + entry.debt(domain)
            found.append(
                AdvisedWorkload(
                    workload_id=entry.workload_id,
                    spec_name=record.spec_name,
                    charges=topology.aggregate_by_pool(entry.charges),
                    running=running,
                    starting=not running,
                    debt=debt,
                    peak=seen.pool_peak,
                    observed_s=max(0, now - max(since, record.updated_at_ns)) / _NS,
                    fully_measured=not partial
                    and mapped < _MAPPED_WORTH_KEEPING
                    and orch.measurement_problem is None
                    and (gpu_seen or not devices & set(entry.charges)),
                    typical_start_s=self._typical_start_s(record.spec_name),
                    cache=self._seen_cache(record),
                )
            )
        return tuple(found)

    def _seen_cache(self, record: WorkloadRecord) -> SeenCache | None:
        """``None`` also if the workload was started with another launch configuration than its
        profile has now: advice from the one would be wrong for the other."""
        orch = self.runtime.orchestrator
        try:
            launch = orch.spec(record.spec_name).launch
        except UnknownSpec:
            return None
        if record.launch is None or record.launch != LaunchFingerprint.of(launch):
            return None
        argv = launch.argv
        use = orch.store.cache_use(record.spec_name, record.launch)
        block = self.runtime.optimiser.cache.block_bytes.get(record.workload_id)
        if use is None or block is None or kv_cache_reservation(argv) != use.reserved_bytes:
            return None
        return SeenCache(
            use.reserved_bytes,
            use.conversation_bytes,
            use.peak_bytes,
            use.watched_ns / _NS,
            use.busy_readings,
            block * vllm_max_requests(argv),
            vllm_max_requests(argv),
        )

    def _summary(
        self, record: WorkloadRecord, users: Mapping[str, tuple[str, ...]] | None = None
    ) -> WorkloadSummary:
        users = self._users() if users is None else users
        orch = self.runtime.orchestrator
        usage: dict[str, int] = {}
        outstanding = None
        if record.state in CHARGED_STATES:
            try:
                entry = orch.ledger.entry(record.workload_id)
                usage = orch.usage_with_swap(record.workload_id, entry.usage)
                outstanding = sum(entry.debt(domain) for domain in entry.charges)
            except UnknownWorkload:
                usage = {}
        lease = orch.store.get_lease_by_workload(record.workload_id)
        starting = record.state is WorkloadState.STARTING
        return WorkloadSummary(
            outstanding_bytes=outstanding,
            pool_peak_bytes=orch.history.of(record.workload_id).pool_peak,
            workload_id=record.workload_id,
            spec_name=record.spec_name,
            owner=record.owner,
            state=record.state,
            charges=record.charges,
            usage=usage,
            lease_id=None if lease is None else lease.lease_id,
            readiness=orch.readiness_detail(record.workload_id)
            if record.state is WorkloadState.STARTING
            else None,
            dependants=users.get(record.spec_name, ()) if record.state in CHARGED_STATES else (),
            use=self._use_view(record),
            starting_for_s=max(0, orch.now_ns() - record.updated_at_ns) / _NS if starting else None,
            typical_start_s=self._typical_start_s(record.spec_name),
            memory=self._memory(record),
        )

    @staticmethod
    def _host_psi(verdict: HostVerdict) -> PsiView:
        """The verdict of the macOS guard, in the fields that every client knows."""
        found = verdict.pressure
        return PsiView(
            enabled=verdict.enforced,
            thrashing=verdict.refusing if verdict.enforced else None,
            reason=verdict.reason if verdict.refusing else None,
            level=None if found is None else found.level,
            available_percent=None if found is None else found.available_percent,
            errors=tuple(s.detail or s.label for s in verdict.signals if s.state == "error"),
        )

    @staticmethod
    def _guard_view(verdict: HostVerdict) -> PressureGuardView:
        return PressureGuardView(
            enforced=verdict.enforced,
            refusing=verdict.refusing,
            reason=verdict.reason if verdict.refusing else None,
            signals=tuple(
                GuardSignalView(
                    name=s.name,
                    label=s.label,
                    unit=s.unit,
                    state=s.state,
                    value=None if s.value is None else float(s.value),
                    limit=None if s.limit is None else float(s.limit),
                    detail=s.detail,
                )
                for s in verdict.signals
            ),
            heavy_programs=tuple(
                ProgramView(name=p.name, rss_bytes=p.rss_bytes, processes=p.processes)
                for p in verdict.programs
            ),
        )

    def _link_listener(self) -> LinkListenerView | None:
        found = self.runtime.listener() if self.runtime.listener else None
        if found is None or found.state in ("off", "open"):
            return None
        return LinkListenerView(
            state=found.state,
            reason=found.reason,
            errno=found.errno,
            errno_name=found.errno_name,
            tries=found.tries,
        )

    async def _psi(self) -> PsiView:
        components = self.runtime.components
        guard = components.guard if components else None
        if guard is None:
            return await self._system_pressure(components.pressure if components else None)
        if isinstance(guard, HostGuard):
            return self._host_psi(await asyncio.to_thread(guard.check, details=False, peek=True))
        verdict = await asyncio.to_thread(guard.check, peek=True)
        pressure = verdict.pressure
        return PsiView(
            enabled=True,
            thrashing=verdict.thrashing,
            reason=verdict.reason if verdict.thrashing else None,
            some_avg10=None if pressure is None else pressure.some.avg10,
            full_avg10=None if pressure is None else pressure.full.avg10,
            some_limit=guard.thresholds.some_avg10,
            full_limit=guard.thresholds.full_avg10,
            errors=verdict.errors,
        )

    @staticmethod
    async def _system_pressure(probe: SystemPressureProbe | None) -> PsiView:
        """Without a guard: what the system itself says, which stops nothing."""
        if probe is None:
            return PsiView(enabled=False)
        try:
            found = await asyncio.to_thread(probe.read_system_pressure)
        except ProbeError as exc:
            return PsiView(enabled=False, errors=(f"pressure: {exc}",))
        return PsiView(enabled=False, level=found.level, available_percent=found.available_percent)

    def _swap(self, pool_id: str) -> SwapView | None:
        orch = self.runtime.orchestrator
        found = orch.swap
        pools = orch.ledger.topology.pools
        host = next((p.id for p in pools if p.kind is not PoolKind.VRAM), None)
        if found is None or pool_id != host:
            return None
        return SwapView(
            total_bytes=found.total_bytes,
            used_bytes=found.used_bytes,
            in_bytes_per_s=found.in_bytes_per_s,
            out_bytes_per_s=found.out_bytes_per_s,
        )

    # -- read side -------------------------------------------------------------------

    def ready(self) -> ReadyResponse:
        rt = self.runtime
        checks: dict[str, CheckView] = {}
        checks["recovery"] = CheckView(
            ok=rt.recovery is not None,
            detail="" if rt.recovery is None else f"{len(rt.recovery.actions)} action(s)",
        )
        try:
            version = rt.store.schema_version
            checks["store"] = CheckView(ok=True, detail=f"schema v{version}")
        except (BallastError, RuntimeError) as exc:
            checks["store"] = CheckView(ok=False, detail=str(exc))
        try:
            st = rt.orchestrator.status()
            inconsistent = st.inconsistent
            checks["orchestrator"] = CheckView(ok=inconsistent is None, detail=inconsistent or "")
            # Not ready while new leases/reservations are refused (drain or shutdown).
            if rt.orchestrator.closing:
                checks["admission"] = CheckView(ok=False, detail="closed: restart to admit")
            elif st.draining:
                checks["admission"] = CheckView(ok=False, detail="draining")
            else:
                checks["admission"] = CheckView(ok=True, detail="open")
        except RuntimeError as exc:
            checks["orchestrator"] = CheckView(ok=False, detail=str(exc))
        orch = rt.orchestrator_or_none
        age = None if orch is None else orch.sweep_age_s()
        if orch is not None and orch.last_sweep_error is not None:
            checks["probe_sweep"] = CheckView(ok=False, detail=orch.last_sweep_error)
        elif age is None or age > rt.sweep_max_age_s:
            checks["probe_sweep"] = CheckView(ok=False, detail="no recent successful sweep")
        else:
            checks["probe_sweep"] = CheckView(ok=True, detail=f"last sweep {age:.1f}s ago")
        dead = sorted(t.get_name() for t in rt.background_tasks if t.done())
        if dead:
            checks["background"] = CheckView(ok=False, detail=f"stopped: {', '.join(dead)}")
        elif rt.recovery is not None and not rt.background_tasks:
            checks["background"] = CheckView(ok=False, detail="background loops not running")
        else:
            checks["background"] = CheckView(ok=True, detail="sweep and reaper running")
        checks["reaper"] = (
            CheckView(ok=False, detail=rt.last_reap_error)
            if rt.last_reap_error is not None
            else CheckView(ok=True, detail="last pass ok")
        )
        return ReadyResponse(ready=all(c.ok for c in checks.values()), checks=checks)

    async def status(self) -> StatusResponse:
        rt = self.runtime
        orch = rt.orchestrator
        st = orch.status()
        topology = orch.ledger.topology
        workloads = []
        records: dict[str, WorkloadRecord] = {}
        users = self._users()
        for entry in st.workloads:
            record = orch.store.get_workload(entry.workload_id)
            if record is not None and record.state in CHARGED_STATES:
                records[entry.workload_id] = record
                workloads.append(self._summary(record, users))
        report = rt.recovery
        age = orch.sweep_age_s()
        swept_at = orch.last_sweep_at
        commit = orch.ledger.commit_headroom()
        commit_admissible = commit.admissible if commit and commit.enforced else None
        host = rt.host_guard
        verdict = (
            None if host is None else await asyncio.to_thread(host.check, details=False, peek=True)
        )
        psi = await self._psi() if verdict is None else self._host_psi(verdict)
        return StatusResponse(
            pressure_guard=None if verdict is None else self._guard_view(verdict),
            link_listener=self._link_listener(),
            telemetry_problem=None if rt.telemetry is None else rt.telemetry.problem,
            commit=None
            if commit is None
            else CommitView(
                limit_bytes=commit.limit,
                available_bytes=commit.observed_available,
                debt_bytes=commit.debt,
                reservation_debt_bytes=commit.reservation_debt,
                headroom_bytes=commit.headroom,
                floor_bytes=commit.floor,
                admissible_bytes=commit.admissible,
                enforced=commit.enforced,
            ),
            auto_optimise=rt.optimiser.auto_mode,
            auto_history=tuple(rt.optimiser.auto_history),
            auto_settings=rt.optimiser.settings,
            display_name=rt.settings.config.daemon.display_name
            or platform.node()
            or "Unnamed host",
            version=__version__,
            driver=rt.settings.driver,
            host_os=_host_os(),
            endings=tuple(
                EndingView(
                    spec_name=name,
                    workload_id=e.workload_id,
                    outcome=e.outcome,
                    reason=e.reason,
                    evicted_for=_evicted_for(e.cause),
                    age_s=max(0, orch.now_ns() - e.at_ns) / _NS,
                    retry_after_s=self._retry_after(name),
                )
                for name, e in sorted(orch.endings.items())
            ),
            boot_id=orch.boot_id,
            generation=st.generation,
            pools=tuple(
                PoolHeadroomView.from_ledger(
                    p.headroom,
                    topology.pool(p.headroom.pool_id).kind,
                    tuple(d.id for d in topology.domains if d.pool == p.headroom.pool_id),
                    level=p.level,
                    cache=p.cache,
                    swap=self._swap(p.headroom.pool_id),
                    commit_admissible=commit_admissible,
                    commit_unobserved=orch.ledger.commit_unobserved(1),
                )
                for p in self._pools()
            ),
            measurement_problem=orch.measurement_problem,
            workloads=tuple(sorted(workloads, key=lambda w: w.workload_id)),
            leases=tuple(
                self._lease_view(lease, records.get(lease.workload_id))
                for lease in orch.store.list_leases()
            ),
            reservations=(held := self.reservations()),
            reservation_coverage=self._coverage(held),
            last_sweep_at=None
            if swept_at is None
            else datetime.fromtimestamp(swept_at, UTC).isoformat(timespec="milliseconds"),
            last_sweep_age_s=age,
            last_sweep_error=orch.last_sweep_error,
            sweep_stale=age is None or age > rt.sweep_max_age_s,
            starting={p: tuple(ws) for p, ws in st.starting.items()},
            stopping=tuple(sorted(st.stopping)),
            inflight=tuple(sorted(st.inflight)),
            queue=self.queue(),
            unverified=dict(st.unverified),
            inconsistent=st.inconsistent,
            psi=psi,
            recovery=()
            if report is None
            else tuple(
                RecoveryActionView(
                    workload_id=a.workload_id,
                    previous=a.previous,
                    outcome=a.outcome.value,
                    state=a.state,
                    detail=a.detail,
                )
                for a in report.actions
            ),
        )

    def _headroom_problem(self, age: float | None) -> str | None:
        """Why the figures of the last sweep cannot be trusted. ``GET /status`` has the error."""
        rt = self.runtime
        orch = rt.orchestrator
        if orch.status().inconsistent is not None:
            return "the state store and the ledger do not agree"
        if orch.last_sweep_error is not None:
            return "the last look at the memory failed"
        if age is None or age > rt.sweep_max_age_s:
            return "no recent successful sweep"
        if orch.ledger.commit_unobserved(1):
            return "the commit limit cannot be read"
        return None

    def _headroom_snapshot(
        self, pool_id: str | None, guard: GuardReading, age: float | None
    ) -> HeadroomSnapshot:
        """The ledger and the last sweep, in one step."""
        if pool_id is None:
            return HeadroomSnapshot(None, problem="this configuration has no host memory pool")
        orch = self.runtime.orchestrator
        ledger = orch.ledger
        pools = ledger.headroom()
        pool, commit, swap = pools[pool_id], ledger.commit_headroom(), orch.swap
        closed = "a drain is in progress" if orch.status().draining else None
        return HeadroomSnapshot(
            memory=None
            if pool.admissible is None
            else Room(pool.admissible, pool.reservation_debt, pool.unattributed),
            commit=None
            if commit is None or not commit.enforced
            else Room(
                commit.admissible,
                commit.reservation_debt,
                sum(each.unattributed for each in pools.values()),
            ),
            guard=guard,
            swapout_bytes_per_s=None if swap is None else swap.out_bytes_per_s,
            active_workers=sum(r.active and r.pool_id == pool_id for r in ledger.reservations()),
            switching=pool_id in ledger.locked_pools(),
            closed="it is closed until it restarts" if orch.closing else closed,
            problem=self._headroom_problem(age),
        )

    async def headroom(self, request: HeadroomRequest) -> HeadroomResponse:
        """How many more workers are safe to start now. Advice: it reserves and measures nothing."""
        guard = await asyncio.to_thread(_read_guard, self.runtime.components)
        orch = self.runtime.orchestrator
        limits = self.runtime.advanced_settings.current.headroom(**request.model_dump())
        pools = orch.ledger.topology.pools
        pool_id = next((p.id for p in pools if p.kind is not PoolKind.VRAM), None)
        age = orch.sweep_age_s()
        snapshot = self._headroom_snapshot(pool_id, guard, age)
        found = recommend(snapshot, limits)
        return HeadroomResponse(
            recommended_additional_workers=found.recommended_additional_workers,
            safe_total_concurrency=found.safe_total_concurrency,
            active_workers=snapshot.active_workers,
            available_headroom_mib=found.available_headroom_mib,
            shortfall_mib=found.shortfall_mib,
            limiting_factor=found.limiting_factor,
            scale_action=found.scale_action,
            reason=found.reason,
            pool=pool_id,
            per_worker_mib=limits.per_worker_mib,
            reserve_mib=limits.reserve_mib,
            max_recommended_slots=limits.max_recommended_slots,
            observed_age_s=age,
        )

    def queue(self) -> QueueView | None:
        """Who waits, the next one first. ``None``: nobody, and there is no order."""
        state = self.runtime.orchestrator.queue_state()
        if not state.waiting and state.rules.policy == DEFAULT_POLICY:
            return None
        return QueueView(
            policy=state.rules.policy,
            ageing_s=state.rules.ageing_s,
            backfill=state.rules.backfill,
            waiting=tuple(
                QueuedView(
                    id=ticket.id,
                    kind=ticket.kind,
                    stage=ticket.stage,
                    name=ticket.name,
                    owner=ticket.owner,
                    pools=tuple(sorted(ticket.pools)),
                    bytes=ticket.amount,
                    priority=ticket.priority,
                    estimate_s=ticket.estimate_s,
                    waited_s=max(0.0, item.waited_s),
                    gives_up_in_s=item.gives_up_in_s,
                    is_turn=is_turn,
                    passed=ticket.id in state.passed,
                )
                for ticket, item, is_turn in state.waiting
            ),
            shares=tuple(
                ShareView(owner=owner, held_bytes=share.held, served_ago_s=share.served_ago_s)
                for owner, share in sorted(state.shares.items())
            ),
        )

    def about(self, scopes: frozenset[Scope] | None) -> AboutResponse:
        """``scopes``: of the caller, ``None`` if no tokens are configured."""
        if scopes is None:
            access: Access = "open"
        else:
            access = "control" if Scope.MUTATE in scopes else "read"
        return AboutResponse(
            version=__version__,
            commit=self._commit,
            driver=self.runtime.settings.driver,
            host_os=_host_os(),
            access=access,
        )

    async def activity(self) -> ActivityResponse:
        return await self._activity.view(metrics_sources(self.runtime.orchestrator))

    def _use_view(self, record: WorkloadRecord) -> UseView | None:
        optimiser, workload_id = self.runtime.optimiser, record.workload_id
        now = self.runtime.orchestrator.now_ns()
        match optimiser.use(workload_id, record):
            case InUse(last):
                return UseView(state="in_use", last_used_s=max(0, now - last) / _NS)
            case Idle(since) as idle:
                protection = optimiser.protection(workload_id, idle, record)
                return UseView(
                    state="idle",
                    last_used_s=max(0, now - since) / _NS,
                    reclaimable=protection is None,
                    reason=protection,
                )
            case Unknown(reason):
                return UseView(state="unknown", reason=reason)
            case None:
                return None

    def auto_settings(self) -> AutoSettingsResponse:
        """The settings of Auto Optimise, where each comes from and what it may be."""
        book = self.runtime.auto_settings
        now, then = book.current.model_dump(), book.configured.model_dump()
        return AutoSettingsResponse(
            mode=self.runtime.optimiser.auto_mode,
            settings=tuple(
                AutoSettingView(
                    name=name,
                    label=each.label,
                    help=each.help,
                    unit=cast(Literal["percent", "seconds", "count"], each.unit),
                    value=now[name],
                    source=book.source(name),
                    fallback=then[name],
                    default=cast(Number, each.default),
                    minimum=each.low,
                    maximum=each.high,
                )
                for name, each in SETTINGS.items()
            ),
            problem=book.problem,
        )

    def change_auto_settings(self, change: AutoSettingsChange) -> AutoSettingsResponse:
        self.runtime.change_auto_settings(change)
        return self.auto_settings()

    def ownership(self) -> OwnershipResponse:
        """How clients find out who a reservation is for, and whether they have to say it."""
        book = self.runtime.ownership
        return OwnershipResponse(
            settings=book.current,
            sources={name: book.source(name) for name in OwnershipSettings.model_fields},
            problem=book.problem,
        )

    def change_ownership(self, change: OwnershipChange) -> OwnershipResponse:
        self.runtime.change_ownership(change)
        return self.ownership()

    def advanced_settings(self) -> AdvancedSettingsResponse:
        """The settings of ``[advanced]``, where each comes from and what it may be."""
        book = self.runtime.advanced_settings
        now, then = book.current.model_dump(), book.configured.model_dump()
        return AdvancedSettingsResponse(
            settings=tuple(
                AdvancedSettingView(
                    name=name,
                    label=each.label,
                    help=each.help,
                    unit=each.unit,
                    value=_shown(now[name]),
                    source=book.source(name),
                    fallback=_shown(then[name]),
                    default=each.default,
                    minimum=low,
                    maximum=high,
                    choices=each.choices,
                )
                for name, each in ADVANCED_SETTINGS.items()
                for low, high in (_limits(each),)
            ),
            problem=book.problem,
        )

    def change_advanced_settings(self, change: AdvancedSettingsChange) -> AdvancedSettingsResponse:
        self.runtime.change_advanced_settings(change)
        return self.advanced_settings()

    async def bench(self) -> BenchResult:
        """Measure this machine in a process of its own, with the pools of this daemon."""
        settings = self.runtime.advanced_settings.current
        return await self.benchmarks.run(settings, self.runtime.config.topology)

    async def tune_plan(self, request: TunePlanRequest) -> TunePlan:
        """What a benchmark kept on this machine says about the settings now. Changes nothing."""
        found = await asyncio.to_thread(
            kept_result, self.runtime.advanced_settings.current, request.run_id
        )
        return propose(
            found.result,
            self.runtime.advanced_settings.current,
            configured_pools(self.runtime.config),
            here=found.here,
            at=datetime.now(UTC),
        )

    async def tune_apply(self, request: TuneApplyRequest) -> TuneApplyResponse:
        """Applies exactly the plan that was shown, or nothing."""
        plan = await self.tune_plan(TunePlanRequest(run_id=request.run_id))
        if plan.plan_id != request.plan_id:
            raise TuningChanged(
                "the settings or the result changed since this plan was made: look at a new one"
            )
        if plan.changes:
            self.runtime.change_advanced_settings(plan.change())
        return TuneApplyResponse(applied=plan.changes, advice=plan.advice)

    def optimise_plan(self) -> OptimisePlanResponse:
        """Which idle workloads could be stopped, and what that frees."""
        store, users = self.runtime.orchestrator.store, self._users()
        plan = self.runtime.optimiser.plan()
        reclaim = []
        for found in plan.candidates:
            record = store.get_workload(found.workload_id)
            if record is None:
                continue
            reclaim.append(
                ReclaimView(
                    workload_id=found.workload_id,
                    owner=record.owner,
                    idle_s=found.idle_s,
                    frees=found.frees,
                    dependants=users.get(record.spec_name, ()),
                )
            )
        pools = self._pools()
        return OptimisePlanResponse(
            plan_id=plan.plan_id,
            expires_in_s=plan.expires_in_s,
            reclaim=tuple(reclaim),
            frees=plan.frees,
            kept=_kept(plan.kept),
            level=worst_level(p.level for p in pools),
            advice=tuple(
                AdviceView(
                    kind=a.kind,
                    workload_id=a.workload_id,
                    spec_name=a.spec_name,
                    pool=a.pool,
                    bytes=a.bytes,
                    suggested_bytes=a.suggested_bytes,
                    reason=a.reason,
                )
                for a in advise(pools, self._advised())
            ),
        )

    async def optimise_apply(self, plan_id: str) -> OptimiseApplyResponse:
        done = await self.runtime.optimiser.apply(plan_id)
        return OptimiseApplyResponse(
            stopped=done.stopped, skipped=_kept(done.skipped), failed=_kept(done.failed)
        )

    def _reusable(self, workload: str, view: PlanResponse) -> ReusableInstance | None:
        """A surviving process from a previous config cannot prove equivalence."""
        orch = self.runtime.orchestrator
        report = self.runtime.recovery
        if report is None:
            return None
        recovered = {action.workload_id for action in report.actions}
        margins = []
        for pool in view.pools:
            if pool.headroom_bytes is None:
                return None
            floor = orch.ledger.topology.pool(pool.pool).floor_bytes
            margins.append((pool.headroom_bytes - floor, pool.pool))
        remaining, limiting = min(margins)
        for lease in orch.store.list_leases():
            wid = lease.workload_id
            if wid in recovered or orch.is_busy(wid) or is_expired(lease, now_ns=orch.now_ns()):
                continue
            record = orch.store.get_workload(wid)
            if record and record.spec_name == workload and record.state is WorkloadState.RUNNING:
                return ReusableInstance(
                    workload_id=wid, limiting_pool=limiting, headroom_bytes=remaining
                )
        return None

    def _retry_after(self, spec_name: str) -> float | None:
        orch = self.runtime.orchestrator
        evicted = orch.cooling(spec_name)
        return None if evicted is None else evicted.retry_after_s(orch.now_ns())

    async def plan(self, workload: str) -> PlanResponse:
        """Dry run. Takes a fresh observation (no workload or lease changes).

        ``retry_after_s`` is left out next to ``reusable``: a dashboard of 0.6.0 refuses a plan
        with it, and would not offer the reuse. The reasons still tell the time."""
        orch = self.runtime.orchestrator
        spec = orch.spec(workload)  # UnknownSpec -> 404 before touching probes
        observation_error = None
        try:
            await orch.sweep()
        except BallastError as exc:
            observation_error = f"{type(exc).__name__}: {exc}"
        view = plan_view(workload, orch.plan(workload))
        records = (orch.store.get_workload(victim) for victim in view.victims)
        users = self._users()
        used = {w for r in records if r is not None for w in users.get(r.spec_name, ())}
        view = view.model_copy(update={"dependants": tuple(sorted(used - set(view.victims)))})
        psi = await self._psi()
        # acquire would refuse in either case, so the plan must not claim it fits.
        blockers: list[str] = []
        if psi.thrashing:
            blockers.append(f"the memory guard would refuse admission: {psi.reason}")
        if observation_error is not None:
            blockers.append(f"fresh observation failed: {observation_error}")
        reusable = (
            None if blockers or spec.placement_group is None else self._reusable(workload, view)
        )
        evicted = orch.cooling(workload) if view.feasible and view.needs_eviction else None
        refusal = None if evicted is None else RecentlyEvicted(evicted, view.victims, orch.now_ns())
        if refusal is not None:
            blockers.append(str(refusal))
        update: dict[str, Any] = {
            "retry_after_s": None if refusal is None or reusable else refusal.retry_after_s,
            "startup_warning": orch.startup_warning(spec, view.victims),
            "thrashing": psi.thrashing,
            "thrash_reason": psi.reason,
            "observation_error": observation_error,
        }
        if spec.placement_group is not None:
            update["placement_group"] = spec.placement_group
            update["reusable"] = reusable
        if blockers:
            update |= {
                "feasible": False,
                "reasons": (*view.reasons, *blockers),
                "summary": "; ".join(blockers) + f" (memory: {view.summary})",
            }
        return view.model_copy(update=update)

    async def doctor(self) -> dict[str, Any]:
        """Read-only checks of *this daemon's* host, config and state store."""
        from ballastd.doctor import run_doctor  # noqa: PLC0415 - heavy, rarely used

        cfg = self.runtime.config
        if cfg.daemon.driver != self.runtime.settings.driver:
            options = cfg.daemon.model_copy(update={"driver": self.runtime.settings.driver})
            cfg = cfg.model_copy(update={"daemon": options})
        state = Path(cfg.state_dir) / DB_FILENAME
        self._doctor_calls.timeout_s = self.runtime.advanced_settings.current.probe_timeout_s
        report = await asyncio.to_thread(
            self._doctor_calls.call, lambda: run_doctor(config=cfg, state_path=state)
        )
        return report.to_json()

    def reservations(self) -> tuple[ReservationView, ...]:
        """Active memory reservations, oldest first."""
        return tuple(
            self._reservation_view(r) for r in self.runtime.orchestrator.store.list_reservations()
        )

    def leases(self) -> tuple[LeaseView, ...]:
        return tuple(self._lease_view(lease) for lease in self.runtime.store.list_leases())

    def workloads(self, *, include_finished: bool = False) -> tuple[WorkloadSummary, ...]:
        records = self.runtime.store.list_workloads()
        users = self._users()
        return tuple(
            self._summary(r, users)
            for r in sorted(records, key=lambda r: r.workload_id)
            if include_finished or r.state not in TERMINAL_STATES
        )

    def workload(self, workload_id: str) -> WorkloadDetail:
        """Also of one that ended, as long as the store knows it; its samples are gone then."""
        orch = self.runtime.orchestrator
        record = orch.store.get_workload(workload_id)
        if record is None:
            raise UnknownWorkload(workload_id)
        now, seen = orch.now_ns(), orch.history.of(workload_id)

        def age(at_ns: int) -> float:
            return max(0, now - at_ns) / _NS

        running = record.state is WorkloadState.RUNNING
        return WorkloadDetail(
            workload=self._summary(record),
            running_for_s=age(record.updated_at_ns) if running else None,
            peak=seen.peak,
            memory=tuple(MemorySampleView(age_s=age(s.at_ns), usage=s.usage) for s in seen.memory),
            rates=tuple(
                RateSampleView(age_s=age(s.at_ns), tokens_per_s=s.tokens_per_s) for s in seen.rates
            ),
            events=tuple(
                WorkloadEventView(age_s=age(e.at_ns), event=e.name, reason=e.reason)
                for e in seen.events
            ),
        )

    def profiles(self) -> tuple[ProfileView, ...]:
        cfg = self.runtime.config
        active: dict[str, list[str]] = {}
        for record in self.runtime.store.list_workloads():
            if record.state in CHARGED_STATES:
                active.setdefault(record.spec_name, []).append(record.workload_id)
        out = []
        for spec in cfg.workloads:
            policy = cfg.policies.get(spec.name)
            out.append(
                ProfileView(
                    name=spec.name,
                    placement_group=spec.placement_group,
                    placement_targets=spec.placement_targets,
                    description=spec.description,
                    driver=spec.driver,
                    charges=spec.charges,
                    argv=homeless(masked(spec.launch.argv)),
                    startup_timeout_s=spec.startup_timeout_s,
                    stop_grace_s=spec.stop_grace_s,
                    ttl_s=spec.ttl_s,
                    idle_ttl_s=spec.idle_ttl_s,
                    priority=0 if policy is None else policy.priority,
                    evictable=True if policy is None else policy.evictable,
                    reclaim_idle=True if policy is None else policy.reclaim_idle,
                    active=tuple(sorted(active.get(spec.name, ()))),
                    depends_on=spec.depends_on,
                    readiness=spec.readiness,
                    acquire_timeout_s=self.runtime.orchestrator.acquire_budget_s(spec.name),
                )
            )
        return tuple(out)

    # -- mutations -------------------------------------------------------------------

    async def acquire(
        self,
        workload: str,
        owner: str,
        *,
        ttl_s: TimerChoice = None,
        idle_ttl_s: TimerChoice = None,
        approved_victims: Iterable[str] | None = None,
        wait_s: float | None = None,
        estimate_s: float | None = None,
    ) -> AcquireResponse:
        if ttl_s is None and idle_ttl_s is None:
            idle_ttl_s = self._default_idle_ttl_s(workload)
        result = await self.runtime.orchestrator.acquire(
            workload,
            owner,
            ttl_s=ttl_s,
            idle_ttl_s=idle_ttl_s,
            approved_victims=approved_victims,
            wait_s=wait_s,
            estimate_s=estimate_s,
        )
        return AcquireResponse(
            workload_id=result.workload_id,
            lease=self._lease_view(result.lease),
            evicted=result.evicted,
            plan=None if result.plan is None else plan_view(workload, result.plan),
        )

    def _default_idle_ttl_s(self, workload: str) -> float | None:
        """The end of a lease that names none: whoever holds it may be gone. The lease counts
        from before the start, when its holder cannot renew it yet, so the longest start is on
        top."""
        orch = self.runtime.orchestrator
        spec = orch.spec(workload)
        idle = self.runtime.advanced_settings.current.lease_idle_ttl_s
        if not idle or spec.ttl_s is not None or spec.idle_ttl_s is not None:
            return None
        return idle + orch.acquire_budget_s(workload)

    def renew(self, lease_id: str, owner: str) -> LeaseView:
        return self._lease_view(self.runtime.orchestrator.renew(lease_id, owner))

    async def release(self, lease_id: str, owner: str, *, wait: bool = True) -> WorkloadSummary:
        record = await self.runtime.orchestrator.release(lease_id, owner, wait=wait)
        return self._summary(record)

    async def stop_workload(self, workload_id: str, *, wait: bool = True) -> WorkloadSummary:
        """Operator stop, regardless of lease owner (graceful, then verified release)."""
        orch = self.runtime.orchestrator
        record = orch.store.get_workload(workload_id)
        if record is None:
            raise UnknownWorkload(workload_id)
        if record.state in TERMINAL_STATES:
            return self._summary(record)
        task = orch.begin_reap(workload_id, WorkloadState.STOPPED, reason="operator_stop")
        if task is None:
            raise WorkloadBusy(
                f"{workload_id} is {record.state.value} and cannot be stopped right now; retry"
            )
        if wait:
            await asyncio.shield(task)
        current = orch.store.get_workload(workload_id)
        assert current is not None  # noqa: S101 - workloads are never deleted
        return self._summary(current)

    async def reserve(self, request: ReserveRequest) -> ReserveResponse:
        """Hold memory for external work (evicting if allowed and needed)."""
        if self.runtime.ownership.current.required and not (
            request.identity is not None and request.identity.identified
        ):
            raise OwnerIdentityRequired(
                "this daemon holds memory only for a caller that names its thread, run or job "
                "(`identity`, or --thread, --run-id or --job-id of `ballast reserve`)"
            )
        result = await self.runtime.orchestrator.reserve(
            request.byte_count,
            request.owner,
            pool_id=request.pool,
            ttl_s=request.ttl_s,
            label=request.label,
            evict=request.evict,
            cgroup=request.cgroup,
            pid=request.pid,
            boot_id=request.boot_id,
            pid_start=request.pid_start,
            wait_s=request.wait_s,
            identity=request.identity,
            queue_priority=request.queue_priority or 0,
            estimate_s=request.estimate_s,
        )
        rid = result.reservation.reservation_id
        return ReserveResponse(
            waited=result.queue_wait_ns > 0,
            wait_ms=result.queue_wait_ns / 1_000_000,
            reservation=self._reservation_view(result.reservation),
            evicted=result.evicted,
            plan=None if result.plan is None else plan_view(rid, result.plan),
        )

    async def attribute_reservation(
        self, reservation_id: str, request: ReservationAttributeBody
    ) -> ReservationView:
        """Name the cgroup or process that uses a reservation (owner-checked, once)."""
        orch = self.runtime.orchestrator
        return self._reservation_view(
            await orch.attribute_reservation(
                reservation_id,
                request.owner,
                cgroup=request.cgroup,
                pid=request.pid,
                boot_id=request.boot_id,
                pid_start=request.pid_start,
            )
        )

    def renew_reservation(
        self, reservation_id: str, owner: str, *, ttl_s: float | None = None
    ) -> ReservationView:
        orch = self.runtime.orchestrator
        return self._reservation_view(orch.renew_reservation(reservation_id, owner, ttl_s=ttl_s))

    def release_reservation(self, reservation_id: str, owner: str) -> ReservationView:
        orch = self.runtime.orchestrator
        return self._reservation_view(orch.release_reservation(reservation_id, owner))

    async def drain(
        self, *, close: bool = False, approved: Collection[str] | None = None
    ) -> DrainResponse:
        """Release every reservation and stop every leased workload (verified)."""
        report = await self.runtime.orchestrator.drain_all(close=close, approved=approved)
        return DrainResponse(
            ok=report.ok,
            released_leases=tuple(
                DrainedLeaseView(lease_id=x.lease_id, workload_id=x.workload_id, owner=x.owner)
                for x in report.released_leases
            ),
            released_reservations=tuple(r.reservation_id for r in report.released_reservations),
            stopped_workloads=report.stopped_workloads,
            errors=tuple(
                DrainErrorView(
                    kind="lease" if e.kind == "lease" else "reservation",
                    id=e.id,
                    workload_id=e.workload_id,
                    code=e.code,
                    message=e.message,
                )
                for e in report.errors
            ),
        )
