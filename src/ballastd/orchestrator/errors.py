"""Orchestrator error types (all :class:`~ballastd.errors.BallastError` subclasses)."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, ClassVar

from ballastd.errors import BallastError

if TYPE_CHECKING:
    from ballastd.orchestrator.planner import EvictionPlan
    from ballastd.orchestrator.psi_guard import ThrashVerdict

__all__ = [
    "AdmissionTimeout",
    "DrainNotApproved",
    "Draining",
    "EvictionFailed",
    "EvictionNotApproved",
    "InsufficientMemory",
    "OrchestratorError",
    "OrchestratorInconsistent",
    "RecoveryBlocked",
    "ShuttingDown",
    "StartFailed",
    "ThrashDetected",
    "UnknownSpec",
    "WorkloadBusy",
]


class OrchestratorError(BallastError):
    code: ClassVar[str] = "orchestrator_error"


class UnknownSpec(OrchestratorError):
    code: ClassVar[str] = "unknown_spec"


class ThrashDetected(OrchestratorError):
    """Admission refused: the host is thrashing (PSI stall or refault storm)."""

    code: ClassVar[str] = "memory_thrashing"

    def __init__(self, verdict: ThrashVerdict) -> None:
        self.verdict = verdict
        super().__init__(f"admission blocked: {verdict.reason}")


class InsufficientMemory(OrchestratorError):
    """No eviction plan can make room for the request; nothing was stopped."""

    code: ClassVar[str] = "insufficient_memory"

    def __init__(self, workload_id: str, plan: EvictionPlan, *, detail: str | None = None) -> None:
        self.workload_id = workload_id
        self.plan = plan
        super().__init__(f"{workload_id}: {detail or plan.describe()}")


class EvictionFailed(OrchestratorError):
    """A victim's release could not be verified; the request was rolled back."""

    code: ClassVar[str] = "eviction_failed"


class DrainNotApproved(OrchestratorError):
    """Something is held that the caller did not approve; nothing was ended."""

    code: ClassVar[str] = "drain_not_approved"

    def __init__(self, ids: Collection[str]) -> None:
        super().__init__(f"nothing was drained: also held now: {', '.join(sorted(ids))}")


class EvictionNotApproved(OrchestratorError):
    """Making room needs victims the caller did not approve; nothing was stopped."""

    code: ClassVar[str] = "eviction_not_approved"

    def __init__(self, workload_id: str, unapproved: Iterable[str]) -> None:
        self.workload_id = workload_id
        self.unapproved = tuple(sorted(unapproved))
        super().__init__(
            f"{workload_id}: this would stop {', '.join(self.unapproved)}, "
            "which the request did not approve; plan again"
        )


class AdmissionTimeout(OrchestratorError):
    code: ClassVar[str] = "admission_timeout"


class StartFailed(OrchestratorError):
    """Launch or readiness failed; the reservation was rolled back."""

    code: ClassVar[str] = "start_failed"


class WorkloadBusy(OrchestratorError):
    """The workload is mid-admission or mid-start; retry once it settles."""

    code: ClassVar[str] = "workload_busy"


class OrchestratorInconsistent(OrchestratorError):
    """The durable store and in-memory ledger may have diverged; the engine fails closed."""

    code: ClassVar[str] = "orchestrator_inconsistent"


class RecoveryBlocked(OrchestratorError):
    """Crash recovery found state it cannot reconcile safely; the daemon must not serve."""

    code: ClassVar[str] = "recovery_blocked"


class ShuttingDown(OrchestratorError):
    """The daemon is shutting down and admits no new workloads."""

    code: ClassVar[str] = "shutting_down"


class Draining(OrchestratorError):
    """A drain is releasing everything; no new leases or reservations meanwhile."""

    code: ClassVar[str] = "draining"
