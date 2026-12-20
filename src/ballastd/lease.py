"""Leases: which owner holds a workload, bound to an exact process identity.

* A lease is created when a workload is admitted and is **unarmed**: its TTL
  and idle timers do not run while the workload waits for evictions, so a
  long eviction never eats into the owner's lease.
* :func:`arm` starts the timers; the orchestrator calls it with the time at
  which eviction was verified complete (the moment the workload may start).
* :func:`bind` attaches the launched process's identity exactly once. The
  identity is ``(boot_id, pid, start_time_ticks)`` plus the cgroup, so a
  recycled PID is never mistaken for the leased process.
* :func:`renew` and :func:`check_release` are owner-checked.

All functions are pure: they return new immutable :class:`Lease` values.
"""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import Field, model_validator
from pydantic.types import Strict

from ballastd.errors import LeaseAlreadyArmed, LeaseAlreadyBound, LeaseOwnerMismatch
from ballastd.strict import Identifier, NonEmptyStr, PositiveSeconds, StrictModel, TimestampNs

__all__ = [
    "Lease",
    "ProcessIdentity",
    "arm",
    "bind",
    "check_release",
    "expires_at_ns",
    "is_expired",
    "renew",
]

_NS = 1_000_000_000


class ProcessIdentity(StrictModel):
    """Identity of a launched process that survives PID reuse.

    ``start_time_ticks`` is field 22 of ``/proc/<pid>/stat``; ``boot_id`` is
    ``/proc/sys/kernel/random/boot_id``. Together with the PID they uniquely
    identify one process instance across the host's lifetime.
    """

    boot_id: NonEmptyStr
    pid: Annotated[int, Strict(), Field(gt=0, le=2**22)]
    start_time_ticks: Annotated[int, Strict(), Field(ge=0)]
    cgroup_path: NonEmptyStr | None = None
    """cgroup v2 path relative to the unified hierarchy root, e.g. ``/ballast.slice/w1.scope``."""

    @model_validator(mode="after")
    def _cgroup_is_absolute(self) -> Self:
        if self.cgroup_path is not None and not self.cgroup_path.startswith("/"):
            raise ValueError("cgroup_path must start with '/'")
        return self

    def same_process(self, other: ProcessIdentity) -> bool:
        return (self.boot_id, self.pid, self.start_time_ticks) == (
            other.boot_id,
            other.pid,
            other.start_time_ticks,
        )


class Lease(StrictModel):
    lease_id: Identifier
    workload_id: Identifier
    owner: Identifier
    created_at_ns: TimestampNs
    ttl_s: PositiveSeconds | None = None
    """Hard lifetime, measured from arming."""
    idle_ttl_s: PositiveSeconds | None = None
    """Idle lifetime, measured from arming or the last renewal, whichever is later."""
    process: ProcessIdentity | None = None
    armed_at_ns: TimestampNs | None = None
    last_renewed_at_ns: TimestampNs | None = None

    @model_validator(mode="after")
    def _times_ordered(self) -> Self:
        if self.armed_at_ns is not None and self.armed_at_ns < self.created_at_ns:
            raise ValueError("armed_at_ns precedes created_at_ns")
        if self.last_renewed_at_ns is not None and self.last_renewed_at_ns < self.created_at_ns:
            raise ValueError("last_renewed_at_ns precedes created_at_ns")
        return self

    @property
    def armed(self) -> bool:
        return self.armed_at_ns is not None


def _require_owner(lease: Lease, owner: str) -> None:
    if owner != lease.owner:
        raise LeaseOwnerMismatch(f"lease {lease.lease_id} is not owned by {owner!r}")


def bind(lease: Lease, process: ProcessIdentity) -> Lease:
    if lease.process is not None:
        raise LeaseAlreadyBound(lease.lease_id)
    return Lease.model_validate({**lease.model_dump(), "process": process.model_dump()})


def arm(lease: Lease, *, eviction_verified_at_ns: int) -> Lease:
    """Start the lease timers once eviction for this workload is verified complete."""
    if lease.armed_at_ns is not None:
        raise LeaseAlreadyArmed(lease.lease_id)
    return Lease.model_validate({**lease.model_dump(), "armed_at_ns": eviction_verified_at_ns})


def renew(lease: Lease, *, owner: str, now_ns: int) -> Lease:
    """Owner-checked renewal; resets the idle timer (it does not arm an unarmed lease)."""
    _require_owner(lease, owner)
    return Lease.model_validate({**lease.model_dump(), "last_renewed_at_ns": now_ns})


def check_release(lease: Lease, *, owner: str) -> None:
    """Raise :class:`LeaseOwnerMismatch` unless ``owner`` may release this lease."""
    _require_owner(lease, owner)


def expires_at_ns(lease: Lease) -> int | None:
    """Earliest expiry instant, or ``None`` if unarmed or no timers are configured."""
    if lease.armed_at_ns is None:
        return None
    deadlines: list[int] = []
    if lease.ttl_s is not None:
        deadlines.append(lease.armed_at_ns + round(lease.ttl_s * _NS))
    if lease.idle_ttl_s is not None:
        idle_from = max(lease.armed_at_ns, lease.last_renewed_at_ns or 0)
        deadlines.append(idle_from + round(lease.idle_ttl_s * _NS))
    return min(deadlines) if deadlines else None


def is_expired(lease: Lease, *, now_ns: int) -> bool:
    deadline = expires_at_ns(lease)
    return deadline is not None and now_ns >= deadline
