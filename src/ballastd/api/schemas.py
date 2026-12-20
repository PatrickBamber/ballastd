"""Request/response schemas for the local HTTP API (and the MCP tools built on it).

Every request model forbids unknown fields, so a client sending e.g.
``dryRun`` or ``estimated_gb`` gets a validation error (HTTP 422) instead of
having the field silently ignored.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, Field

from ballastd.ledger import PoolHeadroom
from ballastd.lifecycle import WorkloadState
from ballastd.strict import (
    ByteCount,
    Identifier,
    NonEmptyStr,
    PositiveSeconds,
    SignedBytes,
    StrictModel,
    TimestampNs,
    require_sequence,
)
from ballastd.topology import PoolKind

__all__ = [
    "AcquireRequest",
    "ErrorResponse",
    "HeadroomResponse",
    "LeaseView",
    "PoolHeadroomView",
    "ReleaseRequest",
    "RenewRequest",
    "WorkloadView",
]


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


# -- responses -------------------------------------------------------------------


class LeaseView(StrictModel):
    lease_id: Identifier
    workload_id: Identifier
    owner: Identifier
    state: Annotated[WorkloadState, Field(strict=False)]
    armed_at_ns: TimestampNs | None
    expires_at_ns: TimestampNs | None


class WorkloadView(StrictModel):
    workload_id: Identifier
    spec_name: Identifier
    state: Annotated[WorkloadState, Field(strict=False)]
    charges: dict[Identifier, ByteCount]
    usage: dict[Identifier, ByteCount]


class PoolHeadroomView(StrictModel):
    pool: Identifier
    kind: Annotated[PoolKind, Field(strict=False)]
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
            observed_available_bytes=ph.observed_available,
            release_credit_bytes=ph.release_credit,
            debt_bytes=ph.debt,
            headroom_bytes=ph.headroom,
        )


class HeadroomResponse(StrictModel):
    pools: Annotated[tuple[PoolHeadroomView, ...], BeforeValidator(require_sequence)]


class ErrorResponse(StrictModel):
    code: NonEmptyStr
    message: str
