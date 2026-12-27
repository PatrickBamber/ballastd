"""Orchestrator error types (all :class:`~ballastd.errors.BallastError` subclasses)."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, ClassVar, Protocol

from ballastd.errors import BallastError, LeaseError

if TYPE_CHECKING:
    from ballastd.orchestrator.evictions import Evicted
    from ballastd.orchestrator.planner import EvictionPlan

__all__ = [
    "AdmissionTimeout",
    "DrainNotApproved",
    "Draining",
    "EvictionFailed",
    "EvictionNotApproved",
    "InsufficientMemory",
    "LeaseEvicted",
    "OrchestratorError",
    "OrchestratorInconsistent",
    "QueuedBehind",
    "RecentlyEvicted",
    "RecoveryBlocked",
    "Shortage",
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


class Refusal(Protocol):
    """The verdict of an admission guard."""

    @property
    def reason(self) -> str: ...


class ThrashDetected(OrchestratorError):
    """Admission refused: the host is thrashing (PSI stall or refault storm), or macOS is
    short of memory, compressor segments, swap or disk space for it."""

    code: ClassVar[str] = "memory_thrashing"

    def __init__(self, verdict: Refusal) -> None:
        self.verdict = verdict
        super().__init__(f"admission blocked: {verdict.reason}")


@dataclass(frozen=True, slots=True)
class Shortage:
    """Why a reservation did not fit just now. The pool is large enough for it, so the same
    request may fit once other work gives memory back."""

    pool: str
    requested_bytes: int
    admissible_bytes: int | None
    """The largest reservation that would have fit without an eviction."""
    waited_s: float
    retry_after_s: float


class InsufficientMemory(OrchestratorError):
    """No eviction plan can make room for the request; nothing was stopped."""

    code: ClassVar[str] = "insufficient_memory"

    def __init__(
        self,
        workload_id: str,
        plan: EvictionPlan,
        *,
        detail: str | None = None,
        shortage: Shortage | None = None,
    ) -> None:
        self.workload_id = workload_id
        self.plan = plan
        self.shortage = shortage
        super().__init__(f"{workload_id}: {detail or plan.describe()}")

    def details(self) -> list[dict[str, object]]:
        """For a reservation: what would fit now, and when to ask again."""
        return [] if self.shortage is None else [asdict(self.shortage)]


class QueuedBehind(OrchestratorError):
    """Others that wait are ahead of it, by the queue policy in force; nothing was stopped."""

    code: ClassVar[str] = "queue_ahead"

    def __init__(self, request_id: str, policy: str, ahead: int) -> None:
        self.policy = policy
        self.ahead = ahead
        self.retry_after_s = 1.0
        super().__init__(
            f"{request_id}: {ahead} waiting request(s) are ahead of it (queue policy "
            f"{policy!r}); ask again, or wait in the queue with wait_s"
        )

    def details(self) -> list[dict[str, object]]:
        return [{"policy": self.policy, "ahead": self.ahead, "retry_after_s": self.retry_after_s}]


class EvictionFailed(OrchestratorError):
    """A victim's release could not be verified; the request was rolled back."""

    code: ClassVar[str] = "eviction_failed"


class DrainNotApproved(OrchestratorError):
    """Something is held that the caller did not approve; nothing was ended."""

    code: ClassVar[str] = "drain_not_approved"

    def __init__(self, ids: Collection[str]) -> None:
        super().__init__(f"nothing was drained: also held now: {', '.join(sorted(ids))}")


def _seconds(retry_after_s: float | None) -> str:
    return "" if retry_after_s is None else f" Retry after {math.ceil(retry_after_s)} s."


def _facts(evicted: Evicted, retry_after_s: float | None) -> list[dict[str, object]]:
    return [
        {
            "workload": evicted.spec_name,
            "workload_id": evicted.workload_id,
            "reason": evicted.reason,
            "retry_after_s": retry_after_s,
            "evicted_for": None if evicted.cause is None else asdict(evicted.cause),
        }
    ]


class LeaseEvicted(LeaseError):
    """The daemon stopped the workload of this lease, and the lease ended with it."""

    code: ClassVar[str] = "lease_evicted"

    def __init__(self, evicted: Evicted, now_ns: int, cooling: Evicted | None = None) -> None:
        """``cooling`` is what its profile waits for, which may be another, later stop."""
        self.evicted = evicted
        latest = cooling if cooling is not None and evicted.cooldown_s else evicted
        self.retry_after_s = latest.retry_after_s(now_ns)
        super().__init__(
            f"{evicted.describe()}, which ended lease {evicted.lease_id}. "
            f"Do not start it again right away.{_seconds(self.retry_after_s)}"
        )

    def details(self) -> list[dict[str, object]]:
        return _facts(self.evicted, self.retry_after_s)


class RecentlyEvicted(OrchestratorError):
    """It was evicted a moment ago and would now evict others in turn; nothing was stopped."""

    code: ClassVar[str] = "recently_evicted"

    def __init__(self, evicted: Evicted, victims: Iterable[str], now_ns: int) -> None:
        self.evicted = evicted
        self.retry_after_s = evicted.retry_after_s(now_ns)
        super().__init__(
            f"{evicted.describe()}. Until its cooldown ends it starts only if it fits, and now it "
            f"would stop {', '.join(sorted(victims))}.{_seconds(self.retry_after_s)}"
        )

    def details(self) -> list[dict[str, object]]:
        return _facts(self.evicted, self.retry_after_s)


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
