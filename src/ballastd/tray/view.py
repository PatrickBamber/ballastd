"""The menu for a :class:`~ballastd.tray.model.Snapshot`, as plain data. Pure."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ballastd.tray.model import Lease, LinkRequest, Local, Pool, Snapshot, Status, Workload, gib

__all__ = [
    "SEPARATOR",
    "Action",
    "AnswerLink",
    "Drain",
    "Entry",
    "Evict",
    "InstallLocal",
    "OpenDashboard",
    "ProtectLocal",
    "Quit",
    "SetUpLocal",
    "StartLocal",
    "Stop",
    "build_menu",
    "confirmation",
    "gib",
    "phone_question",
    "sign_in_question",
]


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
    local: bool = False
    """Of the computer the tray runs on, when the tray shows another one."""


@dataclass(frozen=True, slots=True)
class StartLocal:
    """Start the daemon of the computer the tray runs on."""


@dataclass(frozen=True, slots=True)
class SetUpLocal:
    """Make a configuration for this computer and start its daemon, now and at every login."""


@dataclass(frozen=True, slots=True)
class InstallLocal:
    """Install the service for the configuration that is there, with a token file."""


@dataclass(frozen=True, slots=True)
class ProtectLocal:
    """Make a token file and restart the daemon of this computer with it."""


@dataclass(frozen=True, slots=True)
class AnswerLink:
    """Let a dashboard see or control this computer, or refuse it (``access`` is ``None``)."""

    fingerprint: str
    label: str
    access: Literal["read", "control"] | None


@dataclass(frozen=True, slots=True)
class Quit:
    pass


Destructive = Stop | Evict | Drain
Confirmed = Destructive | AnswerLink | SetUpLocal | InstallLocal | ProtectLocal
Action = Confirmed | OpenDashboard | StartLocal | Quit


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


def _readable(fingerprint: str) -> list[str]:
    """In groups of four, sixteen to a line: how both sides show it, to be compared."""
    groups = [fingerprint[i : i + 4] for i in range(0, len(fingerprint), 4)]
    return [" ".join(groups[i : i + 4]) for i in range(0, len(groups), 4)]


_PROTECT = "Protect ballastd with a token\u2026"
_LOCKED = "To allow it, ballastd has to run with a token"
_UNLOCK = f"To allow it, choose {_PROTECT} in this menu"


def _request(request: LinkRequest, locked: str) -> Entry:
    label = request.name or f"Dashboard {request.fingerprint[:8]}"
    answers = (
        ("Allow viewing\u2026", "read"),
        ("Allow full control\u2026", "control"),
        ("Refuse", None),
    )
    return Entry(
        f"\u25c6 {label} asks to link",
        children=(
            Entry("Key of the dashboard:"),
            *map(Entry, _readable(request.fingerprint)),
            SEPARATOR,
            *(() if request.allowable else (Entry(locked),)),
            *(
                Entry(text, AnswerLink(request.fingerprint, label, access))  # type: ignore[arg-type]
                for text, access in answers
                if access is None or request.allowable
            ),
        ),
    )


def _here(local: Local, *, busy: bool) -> list[Entry]:
    """What only this computer can settle, whichever daemon the tray shows."""
    said = [] if local.token_problem is None else [Entry(local.token_problem)]
    if local.running:
        if local.protectable and not busy:
            said.append(Entry(_PROTECT, ProtectLocal()))
        if not busy:
            locked = _UNLOCK if local.protectable else _LOCKED
            said += [_request(request, locked) for request in local.requests]
        return [*said, SEPARATOR] if said else []
    if local.new:
        welcome = Entry("Welcome! ballastd is not set up on this computer yet")
        offer = () if busy else (Entry("Set up this computer\u2026", SetUpLocal()),)
        return [welcome, *offer, SEPARATOR]
    entries = [Entry("\u25cb ballastd is not running on this computer")]
    if local.problem is not None:
        return [*entries, Entry(local.problem), SEPARATOR]
    entries += said
    if local.startable and not busy:
        entries.append(Entry("Start ballastd on this computer", StartLocal()))
    elif local.installable and not busy:
        entries.append(Entry("Start ballastd on this computer\u2026", InstallLocal()))
    return [*entries, SEPARATOR]


def _dashboards(status: Status | None, dashboard: str | None, local: Local | None) -> list[Entry]:
    """Each names its machine: two of them ask for two different tokens."""
    entries = []
    if dashboard is not None:
        name = status.display_name if status is not None else None
        whose = f"{name} dashboard" if name else "dashboard"
        entries.append(Entry(f"Open {whose}", OpenDashboard(dashboard)))
    if local is not None and local.dashboard is not None:
        text = "Open this computer's own dashboard"
        entries.append(Entry(text, OpenDashboard(local.dashboard, local=True)))
    return entries


def build_menu(
    snapshot: Snapshot,
    *,
    dashboard: str | None,
    local: Local | None = None,
    busy: bool = False,
    note: str | None = None,
) -> tuple[Entry, ...]:
    """``busy``: an action is under way, so no other is offered. ``note``: how the last ended."""
    entries = [Entry(snapshot.summary), SEPARATOR]
    if local is not None:
        entries += _here(local, busy=busy)
    if note is not None:
        entries[1:1] = [Entry(note)]
    status = snapshot.status
    if status is not None:
        entries += _figures(status, snapshot.pinned, dashboard, busy=busy)
        if status.holders and not busy:
            drain = Drain(len(status.leases), len(status.reservations), status.holders)
            entries.append(Entry("Drain everything\u2026", drain))
    entries += _dashboards(status, dashboard, local)
    entries.append(Entry("Quit tray", Quit()))
    return tuple(entries)


def _warning(dependants: tuple[str, ...]) -> str:
    return f" Still in use by: {', '.join(dependants)}." if dependants else ""


def sign_in_question(number: str) -> Confirmation:
    return Confirmation(
        "Sign this browser in?",
        f"The dashboard page has to show the number {number[:3]} {number[3:]}. "
        "If it shows another one, or none, choose Cancel.",
        "Sign in",
    )


def phone_question(number: str, access: Literal["read", "control"], machine: str) -> Confirmation:
    may = (
        "see the figures and also start and stop workloads"
        if access == "control"
        else "see the figures, but change nothing"
    )
    return Confirmation(
        "Sign this phone in?",
        f"A phone asks to sign in to ballastd on {machine}. It has to show the number "
        f"{number[:3]} {number[3:]}. Compare it with the phone. It could then {may}. "
        "Choose Cancel if the number differs, or if you did not scan a code just now.",
        "Sign in",
    )


def _set_up_question(action: SetUpLocal | InstallLocal | ProtectLocal) -> Confirmation:
    match action:
        case SetUpLocal():
            return Confirmation(
                "Set up ballastd on this computer?",
                "ballastd shares the memory of this computer between AI models, so that they do "
                "not crash it. This reads how much memory there is, writes a configuration and "
                "a private token file into your own folder, and starts ballastd now and at "
                "every login. It starts and stops no model.",
                "Set up",
            )
        case InstallLocal():
            return Confirmation(
                "Start ballastd on this computer?",
                "ballastd starts now and at every login. A private token file is made in your "
                "own folder, unless there is one. It starts and stops no model.",
                "Start",
            )
        case ProtectLocal():
            return Confirmation(
                "Protect ballastd with a token?",
                "This makes a private token file in your own folder, unless there is one, and "
                "restarts ballastd. On "
                "Windows this stops the models it runs. A token is needed to pair a phone or to "
                "link machines. Programs that use ballastd without the token file have to be "
                "given access.",
                "Protect",
            )


def confirmation(action: Confirmed) -> Confirmation:
    match action:
        case SetUpLocal() | InstallLocal() | ProtectLocal():
            return _set_up_question(action)
        case AnswerLink():
            may = (
                "see its figures and also start, stop and drain workloads"
                if action.access == "control"
                else "see its figures, but change nothing"
            )
            return Confirmation(
                f"Allow {action.label} "
                f"{'full control of' if action.access == 'control' else 'to view'} this computer?",
                f"It could then {may}. Allow it only if the dashboard shows the same key:\n"
                + "\n".join(_readable(action.fingerprint)),
                "Allow",
            )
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
