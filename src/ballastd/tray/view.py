"""The menu for a :class:`~ballastd.tray.model.Snapshot`, as plain data. Pure."""

from __future__ import annotations

from dataclasses import dataclass

from ballastd.tray.model import Lease, Pool, Snapshot, Status, Workload

__all__ = [
    "SEPARATOR",
    "Action",
    "Drain",
    "Entry",
    "Evict",
    "OpenDashboard",
    "Quit",
    "Stop",
    "build_menu",
    "confirmation",
    "gib",
]

_GIB = 2**30


@dataclass(frozen=True, slots=True)
class Stop:
    """Release the lease of a workload, which stops it."""

    workload_id: str
    lease_id: str
    owner: str
    dependants: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Evict:
    """Stop a workload as the operator, whoever holds it."""

    workload_id: str
    owner: str
    pinned: bool = False
    dependants: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Drain:
    """Stop and release everything, as long as ``holders`` is still what there is."""

    leases: int
    reservations: int
    holders: frozenset[str]


@dataclass(frozen=True, slots=True)
class OpenDashboard:
    url: str


@dataclass(frozen=True, slots=True)
class Quit:
    pass


Destructive = Stop | Evict | Drain
Action = Destructive | OpenDashboard | Quit


@dataclass(frozen=True, slots=True)
class Entry:
    """One line. Without an action or children it only informs."""

    text: str
    action: Action | None = None
    children: tuple[Entry, ...] = ()


SEPARATOR = Entry("")


@dataclass(frozen=True, slots=True)
class Confirmation:
    title: str
    text: str
    button: str


def gib(amount: int) -> str:
    """Short on purpose: a menu that changes with every sweep is hard to use."""
    value = amount / _GIB
    return f"{value:.0f} GiB" if abs(value) >= 10 else f"{value:.1f} GiB"


def _gauge(percent: int | None) -> str:
    """Headroom in ten steps, so that the menu shows it at a glance and changes rarely."""
    filled = 0 if percent is None else min(10, max(0, (percent + 5) // 10))
    return "\u2588" * filled + "\u2591" * (10 - filled)


_SIGNS = {"running": "\u25cf", "starting": "\u25d0", "reserved": "\u25d0", "stopping": "\u25d1"}


def _pool(pool: Pool) -> Entry:
    if pool.headroom_bytes is None or pool.capacity_bytes is None:
        return Entry(f"{pool.pool}: headroom not measured")
    return Entry(
        f"{pool.pool}: {gib(pool.headroom_bytes)} of {gib(pool.capacity_bytes)} "
        f"headroom ({pool.percent}%)  {_gauge(pool.percent)}"
    )


def _workload(workload: Workload, *, pinned: bool, busy: bool) -> Entry:
    name, owner, used = workload.workload_id, workload.owner, tuple(workload.dependants)
    idle = ", idle" if workload.use is not None and workload.use.state == "idle" else ""
    children = [
        Entry(f"{workload.state.capitalize()}{idle}, {gib(workload.bytes)}"),
        Entry(f"Held by {owner}"),
    ]
    if not busy:
        children.append(SEPARATOR)
        if workload.lease_id is not None:
            children.append(Entry("Stop\u2026", Stop(name, workload.lease_id, owner, used)))
        children.append(Entry("Evict\u2026", Evict(name, owner, pinned, used)))
    sign = _SIGNS.get(workload.state, "\u25cb")
    return Entry(f"{sign} {name}", children=tuple(children))


def _expiry(seconds: float | None) -> str:
    if seconds is None:
        return "never expires"
    if seconds < 60:
        return "expires within a minute"
    if seconds < 3600:
        return f"expires in {seconds // 60:.0f} min"
    return f"expires in {seconds // 3600:.0f} h"


def _lease(lease: Lease) -> Entry:
    return Entry(f"{lease.workload_id}: {lease.owner}, {_expiry(lease.expires_in_s)}")


def _group(title: str, children: list[Entry]) -> Entry:
    return Entry(f"{title}: {len(children) or 'none'}", children=tuple(children))


def _hint(status: Status, dashboard: str | None) -> list[Entry]:
    """Leads to the dashboard, which shows the plan before anything stops."""
    if not (idle := status.reclaimable):
        return []
    more = f" and {len(idle) - 1} more" if len(idle) > 1 else ""
    text = f"Idle, can be freed: {idle[0].spec_name} ({gib(idle[0].bytes)}){more}"
    return [Entry(text, None if dashboard is None else OpenDashboard(dashboard))]


def _figures(
    status: Status, pinned: frozenset[str], dashboard: str | None, *, busy: bool
) -> list[Entry]:
    largest = status.largest
    loaded = "none" if largest is None else f"{largest.spec_name} ({gib(largest.bytes)})"
    return [
        *(_pool(pool) for pool in status.pools),
        SEPARATOR,
        Entry(f"Largest model loaded: {loaded}"),
        *_hint(status, dashboard),
        _group(
            "Workloads",
            [_workload(w, pinned=w.spec_name in pinned, busy=busy) for w in status.workloads],
        ),
        _group("Leases", [_lease(lease) for lease in status.leases]),
        SEPARATOR,
    ]


def build_menu(
    snapshot: Snapshot, *, dashboard: str | None, busy: bool = False, note: str | None = None
) -> tuple[Entry, ...]:
    """``busy``: an action is under way, so no other is offered. ``note``: how the last ended."""
    entries = [Entry(snapshot.summary), SEPARATOR]
    if note is not None:
        entries[1:1] = [Entry(note)]
    status = snapshot.status
    if status is not None:
        entries += _figures(status, snapshot.pinned, dashboard, busy=busy)
        if status.holders and not busy:
            drain = Drain(len(status.leases), len(status.reservations), status.holders)
            entries.append(Entry("Drain everything\u2026", drain))
    if dashboard is not None:
        entries.append(Entry("Open dashboard", OpenDashboard(dashboard)))
    entries.append(Entry("Quit tray", Quit()))
    return tuple(entries)


def _warning(dependants: tuple[str, ...]) -> str:
    return f" Still in use by: {', '.join(dependants)}." if dependants else ""


def confirmation(action: Destructive) -> Confirmation:
    match action:
        case Stop():
            return Confirmation(
                "Stop this workload?",
                f"This releases the lease held by {action.owner} and stops {action.workload_id}."
                + _warning(action.dependants),
                "Stop workload",
            )
        case Evict():
            return Confirmation(
                "Evict this workload?",
                f"This stops {action.workload_id} as the operator. {action.owner} loses it "
                "without being asked."
                + (" It is configured never to be evicted automatically." * action.pinned)
                + _warning(action.dependants),
                "Evict workload",
            )
        case Drain():
            return Confirmation(
                "Drain everything?",
                "This stops every leased workload and releases every reservation, whoever "
                f"holds them. Leases: {action.leases}. Reservations: {action.reservations}.",
                "Drain everything",
            )
