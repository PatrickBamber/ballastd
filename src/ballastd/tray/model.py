"""What the tray knows about the daemon, and how healthy that is. Pure."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict

__all__ = [
    "LOW_HEADROOM_PERCENT",
    "Check",
    "Health",
    "Lease",
    "Offline",
    "Pool",
    "Readiness",
    "Reservation",
    "Snapshot",
    "Status",
    "Workload",
]

LOW_HEADROOM_PERCENT = 10


class Health(StrEnum):
    HEALTHY = "healthy"
    LOW = "low"
    DOWN = "down"


class _Reply(BaseModel):
    """Part of an answer. Fields of a newer daemon are ignored, as only requests are strict."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True, allow_inf_nan=False)


class Pool(_Reply):
    pool: str
    capacity_bytes: int | None = None
    headroom_bytes: int | None = None

    @property
    def percent(self) -> int | None:
        """Headroom rounded down to a whole percentage; ``None`` if it is not known."""
        if self.headroom_bytes is None or not self.capacity_bytes:
            return None
        return self.headroom_bytes * 100 // self.capacity_bytes

    @property
    def is_low(self) -> bool:
        """Unknown is never plenty."""
        return self.percent is None or self.percent < LOW_HEADROOM_PERCENT


class Workload(_Reply):
    workload_id: str
    spec_name: str
    state: str
    owner: str
    lease_id: str | None = None
    charges: dict[str, int]
    usage: dict[str, int | None] = {}

    @property
    def bytes(self) -> int:
        """Measured use, or the charge of each memory domain that is not measured."""
        measured = {name: used for name, used in self.usage.items() if used is not None}
        return sum({**self.charges, **measured}.values())


class Lease(_Reply):
    lease_id: str
    workload_id: str
    owner: str
    expires_in_s: float | None = None


class Reservation(_Reply):
    reservation_id: str


class Status(_Reply):
    version: str
    pools: list[Pool]
    workloads: list[Workload]
    leases: list[Lease]
    reservations: list[Reservation] = []

    @property
    def largest(self) -> Workload | None:
        """The running workload that takes the most memory."""
        running = [w for w in self.workloads if w.state == "running"]
        return max(running, key=lambda w: w.bytes, default=None)

    @property
    def holders(self) -> frozenset[str]:
        """The id of everything that a drain ends."""
        leases = {lease.lease_id for lease in self.leases}
        return frozenset(leases | {r.reservation_id for r in self.reservations})


class Check(_Reply):
    ok: bool
    detail: str = ""


class Readiness(_Reply):
    ready: bool
    checks: dict[str, Check] = {}


@dataclass(frozen=True, slots=True)
class Offline:
    """Why there are no figures. Never holds text that could contain a token."""

    reason: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    health: Health
    summary: str
    status: Status | None = None

    @classmethod
    def judge(cls, status: Status, readiness: Readiness) -> Self:
        name = f"ballastd {status.version}"
        if not readiness.ready:
            failing = sorted(check for check, found in readiness.checks.items() if not found.ok)
            detail = f" ({', '.join(failing).replace('_', ' ')})" if failing else ""
            return cls(Health.DOWN, f"{name} is not healthy{detail}", status)
        low = [pool.pool for pool in status.pools if pool.is_low]
        if low:
            text = f"{name}: under {LOW_HEADROOM_PERCENT}% headroom in {', '.join(low)}"
            return cls(Health.LOW, text, status)
        return cls(Health.HEALTHY, f"{name} is healthy", status)

    @classmethod
    def offline(cls, offline: Offline) -> Self:
        return cls(Health.DOWN, offline.reason)
