"""Process groups as workload scopes, for hosts without cgroups (macOS).

A workload is launched as the leader of its own session and process group, so
its members can be listed (``ps -g``), signalled (``killpg``) and proven gone
(``killpg(pgid, 0)`` fails with ``ESRCH``). Its scope has a synthetic path that
names one group instance::

    /ballast-pgrp/<pgid>-<start time of its leader, in epoch seconds>

A PID is not reused while a process group has that id, so a group whose leader
has exited still belongs to the workload. A *leader* with another start time
proves the opposite: the id was free in between, and the workload is gone.

Usage is the resident memory (RSS) of all members. Limits, compared to a cgroup:

* pages that several members map are counted once in each of them;
* memory that a Metal client allocates through the GPU driver may be missing
  from RSS. It then stays charged, which is the safe side;
* a process that starts a session or process group of its own leaves the scope,
  and is neither measured nor stopped.
"""

from __future__ import annotations

import calendar
import os
import re
import subprocess
from dataclasses import dataclass

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe, Runner, run_tool
from ballastd.probes.protocol import ScopeMemory, ScopeState, WorkloadUsage

__all__ = [
    "SCOPE_ROOT",
    "GroupMember",
    "ProcessGroupProbe",
    "group_scope",
    "parse_group_scope",
    "parse_lstart",
    "parse_ps",
]

SCOPE_ROOT = "/ballast-pgrp"

_PS = "/bin/ps"
_COLUMNS = ("-o", "pid=", "-o", "pgid=", "-o", "stat=", "-o", "rss=", "-o", "lstart=")
"""One ``-o`` per column: in ``-o pid=,rss=`` BSD ps takes ``,rss=`` as the title of ``pid``."""
_SCOPE_RE = re.compile(re.escape(SCOPE_ROOT) + r"/([1-9][0-9]*)-([0-9]+)")
_LSTART_RE = re.compile(
    r"[A-Z][a-z]{2} ([A-Z][a-z]{2}) +([0-9]{1,2}) ([0-9]{2}):([0-9]{2}):([0-9]{2}) ([0-9]{4})"
)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True, slots=True)
class GroupMember:
    pid: int
    pgid: int
    zombie: bool
    """It has exited and holds no memory; only its exit status is left."""
    rss_bytes: int
    started: int | None
    """Start time in epoch seconds (``None``: not reported for a zombie)."""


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


class ProcessGroupProbe:
    """Scope, usage and reservation-target probe over process groups."""

    def __init__(
        self, host: MacosUnifiedMemoryProbe | None = None, *, runner: Runner = subprocess.run
    ) -> None:
        self.host = host or MacosUnifiedMemoryProbe(runner)
        self._runner = runner

    def _ps(self, *selection: str) -> tuple[GroupMember, ...]:
        """Selected processes. ``ps`` exits 1 without a message when nothing matches."""
        done = run_tool([_PS, *_COLUMNS, *selection], self._runner)
        nothing = not done.stdout.strip() and not done.stderr.strip()
        if done.returncode != 0 and not (done.returncode == 1 and nothing):
            raise ProbeError(f"ps exited with {done.returncode}")
        return parse_ps(done.stdout)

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
        raises :class:`ProbeError` instead of counting as empty.
        """
        pgid, started = parse_group_scope(scope)
        if not self.group_exists(pgid):
            return ()
        rows = self.members(pgid)
        if not rows:
            if self.group_exists(pgid):
                raise ProbeError(f"ps lists no member of existing process group {pgid}")
            return ()
        leader = next((row for row in rows if row.pid == pgid), None)
        if leader is not None and leader.started not in (None, started):
            return ()
        return tuple(row for row in rows if not row.zombie)

    def is_populated(self, cgroup_path: str) -> bool:
        return bool(self.survivors(cgroup_path))

    def is_drained(self, cgroup_path: str) -> bool:
        return not self.survivors(cgroup_path)

    def scope_state(self, cgroup_path: str) -> ScopeState:
        """An empty process group no longer exists, so there is nothing between the two."""
        return ScopeState.POPULATED if self.survivors(cgroup_path) else ScopeState.REMOVED

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        rows = self.survivors(cgroup_path)
        if not rows:
            raise ScopeGone(f"process group {cgroup_path} no longer exists")
        with reading("process group memory"):
            return ScopeMemory(current_bytes=sum(row.rss_bytes for row in rows))

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        memory = self.read_scope_memory(cgroup_path)
        with reading("workload usage"):
            return WorkloadUsage.model_validate(
                {
                    "workload_id": workload_id,
                    "cgroup_path": cgroup_path,
                    "usage": {"host": memory.working_set},
                    "populated": True,
                }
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
        """The scope ``pid`` is in. Unknown (an error) once the group's leader has exited."""
        row = self.process(pid)
        if row is None:
            return None
        leader = row if row.pgid == pid else self.process(row.pgid)
        if leader is None or leader.started is None:
            raise ProbeError(f"the leader of process group {row.pgid} has exited")
        return group_scope(row.pgid, leader.started)

    def read_process_usage(self, pid: int, start_time_ticks: int) -> int:
        """Resident memory of one process instance."""
        row = self.process(pid)
        if row is None or row.started != start_time_ticks:
            raise ScopeGone(f"process {pid} no longer exists")
        return row.rss_bytes
