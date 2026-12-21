"""Leases: which owner holds a workload, bound to an exact process identity.

Formal correspondence (``formal/BallastdLedger.tla``): a lease is created at
admission (``Admit``: ``live`` and ``timers`` gain the workload), which only
happens after any eviction switch is verified. So the lease is created **armed**
at the reservation instant; :func:`arm` exists for leases built in two steps.

* :func:`bind` attaches the launched process's identity exactly once. The
  identity is ``(boot_id, pid, start_time_ticks)``, so a recycled PID is never
  mistaken for the leased process, plus the cgroup that contains it.
* :func:`renew` is owner-checked, refuses an expired lease (no resurrection),
  refuses a lease whose process belongs to a previous boot, and never moves a
  clock backwards.
* Every change bumps ``revision`` so the store can reject stale writers.

All functions are pure: they return new immutable :class:`Lease` values.
Clock-ordering violations raise :class:`~ballastd.errors.LeaseTimeError`.
"""

from __future__ import annotations

import re
from typing import Annotated, Final, Literal, Self

from pydantic import AfterValidator, Field, model_validator
from pydantic.types import Strict

from ballastd.errors import (
    LeaseAlreadyArmed,
    LeaseAlreadyBound,
    LeaseError,
    LeaseExpired,
    LeaseOwnerMismatch,
    LeaseTimeError,
)
from ballastd.strict import MAX_BYTES, Identifier, PositiveSeconds, StrictModel, TimestampNs

__all__ = [
    "NEVER",
    "BootId",
    "CgroupPath",
    "Lease",
    "Pid",
    "ProcessIdentity",
    "StartTimeTicks",
    "TimerChoice",
    "TimerRequest",
    "arm",
    "bind",
    "check_release",
    "expires_at_ns",
    "is_expired",
    "renew",
    "resolve_timer",
    "validate_cgroup_path",
]

#: A client's explicit "this lease timer never fires" (overrides the profile default).
NEVER: Final = "never"

#: A lease timer as a client requests it: seconds, :data:`NEVER`, or ``None``
#: (use the workload profile's default, which may itself be "no timer").
TimerChoice = float | Literal["never"] | None

#: Strict request-field form of :data:`TimerChoice` (HTTP bodies, MCP arguments).
TimerRequest = PositiveSeconds | Literal["never"] | None


def resolve_timer(choice: TimerChoice, default: float | None) -> float | None:
    """The effective timer: ``default`` for ``None``, no timer for ``"never"``."""
    if choice is None:
        return default
    if isinstance(choice, str):  # NEVER: the only string a TimerChoice may hold
        return None
    return choice


_NS = 1_000_000_000
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SEGMENT_RE = re.compile(r"[A-Za-z0-9@:_.+-]+")
#: Linux PID_MAX_LIMIT.
_PID_MAX = 2**22


def validate_cgroup_path(path: str) -> str:
    """Accept only canonical, non-root cgroup v2 paths below the hierarchy root.

    Rejects ``/`` (the root cgroup), empty segments, ``.``/``..`` traversal,
    trailing slashes and any character outside a conservative set, so a later
    join onto ``/sys/fs/cgroup`` can never escape or target the root.
    """
    if not path.startswith("/") or path == "/" or path.endswith("/"):
        raise ValueError("cgroup_path must be an absolute, non-root path without trailing '/'")
    for segment in path[1:].split("/"):
        if segment in ("", ".", "..") or _SEGMENT_RE.fullmatch(segment) is None:
            raise ValueError(f"invalid cgroup path segment {segment!r}")
    return path


def _validate_boot_id(value: str) -> str:
    if _UUID_RE.fullmatch(value) is None:
        raise ValueError("boot_id must be a canonical lowercase UUID")
    return value


BootId = Annotated[str, Strict(), AfterValidator(_validate_boot_id)]
CgroupPath = Annotated[str, Strict(), Field(max_length=4096), AfterValidator(validate_cgroup_path)]


Pid = Annotated[int, Strict(), Field(gt=0, le=_PID_MAX)]
#: Field 22 of ``/proc/<pid>/stat``; with the boot id it tells apart PID reuse.
StartTimeTicks = Annotated[int, Strict(), Field(ge=0, le=MAX_BYTES)]


class ProcessIdentity(StrictModel):
    """Identity of a launched workload process that survives PID reuse.

    ``start_time_ticks`` is field 22 of ``/proc/<pid>/stat``; ``boot_id`` is
    ``/proc/sys/kernel/random/boot_id``. Together with the PID they identify
    one process instance across the host's lifetime. ``cgroup_path`` is the
    workload's cgroup v2 scope (relative to the hierarchy root), which is the
    unit of containment, usage accounting and release verification.
    """

    boot_id: BootId
    pid: Pid
    start_time_ticks: StartTimeTicks
    cgroup_path: CgroupPath

    def same_process(self, other: ProcessIdentity) -> bool:
        """Same process *instance* (ignores cgroup membership)."""
        return (self.boot_id, self.pid, self.start_time_ticks) == (
            other.boot_id,
            other.pid,
            other.start_time_ticks,
        )

    def same_containment(self, other: ProcessIdentity) -> bool:
        """Same instance *and* still in the same cgroup: required before managing it."""
        return self.same_process(other) and self.cgroup_path == other.cgroup_path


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
    revision: Annotated[int, Strict(), Field(ge=0, le=MAX_BYTES)] = 0

    @model_validator(mode="after")
    def _times_ordered(self) -> Self:
        if self.armed_at_ns is not None and self.armed_at_ns < self.created_at_ns:
            raise ValueError("armed_at_ns precedes created_at_ns")
        if self.last_renewed_at_ns is not None:
            if self.armed_at_ns is None:
                raise ValueError("an unarmed lease cannot have been renewed")
            if self.last_renewed_at_ns < self.armed_at_ns:
                raise ValueError("last_renewed_at_ns precedes armed_at_ns")
        if (deadline := expires_at_ns(self)) is not None and deadline > MAX_BYTES:
            raise ValueError("lease deadline is not representable")
        return self

    @property
    def armed(self) -> bool:
        return self.armed_at_ns is not None


def _seconds_to_ns(seconds: float) -> int:
    return max(1, round(seconds * _NS))


def _require_owner(lease: Lease, owner: str) -> None:
    if owner != lease.owner:
        raise LeaseOwnerMismatch(f"lease {lease.lease_id} is not owned by {owner!r}")


def _evolve(lease: Lease, **changes: object) -> Lease:
    data = {**lease.model_dump(), **changes, "revision": lease.revision + 1}
    deadline = expires_at_ns(lease.model_construct(**data))
    if deadline is not None and deadline > MAX_BYTES:
        raise LeaseTimeError(f"lease {lease.lease_id} deadline is not representable")
    return Lease.model_validate(data)


def bind(lease: Lease, process: ProcessIdentity) -> Lease:
    if lease.process is not None:
        raise LeaseAlreadyBound(lease.lease_id)
    return _evolve(lease, process=process.model_dump())


def arm(lease: Lease, *, eviction_verified_at_ns: int) -> Lease:
    """Start the lease timers once eviction for this workload is verified complete."""
    if lease.armed_at_ns is not None:
        raise LeaseAlreadyArmed(lease.lease_id)
    if eviction_verified_at_ns < lease.created_at_ns:
        raise LeaseTimeError(f"lease {lease.lease_id}: arming before creation")
    return _evolve(lease, armed_at_ns=eviction_verified_at_ns)


def renew(lease: Lease, *, owner: str, now_ns: int, boot_id: str) -> Lease:
    """Owner-checked renewal; resets the idle timer.

    Raises :class:`LeaseExpired` if the lease already expired at ``now_ns`` or
    its bound process belongs to a different boot (it cannot still be running),
    and :class:`LeaseTimeError` if ``now_ns`` would move a clock backwards.
    """
    _require_owner(lease, owner)
    if lease.armed_at_ns is None:
        raise LeaseError(f"lease {lease.lease_id} is not armed")
    if lease.process is not None and lease.process.boot_id != boot_id:
        raise LeaseExpired(f"lease {lease.lease_id} belongs to a previous boot")
    latest = max(lease.armed_at_ns, lease.last_renewed_at_ns or 0)
    if now_ns < latest:
        raise LeaseTimeError(f"lease {lease.lease_id}: renewal at {now_ns} precedes {latest}")
    if is_expired(lease, now_ns=now_ns):
        raise LeaseExpired(f"lease {lease.lease_id} expired; it cannot be renewed")
    return _evolve(lease, last_renewed_at_ns=now_ns)


def check_release(lease: Lease, *, owner: str) -> None:
    """Raise :class:`LeaseOwnerMismatch` unless ``owner`` may release this lease."""
    _require_owner(lease, owner)


def expires_at_ns(lease: Lease) -> int | None:
    """Earliest expiry instant, or ``None`` if unarmed or no timers are configured."""
    if lease.armed_at_ns is None:
        return None
    deadlines: list[int] = []
    if lease.ttl_s is not None:
        deadlines.append(lease.armed_at_ns + _seconds_to_ns(lease.ttl_s))
    if lease.idle_ttl_s is not None:
        idle_from = max(lease.armed_at_ns, lease.last_renewed_at_ns or 0)
        deadlines.append(idle_from + _seconds_to_ns(lease.idle_ttl_s))
    return min(deadlines) if deadlines else None


def is_expired(lease: Lease, *, now_ns: int) -> bool:
    deadline = expires_at_ns(lease)
    return deadline is not None and now_ns >= deadline
