"""Request/response schemas for the local HTTP API (and the MCP tools built on it).

Every request model forbids unknown fields, so a client sending e.g.
``dryRun`` or ``estimated_gb`` gets a validation error (HTTP 422) instead of
having the field silently ignored.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from ballastd.ledger import PoolHeadroom
from ballastd.lifecycle import WorkloadState
from ballastd.strict import (
    ByteCount,
    FrozenMap,
    Identifier,
    NonEmptyStr,
    PositiveSeconds,
    SignedBytes,
    StrictModel,
    TimestampNs,
    enum_input,
    require_sequence,
)
from ballastd.topology import PoolKind
from ballastd.workload import WorkloadDriver

__all__ = [
    "AcquireRequest",
    "AcquireResponse",
    "ActivateRequest",
    "CheckView",
    "ErrorDetail",
    "ErrorEnvelope",
    "ErrorResponse",
    "HeadroomResponse",
    "LeaseView",
    "NoArguments",
    "OwnerRequest",
    "PlanRequest",
    "PlanResponse",
    "PoolHeadroomView",
    "PoolPlanView",
    "ProfileView",
    "PsiView",
    "ReadyResponse",
    "RecoveryActionView",
    "ReleaseBody",
    "ReleaseRequest",
    "RenewRequest",
    "StatusResponse",
    "StopRequest",
    "WorkloadSummary",
    "WorkloadView",
]

_State = Annotated[WorkloadState, Field(strict=False), BeforeValidator(enum_input)]


# -- requests --------------------------------------------------------------------


class AcquireRequest(StrictModel):
    """Ask for a configured workload to be started and leased to ``owner``."""

    workload: Identifier
    owner: Identifier
    ttl_s: PositiveSeconds | None = None
    idle_ttl_s: PositiveSeconds | None = None


class RenewRequest(StrictModel):
    lease_id: Identifier
    owner: Identifier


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
    ttl_s: PositiveSeconds | None = None
    idle_ttl_s: PositiveSeconds | None = None


class StopRequest(StrictModel):
    """Optional body of ``POST /workloads/{workload_id}/stop``."""

    wait: StrictBool = True


class NoArguments(StrictModel):
    """Tools that take no arguments still reject unknown ones."""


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


class WorkloadSummary(StrictModel):
    workload_id: Identifier
    spec_name: Identifier
    owner: Identifier
    state: _State
    charges: FrozenMap[Identifier, ByteCount]
    usage: FrozenMap[Identifier, ByteCount] = Field(default_factory=dict)
    lease_id: Identifier | None = None


class WorkloadView(StrictModel):
    workload_id: Identifier
    spec_name: Identifier
    state: _State
    charges: FrozenMap[Identifier, ByteCount]
    usage: FrozenMap[Identifier, ByteCount]


class PoolHeadroomView(StrictModel):
    pool: Identifier
    kind: Annotated[PoolKind, Field(strict=False), BeforeValidator(enum_input)]
    floor_bytes: ByteCount
    observed_available_bytes: ByteCount | None
    release_credit_bytes: ByteCount
    debt_bytes: ByteCount
    headroom_bytes: SignedBytes | None
    """Unclamped: negative means the pool is overcommitted."""

    @classmethod
    def from_ledger(cls, ph: PoolHeadroom, kind: PoolKind) -> PoolHeadroomView:
        return cls(
            pool=ph.pool_id,
            kind=kind,
            floor_bytes=ph.floor,
            observed_available_bytes=ph.observed_available,
            release_credit_bytes=ph.release_credit,
            debt_bytes=ph.debt,
            headroom_bytes=ph.headroom,
        )


class HeadroomResponse(StrictModel):
    pools: Annotated[tuple[PoolHeadroomView, ...], BeforeValidator(require_sequence)]


class PoolPlanView(StrictModel):
    pool: Identifier
    required_bytes: ByteCount
    """Safety floor plus the workload's charge on this pool."""
    headroom_bytes: SignedBytes | None
    recovered_bytes: ByteCount
    projected_bytes: SignedBytes | None
    satisfied: StrictBool


class PlanResponse(StrictModel):
    workload: Identifier
    feasible: StrictBool
    needs_eviction: StrictBool
    victims: tuple[Identifier, ...]
    reasons: tuple[StrictStr, ...]
    pools: tuple[PoolPlanView, ...]
    summary: StrictStr
    thrashing: StrictBool | None = None
    """``None`` when the PSI guard is disabled."""
    thrash_reason: StrictStr | None = None
    observation_error: StrictStr | None = None
    """Set if a fresh probe sweep failed; the plan then uses the last observation."""


class PsiView(StrictModel):
    enabled: StrictBool
    thrashing: StrictBool | None = None
    reason: StrictStr | None = None
    some_avg10: StrictFloat | None = None
    full_avg10: StrictFloat | None = None
    errors: tuple[StrictStr, ...] = ()


class RecoveryActionView(StrictModel):
    workload_id: Identifier
    previous: _State
    outcome: StrictStr
    state: _State
    detail: StrictStr = ""


class CheckView(StrictModel):
    ok: StrictBool
    detail: StrictStr = ""


class ReadyResponse(StrictModel):
    ready: StrictBool
    checks: FrozenMap[StrictStr, CheckView]


class StatusResponse(StrictModel):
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


class AcquireResponse(StrictModel):
    workload_id: Identifier
    lease: LeaseView
    evicted: tuple[Identifier, ...]
    plan: PlanResponse | None


class ProfileView(StrictModel):
    name: Identifier
    driver: WorkloadDriver = "process"
    charges: FrozenMap[Identifier, ByteCount]
    argv: tuple[StrictStr, ...]
    startup_timeout_s: PositiveSeconds
    stop_grace_s: PositiveSeconds
    ttl_s: PositiveSeconds | None
    idle_ttl_s: PositiveSeconds | None
    priority: StrictInt
    evictable: StrictBool
    active: tuple[Identifier, ...] = ()
    """Charged workloads currently running this profile."""


class ErrorDetail(StrictModel):
    loc: tuple[StrictStr | StrictInt, ...]
    msg: StrictStr
    type: StrictStr


class ErrorResponse(StrictModel):
    code: NonEmptyStr
    message: StrictStr
    details: tuple[ErrorDetail, ...] = ()


class ErrorEnvelope(StrictModel):
    error: ErrorResponse
