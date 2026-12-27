"""Process groups as workload scopes, for hosts without cgroups (macOS).

A workload is launched as the leader of its own session and process group, so
its members can be listed (``ps -g``), signalled (``killpg``) and proven gone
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

Usage is the resident memory (RSS) of the *largest* member, not the sum. Forked
processes share pages, and ``ps`` counts those once in each of them. The largest
RSS never exceeds what the group really holds; the rest stays charged. Limits,
compared to a cgroup:

* a workload spread over several processes gets credit for one of them only;
* memory that a Metal client allocates through the GPU driver may be missing
  from RSS. It then stays charged, which is the safe side;
* a process that starts a session or process group of its own leaves the scope,
  and is neither measured nor stopped.

A reservation's process is measured with everything it started
(:meth:`ProcessGroupProbe.read_trees`), whatever group that is in.
"""

from __future__ import annotations

import calendar
import logging
import os
import re
import subprocess
import threading
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity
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


def trees(
    processes: Mapping[int, tuple[int, GroupMember]],
    targets: Mapping[str, PidTarget],
    groups: Collection[int],
) -> dict[str, tuple[GroupMember, ...]]:
    """Each target's process, first, and the live processes that descend from it.

    A process belongs to its nearest target only, so nested targets share nothing. One in
    a process group of ``groups`` (the workloads') belongs to none, nor does what it
    started. A target that has ended is absent.
    """
    owners: dict[int, str] = {}
    for key, target in targets.items():
        found = processes.get(target.pid)
        if found is None or found[1].zombie or found[1].started != target.start_time_ticks:
            continue
        if found[1].pgid not in groups:
            owners[target.pid] = key

    def owner(pid: int) -> str | None:
        seen: set[int] = set()
        while pid in processes and pid not in seen:
            parent, member = processes[pid]
            if member.pgid in groups:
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
    ) -> None:
        self.host = host or MacosUnifiedMemoryProbe(runner)
        self._runner = runner
        self._private = private
        self._lock = threading.Lock()
        self._anchored: set[str] = set()
        self._seen: dict[str, frozenset[tuple[int, int | None]]] = {}
        self._reported: set[str] = set()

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

    def members(self, pgid: int) -> tuple[GroupMember, ...]:
        """Every member, zombies included.

        Linux ``ps -g`` selects a session, so rows of other groups are dropped.
        """
        return tuple(row for row in self._ps("-g", str(pgid)) if row.pgid == pgid)

    def survivors(self, scope: str) -> tuple[GroupMember, ...]:
        """Live members of this group instance; empty only when verified gone.

        ``ps`` and ``killpg`` must agree: a group that exists but lists no member
        raises :class:`ProbeError` instead of counting as empty. So does a group
        that cannot be told from a later one with the same id
        (:class:`GroupUnproven`).
        """
        pgid, started = parse_group_scope(scope)
        if not self.group_exists(pgid):
            return self._gone(scope)
        rows = self.members(pgid)
        if not rows:
            if self.group_exists(pgid):
                raise ProbeError(f"ps lists no member of existing process group {pgid}")
            return self._gone(scope)
        live = tuple(row for row in rows if not row.zombie)
        if not live or not self._is_same_group(scope, pgid, started, rows, live):
            return self._gone(scope)
        with self._lock:
            self._seen[scope] = frozenset((row.pid, row.started) for row in live)
        return live

    def _gone(self, scope: str) -> tuple[GroupMember, ...]:
        with self._lock:
            self._seen.pop(scope, None)
            self._reported.discard(scope)
        return ()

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
        """An empty process group no longer exists, so there is nothing between the two."""
        return ScopeState.POPULATED if self.survivors(cgroup_path) else ScopeState.REMOVED

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        """RSS of the largest member: a lower bound, whatever pages members share."""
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
        """For a nonleader exclude every workload with this PGID, even after reuse."""
        row = self.process(pid)
        if row is None:
            return None
        if row.pgid <= 0 or row.started is None:
            raise ProbeError(f"cannot identify process group of {pid}")
        if row.pgid != pid:
            return MemberGroup(f"{SCOPE_ROOT}/{row.pgid}")
        return group_scope(row.pgid, row.started)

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
        exact: dict[str, int] = {}
        shared: dict[str, int] = {}
        for key, members in trees(processes, targets, groups).items():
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
