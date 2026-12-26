"""Exception hierarchy.

Every error raised deliberately by ballastd derives from :class:`BallastError`
so callers (HTTP layer, CLI, MCP server) can map them to stable error codes.
Validation of untrusted input is *not* in this hierarchy: it surfaces as
:class:`pydantic.ValidationError` (HTTP 422 semantics). Internal invariants
(clock ordering, lifecycle, persistence) never raise ``ValidationError``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from ballastd.ledger import GateDecision

__all__ = [
    "AlreadyReleased",
    "BallastError",
    "ConfigError",
    "DriverError",
    "DuplicateWorkload",
    "GateClosed",
    "InvalidSweep",
    "InvalidTransition",
    "LaunchRejected",
    "LeaseAlreadyArmed",
    "LeaseAlreadyBound",
    "LeaseConflict",
    "LeaseError",
    "LeaseExpired",
    "LeaseOwnerMismatch",
    "LeaseTimeError",
    "LedgerError",
    "PlatformUnsupportedError",
    "ProbeError",
    "ReservationConflict",
    "ReservationError",
    "ReservationExpired",
    "ReservationInvalid",
    "ReservationOwnerMismatch",
    "ScopeGone",
    "StaleObservation",
    "StateStoreBusy",
    "StateStoreConflict",
    "StateStoreCorrupt",
    "StateStoreError",
    "StateStoreExists",
    "StateStoreLocked",
    "StateStoreMissing",
    "StateStoreSchemaMismatch",
    "StateStoreUnavailable",
    "SwitchLocked",
    "TopologyError",
    "UnknownDomain",
    "UnknownLease",
    "UnknownPlan",
    "UnknownPool",
    "UnknownReservation",
    "UnknownWorkload",
    "UnsatisfiableCharge",
]


class BallastError(Exception):
    """Base class for all deliberate ballastd errors."""

    code: ClassVar[str] = "ballast_error"
    retry_after_s: float | None = None
    """Before this many seconds have passed, the same request is refused again."""

    def details(self) -> list[dict[str, object]]:
        """Facts for programs, next to the message."""
        return []


class ConfigError(BallastError):
    """The configuration file could not be read or decoded (not a schema error)."""

    code: ClassVar[str] = "config_error"


class PlatformUnsupportedError(BallastError):
    """This host OS lacks a facility the operation needs (e.g. Unix sockets on Windows).

    The client commands work everywhere; the local daemon needs Linux, macOS or
    Windows, and the service manager integration Linux or macOS.
    """

    code: ClassVar[str] = "platform_unsupported"


# -- lifecycle ---------------------------------------------------------------


class InvalidTransition(BallastError):
    code: ClassVar[str] = "invalid_transition"


# -- topology ----------------------------------------------------------------


class TopologyError(BallastError):
    code: ClassVar[str] = "topology_error"


class UnknownDomain(TopologyError):
    code: ClassVar[str] = "unknown_domain"


class UnknownPool(TopologyError):
    code: ClassVar[str] = "unknown_pool"


# -- ledger ------------------------------------------------------------------


class LedgerError(BallastError):
    code: ClassVar[str] = "ledger_error"


class UnknownWorkload(LedgerError):
    code: ClassVar[str] = "unknown_workload"


class DuplicateWorkload(LedgerError):
    code: ClassVar[str] = "duplicate_workload"


class UnsatisfiableCharge(LedgerError):
    """A workload charges more than a pool can ever provide (capacity minus floor)."""

    code: ClassVar[str] = "unsatisfiable_charge"


class AlreadyReleased(LedgerError):
    """A workload's release was already verified; memory is credited at most once."""

    code: ClassVar[str] = "already_released"


class StaleObservation(LedgerError):
    """A probe sweep is not newer than the one already applied."""

    code: ClassVar[str] = "stale_observation"


class InvalidSweep(LedgerError):
    """A probe sweep is incomplete or physically impossible; nothing was applied."""

    code: ClassVar[str] = "invalid_sweep"


class SwitchLocked(LedgerError):
    """Another workload's eviction switch owns a pool this workload needs."""

    code: ClassVar[str] = "switch_locked"


class GateClosed(LedgerError):
    """The admission or startup gate refused the request."""

    code: ClassVar[str] = "gate_closed"

    def __init__(self, decision: GateDecision) -> None:
        self.decision = decision
        parts = []
        for check in decision.blocking:
            if check.headroom is None:
                parts.append(f"{check.pool_id}: unobserved")
            else:
                parts.append(
                    f"{check.pool_id}: need {check.required} bytes, headroom {check.headroom}"
                )
        commit = decision.commit
        if commit is not None and not commit.ok:
            parts.append(
                f"commit limit (RAM + page file): need {commit.required} bytes, "
                f"headroom {commit.headroom}"
            )
        parts.extend(decision.reasons)
        super().__init__(f"{decision.workload_id} blocked: " + "; ".join(parts))


# -- leases ------------------------------------------------------------------


class UnknownPlan(BallastError):
    code: ClassVar[str] = "unknown_plan"


class LeaseError(BallastError):
    code: ClassVar[str] = "lease_error"


class UnknownLease(LeaseError):
    code: ClassVar[str] = "unknown_lease"


class LeaseOwnerMismatch(LeaseError):
    code: ClassVar[str] = "lease_owner_mismatch"


class LeaseAlreadyBound(LeaseError):
    code: ClassVar[str] = "lease_already_bound"


class LeaseAlreadyArmed(LeaseError):
    code: ClassVar[str] = "lease_already_armed"


class LeaseExpired(LeaseError):
    """The lease expired, or its process belongs to a previous boot; it cannot be revived."""

    code: ClassVar[str] = "lease_expired"


class LeaseTimeError(LeaseError):
    """A timestamp would move a lease clock backwards or out of range."""

    code: ClassVar[str] = "lease_time_error"


class LeaseConflict(LeaseError):
    """A concurrent or stale writer changed the lease first."""

    code: ClassVar[str] = "lease_conflict"


# -- memory reservations ----------------------------------------------------


class ReservationError(BallastError):
    code: ClassVar[str] = "reservation_error"


class UnknownReservation(ReservationError):
    code: ClassVar[str] = "unknown_reservation"


class ReservationOwnerMismatch(ReservationError):
    code: ClassVar[str] = "reservation_owner_mismatch"


class ReservationExpired(ReservationError):
    """The reservation expired (or belongs to a previous boot); it cannot be renewed."""

    code: ClassVar[str] = "reservation_expired"


class ReservationInvalid(ReservationError):
    """The request cannot name a reservation target (e.g. no pool on a multi-pool host)."""

    code: ClassVar[str] = "invalid_reservation"


class OwnerIdentityRequired(ReservationError):
    """This daemon only holds memory for a caller that names its thread, run or job."""

    code: ClassVar[str] = "owner_identity_required"


class ReservationConflict(ReservationError):
    """A concurrent or stale writer changed the reservation first."""

    code: ClassVar[str] = "reservation_conflict"


# -- drivers / probes --------------------------------------------------------


class DriverError(BallastError):
    code: ClassVar[str] = "driver_error"


class LaunchRejected(DriverError):
    """A definitive failure before any process was started."""


class ProbeError(BallastError):
    code: ClassVar[str] = "probe_error"


class ScopeGone(ProbeError):
    """The workload's cgroup verifiably no longer exists (confirmed absence, not a read error).

    Only this subclass may be read as "the workload uses nothing"; any other
    :class:`ProbeError` means the observation is unavailable and must fail closed.
    """

    code: ClassVar[str] = "scope_gone"


class SettingsNotSaved(BallastError):
    """The changed settings could not be written, so the old ones stay in force."""

    code: ClassVar[str] = "settings_not_saved"


class BenchError(BallastError):
    """Base for ``ballast bench`` and ``ballast tune``."""

    code: ClassVar[str] = "bench_error"


class BenchRunning(BenchError):
    """One benchmark at a time: two would measure each other."""

    code: ClassVar[str] = "bench_running"


class BenchFailed(BenchError):
    code: ClassVar[str] = "bench_failed"


class BenchOutputRefused(BenchError):
    """The folder for the results is inside a checkout of ballastd, or cannot be written to."""

    code: ClassVar[str] = "bench_output_refused"


class BenchResultMissing(BenchError):
    code: ClassVar[str] = "no_bench_result"


class BenchResultUnusable(BenchError):
    """Damaged, too old, or from another kind of machine."""

    code: ClassVar[str] = "bench_result_unusable"


class TuningChanged(BenchError):
    """What would be applied is no longer what was shown."""

    code: ClassVar[str] = "tuning_changed"


# -- state store -------------------------------------------------------------


class StateStoreError(BallastError):
    """Base for state store failures. The daemon must refuse to run on these."""

    code: ClassVar[str] = "state_store_error"


class StateStoreMissing(StateStoreError):
    code: ClassVar[str] = "state_store_missing"


class StateStoreExists(StateStoreError):
    code: ClassVar[str] = "state_store_exists"


class StateStoreCorrupt(StateStoreError):
    code: ClassVar[str] = "state_store_corrupt"


class StateStoreSchemaMismatch(StateStoreError):
    code: ClassVar[str] = "state_store_schema_mismatch"


class StateStoreBusy(StateStoreError):
    """Another writer holds the database lock beyond the busy timeout (not corruption)."""

    code: ClassVar[str] = "state_store_busy"


class StateStoreLocked(StateStoreBusy):
    """Another daemon process owns this state directory (exclusive lock held)."""

    code: ClassVar[str] = "state_store_locked"


class StateStoreUnavailable(StateStoreError):
    """I/O, permission, read-only or disk-full failure (not corruption)."""

    code: ClassVar[str] = "state_store_unavailable"


class StateStoreConflict(StateStoreError):
    """A write conflicts with existing rows (duplicate id, missing parent, broken invariant)."""

    code: ClassVar[str] = "state_store_conflict"
