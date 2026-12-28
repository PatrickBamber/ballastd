"""What the tray knows about the daemon, and how healthy that is. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "LOW_HEADROOM_PERCENT",
    "Check",
    "Health",
    "Lease",
    "LinkRequest",
    "Local",
    "Offline",
    "Pool",
    "Profile",
    "Readiness",
    "Reservation",
    "Snapshot",
    "Status",
    "Use",
    "Workload",
    "gib",
]

LOW_HEADROOM_PERCENT = 10

_Bytes = Annotated[int, Field(ge=0, lt=2**63)]
_SignedBytes = Annotated[int, Field(gt=-(2**63), lt=2**63)]


def gib(amount: int) -> str:
    """Short on purpose: a menu that changes with every sweep is hard to use."""
    value = amount / 2**30
    return f"{value:.0f} GiB" if abs(value) >= 10 else f"{value:.1f} GiB"


class Health(StrEnum):
    HEALTHY = "healthy"
    LOW = "low"
    DOWN = "down"


class _Reply(BaseModel):
    """Part of an answer. Fields of a newer daemon are ignored, as only requests are strict."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True, allow_inf_nan=False)


class Pool(_Reply):
    pool: str
    capacity_bytes: _Bytes | None = None
    headroom_bytes: _SignedBytes | None = None

    @property
    def percent(self) -> int | None:
        """Headroom rounded down to a whole percentage; ``None`` if it is not known."""
        if self.headroom_bytes is None or not self.capacity_bytes:
            return None
        return self.headroom_bytes * 100 // self.capacity_bytes


class Use(_Reply):
    state: str
    reclaimable: bool = False


class Workload(_Reply):
    workload_id: str
    spec_name: str
    state: str
    owner: str
    lease_id: str | None = None
    dependants: list[str] = []
    charges: dict[str, _Bytes]
    usage: dict[str, _Bytes | None] = {}
    use: Use | None = None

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
    display_name: str | None = None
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
    def reclaimable(self) -> list[Workload]:
        """What ``ballast optimise`` may stop, the largest first."""
        idle = [w for w in self.workloads if w.use is not None and w.use.reclaimable]
        return sorted(idle, key=lambda w: w.bytes, reverse=True)

    @property
    def holders(self) -> frozenset[str]:
        """The id of everything that a drain ends."""
        leases = {lease.lease_id for lease in self.leases}
        return frozenset(leases | {r.reservation_id for r in self.reservations})


class Profile(_Reply):
    name: str
    evictable: bool = True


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
class LinkRequest:
    """A dashboard that wants to see this computer. Its name is only what it calls itself."""

    fingerprint: str
    name: str
    allowable: bool = True
    """Not if the daemon has no token: it then lets nobody in."""


@dataclass(frozen=True, slots=True)
class Local:
    """The daemon of the computer the tray runs on."""

    running: bool
    startable: bool
    requests: tuple[LinkRequest, ...] = ()
    dashboard: str | None = None
    """Only if the tray shows another daemon."""
    new: bool = False
    """Nothing is set up here yet, and the tray can do it."""
    problem: str | None = None
    """Why the tray can neither set up nor start it. For the menu, so never with a token."""
    installable: bool = False
    """There is a configuration but no service, and the tray can make one."""
    protectable: bool = False
    """Our service runs without tokens, and the tray can give it some."""
    token_problem: str | None = None
    """Why the tray may not change anything. For the menu, so never with a token."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    health: Health
    summary: str
    status: Status | None = None
    pinned: frozenset[str] = frozenset()
    """The profiles that are never evicted automatically."""

    @classmethod
    def judge(cls, status: Status, readiness: Readiness, profiles: Sequence[Profile] = ()) -> Self:
        """Not measured counts as low, as unknown is never plenty."""
        pinned = frozenset(p.name for p in profiles if not p.evictable)
        health, summary = cls._judge(status, readiness)
        return cls(health, summary, status, pinned)

    @staticmethod
    def _judge(status: Status, readiness: Readiness) -> tuple[Health, str]:
        name = f"ballastd {status.version}"
        if status.display_name:
            name = f"ballastd on {status.display_name}"
            capacities = [p.capacity_bytes for p in status.pools if p.capacity_bytes is not None]
            if capacities and len(capacities) == len(status.pools):
                name += f" ({gib(sum(capacities))} total)"
        if not readiness.ready:
            failing = sorted(check for check, found in readiness.checks.items() if not found.ok)
            detail = f" ({', '.join(failing).replace('_', ' ')})" if failing else ""
            return Health.DOWN, f"{name} is not healthy{detail}"
        percents = {pool.pool: pool.percent for pool in status.pools}
        low = [
            p for p, left in percents.items() if left is not None and left < LOW_HEADROOM_PERCENT
        ]
        if low:
            text = f"{name}: under {LOW_HEADROOM_PERCENT}% headroom in {', '.join(low)}"
            return Health.LOW, text
        unknown = [pool for pool, left in percents.items() if left is None]
        if unknown:
            return Health.LOW, f"{name}: headroom not known in {', '.join(unknown)}"
        return Health.HEALTHY, f"{name} is healthy"

    @classmethod
    def offline(cls, offline: Offline) -> Self:
        return cls(Health.DOWN, offline.reason)
