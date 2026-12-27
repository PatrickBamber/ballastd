"""How many more workers fit: a pure recommendation from one snapshot of the host.

It is advice only: it reserves nothing and changes no admission. Whatever is not known means
that no more workers are recommended. No I/O, no clock and no event loop here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Final

__all__ = [
    "GuardReading",
    "GuardState",
    "HeadroomLimits",
    "HeadroomSnapshot",
    "LimitingFactor",
    "Recommendation",
    "Room",
    "ScaleAction",
    "recommend",
]

_MIB: Final = 2**20


class LimitingFactor(StrEnum):
    MEMORY = "memory"
    COMMIT_LIMIT = "commit_limit"
    MEMORY_PRESSURE = "memory_pressure"
    SWAP = "swap"
    ACTIVE_RESERVATIONS = "active_reservations"
    GUARD_ACTIVE = "guard_active"
    MAX_SLOTS_CAP = "max_slots_cap"
    ADMISSION_CLOSED = "admission_closed"
    TELEMETRY_UNAVAILABLE = "telemetry_unavailable"


class ScaleAction(StrEnum):
    SCALE_UP = "scale_up"
    HOLD = "hold"
    SCALE_DOWN = "scale_down"


class GuardState(StrEnum):
    CLEAR = "clear"
    REFUSING = "refusing"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class GuardReading:
    """What the admission guard of the host says."""

    state: GuardState = GuardState.CLEAR
    factor: LimitingFactor = LimitingFactor.GUARD_ACTIVE
    """Used when refusing: memory pressure, swap or guard active."""
    critical: bool = False
    """The system itself says that it is critically short."""
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Room:
    """One resource: the host pool, or the commit limit of Windows."""

    admissible_bytes: int
    """Headroom minus floor, unclamped."""
    reservation_debt_bytes: int
    """What active reservations still hold of it."""
    unattributed_bytes: int
    """The part of that whose use cannot be measured."""


@dataclass(frozen=True, slots=True)
class HeadroomSnapshot:
    memory: Room | None
    """``None``: not observed."""
    commit: Room | None = None
    """``None``: no commit limit, or not enforced."""
    guard: GuardReading = GuardReading()
    swapout_bytes_per_s: float | None = None
    """``None``: the system does not say (yet)."""
    active_workers: int = 0
    """Active reservations of the pool."""
    switching: bool = False
    """An eviction switch holds the pool."""
    closed: str | None = None
    """Why the daemon admits nothing now."""
    problem: str | None = None
    """Why the telemetry cannot be trusted."""


@dataclass(frozen=True, slots=True)
class HeadroomLimits:
    per_worker_mib: int
    reserve_mib: int
    max_recommended_slots: int
    swapout_mib_per_s: int

    def __post_init__(self) -> None:
        for each in fields(self):
            value = getattr(self, each.name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{each.name} must be an int")
            least = 1 if each.name in ("per_worker_mib", "max_recommended_slots") else 0
            if value < least:
                raise ValueError(f"{each.name} must be >= {least}")


@dataclass(frozen=True, slots=True)
class Recommendation:
    recommended_additional_workers: int
    safe_total_concurrency: int
    available_headroom_mib: int | None
    shortfall_mib: int
    limiting_factor: LimitingFactor
    scale_action: ScaleAction
    reason: str


def _workers(count: int) -> str:
    return f"{count} worker" if count == 1 else f"{count} workers"


def _because(text: str, detail: str) -> str:
    detail = detail.rstrip(". ")
    return f"{text}: {detail}." if detail else f"{text}."


def _swapping(rate: float | None, limit_mib: int) -> tuple[LimitingFactor, str] | None:
    """Whether the system writes too much to swap. A limit of 0 turns this off."""
    if limit_mib == 0 or rate is None:
        return None
    if not math.isfinite(rate) or rate < 0:
        return LimitingFactor.TELEMETRY_UNAVAILABLE, "The swap-out rate cannot be read."
    if rate < limit_mib * _MIB:
        return None
    said = (
        f"The system writes {rate / _MIB:.0f} MiB/s to swap, at or above the limit of "
        f"{limit_mib} MiB/s."
    )
    return LimitingFactor.SWAP, said


def _blocked(
    snapshot: HeadroomSnapshot, limits: HeadroomLimits
) -> tuple[LimitingFactor, str] | None:
    """What stands in the way whatever the room is, the first that applies."""
    guard = snapshot.guard
    if guard.state is GuardState.UNREADABLE:
        said = _because("The memory guard cannot be read", guard.detail)
        return LimitingFactor.TELEMETRY_UNAVAILABLE, said
    if snapshot.closed:
        said = _because("The daemon admits nothing now", snapshot.closed)
        return LimitingFactor.ADMISSION_CLOSED, said
    if guard.state is GuardState.REFUSING:
        return guard.factor, _because("The memory guard refuses new work", guard.detail)
    swapping = _swapping(snapshot.swapout_bytes_per_s, limits.swapout_mib_per_s)
    if swapping is not None:
        return swapping
    if snapshot.switching:
        said = "An eviction switch holds the memory pool; ask again when it is done."
        return LimitingFactor.ACTIVE_RESERVATIONS, said
    return None


def _capacity(
    snapshot: HeadroomSnapshot, limits: HeadroomLimits, memory: Room
) -> tuple[int, LimitingFactor, str]:
    """How many more workers the room and the cap allow, and what sets that number."""
    worker = limits.per_worker_mib * _MIB
    reserve = limits.reserve_mib * _MIB
    rooms = [memory] if snapshot.commit is None else [memory, snapshot.commit]
    usable = min(room.admissible_bytes - reserve for room in rooms)
    available = max(0, usable) // _MIB
    fit = max(0, usable) // worker
    free_slots = max(0, limits.max_recommended_slots - snapshot.active_workers)
    found = min(fit, free_slots)
    held = max(room.reservation_debt_bytes for room in rooms)
    without_hold = min(
        max(0, room.admissible_bytes - reserve + room.reservation_debt_bytes) // worker
        for room in rooms
    )
    if free_slots < fit:
        factor = LimitingFactor.MAX_SLOTS_CAP
    elif held > 0 and without_hold > fit:
        factor = LimitingFactor.ACTIVE_RESERVATIONS
    elif snapshot.commit is not None and snapshot.commit.admissible_bytes < memory.admissible_bytes:
        factor = LimitingFactor.COMMIT_LIMIT
    else:
        factor = LimitingFactor.MEMORY
    of = f"{limits.per_worker_mib} MiB"
    what = "commit limit" if factor is LimitingFactor.COMMIT_LIMIT else "memory"
    room_said = f"{available} MiB of usable {what}"
    if factor is LimitingFactor.MAX_SLOTS_CAP:
        said = (
            f"At most {_workers(limits.max_recommended_slots)} run at once and "
            f"{snapshot.active_workers} are active, so {found} more are recommended, although "
            f"{fit} of {of} fit in {room_said}."
        )
    elif found:
        said = f"{found} more {'worker' if found == 1 else 'workers'} of {of} fit in {room_said}."
    else:
        said = f"No more worker of {of} fits in {room_said}."
    if factor is LimitingFactor.ACTIVE_RESERVATIONS:
        said += f" Active reservations still hold {math.ceil(held / _MIB)} MiB."
    return found, factor, said


def recommend(snapshot: HeadroomSnapshot, limits: HeadroomLimits) -> Recommendation:
    """How many more workers of ``limits.per_worker_mib`` to start, hold, or stop."""
    active = snapshot.active_workers
    memory = snapshot.memory
    if snapshot.problem is not None or memory is None:
        why = snapshot.problem or "the memory has not been observed"
        return Recommendation(
            0,
            active,
            None,
            0,
            LimitingFactor.TELEMETRY_UNAVAILABLE,
            ScaleAction.HOLD,
            _because("The memory figures cannot be used", why),
        )
    worker = limits.per_worker_mib * _MIB
    rooms = [memory] if snapshot.commit is None else [memory, snapshot.commit]
    usable = min(room.admissible_bytes for room in rooms) - limits.reserve_mib * _MIB
    available = max(0, usable) // _MIB
    deficit = max(max(0, -(room.admissible_bytes + room.unattributed_bytes)) for room in rooms)
    shortfall = -(-deficit // _MIB)
    blocked = _blocked(snapshot, limits)
    if blocked is None:
        found, factor, reason = _capacity(snapshot, limits, memory)
    else:
        found, (factor, reason) = 0, blocked
    guard = snapshot.guard
    critical = guard.state is GuardState.REFUSING and guard.critical
    if deficit > 0 or critical:
        shed = max(1, -(-deficit // worker))
        total = max(0, active - shed)
        why = (
            f"Memory is below the safety floor by {shortfall} MiB, rounded up"
            if deficit > 0
            else "The system is critically short of memory"
        )
        if blocked is None:
            reason = f"No more workers: {available} MiB of memory are usable."
        reason += f" {why}; scale down to {_workers(total)}."
        return Recommendation(
            0, total, available, shortfall, factor, ScaleAction.SCALE_DOWN, reason
        )
    action = ScaleAction.SCALE_UP if found > 0 else ScaleAction.HOLD
    return Recommendation(found, active + found, available, shortfall, factor, action, reason)
