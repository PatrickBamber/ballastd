"""Process groups as workload scopes, for hosts without cgroups (macOS).

A workload is launched as the leader of its own session and process group, so
its members can be listed (``ps``), signalled (``killpg``) and proven gone
(``killpg(pgid, 0)`` fails with ``ESRCH``). Its scope has a synthetic path that
names one group instance::

    /ballast-pgrp/<pgid>-<start time of its leader, in epoch seconds>

A group id can be reused once its group is empty, so a group is the workload's
only if one of these proves it (see :meth:`ProcessGroupProbe.survivors`):

* the driver holds the leader unreaped (*anchored*): its PID cannot be reused;
* the leader is there, with the recorded start time;
* a member seen while the group was proven is still in it.

A leader with another start time, or a member of another session, proves the
opposite: the id was reused and the workload is gone. Anything else raises
:class:`GroupUnproven`. Such a group is never signalled and never counts as gone.

A process can leave its group (``setsid``, ``setpgid``) and still belong to the
workload: it is an *escapee*. Every look at a scope reads one list of all processes with
their parents and walks down from the group's members, from those of the last look,
wherever they are now, and from the escapees recorded before. Each descendant outside the
group is recorded as ``(pid, start time)``, in memory and, once
:meth:`ProcessGroupProbe.keep_escapees` named a directory, in
``<pgid>-<leader start time>.escapees`` there, so the record survives a restart of the
daemon. So are the members of a proven group, in ``.members``, and what descends from a known
process inside a group that a look could not prove. That record only tells whom to look for:
it never proves a group, and nobody is signalled for being in it. A process whose row cannot
be read, but that descends from a known one, is in ``.unsure`` with the time of that look: a
process with its PID that started no later is the same one. A scope is gone only when its
group is gone and nobody recorded runs.

What this does not cover:

* a process that no look found in the group or below it, and that leaves the group while
  its parents up to the workload all end, is missed: it is neither measured nor stopped.
  That includes a child forked just before the group is killed, or while the daemon is down;
* a row of ``ps`` that does not even tell PID, parent and group lets the look fail, but nobody
  can be remembered from it. Nor is a child remembered whose only known ancestor cannot be
  read any more, as that PID may be a later process;
* a process that no look could read is missed if the clock was set back after it began, unless
  a process that could be read is as young;
* a process that launchd or another service starts for the workload is not its
  descendant and is never tracked.

Usage is the resident memory (RSS) of the *largest* member or escapee, not the sum. Forked
processes share pages, and ``ps`` counts those once in each of them. The largest
RSS never exceeds what the group really holds; the rest stays charged. Limits,
compared to a cgroup:

* a workload spread over several processes gets credit for one of them only;
* memory that a Metal client allocates through the GPU driver may be missing
  from RSS. It then stays charged, which is the safe side.

A reservation's process is measured with everything it started
(:meth:`ProcessGroupProbe.read_trees`), whatever group that is in. A workload's members,
escapees and all they started are the workload's, never a reservation's.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import BootId, ProcessIdentity
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.macos_private import PrivateMemoryReader
from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe, Runner, run_tool
from ballastd.probes.protocol import ScopeMemory, ScopeState, WorkloadUsage
from ballastd.reservation import PidTarget

__all__ = [
    "SCOPE_ROOT",
    "GroupMember",
    "GroupUnproven",
    "ProcessGroupProbe",
    "ScopeProcesses",
    "group_scope",
    "parse_group_scope",
    "parse_lstart",
    "parse_ps",
    "parse_ps_tree",
    "trees",
]

log = logging.getLogger("ballastd")

SCOPE_ROOT = "/ballast-pgrp"

_PS = "/bin/ps"
_COLUMNS = ("-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "rss=", "-o", "lstart=")
"""One ``-o`` per column: in ``-o pid=,rss=`` BSD ps takes ``,rss=`` as the title of ``pid``."""
_TREE_COLUMNS = ("-o", "pid=", "-o", "ppid=", *_COLUMNS[2:])
_ESCAPEES = "escapees"
_MEMBERS = "members"
_UNSURE = "unsure"
_KINDS = (_ESCAPEES, _MEMBERS, _UNSURE)

Escapees = frozenset[tuple[int, int]]
"""``(pid, start time)`` of each process in a record of a scope: those that left its group
(``escapees``), or the ``members`` last seen in it. For ``unsure`` the time is that of the
look that could not read when the process began: the wall clock once ``ps`` has ended, in whole
seconds like ``lstart``, or the newest start time listed if the clock is behind it."""

_SCOPE_RE = re.compile(re.escape(SCOPE_ROOT) + r"/([1-9][0-9]*)-([0-9]+)")
_LSTART_RE = re.compile(
    r"[A-Z][a-z]{2} ([A-Z][a-z]{2}) +([0-9]{1,2}) ([0-9]{2}):([0-9]{2}):([0-9]{2}) ([0-9]{4})"
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class GroupUnproven(ProbeError):
    """A process group exists, but nothing shows whether it is still the workload's."""


@dataclass(frozen=True, slots=True)
class GroupMember:
    pid: int
    pgid: int
    zombie: bool
    """It has exited and holds no memory; only its exit status is left."""
    rss_bytes: int
    started: int | None
    """Start time in epoch seconds (``None``: not reported for a zombie)."""


class MemberGroup(str):
    """A PGID for excluding overlaps, never proof of a workload instance."""

    def overlaps(self, scope: str) -> bool:
        return scope.startswith(f"{self}-")


@dataclass(frozen=True, slots=True)
class ScopeProcesses:
    """The live processes of a scope, from one look."""

    group: tuple[GroupMember, ...]
    """Members of the group, only if it is proven to be the workload's."""
    escaped: tuple[GroupMember, ...]
    """Recorded descendants outside the group."""


def group_scope(pgid: int, started: int) -> str:
    return f"{SCOPE_ROOT}/{pgid}-{started}"


def parse_group_scope(path: str) -> tuple[int, int]:
    """``(pgid, leader start time)`` of a scope path; ids 0 and 1 are never a workload's."""
    match = _SCOPE_RE.fullmatch(path)
    if match is None or int(match[1]) <= 1:
        raise ProbeError(f"not a process-group scope: {path!r}")
    return int(match[1]), int(match[2])


def parse_lstart(text: str) -> int:
    """Epoch seconds of a C-locale, UTC ``lstart`` such as ``Tue Dec 22 09:05:01 2026``."""
    with reading("process start time"):
        match = _LSTART_RE.fullmatch(text.strip())
        if match is None:
            raise ValueError(text)
        month, day, hour, minute, second, year = match.groups()
        fields = (int(year), _MONTHS.index(month) + 1, int(day))
        return calendar.timegm((*fields, int(hour), int(minute), int(second)))


def _parse_row(line: str) -> GroupMember:
    fields = line.split(maxsplit=4)
    if len(fields) < 3:
        raise ValueError(line)
    pid, pgid, state = count(fields[0]), count(fields[1]), fields[2]
    if state.startswith("Z"):
        try:
            started = parse_lstart(fields[4]) if len(fields) == 5 else None
        except ProbeError:
            started = None
        return GroupMember(pid, pgid, True, 0, started)
    return GroupMember(pid, pgid, False, count(fields[3]) * 1024, parse_lstart(fields[4]))


def parse_ps(text: str) -> tuple[GroupMember, ...]:
    """Rows of ``ps -o pid= -o pgid= -o stat= -o rss= -o lstart=`` (RSS is in KiB)."""
    with reading("ps"):
        rows = tuple(_parse_row(line) for line in text.splitlines() if line.strip())
        if len({row.pid for row in rows}) != len(rows):
            raise ValueError("duplicate pid")
        return rows


def parse_ps_tree(text: str) -> dict[int, tuple[int, GroupMember]]:
    """``{pid: (parent, process)}`` of a list of every process on the host.

    A row that cannot be read is left out: what descends from it then has no known
    origin and is credited to nobody.
    """
    found: dict[int, tuple[int, GroupMember]] = {}
    for line in text.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) != 3:
            continue
        try:
            member = _parse_row(f"{fields[0]} {fields[2]}")
            found[member.pid] = (count(fields[1]), member)
        except (ProbeError, ValueError, IndexError):
            continue
    return found


def _unread(text: str, processes: Mapping[int, tuple[int, GroupMember]]) -> list[list[str]]:
    """The fields of each row that :func:`parse_ps_tree` left out."""
    rows = (line.split() for line in text.splitlines())
    return [r for r in rows if r and not (r[0].isdecimal() and int(r[0]) in processes)]


def _concerns(row: list[str], pgid: int, known: Collection[int], tracked: Collection[int]) -> bool:
    """Could this unreadable row be a process of the scope? One that says too little could."""
    if len(row) < 3 or not all(field.isdecimal() for field in row[:3]):
        return True
    pid, parent, group = (int(field) for field in row[:3])
    return group == pgid or pid in known or parent in tracked


def _links(unread: list[list[str]]) -> dict[int, tuple[int, int]]:
    """``{pid: (parent, group)}`` of the unreadable rows that tell at least that."""
    return {
        int(row[0]): (int(row[1]), int(row[2]))
        for row in unread
        if len(row) >= 3 and all(field.isdecimal() for field in row[:3])
    }


def _descendants(
    processes: Mapping[int, tuple[int, GroupMember]],
    roots: Collection[int],
    links: Mapping[int, tuple[int, int]] | None = None,
) -> set[int]:
    """``roots`` and everything that descends from them, also through unreadable ``links``."""
    children: dict[int, list[int]] = {}
    for pid, (parent, _) in (*processes.items(), *(links or {}).items()):
        children.setdefault(parent, []).append(pid)
    found = set(roots)
    queue = list(found)
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in found:
                found.add(child)
                queue.append(child)
    return found


def _identities(rows: Collection[GroupMember]) -> Escapees:
    return frozenset((row.pid, row.started or 0) for row in rows)


def _latest(kind: str, found: Escapees) -> Escapees:
    """``found`` with one time for each PID that is unsure: the last look that listed it."""
    return frozenset(dict(sorted(found)).items()) if kind == _UNSURE else found


def _trackable(member: GroupMember) -> bool:
    """A live process that may be recorded and signalled: never init, the daemon or its group."""
    own_group = getattr(os, "getpgrp", None)
    return (
        not member.zombie
        and member.started is not None
        and member.pid > 1
        and member.pid != os.getpid()
        and (own_group is None or member.pgid != own_group())
    )


def _parse_processes(text: str, kind: str) -> tuple[str, Escapees]:
    """Boot id and processes of a record; :class:`ValueError` if no daemon wrote it like that.

    A record without a process is damaged too, as an empty one is deleted, never stored.
    """
    data = json.loads(text)
    if not isinstance(data, dict) or set(data) != {"boot_id", kind}:
        raise ValueError("unexpected fields")
    boot_id, rows = TypeAdapter(BootId).validate_python(data["boot_id"]), data[kind]
    if not isinstance(rows, list) or not rows:
        raise ValueError("no list of processes")
    found = set()
    for row in rows:
        if not isinstance(row, list) or [type(value) for value in row] != [int, int]:
            raise ValueError("unexpected types")
        if row[0] <= 1 or row[1] < 0:
            raise ValueError("impossible process")
        found.add((row[0], row[1]))
    return boot_id, frozenset(found)


def trees(
    processes: Mapping[int, tuple[int, GroupMember]],
    targets: Mapping[str, PidTarget],
    groups: Collection[int],
    escaped: Collection[int] = (),
) -> dict[str, tuple[GroupMember, ...]]:
    """Each target's process, first, and the live processes that descend from it.

    A process belongs to its nearest target only, so nested targets share nothing. One in
    a process group of ``groups`` (the workloads') or in ``escaped`` (theirs too) belongs
    to none, nor does what it started. A target that has ended is absent.
    """
    workloads = _descendants(
        processes,
        [pid for pid, (_, m) in processes.items() if m.pgid in groups or pid in escaped],
    )
    owners: dict[int, str] = {}
    for key, target in targets.items():
        found = processes.get(target.pid)
        if found is None or found[1].zombie or found[1].started != target.start_time_ticks:
            continue
        if target.pid not in workloads:
            owners[target.pid] = key

    def owner(pid: int) -> str | None:
        seen: set[int] = set()
        while pid in processes and pid not in seen:
            parent, _ = processes[pid]
            if pid in workloads:
                return None
            if pid in owners:
                return owners[pid]
            seen.add(pid)
            pid = parent
        return None

    members: dict[str, list[GroupMember]] = {
        key: [processes[pid][1]] for pid, key in owners.items()
    }
    for pid, (_, member) in processes.items():
        if pid in owners or member.zombie:
            continue
        if (nearest := owner(pid)) is not None:
            members[nearest].append(member)
    return {key: tuple(rows) for key, rows in members.items()}


class ProcessGroupProbe:
    """Scope, usage and reservation-target probe over process groups."""

    def __init__(
        self,
        host: MacosUnifiedMemoryProbe | None = None,
        *,
        runner: Runner = subprocess.run,
        private: PrivateMemoryReader | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.host = host or MacosUnifiedMemoryProbe(runner)
        self._runner = runner
        self._private = private
        self._clock = clock
        self._lock = threading.Lock()
        self._anchored: set[str] = set()
        self._seen: dict[str, Escapees] = {}
        self._reported: set[str] = set()
        self._looking = threading.RLock()
        self._directory: Path | None = None
        self._known: dict[tuple[str, str], Escapees] = {}
        self._saved: dict[tuple[str, str], Escapees] = {}

    def anchor(self, scope: str) -> None:
        """The caller holds the group's leader unreaped, so its id cannot be reused."""
        with self._lock:
            self._anchored.add(scope)

    def release_anchor(self, scope: str) -> None:
        """Call before the leader is reaped."""
        with self._lock:
            self._anchored.discard(scope)

    def _list(self, *arguments: str) -> str:
        """Output of ``ps``, which exits 1 without a message when nothing matches."""
        done = run_tool([_PS, *arguments], self._runner)
        nothing = not done.stdout.strip() and not done.stderr.strip()
        if done.returncode != 0 and not (done.returncode == 1 and nothing):
            raise ProbeError(f"ps exited with {done.returncode}")
        return done.stdout

    def _ps(self, *selection: str) -> tuple[GroupMember, ...]:
        """Selected processes."""
        return parse_ps(self._list(*_COLUMNS, *selection))

    @staticmethod
    def group_exists(pgid: int) -> bool:
        """``killpg(pgid, 0)``. macOS answers ``EPERM`` for a group of zombies: it exists."""
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def keep_escapees(self, directory: Path) -> None:
        """Store the records of escapees and members in ``directory``, and load them from there."""
        with self._looking:
            self._directory = directory

    def escapees(self, scope: str) -> Escapees:
        """The recorded processes of this scope that left its group."""
        return self._recorded(scope, _ESCAPEES)

    def _recorded(self, scope: str, kind: str) -> Escapees:
        with self._looking:
            known = self._known.get((scope, kind))
            if known is None:
                known = self._known[scope, kind] = self._saved[scope, kind] = self._load(
                    scope, kind
                )
            return known

    def _running(self, scope: str, processes: Mapping[int, tuple[int, GroupMember]]) -> set[int]:
        """Who of ``processes`` is recorded for the scope, wherever it is now."""
        known = self.escapees(scope) | self._recorded(scope, _MEMBERS)
        unsure = dict(self._recorded(scope, _UNSURE))
        return {
            pid
            for pid, (_, member) in processes.items()
            if not member.zombie
            and member.started is not None
            and ((pid, member.started) in known or member.started <= unsure.get(pid, -1))
        }

    def forget(self, scope: str) -> None:
        """Drop the stored records of a released scope, and those of earlier boots."""
        with self._looking:
            for kind in _KINDS:
                if self._directory is not None:
                    self._drop(self._directory, scope, kind)
                self._known.pop((scope, kind), None)
                self._saved.pop((scope, kind), None)

    def _drop(self, directory: Path, scope: str, kind: str) -> None:
        path = self._path(directory, scope, kind)
        try:
            path.unlink(missing_ok=True)
            path.with_suffix(".partial").unlink(missing_ok=True)
            boot_id = self.host.read_boot_id()
            for other in directory.glob(f"*.{kind}"):
                try:
                    found = _parse_processes(other.read_text(encoding="utf-8"), kind)[0]
                except ValueError:
                    continue
                if found != boot_id:
                    other.unlink(missing_ok=True)
        except OSError as exc:
            raise ProbeError(f"cannot drop the record {path.name}: {exc}") from exc

    @staticmethod
    def _path(directory: Path, scope: str, kind: str) -> Path:
        pgid, started = parse_group_scope(scope)
        return directory / f"{pgid}-{started}.{kind}"

    def _load(self, scope: str, kind: str) -> Escapees:
        if self._directory is None:
            return frozenset()
        path = self._path(self._directory, scope, kind)
        try:
            boot_id, found = _parse_processes(path.read_text(encoding="utf-8"), kind)
        except FileNotFoundError:
            return frozenset()
        except (OSError, ValueError) as exc:
            raise ProbeError(
                f"cannot read {path.name} in the launch records, so what left the process "
                "group is unknown"
            ) from exc
        return found if boot_id == self.host.read_boot_id() else frozenset()

    def _record(self, scope: str, kind: str, found: Escapees) -> None:
        """Keep ``found``; a failed store is an error and is tried again at the next look."""
        self._known[scope, kind] = found
        if self._directory is None or self._saved.get((scope, kind), frozenset()) == found:
            return
        path = self._path(self._directory, scope, kind)
        try:
            if not found:
                path.unlink(missing_ok=True)
            else:
                self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                partial = path.with_suffix(".partial")
                with partial.open("w", encoding="utf-8") as out:
                    json.dump({"boot_id": self.host.read_boot_id(), kind: sorted(found)}, out)
                    out.flush()
                    os.fsync(out.fileno())
                partial.replace(path)
        except OSError as exc:
            raise ProbeError(f"cannot store the record {path.name}: {exc}") from exc
        self._saved[scope, kind] = found

    def _every(self) -> tuple[dict[int, tuple[int, GroupMember]], list[list[str]]]:
        """Every process with its parent, and the rows that cannot be read."""
        text = self._list("-A", *_TREE_COLUMNS)
        processes = parse_ps_tree(text)
        return processes, _unread(text, processes)

    def look(self, scope: str) -> ScopeProcesses:
        """What runs of this scope; empty only when verified gone.

        ``ps`` and ``killpg`` must agree: a group that exists but lists no member
        raises :class:`ProbeError` instead of counting as empty. So does a group
        that cannot be told from a later one with the same id
        (:class:`GroupUnproven`), and a row that cannot be read and may be a
        process of the scope. Everybody who is known by a proven group or by descent from
        a recorded process is stored before any of these is raised.
        """
        pgid, started = parse_group_scope(scope)
        with self._looking:
            recorded = self._recorded_pids(scope)
            exists = self.group_exists(pgid)
            if not exists and not recorded:
                for kind in _KINDS:
                    self._record(scope, kind, frozenset())
                self._gone(scope)
                return ScopeProcesses((), ())
            processes, unread = self._every()
            looked = int(self._clock())
            if not processes:
                raise ProbeError("ps lists no process")
            links = _links(unread)
            hidden = {pid for pid, (_, group_id) in links.items() if group_id == pgid}
            group: tuple[GroupMember, ...] = ()
            roots = self._running(scope, processes)
            problem: ProbeError | None = None
            if exists:
                rows = tuple(m for _, m in processes.values() if m.pgid == pgid)
                if not rows and self.group_exists(pgid):
                    problem = ProbeError(f"ps lists no member of existing process group {pgid}")
                live = tuple(row for row in rows if not row.zombie)
                try:
                    if (live or hidden) and self._is_same_group(scope, pgid, started, rows, live):
                        group = live
                        roots |= hidden
                except GroupUnproven as exc:
                    problem = exc
            members = {row.pid for row in group}
            tracked = _descendants(processes, members | roots, links)
            outside = tuple(
                processes[pid][1]
                for pid in sorted(tracked - members)
                if pid in processes and _trackable(processes[pid][1])
            )
            inside = tuple(m for m in outside if problem is not None and m.pgid == pgid)
            escaped = tuple(row for row in outside if row not in inside)
            if any(_concerns(row, pgid, recorded, tracked) for row in unread):
                problem = ProbeError(f"ps lists a process of {scope} that cannot be read")
            looked = max(looked, *(member.started or 0 for _, member in processes.values()))
            found = {
                _ESCAPEES: _identities(escaped),
                _MEMBERS: _identities(group + inside),
                _UNSURE: frozenset(
                    (pid, looked)
                    for pid in tracked & links.keys()
                    if pid > 1 and pid != os.getpid()
                ),
            }
            self._remember(scope, found, _identities(group), settled=problem is None)
            if problem is not None:
                raise problem
            if not group:
                self._gone(scope)
            return ScopeProcesses(group, escaped)

    def _recorded_pids(self, scope: str) -> set[int]:
        return {pid for kind in _KINDS for pid, _ in self._recorded(scope, kind)}

    def _remember(
        self, scope: str, found: Mapping[str, Escapees], proof: Escapees, *, settled: bool
    ) -> None:
        """Keep what a look found. If it has not ``settled``, nobody recorded earlier is dropped.

        Only ``proof``, the members of a proven group, can prove that group later. Every record
        first gains whom it lacks, and only then does any let go of somebody. So a write that
        fails, or a crash, leaves who moves between two of them in both, never in none.
        """
        with self._lock:
            if proof:
                self._seen[scope] = self._seen.get(scope, frozenset()) | proof
        earlier = {kind: self._recorded(scope, kind) for kind in found}
        failed: ProbeError | None = None
        for kind, new in found.items():
            saved = self._saved.get((scope, kind), frozenset())
            if new - saved:
                try:
                    self._record(scope, kind, _latest(kind, earlier[kind] | saved | new))
                except ProbeError as exc:
                    failed = failed or exc
        if failed is not None:
            raise failed
        for kind, new in found.items():
            self._record(scope, kind, new if settled else _latest(kind, earlier[kind] | new))
        if settled and proof:
            with self._lock:
                self._seen[scope] = proof

    def survivors(self, scope: str) -> tuple[GroupMember, ...]:
        """Live members of this group instance and its escapees; see :meth:`look`."""
        found = self.look(scope)
        return found.group + found.escaped

    def _gone(self, scope: str) -> None:
        """Forget what proved the group. The record of escapees is not touched."""
        with self._lock:
            self._seen.pop(scope, None)
            self._reported.discard(scope)

    def _is_same_group(
        self,
        scope: str,
        pgid: int,
        started: int,
        rows: tuple[GroupMember, ...],
        live: tuple[GroupMember, ...],
    ) -> bool:
        """Is this the group that was launched, or a later one that reuses its id?"""
        with self._lock:
            anchored = scope in self._anchored
            seen = self._seen.get(scope, frozenset())
        if anchored:
            return True
        leader = next((row for row in rows if row.pid == pgid), None)
        if leader is not None and leader.started is not None:
            return leader.started == started
        if any((row.pid, row.started) in seen for row in live):
            return True
        if any(self._session(row.pid) not in (None, pgid) for row in live):
            return False
        raise GroupUnproven(
            f"the leader of process group {pgid} has exited, and nothing shows whether its "
            "members belong to the workload"
        )

    @staticmethod
    def _session(pid: int) -> int | None:
        """A workload leads its own session, so every member of its group is in it."""
        try:
            return os.getsid(pid)
        except OSError:
            return None

    def is_populated(self, cgroup_path: str) -> bool:
        return bool(self.survivors(cgroup_path))

    def is_drained(self, cgroup_path: str) -> bool:
        return not self.survivors(cgroup_path)

    def scope_state(self, cgroup_path: str) -> ScopeState:
        """Members and escapees are all there is, so there is nothing between the two."""
        return ScopeState.POPULATED if self.survivors(cgroup_path) else ScopeState.REMOVED

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        """RSS of the largest member or escapee: a lower bound, whatever pages they share."""
        rows = self.survivors(cgroup_path)
        if not rows:
            raise ScopeGone(f"process group {cgroup_path} no longer exists")
        with reading("process group memory"):
            return ScopeMemory(current_bytes=max(row.rss_bytes for row in rows))

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        """Usage of the group. An unproven group reports none, so its charge stays held."""
        try:
            usage = {"host": self.read_scope_memory(cgroup_path).working_set}
        except GroupUnproven as exc:
            self._report(workload_id, cgroup_path, exc)
            usage = {}
        with reading("workload usage"):
            return WorkloadUsage.model_validate(
                {
                    "workload_id": workload_id,
                    "cgroup_path": cgroup_path,
                    "usage": usage,
                    "populated": True,
                }
            )

    def _report(self, workload_id: str, scope: str, problem: GroupUnproven) -> None:
        """Say once that only an operator can decide about this group."""
        with self._lock:
            known = scope in self._reported
            self._reported.add(scope)
        if not known:
            log.warning(
                "%s: %s; it is not signalled and the charge stays held until the group is gone",
                workload_id,
                problem,
            )

    def process(self, pid: int) -> GroupMember | None:
        """The live process ``pid``, or ``None`` once it has exited."""
        if pid <= 0:
            raise ProbeError(f"invalid pid {pid}")
        rows = self._ps("-p", str(pid))
        if not rows:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return None
            except (OSError, OverflowError) as exc:
                raise ProbeError(f"ps does not list process {pid}") from exc
            raise ProbeError(f"ps does not list existing process {pid}")
        if len(rows) != 1 or rows[0].pid != pid:
            raise ProbeError(f"ps listed other processes than {pid}")
        return None if rows[0].zombie else rows[0]

    def identity(self, pid: int) -> ProcessIdentity:
        """Identity of a process that leads its own group."""
        row = self.process(pid)
        if row is None or row.started is None:
            raise ProbeError(f"process {pid} exited during inspection")
        if row.pgid != pid:
            raise ProbeError(f"process {pid} does not lead its process group")
        with reading("process identity"):
            return ProcessIdentity(
                pid=pid,
                start_time_ticks=row.started,
                boot_id=self.host.read_boot_id(),
                cgroup_path=group_scope(pid, row.started),
            )

    def is_alive(self, process: ProcessIdentity) -> bool:
        if self.host.read_boot_id() != process.boot_id:
            return False
        row = self.process(process.pid)
        return row is not None and row.started == process.start_time_ticks

    def read_cgroup_inode(self, cgroup_path: str) -> int:
        raise ProbeError(f"this host has no cgroups (cannot resolve {cgroup_path}); name a pid")

    def read_start_time(self, pid: int) -> int:
        row = self.process(pid)
        if row is None or row.started is None:
            raise ScopeGone(f"process {pid} no longer exists")
        return row.started

    def group_of_pid(self, pid: int) -> str | None:
        """The scope ``pid`` is in: a workload's also for an escapee and what descends from it.

        For any other nonleader exclude every workload with this PGID, even after reuse.
        """
        row = self.process(pid)
        if row is None:
            return None
        if row.pgid <= 0 or row.started is None:
            raise ProbeError(f"cannot identify process group of {pid}")
        if (workload := self._workload_of(row)) is not None:
            return workload
        if row.pgid != pid:
            return MemberGroup(f"{SCOPE_ROOT}/{row.pgid}")
        return group_scope(row.pgid, row.started)

    def _scopes(self) -> set[str]:
        """Every scope this probe watched or has a stored record of."""
        with self._lock:
            found = self._anchored | set(self._seen)
        found |= {scope for (scope, _), known in self._known.items() if known}
        if self._directory is None:
            return found
        try:
            names = {path.stem for kind in _KINDS for path in self._directory.glob(f"*.{kind}")}
        except OSError as exc:
            raise ProbeError(f"cannot list the launch records: {exc}") from exc
        stored = {
            f"{SCOPE_ROOT}/{name}" for name in names if _SCOPE_RE.fullmatch(f"{SCOPE_ROOT}/{name}")
        }
        return found | {scope for scope in stored - found if self._recorded_pids(scope)}

    def _workload_of(self, row: GroupMember) -> str | None:
        """The scope of the workload that ``row`` left or descends from, if it did."""
        with self._looking:
            scopes = sorted(self._scopes())
            if not scopes:
                return None
            groups = {parse_group_scope(scope)[0]: scope for scope in scopes}
            escaped = {entry: scope for scope in scopes for entry in self.escapees(scope)}
        if (row.pid, row.started) in escaped:
            return escaped[(row.pid, row.started or 0)]
        if row.pgid in groups:
            return None
        processes, _ = self._every()
        ours = {pid: scope for scope in scopes for pid in self._running(scope, processes)}
        pid, seen = row.pid, set[int]()
        while pid in processes and pid not in seen:
            parent, member = processes[pid]
            if pid in ours:
                return ours[pid]
            if member.pgid in groups:
                return groups[member.pgid]
            seen.add(pid)
            pid = parent
        return None

    def read_process_usage(self, pid: int, start_time_ticks: int) -> int:
        """Resident memory of one process instance."""
        row = self.process(pid)
        if row is None or row.started != start_time_ticks:
            raise ScopeGone(f"process {pid} no longer exists")
        return row.rss_bytes

    def read_trees(
        self, targets: Mapping[str, PidTarget], scopes: Collection[str]
    ) -> dict[str, int]:
        """Memory of each target's process and its descendants, from one list of processes.

        It is the sum of what each process holds alone, so all targets are credited. Where
        that cannot be read (a process of another user), only resident memory is left,
        which may include shared pages: of all such targets the one with the largest
        process gets the size of that process, and the others are absent.
        """
        if not targets:
            return {}
        groups = {parse_group_scope(scope)[0] for scope in scopes}
        processes = parse_ps_tree(self._list("-A", *_TREE_COLUMNS))
        escaped = {pid for scope in scopes for pid in self._running(scope, processes)}
        exact: dict[str, int] = {}
        shared: dict[str, int] = {}
        for key, members in trees(processes, targets, groups, escaped).items():
            alone = [self._held_alone(member) for member in members]
            if alone[0] is None:
                shared[key] = max(member.rss_bytes for member in members)
            else:
                exact[key] = sum(amount or 0 for amount in alone)
        if shared:
            largest = max(shared, key=lambda key: (shared[key], key))
            exact[largest] = shared[largest]
        return exact

    def _held_alone(self, member: GroupMember) -> int | None:
        if self._private is None or member.started is None:
            return None
        return self._private.private_bytes(member.pid, member.started)
