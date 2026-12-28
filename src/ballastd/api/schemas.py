"""Request/response schemas for the local HTTP API (and the MCP tools built on it).

Every request model forbids unknown fields, so a client sending e.g.
``dryRun`` or ``estimated_gb`` gets a validation error (HTTP 422) instead of
having the field silently ignored.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import (
    BeforeValidator,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    model_serializer,
    model_validator,
)
from pydantic.types import Strict

from ballastd.advancedsettings import SETTINGS as ADVANCED_SETTINGS
from ballastd.autosettings import AutoSettings, Source
from ballastd.bench.result import RunId
from ballastd.bench.tune import Advice, Change
from ballastd.headroom import LimitingFactor, ScaleAction
from ballastd.lease import BootId, CgroupPath, Pid, StartTimeTicks, TimerRequest
from ballastd.ledger import PoolHeadroom
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator.advice import AdviceKind, Level
from ballastd.orchestrator.host_guard import SignalState, SignalUnit
from ballastd.orchestrator.optimise import AutoMode, KeptCode
from ballastd.ownership import OwnerIdentity, OwnershipSettings
from ballastd.probes.protocol import HostSignal, PressureLevel
from ballastd.readiness import ReadinessProbe
from ballastd.reservation import (
    DEFAULT_RESERVATION_TTL_S,
    MAX_RESERVE_WAIT_S,
    Attribution,
    ReservationLabel,
    ReservationTtl,
)
from ballastd.strict import (
    MAX_BYTES,
    ByteCount,
    FrozenMap,
    Identifier,
    NonEmptyStr,
    PositiveSeconds,
    SignedBytes,
    StrictModel,
    TimestampNs,
    enum_input,
    parse_byte_quantity,
    require_sequence,
)
from ballastd.topology import PoolKind
from ballastd.workload import TargetFingerprint, WorkloadDriver

__all__ = [
    "AboutResponse",
    "AcquireRequest",
    "AcquireResponse",
    "ActivateRequest",
    "ActivityResponse",
    "AdvancedSettingView",
    "AdvancedSettingsResponse",
    "CheckView",
    "CommitPlanView",
    "CommitView",
    "DrainBody",
    "DrainErrorView",
    "DrainRequest",
    "DrainResponse",
    "DrainedLeaseView",
    "EndingView",
    "EvictedForView",
    "HeadroomRequest",
    "HeadroomResponse",
    "HostActivityView",
    "LeaseView",
    "LoadedModelView",
    "NoArguments",
    "OwnerRequest",
    "PlanRequest",
    "PlanResponse",
    "PoolHeadroomView",
    "PoolPlanView",
    "ProfileView",
    "PsiView",
    "QueueView",
    "QueuedView",
    "ReadyResponse",
    "RecoveryActionView",
    "ReleaseBody",
    "ReleaseRequest",
    "ReservationAttributeBody",
    "ReservationOwnerBody",
    "ReservationReleaseArgs",
    "ReservationRenewArgs",
    "ReservationRenewBody",
    "ReservationView",
    "ReserveRequest",
    "ReserveResponse",
    "ShareView",
    "StatusResponse",
    "StdioReserveRequest",
    "StdioSessionRequest",
    "StopRequest",
    "TuneApplyRequest",
    "TuneApplyResponse",
    "TunePlanRequest",
    "WorkloadActivityView",
    "WorkloadSummary",
]

_State = Annotated[WorkloadState, Field(strict=False), BeforeValidator(enum_input)]


# -- requests --------------------------------------------------------------------


MAX_ESTIMATE_S = 30 * 86400.0

ReserveWait = Annotated[float, Strict(), Field(ge=0, le=MAX_RESERVE_WAIT_S)]
Estimate = Annotated[float, Strict(), Field(gt=0, le=MAX_ESTIMATE_S)]
QueuePriority = Annotated[int, Strict(), Field(ge=-1000, le=1000)]


class AcquireRequest(StrictModel):
    """Ask for a configured workload to be started and leased to ``owner``.

    ``ttl_s`` / ``idle_ttl_s``: seconds, ``"never"`` (no such timer: a standing
    lease, overriding the profile's default) or omitted (the profile's default). If neither
    the request nor the profile names one, ``lease_idle_ttl_s`` of ``[advanced]`` counts.
    """

    workload: Identifier
    owner: Identifier
    ttl_s: TimerRequest = None
    idle_ttl_s: TimerRequest = None
    placement_group: Identifier | None = None
    approved_victims: (
        Annotated[tuple[Identifier, ...], BeforeValidator(require_sequence)] | None
    ) = None
    """The only workload ids this request may evict, usually a plan's ``victims``. If
    others are needed by then, it is refused (``eviction_not_approved``) and nothing is
    stopped. Omitted: any the eviction policy allows."""
    wait_s: ReserveWait | None = None
    """Wait up to this long in the queue for room, and for memory pressure on the host to pass,
    instead of failing at once. The order of the queue is ``queue_policy`` of the advanced
    settings."""
    estimate_s: Estimate | None = None
    """How long the work will take. Only the queue policy ``shortest`` looks at it."""


class ReleaseRequest(StrictModel):
    lease_id: Identifier
    owner: Identifier


class OwnerRequest(StrictModel):
    """Body of ``POST /leases/{lease_id}/renew``."""

    owner: Identifier


class ReleaseBody(StrictModel):
    """Body of ``DELETE /leases/{lease_id}``."""

    owner: Identifier
    wait: StrictBool = True
    """Wait until the release is verified (memory credited) before answering."""


class PlanRequest(StrictModel):
    """Dry-run admission of a configured workload profile; mutates nothing."""

    workload: Identifier


class ActivateRequest(StrictModel):
    """Body of ``POST /profiles/{profile_name}/activate``."""

    owner: Identifier
    ttl_s: TimerRequest = None
    idle_ttl_s: TimerRequest = None


class StopRequest(StrictModel):
    """Optional body of ``POST /workloads/{workload_id}/stop``."""

    wait: StrictBool = True


class NoArguments(StrictModel):
    """Tools that take no arguments still reject unknown ones."""


def _headroom_range(setting: str, text: str) -> Any:
    each = ADVANCED_SETTINGS[setting]
    said = f"{text} Omitted: the advanced setting {setting}."
    return Field(ge=each.low, le=each.high, strict=True, description=said)


class HeadroomRequest(StrictModel):
    """Query of ``GET /headroom`` (and the ``get_headroom_recommendation`` MCP tool)."""

    per_worker_mib: (
        Annotated[
            int, _headroom_range("headroom_per_worker_mib", "Memory that one worker needs, in MiB.")
        ]
        | None
    ) = None
    reserve_mib: (
        Annotated[
            int,
            _headroom_range(
                "headroom_reserve_mib", "Memory to leave free on top of the safety floor, in MiB."
            ),
        ]
        | None
    ) = None
    max_recommended_slots: (
        Annotated[
            int,
            _headroom_range(
                "headroom_max_recommended_slots", "Never recommend more workers in total than this."
            ),
        ]
        | None
    ) = None


class HeadroomResponse(StrictModel):
    """How many more workers are safe to start now. It reserves nothing."""

    recommended_additional_workers: Annotated[int, Strict(), Field(ge=0)]
    safe_total_concurrency: Annotated[int, Strict(), Field(ge=0)]
    active_workers: Annotated[int, Strict(), Field(ge=0)]
    """Active reservations of the pool. A worker without one is not counted."""
    available_headroom_mib: Annotated[int, Strict(), Field(ge=0)] | None
    """What is left after the safety floor and the reserve. ``None``: not known."""
    shortfall_mib: Annotated[int, Strict(), Field(ge=0)]
    """How far memory is proven to be below the safety floor, rounded up."""
    limiting_factor: LimitingFactor
    scale_action: ScaleAction
    reason: StrictStr
    pool: Identifier | None
    """The host memory pool that was judged. VRAM is not."""
    per_worker_mib: StrictInt
    reserve_mib: StrictInt
    max_recommended_slots: StrictInt
    observed_age_s: Annotated[float, Strict(), Field(ge=0)] | None
    """How long ago the memory was last measured."""


PositiveBytes = Annotated[int, Strict(), Field(gt=0, le=MAX_BYTES)]
#: Human-readable size such as ``"12GiB"`` (IEC units, see ``parse_byte_quantity``).
SizeText = Annotated[str, Strict(), StringConstraints(min_length=2, max_length=32)]


class ReserveRequest(StrictModel):
    """Body of ``POST /reservations`` (and the ``reserve_memory`` MCP tool).

    Exactly one of ``bytes`` (integer) or ``size`` (e.g. ``"12GiB"``) is required.
    ``pool`` may be omitted only on a single-pool host.
    """

    bytes: PositiveBytes | None = None
    size: SizeText | None = None
    pool: Identifier | None = None
    owner: Identifier
    ttl_s: ReservationTtl = DEFAULT_RESERVATION_TTL_S
    label: ReservationLabel | None = None
    evict: StrictBool = True
    """Stop evictable workloads of priority 0 or lower if the pool is short (never pinned
    ones)."""
    cgroup: CgroupPath | None = None
    """The cgroup v2 scope whose processes use this memory (at most one of ``cgroup``
    and ``pid``). The reservation then owes only what that scope does not use yet;
    with neither it is held in full for its whole life."""
    pid: Pid | None = None
    """The process that uses this memory: on macOS with everything it started, elsewhere
    without its children."""
    boot_id: BootId | None = None
    """Boot id of the host ``cgroup``/``pid`` was read on; refused if it is not the daemon's."""
    pid_start: StartTimeTicks | None = None
    """When ``pid`` started, as its system counts it (field 22 of ``/proc/<pid>/stat``). Refused
    if the PID belongs to a later process by now."""
    identity: OwnerIdentity | None = None
    """Who the memory is for: thread, run, job. Shown to people, and not verified."""
    queue_priority: QueuePriority | None = None
    """A higher one goes first under the queue policy ``priority``. For an eviction the
    reservation keeps priority 0."""
    estimate_s: Estimate | None = None
    """How long the work will take. Only the queue policy ``shortest`` looks at it."""
    wait_s: ReserveWait | None = None
    """Wait up to this many seconds for room, instead of failing at once, if other work
    holds the memory now, and for memory pressure on the host to pass. The check and the
    reservation stay one step, so between them nobody else can take the room, unlike
    between ``GET /status`` and this request."""

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if self.cgroup is not None and self.pid is not None:
            raise ValueError("give at most one of `cgroup` and `pid`")
        if self.pid_start is not None and self.pid is None:
            raise ValueError("`pid_start` needs `pid`")
        return self

    @model_validator(mode="after")
    def _one_amount(self) -> Self:
        if (self.bytes is None) == (self.size is None):
            raise ValueError('give exactly one of `bytes` (integer) or `size` (e.g. "12GiB")')
        if self.size is not None:
            amount = parse_byte_quantity(self.size)
            if not isinstance(amount, int) or not 0 < amount <= MAX_BYTES:
                raise ValueError(f"size must be between 1B and {MAX_BYTES} bytes")
        return self

    @property
    def byte_count(self) -> int:
        """The requested size in bytes (validated)."""
        if self.bytes is not None:
            return self.bytes
        amount = parse_byte_quantity(self.size)
        assert isinstance(amount, int)  # noqa: S101 - checked by the validator
        return amount


class ReservationRenewBody(StrictModel):
    """Body of ``POST /reservations/{reservation_id}/renew``."""

    owner: Identifier
    ttl_s: ReservationTtl | None = None
    """New lifetime from now (default: the reservation's current TTL)."""


class ReservationAttributeBody(StrictModel):
    """Body of ``POST /reservations/{reservation_id}/attribution``."""

    owner: Identifier
    cgroup: CgroupPath | None = None
    pid: Pid | None = None
    boot_id: BootId | None = None
    pid_start: StartTimeTicks | None = None

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if (self.cgroup is None) == (self.pid is None):
            raise ValueError("give exactly one of `cgroup` and `pid`")
        if self.pid_start is not None and self.pid is None:
            raise ValueError("`pid_start` needs `pid`")
        return self


class StdioSessionRequest(StrictModel):
    """Body of ``POST /mcp/session``."""

    boot_id: Annotated[str, Strict(), StringConstraints(min_length=1, max_length=128)]
    """The proxy's own. Through a tunnel both ends look like loopback, but this differs."""


class StdioReserveRequest(StrictModel):
    """Body of ``POST /mcp/reservations``: a reservation that ends with its stdio session."""

    session: Annotated[str, Strict(), StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    request: ReserveRequest


class ReservationOwnerBody(StrictModel):
    """Body of ``DELETE /reservations/{reservation_id}`` (like ``DELETE /leases/{id}``)."""

    owner: Identifier


class ReservationRenewArgs(ReservationRenewBody):
    """``renew_reservation`` MCP tool arguments."""

    reservation_id: Identifier


class ReservationReleaseArgs(ReservationOwnerBody):
    """``release_reservation`` MCP tool arguments."""

    reservation_id: Identifier


class AutoOptimiseRequest(StrictModel):
    mode: AutoMode


class AutoSettingView(StrictModel):
    """One setting of Auto Optimise, with all that a form needs."""

    name: StrictStr
    label: StrictStr
    help: StrictStr
    unit: Literal["percent", "seconds", "count"]
    value: StrictInt | StrictFloat
    source: Literal["saved", "config", "default"]
    fallback: StrictInt | StrictFloat
    """The value after a reset: that of the configuration file, or the default."""
    default: StrictInt | StrictFloat
    minimum: StrictInt | StrictFloat
    maximum: StrictInt | StrictFloat


class AutoSettingsResponse(StrictModel):
    mode: AutoMode
    settings: tuple[AutoSettingView, ...]
    problem: StrictStr | None = None
    """Why saved changes were left out at the start."""


AdvancedValue = StrictBool | StrictInt | StrictFloat | StrictStr


class AdvancedSettingView(StrictModel):
    """One setting of ``[advanced]``, with all that a form needs."""

    name: StrictStr
    label: StrictStr
    help: StrictStr
    unit: Literal["percent", "seconds", "count", "switch", "bytes", "folder", "choice"]
    value: AdvancedValue
    source: Literal["saved", "config", "default"]
    fallback: AdvancedValue
    """The value after a reset: that of the configuration file, or the default."""
    default: AdvancedValue
    minimum: AdvancedValue | None
    """``None`` for a ``folder`` or a ``choice``, as is ``maximum``."""
    maximum: AdvancedValue | None
    choices: tuple[StrictStr, ...] = ()
    """What a ``choice`` may be."""


class AdvancedSettingsResponse(StrictModel):
    settings: tuple[AdvancedSettingView, ...]
    problem: StrictStr | None = None
    """Why saved changes were left out at the start."""


class CommitView(StrictModel):
    """The commit limit (RAM plus page files) of a Windows host."""

    limit_bytes: ByteCount
    available_bytes: ByteCount
    """In the last sweep."""
    debt_bytes: ByteCount
    """Outstanding workload charges of all pools."""
    reservation_debt_bytes: ByteCount
    headroom_bytes: SignedBytes
    floor_bytes: ByteCount
    admissible_bytes: SignedBytes
    """``headroom_bytes - floor_bytes``, unclamped."""
    enforced: StrictBool


class CommitPlanView(StrictModel):
    required_bytes: ByteCount
    """Commit floor plus the workload's whole charge."""
    headroom_bytes: SignedBytes
    recovered_bytes: ByteCount
    projected_bytes: SignedBytes
    satisfied: StrictBool


class OptimiseApplyRequest(StrictModel):
    """Body of ``POST /optimise/apply``: a plan that the caller has seen and approves."""

    plan_id: Identifier


class TunePlanRequest(StrictModel):
    """Body of ``POST /tune/plan``."""

    run_id: RunId | None = Field(
        default=None, description="Which benchmark to use. Omit for the newest one."
    )


class TuneApplyRequest(StrictModel):
    """Body of ``POST /tune/apply``: a plan that the caller has seen and approves."""

    run_id: RunId = Field(description="`run_id` of the plan that the user saw.")
    plan_id: Annotated[str, StringConstraints(pattern=r"^tune-[0-9a-f]{16}$")] = Field(
        description="`plan_id` of that plan. Refused if the plan is another one by now."
    )


class TuneApplyResponse(StrictModel):
    applied: tuple[Change, ...]
    advice: tuple[Advice, ...]
    """What only a person can change, in ``ballastd.toml``."""


class DrainRequest(StrictModel):
    """Optional body of ``POST /drain``."""

    close: StrictBool = False
    """Keep refusing new leases and reservations afterwards, until the daemon restarts."""


class DrainBody(DrainRequest):
    """The body over HTTP, where another daemon can have the address by now."""

    expected_pid: Annotated[StrictInt, Field(ge=1)] | None = None
    """Do nothing unless this is the process ID of the daemon."""
    approved: tuple[Identifier, ...] | None = None
    """The lease and reservation ids that may end. If anything else is held by then, nothing
    ends (``drain_not_approved``). Omitted: everything may end."""


# -- responses -------------------------------------------------------------------


class LeaseView(StrictModel):
    lease_id: Identifier
    workload_id: Identifier
    owner: Identifier
    state: _State
    armed_at_ns: TimestampNs | None
    expires_at_ns: TimestampNs | None
    """Daemon monotonic clock; use ``expires_in_s`` for a relative deadline."""
    expires_in_s: StrictFloat | None = None
    ttl_s: PositiveSeconds | None = None
    idle_ttl_s: PositiveSeconds | None = None
    pid: StrictInt | None = None


class UseView(StrictModel):
    """Whether something uses it, from what its server reports and its lease's renewals."""

    state: Literal["in_use", "idle", "unknown"]
    last_used_s: Annotated[float, Strict(), Field(ge=0)] | None = None
    """How long ago, as far as it is known."""
    reclaimable: StrictBool = False
    """Idle, and ``ballast optimise`` may stop it."""
    reason: StrictStr | None = None
    """Why it is not known, or why it may not be stopped although it is idle."""


Age = Annotated[float, Strict(), Field(ge=0)]


class MemorySplitView(StrictModel):
    """Where a workload's memory is, for people (``None``: not known)."""

    gpu_bytes: ByteCount | None = None
    """What the GPU driver reports for its processes."""
    host_bytes: ByteCount | None = None
    """The working set of its cgroup."""
    swapped_bytes: ByteCount | None = None
    """What of it is in swap, on Linux. Part of ``usage``, but takes no memory now."""
    kv_cache_bytes: ByteCount | None = None
    """What its launch arguments reserve for the KV cache."""


class WorkloadSummary(StrictModel):
    outstanding_bytes: ByteCount | None = None
    """Sum of outstanding charges, calculated per domain by the ledger."""
    pool_peak_bytes: FrozenMap[Identifier, ByteCount] = Field(default_factory=dict)
    """Maximum sampled simultaneous usage in each pool since observation began."""
    workload_id: Identifier
    spec_name: Identifier
    owner: Identifier
    state: _State
    charges: FrozenMap[Identifier, ByteCount]
    usage: FrozenMap[Identifier, ByteCount] = Field(default_factory=dict)
    """Measured, with ``memory.swapped_bytes``. What is in swap stays owed as well."""
    lease_id: Identifier | None = None
    readiness: StrictStr | None = None
    """While ``starting``: the last readiness probe result (e.g. ``HTTP 503``)."""
    dependants: tuple[Identifier, ...] = ()
    """Active workloads whose profile names this one in ``depends_on``."""
    use: UseView | None = None
    """Only while it runs."""
    starting_for_s: Age | None = None
    """Only while ``starting``."""
    typical_start_s: Age | None = None
    """Median of the last successful starts of its profile that a readiness probe timed."""
    memory: MemorySplitView | None = None


class MemorySampleView(StrictModel):
    age_s: Age
    usage: FrozenMap[Identifier, ByteCount]


class RateSampleView(StrictModel):
    age_s: Age
    tokens_per_s: Age
    """Generated tokens, on average since the reading before."""


class WorkloadEventView(StrictModel):
    age_s: Age
    event: StrictStr
    """An audit event without its ``workload.``, such as ``ready`` or ``stopping``."""
    reason: StrictStr | None = None


class WorkloadDetail(StrictModel):
    """``GET /workloads/{id}``: what ballastd saw of one workload since the daemon started.

    Kept in memory only and bounded, for people. Samples and events are oldest first."""

    workload: WorkloadSummary
    running_for_s: Age | None = None
    """Since it was ready. Only while it runs."""
    peak: FrozenMap[Identifier, ByteCount]
    """The most measured per memory domain; without what was not measured."""
    memory: tuple[MemorySampleView, ...]
    rates: tuple[RateSampleView, ...]
    events: tuple[WorkloadEventView, ...]


class EvictedForView(StrictModel):
    """For whom a workload was stopped: the ids that ``GET /status`` shows anyway, no owner."""

    kind: Literal["workload", "reservation", "operator"]
    id: Identifier | None = None
    spec_name: Identifier | None = None


class EndingView(StrictModel):
    """How the last workload of a profile ended, since the daemon started."""

    spec_name: Identifier
    workload_id: Identifier
    outcome: Literal["stopped", "evicted", "failed"]
    """``evicted``: stopped for another workload or by the operator, whoever held it."""
    reason: StrictStr | None = None
    """``evicted`` means that other work needed the memory."""
    evicted_for: EvictedForView | None = None
    """That other work, or the operator. It may have ended since."""
    retry_after_s: Annotated[float, Strict(), Field(ge=0)] | None = None
    """Until then it starts only if it fits without evicting another."""
    age_s: Annotated[float, Strict(), Field(ge=0)]


class SwapView(StrictModel):
    """Swap of the whole host (Linux and macOS)."""

    total_bytes: ByteCount
    used_bytes: ByteCount
    in_bytes_per_s: Age | None = None
    """Read back into memory lately (``None``: not known yet)."""
    out_bytes_per_s: Age | None = None


class PoolHeadroomView(StrictModel):
    pool: Identifier
    kind: Annotated[PoolKind, Field(strict=False), BeforeValidator(enum_input)]
    domains: tuple[Identifier, ...] = ()
    """The memory domains, as in a workload's ``charges``, that take from this pool."""
    capacity_bytes: ByteCount | None = None
    """Physical size of the pool (``None`` only from daemons before 0.2.0)."""
    floor_bytes: ByteCount
    observed_available_bytes: ByteCount | None
    """``MemAvailable`` (or free VRAM) in the last sweep: running jobs already used the rest."""
    release_credit_bytes: ByteCount
    debt_bytes: ByteCount
    """Outstanding workload charges."""
    observed_headroom_bytes: SignedBytes | None = None
    """``observed_available + release_credit - debt``: before reservations, telemetry only."""
    headroom_bytes: SignedBytes | None
    """What every admission uses: ``observed_headroom_bytes - reservation_debt_bytes``.

    Exact while ``unattributed_reserved_bytes`` is 0 and every reservation is measured,
    else a lower bound. Unclamped: negative means the pool is overcommitted."""
    admissible_bytes: SignedBytes | None = None
    """``headroom_bytes - floor_bytes``: largest new charge that fits without eviction
    (unclamped: negative means headroom is below the floor)."""
    reserved_bytes: ByteCount = 0
    """Nominal size of all active memory reservations."""
    reservation_debt_bytes: ByteCount | None = None
    """The part of ``reserved_bytes`` not in use yet, as far as that can be measured. This
    is what ``headroom_bytes`` subtracts."""
    unattributed_reserved_bytes: ByteCount | None = None
    """The part of ``reserved_bytes`` without a cgroup or PID: always owed in full, so once
    its job allocates, that memory is counted twice."""
    settling_bytes: ByteCount = 0
    """The part of ``debt_bytes`` owed by starting workloads."""
    workload_used_bytes: ByteCount = 0
    """Measured usage of the workloads."""
    other_used_bytes: ByteCount | None = None
    """``capacity - observed_available`` without the measured usage of workloads and
    reservations, never below 0."""
    cache_bytes: ByteCount | None = None
    """File cache the kernel would give back, already part of the available memory
    (the host pool on Linux only)."""
    level: Level = "unknown"
    swap: SwapView | None = None
    """Only of the pool of the host's memory, and only if there is swap. macOS makes swap
    files as it needs them, so there it may be 0 of 0."""

    @classmethod
    def from_ledger(
        cls,
        ph: PoolHeadroom,
        kind: PoolKind,
        domains: tuple[str, ...],
        *,
        level: Level,
        cache: int | None,
        swap: SwapView | None = None,
        commit_admissible: int | None = None,
        commit_unobserved: bool = False,
    ) -> PoolHeadroomView:
        return cls(
            pool=ph.pool_id,
            kind=kind,
            domains=domains,
            capacity_bytes=ph.capacity,
            floor_bytes=ph.floor,
            observed_available_bytes=ph.observed_available,
            release_credit_bytes=ph.release_credit,
            debt_bytes=ph.debt,
            observed_headroom_bytes=ph.observed_headroom,
            headroom_bytes=ph.headroom,
            admissible_bytes=None
            if commit_unobserved
            else ph.admissible
            if ph.admissible is None or commit_admissible is None
            else min(ph.admissible, commit_admissible),
            reserved_bytes=ph.reserved,
            reservation_debt_bytes=ph.reservation_debt,
            unattributed_reserved_bytes=ph.unattributed,
            settling_bytes=ph.settling,
            workload_used_bytes=ph.workload_used,
            other_used_bytes=ph.other_used,
            cache_bytes=cache,
            level=level,
            swap=swap,
        )


class PoolPlanView(StrictModel):
    pool: Identifier
    required_bytes: ByteCount
    """Safety floor plus the workload's charge on this pool."""
    headroom_bytes: SignedBytes | None
    recovered_bytes: ByteCount
    projected_bytes: SignedBytes | None
    satisfied: StrictBool


class ReusableInstance(StrictModel):
    workload_id: Identifier
    limiting_pool: Identifier
    headroom_bytes: SignedBytes


class PlanResponse(StrictModel):
    placement_group: Identifier | None = None
    reusable: ReusableInstance | None = None
    workload: Identifier
    feasible: StrictBool
    needs_eviction: StrictBool
    victims: tuple[Identifier, ...]
    dependants: tuple[Identifier, ...] = ()
    """Other active workloads that use one of the victims (``depends_on``)."""
    reasons: tuple[StrictStr, ...]
    pools: tuple[PoolPlanView, ...]
    summary: StrictStr
    thrashing: StrictBool | None = None
    """``None`` when the guard of this host is off."""
    thrash_reason: StrictStr | None = None
    observation_error: StrictStr | None = None
    """Set if a fresh probe sweep failed; the plan then uses the last observation."""
    startup_warning: StrictStr | None = None
    """Why its own server may refuse to start although the plan fits. Left out if there is
    nothing to say: a linked dashboard before 0.6.0 refuses a plan with a field it does not know."""

    retry_after_s: Annotated[float, Strict(), Field(ge=0)] | None = None
    """It was evicted itself a moment ago and may not evict others before. Left out likewise."""

    commit: CommitPlanView | None = None
    """Only on a host with an enforced commit limit. Left out likewise."""

    @model_serializer(mode="wrap")
    def _without_empty_warning(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.startup_warning is None:
            data.pop("startup_warning", None)
        if self.retry_after_s is None:
            data.pop("retry_after_s", None)
        if self.commit is None:
            data.pop("commit", None)
        return data


class ReclaimView(StrictModel):
    """An idle workload that the plan would stop."""

    workload_id: Identifier
    owner: Identifier
    idle_s: Annotated[float, Strict(), Field(ge=0)]
    frees: FrozenMap[Identifier, ByteCount]
    """Per pool, once its release is verified."""
    dependants: tuple[Identifier, ...] = ()


class KeptView(StrictModel):
    workload_id: Identifier
    reason: StrictStr
    code: KeptCode | None = None
    """``None`` only from daemons before 0.5.3."""


class AdviceView(StrictModel):
    """Something worth knowing; nothing is changed by it."""

    kind: AdviceKind
    workload_id: Identifier | None = None
    spec_name: Identifier | None = None
    pool: Identifier | None = None
    bytes: ByteCount | None = None
    suggested_bytes: ByteCount | None = None
    reason: StrictStr


class OptimisePlanResponse(StrictModel):
    """``POST /optimise/plan``. Nothing is stopped until the plan is applied."""

    plan_id: Identifier | None
    """``None`` if there is nothing to stop. Valid once, for ``expires_in_s``."""
    expires_in_s: StrictFloat
    reclaim: tuple[ReclaimView, ...]
    frees: FrozenMap[Identifier, ByteCount]
    kept: tuple[KeptView, ...]
    """Every other running workload."""
    level: Level = "unknown"
    """The worst level of the pools."""
    advice: tuple[AdviceView, ...] = ()


class OptimiseApplyResponse(StrictModel):
    stopped: tuple[Identifier, ...]
    """Their memory is verified free."""
    skipped: tuple[KeptView, ...]
    """Not touched, for instance because they were used since the plan."""
    failed: tuple[KeptView, ...]
    """Told to stop, but their memory still counts as taken."""


class PsiView(StrictModel):
    enabled: StrictBool
    """Whether pressure can stop new starts (PSI on Linux, the guard of macOS)."""
    thrashing: StrictBool | None = None
    reason: StrictStr | None = None
    some_avg10: StrictFloat | None = None
    full_avg10: StrictFloat | None = None
    some_limit: StrictFloat | None = None
    """New starts stop at this ``some_avg10``."""
    full_limit: StrictFloat | None = None
    level: PressureLevel | None = None
    """The kernel's own memory pressure (macOS only)."""
    available_percent: Annotated[StrictInt, Field(ge=0, le=100)] | None = None
    """The share of memory that the kernel counts as available (macOS only)."""
    errors: tuple[StrictStr, ...] = ()


class GuardSignalView(StrictModel):
    name: HostSignal
    label: StrictStr
    unit: SignalUnit
    state: SignalState
    value: StrictFloat | None = None
    limit: StrictFloat | None = None
    detail: StrictStr | None = None


class ProgramView(StrictModel):
    name: StrictStr
    rss_bytes: ByteCount
    """Added up, so an upper bound: forked processes share memory."""
    processes: StrictInt


class PressureGuardView(StrictModel):
    """The guard of a macOS host: what it looks at, and which limits hold."""

    enforced: StrictBool
    refusing: StrictBool
    reason: StrictStr | None = None
    signals: tuple[GuardSignalView, ...]
    heavy_programs: tuple[ProgramView, ...] = ()
    """Programs that ballastd did not start (only with ``heavy_watch``)."""


class LinkListenerView(StrictModel):
    """Why no other machine can connect here now. The address is not told: this is open to
    everybody who may read the status."""

    state: Literal["retrying", "closed"]
    reason: StrictStr | None = None
    errno: StrictInt | None = None
    errno_name: StrictStr | None = None
    tries: StrictInt = 0


class RecoveryActionView(StrictModel):
    workload_id: Identifier
    previous: _State
    outcome: StrictStr
    state: _State
    detail: StrictStr = ""


class CheckView(StrictModel):
    ok: StrictBool
    detail: StrictStr = ""


class ReservationView(StrictModel):
    reservation_id: Identifier
    pool: Identifier
    bytes: PositiveBytes
    owner: Identifier
    label: StrictStr | None = None
    ttl_s: PositiveSeconds
    created_at_ns: TimestampNs
    renewed_at_ns: TimestampNs
    expires_at_ns: TimestampNs
    """Daemon monotonic clock; use ``expires_in_s`` for a relative deadline."""
    expires_in_s: StrictFloat
    attribution: Attribution = "unattributed"
    """``cgroup`` or ``pid``: its usage is measured. ``unattributed``: held in full."""
    cgroup: CgroupPath | None = None
    pid: Pid | None = None
    usage_bytes: ByteCount | None = None
    """Used by its target in the last sweep (``None``: unattributed or not measured)."""
    debt_bytes: ByteCount | None = None
    """What it still withholds from headroom: ``max(0, bytes - usage_bytes)``."""
    attribution_problem: StrictStr | None = None
    """Why a requested attribution failed, if any."""
    identity: OwnerIdentity | None = None
    """Who it is for, as its caller says. Not verified."""
    identified: StrictBool = False
    """Whether that names a thread, a run or a job."""


class ReservationCoverage(StrictModel):
    """How many reservations say who they are for, and of how many the memory is measured.
    Two different questions: neither follows from the other."""

    active: StrictInt
    identified: StrictInt
    attributed: StrictInt
    """Those with a verified cgroup or process."""
    measured: StrictInt
    """Those whose usage the last sweep knows. All others are held in full."""
    created_since_start: StrictInt
    identified_since_start: StrictInt
    attributed_since_start: StrictInt


class OwnershipResponse(StrictModel):
    settings: OwnershipSettings
    sources: FrozenMap[StrictStr, Source]
    problem: StrictStr | None = None
    """Why saved changes could not be used at the start."""


class ReserveResponse(StrictModel):
    waited: StrictBool
    wait_ms: StrictFloat
    reservation: ReservationView
    evicted: tuple[Identifier, ...]
    plan: PlanResponse | None
    """The eviction plan that was executed, if any (``workload`` is the reservation id)."""


class DrainedLeaseView(StrictModel):
    lease_id: Identifier
    workload_id: Identifier
    owner: Identifier


class DrainErrorView(StrictModel):
    kind: Literal["lease", "reservation"]
    id: Identifier
    workload_id: Identifier | None = None
    code: NonEmptyStr
    message: StrictStr


class DrainResponse(StrictModel):
    ok: StrictBool
    """``True`` iff ``errors`` is empty."""
    released_leases: tuple[DrainedLeaseView, ...]
    released_reservations: tuple[Identifier, ...]
    stopped_workloads: tuple[Identifier, ...]
    """Workload ids that were running and whose release was verified."""
    errors: tuple[DrainErrorView, ...]


class ReadyResponse(StrictModel):
    ready: StrictBool
    checks: FrozenMap[StrictStr, CheckView]


TotalBytes = Annotated[int, Strict(), Field(ge=0, le=2**80)]
"""Over several pools together, so more than one of them may have."""


class QueuedView(StrictModel):
    """One request that waits. Times are ages, as the clocks of two machines differ."""

    id: Identifier
    kind: Literal["workload", "reservation"]
    stage: Literal["room", "start"]
    """``room``: waits for memory. ``start``: has it, and waits for the startup slot."""
    name: StrictStr | None = None
    """The profile, or the label of the reservation."""
    owner: StrictStr
    pools: tuple[Identifier, ...]
    bytes: TotalBytes
    priority: StrictInt
    estimate_s: StrictFloat | None = None
    waited_s: StrictFloat
    gives_up_in_s: StrictFloat | None = None
    is_turn: StrictBool
    passed: StrictBool = False
    """It holds nobody up now: it does not fit, and the settings let others pass it."""


class ShareView(StrictModel):
    """What an owner has had already. Only under the policy ``fair_share``."""

    owner: StrictStr
    held_bytes: TotalBytes
    served_ago_s: StrictFloat | None = None


class QueueView(StrictModel):
    policy: StrictStr
    ageing_s: StrictFloat
    backfill: StrictBool
    waiting: tuple[QueuedView, ...] = ()
    """The next one first."""
    shares: tuple[ShareView, ...] = ()


class StatusResponse(StrictModel):
    auto_optimise: AutoMode = "off"
    auto_history: tuple[StrictStr, ...] = ()
    auto_settings: AutoSettings | None = None
    display_name: StrictStr
    version: StrictStr
    driver: StrictStr
    boot_id: StrictStr
    generation: StrictInt
    pools: tuple[PoolHeadroomView, ...]
    workloads: tuple[WorkloadSummary, ...]
    """Every charged (active) workload."""
    leases: tuple[LeaseView, ...]
    starting: FrozenMap[Identifier, tuple[Identifier, ...]]
    stopping: tuple[Identifier, ...]
    inflight: tuple[Identifier, ...]
    unverified: FrozenMap[Identifier, StrictStr]
    inconsistent: StrictStr | None
    psi: PsiView
    recovery: tuple[RecoveryActionView, ...]
    """What startup crash recovery did."""
    reservations: tuple[ReservationView, ...] = ()
    """Active memory reservations (their bytes are each pool's ``reserved_bytes``)."""
    reservation_coverage: ReservationCoverage | None = None
    last_sweep_at: NonEmptyStr | None = None
    """When the figures above were observed (UTC, ISO 8601)."""
    last_sweep_age_s: Annotated[float, Strict(), Field(ge=0)] | None = None
    last_sweep_error: StrictStr | None = None
    """Why the most recent sweep failed, periodic or for a request (``None``: it succeeded).
    The figures are then those of the last good one."""
    sweep_stale: StrictBool = False
    """The last good sweep is too old to trust (``/ready`` fails as well)."""
    host_os: StrictStr | None = None
    """Operating system, kernel release and architecture of the daemon's host."""
    endings: tuple[EndingView, ...] = ()
    """The last one per profile; the daemon forgets them when it restarts."""
    measurement_problem: StrictStr | None = None
    """Why the unified-memory GPU usage in the last sweep was incomplete."""
    queue: QueueView | None = None
    """Left out while nobody waits and there is no order, for the same reason as ``commit``."""
    commit: CommitView | None = None
    """Only on a host with a commit limit (Windows). Left out elsewhere: a linked dashboard of
    an earlier version refuses a status with a field it does not know."""
    pressure_guard: PressureGuardView | None = None
    """Only on macOS. Left out elsewhere, likewise."""
    link_listener: LinkListenerView | None = None
    """Only while the listener for other machines is configured and cannot listen."""
    telemetry_problem: StrictStr | None = None
    """Only while the crash log cannot be written."""

    @model_serializer(mode="wrap")
    def _without_absent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for name in ("commit", "queue", "pressure_guard", "link_listener", "telemetry_problem"):
            if getattr(self, name) is None:
                data.pop(name, None)
        return data


class AboutResponse(StrictModel):
    """``GET /about``: the installation, and what the caller may do with it."""

    version: StrictStr
    commit: StrictStr | None = None
    """Only if it was installed from git."""
    driver: StrictStr
    host_os: StrictStr
    access: Literal["open", "read", "control"]
    """``open``: no tokens are configured. ``read``: the token cannot change anything."""


class HostActivityView(StrictModel):
    """``None``: not measured on this system, or not yet."""

    cpu_percent: StrictFloat | None = None
    """Of all CPUs together."""
    net_received_bytes_per_s: StrictFloat | None = None
    """All hardware network interfaces together."""
    net_sent_bytes_per_s: StrictFloat | None = None


class LoadedModelView(StrictModel):
    name: StrictStr
    bytes: ByteCount | None = None
    vram_bytes: ByteCount | None = None


class WorkloadActivityView(StrictModel):
    """What the model server of a workload reports; ``None`` is what it does not."""

    workload_id: Identifier
    source: Literal["vllm", "ollama"]
    generated_tokens_per_s: StrictFloat | None = None
    prompt_tokens_per_s: StrictFloat | None = None
    generated_tokens: StrictFloat | None = None
    """Since its server started."""
    prompt_tokens: StrictFloat | None = None
    requests_running: StrictFloat | None = None
    requests_waiting: StrictFloat | None = None
    kv_cache_percent: StrictFloat | None = None
    models: tuple[LoadedModelView, ...] | None = None


class ActivityResponse(StrictModel):
    """``GET /activity``: live figures for people. No decision of the daemon uses them."""

    host: HostActivityView
    workloads: tuple[WorkloadActivityView, ...]
    """Running workloads with ``[workloads.metrics]`` whose server answered."""


class AcquireResponse(StrictModel):
    workload_id: Identifier
    lease: LeaseView
    evicted: tuple[Identifier, ...]
    plan: PlanResponse | None


class ProfileView(StrictModel):
    placement_group: Identifier | None = None
    placement_targets: tuple[TargetFingerprint, ...] | None = None
    name: Identifier
    description: StrictStr | None = None
    driver: WorkloadDriver = "process"
    charges: FrozenMap[Identifier, ByteCount]
    argv: tuple[StrictStr, ...]
    """The command, for people: what looks like a secret is replaced, and a home folder is ``~``
    (:mod:`ballastd.masking`)."""
    startup_timeout_s: PositiveSeconds
    stop_grace_s: PositiveSeconds
    ttl_s: PositiveSeconds | None
    idle_ttl_s: PositiveSeconds | None
    priority: StrictInt
    evictable: StrictBool
    reclaim_idle: StrictBool = True
    """``ballast optimise`` may offer to stop it while it is idle."""
    active: tuple[Identifier, ...] = ()
    """Charged workloads currently running this profile."""
    depends_on: tuple[Identifier, ...] = ()
    readiness: ReadinessProbe | None = None
    """The probe that must pass before a workload of this profile is ``running``."""
    acquire_timeout_s: Annotated[float, Strict(), Field(gt=0)] | None = None
    """Upper bound on how long ``POST /leases`` for this profile can take
    (admission, evictions, startup gate, readiness and a failed start's stop):
    a client timeout at least this long never gives up on a request the daemon
    is still serving."""
