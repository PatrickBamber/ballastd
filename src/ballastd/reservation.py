"""Memory reservations: headroom held for work ballastd does not launch itself.

A reservation sets aside ``bytes`` of one physical pool for an owner (e.g. a
one-shot render or benchmark started outside ballastd) until it is released or
its TTL elapses. While it is active it counts against the pool's headroom in
every admission decision (workload leases, plans and other reservations), so
nothing ballastd admits can silently race the external job.

A reservation is *attributed* once it names what will use the memory
(:data:`AttributionTarget`: a cgroup, or one process). Every sweep then measures
that target exactly like a workload, and the reservation owes only
``max(0, bytes - usage)``: memory the job has allocated is already missing from
observed availability and is not counted a second time.

Without a target ballastd cannot tell the job's memory from anyone else's. The
reservation then stays fully charged for its whole life, even after the job has
allocated: accounting errs on the safe side, exactly like a RESERVED workload.
A target is set at most once (:func:`attribute`) and never removed.

Times are the daemon's monotonic clock, so a reservation is bound to the boot
it was made in (``boot_id``); after a reboot it is void. All functions here are
pure and return new immutable :class:`Reservation` values.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator
from pydantic.types import Strict

from ballastd.errors import (
    ReservationConflict,
    ReservationError,
    ReservationExpired,
    ReservationOwnerMismatch,
)
from ballastd.lease import BootId, CgroupPath, Pid, StartTimeTicks
from ballastd.ownership import OwnerIdentity
from ballastd.strict import MAX_BYTES, MIN_SECONDS, Identifier, StrictModel, TimestampNs

__all__ = [
    "DEFAULT_RESERVATION_TTL_S",
    "MAX_RESERVATION_TTL_S",
    "MAX_RESERVE_WAIT_S",
    "Attribution",
    "AttributionTarget",
    "CgroupTarget",
    "PidTarget",
    "Reservation",
    "ReservationLabel",
    "ReservationTtl",
    "attribute",
    "check_owner",
    "is_expired",
    "renew",
    "ttl_ns",
]

_NS = 1_000_000_000

#: Default reservation lifetime when the request names none.
DEFAULT_RESERVATION_TTL_S = 300.0
#: Upper bound on one reservation lifetime; longer jobs renew (``ballast reserve`` does).
MAX_RESERVATION_TTL_S = 24 * 3600.0

MAX_RESERVE_WAIT_S = 60.0
"""Longest time that one request may wait for room."""

#: A reservation TTL in seconds: at least 1 ms, at most a day.
ReservationTtl = Annotated[float, Strict(), Field(ge=MIN_SECONDS, le=MAX_RESERVATION_TTL_S)]

#: Free-form, single-line description of what the reservation is for.
ReservationLabel = Annotated[
    str,
    Strict(),
    StringConstraints(
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f]*[^\x00-\x20\x7f][^\x00-\x1f\x7f]*$",
    ),
]


#: How a reservation's live usage is known (``unattributed``: it is not).
Attribution = Literal["unattributed", "cgroup", "pid"]


class CgroupTarget(StrictModel):
    """Everything in this cgroup v2 scope and its descendants uses the reservation."""

    kind: Literal["cgroup"] = "cgroup"
    cgroup_path: CgroupPath
    cgroup_inode: Annotated[int, Strict(), Field(ge=1, le=MAX_BYTES)]
    """Tells the cgroup from a later one at the same path."""


class PidTarget(StrictModel):
    """One process instance uses the reservation: on macOS with its descendants, elsewhere
    never with its children."""

    kind: Literal["pid"] = "pid"
    pid: Pid
    start_time_ticks: StartTimeTicks
    """Tells the process from a later one with the same PID."""


AttributionTarget = Annotated[CgroupTarget | PidTarget, Field(discriminator="kind")]


def ttl_ns(ttl_s: float) -> int:
    """A TTL in whole nanoseconds (never zero)."""
    return max(1, round(ttl_s * _NS))


class Reservation(StrictModel):
    reservation_id: Identifier
    pool_id: Identifier
    bytes: Annotated[int, Strict(), Field(gt=0, le=MAX_BYTES)]
    owner: Identifier
    label: ReservationLabel | None = None
    boot_id: BootId
    ttl_s: ReservationTtl
    """Lifetime granted by the last create/renew, measured from ``renewed_at_ns``."""
    created_at_ns: TimestampNs
    renewed_at_ns: TimestampNs
    """Creation or last renewal instant (daemon monotonic clock)."""
    expires_at_ns: TimestampNs
    revision: Annotated[int, Strict(), Field(ge=0, le=MAX_BYTES)] = 0
    target: AttributionTarget | None = None
    """What uses the memory (``None``: unattributed, held in full)."""
    identity: OwnerIdentity | None = None
    """Who it is for, as the caller says (``None``: it did not say). Never used in a decision."""

    @property
    def attribution(self) -> Attribution:
        return "unattributed" if self.target is None else self.target.kind

    @model_validator(mode="after")
    def _times_ordered(self) -> Self:
        if self.renewed_at_ns < self.created_at_ns:
            raise ValueError("renewed_at_ns precedes created_at_ns")
        if self.expires_at_ns != self.renewed_at_ns + ttl_ns(self.ttl_s):
            raise ValueError("expires_at_ns must equal renewed_at_ns + ttl_s")
        return self

    @classmethod
    def create(
        cls,
        *,
        reservation_id: str,
        pool_id: str,
        bytes_: int,
        owner: str,
        boot_id: str,
        ttl_s: float,
        now_ns: int,
        label: str | None = None,
        target: CgroupTarget | PidTarget | None = None,
        identity: OwnerIdentity | None = None,
    ) -> Reservation:
        return cls(
            reservation_id=reservation_id,
            pool_id=pool_id,
            bytes=bytes_,
            owner=owner,
            label=label,
            boot_id=boot_id,
            ttl_s=ttl_s,
            created_at_ns=now_ns,
            renewed_at_ns=now_ns,
            expires_at_ns=now_ns + ttl_ns(ttl_s),
            target=target,
            identity=identity,
        )


def is_expired(reservation: Reservation, *, now_ns: int) -> bool:
    return now_ns >= reservation.expires_at_ns


def check_owner(reservation: Reservation, owner: str) -> None:
    """Raise :class:`ReservationOwnerMismatch` unless ``owner`` holds the reservation."""
    if owner != reservation.owner:
        raise ReservationOwnerMismatch(
            f"reservation {reservation.reservation_id} is not owned by {owner!r}"
        )


def attribute(
    reservation: Reservation,
    target: CgroupTarget | PidTarget,
    *,
    owner: str,
    now_ns: int,
    boot_id: str,
) -> Reservation:
    """Owner-checked, once only: ``target`` now uses the reserved memory.

    Repeating the same target changes nothing; a different one is refused.
    """
    check_owner(reservation, owner)
    if reservation.boot_id != boot_id or is_expired(reservation, now_ns=now_ns):
        raise ReservationExpired(f"reservation {reservation.reservation_id} expired")
    if reservation.target == target:
        return reservation
    if reservation.target is not None:
        raise ReservationConflict(
            f"reservation {reservation.reservation_id} is already attributed "
            f"({reservation.attribution})"
        )
    return reservation.model_copy(update={"target": target, "revision": reservation.revision + 1})


def renew(
    reservation: Reservation,
    *,
    owner: str,
    now_ns: int,
    boot_id: str,
    ttl_s: float | None = None,
) -> Reservation:
    """Owner-checked renewal: the reservation now expires ``ttl_s`` after ``now_ns``.

    ``ttl_s`` defaults to the reservation's current TTL. An expired reservation
    (or one from a previous boot) is never revived, and clocks never go backwards.
    """
    check_owner(reservation, owner)
    if reservation.boot_id != boot_id:
        raise ReservationExpired(
            f"reservation {reservation.reservation_id} belongs to a previous boot"
        )
    if now_ns < reservation.renewed_at_ns:
        raise ReservationError(
            f"reservation {reservation.reservation_id}: renewal at {now_ns} precedes "
            f"{reservation.renewed_at_ns}"
        )
    if is_expired(reservation, now_ns=now_ns):
        raise ReservationExpired(
            f"reservation {reservation.reservation_id} expired; it cannot be renewed"
        )
    ttl = reservation.ttl_s if ttl_s is None else ttl_s
    data = {
        **reservation.model_dump(),
        "ttl_s": ttl,
        "renewed_at_ns": now_ns,
        "expires_at_ns": now_ns + ttl_ns(ttl),
        "revision": reservation.revision + 1,
    }
    if data["expires_at_ns"] > MAX_BYTES:
        raise ReservationError(f"reservation {reservation.reservation_id}: deadline overflows")
    return Reservation.model_validate(data)
