"""Which processes belong to one Job Object, and whether they have all ended.

Children are created in the job of their parent, except those of packaged programs
(such as the Microsoft Store's Python), which Windows creates outside every job. A
:class:`JobScope` finds those, puts them into the job, and says when nothing the
workload started is left. It rests on four facts:

* **An open handle pins a PID.** A process we hold cannot give its PID to another one.
  Held processes are the scope's *members*; everything is derived from them.
* **The kernel reports who enters a job.** A completion port receives the PID of every
  process that joins, also of one that ended long before we look.
* **One system call lists every process with its parent and creation time**, so a
  process is known by PID and creation time even if it ends before it can be opened.
* **Parents never change.** A process that was not ours once never will be.

:meth:`JobScope.look` applies them in this order:

1. Hold every process that joined since the last look. One that has ended already
   leaves a *ghost*: a PID that was ours until, at the latest, its next holder was created.
2. Note whether the job is empty and which members have ended, then list all processes.
   Whatever an ended process started is on that list, or has ended as well.
3. Ask the port again who joined: those are in the job. One that ended meanwhile is a
   ghost until the *next* list, which is the first to show all it started. What remains of
   the descendants of members and ghosts was started outside the job.
4. Put those into the job. Only a child of a *held* parent qualifies, and only after its
   own handle confirmed parent and creation time, so no reused PID leads to a stranger.

A descendant that cannot be contained, or no longer be identified, *breaches* the scope:
it counts as populated until the daemon ends. That it ended proves nothing, because what
it started may be running. A failed call is no such evidence. It fails the look, and the
next one first finishes judging the same list, so nothing seen is ever forgotten.

What Windows does not reveal, and this cannot tell:

* A child that escapes, starts a process and ends, all between two looks, is on no list,
  and its own child has a parent unknown to us.
* A process that another program starts on the workload's behalf (a service, the task
  scheduler) is that program's child, not the workload's.
* Windows does not guarantee to deliver job notifications (it can run out of kernel
  memory). A lost one can breach a scope needlessly. It can hide an escaped process only
  if the parent joined and ended between two looks as well.
* A PID can pass from one process to another between the two readings of the port around
  one list. If none of them lives long enough to be opened, a listed process with that PID
  is taken for the one that joined, and what any of them started may breach the scope.
* A breach is not stored. Closing the job ends only what is in it, so after a restart of
  the daemon an escaped process is nobody's.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final

from ballastd.errors import ProbeError
from ballastd.win32 import ERROR_ACCESS_DENIED, Kernel32, ProcessEntry, Win32Error

__all__ = ["JobScope", "denied"]

_CONTAIN_ROUNDS: Final = 16

_log = logging.getLogger("ballastd")

_Entries = dict[ProcessEntry, None]


def denied(exc: BaseException | None) -> bool:
    return isinstance(exc, Win32Error) and exc.code == ERROR_ACCESS_DENIED


@dataclass(slots=True)
class _Member:
    """A process of the scope, whose open handle keeps its PID from being reused."""

    handle: int
    created: int
    inside: bool
    reported: bool = False
    """Whether the port has announced it, so that a further notice means another process."""


@dataclass(frozen=True, slots=True, eq=False)
class _Ghost:
    """A process that joined the job and ended before it could be held.

    Its PID was its own until ``until`` at the latest, when a process outside the job, or
    one held by now, was created with it. Two ghosts can share a PID.
    """

    pid: int
    until: float


@dataclass(slots=True)
class _Listing:
    """All processes at one moment, and what was known right before it was taken."""

    processes: tuple[ProcessEntry, ...]
    idle: bool
    ended: tuple[int, ...]
    ghosts: tuple[_Ghost, ...]
    """Those that ended before it was taken."""
    joined: Counter[int] | None = None
    """Who joined the job around that moment; ``None`` until the port was read again."""
    passing: list[_Ghost] = field(default_factory=list)
    """Those of ``joined`` that have ended, before or after it was taken."""

    def explains(self, entry: ProcessEntry) -> bool:
        """Can this be one of the processes that joined and ended around that moment?"""
        return any(g.pid == entry.pid and entry.created < g.until for g in self.passing)

    def descendants(self, members: dict[int, _Member], since: int) -> _Entries:
        """What the members and ghosts started, parents first.

        A child is not older than its parent, and no ghost is older than ``since``. Whoever
        is listed with the PID of a ghost that had ended before is its successor. For one
        that was passing it can be the ghost itself, an earlier or a later holder, so
        nothing follows from that.
        """
        children: defaultdict[int, list[ProcessEntry]] = defaultdict(list)
        oldest: dict[int, int] = {}
        for entry in self.processes:
            children[entry.parent].append(entry)
            oldest[entry.pid] = min(entry.created, oldest.get(entry.pid, entry.created))
        spans: deque[tuple[int, int, float]] = deque(
            (pid, member.created, math.inf) for pid, member in members.items()
        )
        spans.extend((g.pid, since, min(g.until, oldest.get(g.pid, math.inf))) for g in self.ghosts)
        spans.extend((g.pid, since, g.until) for g in self.passing)
        found: _Entries = {}
        while spans:
            parent, start, stop = spans.popleft()
            for entry in children[parent]:
                if start <= entry.created <= stop and entry not in found:
                    found[entry] = None
                    spans.append((entry.pid, entry.created, math.inf))
        return found


@dataclass(slots=True)
class JobScope:
    """A job we own, its notifications, and a handle to every process known to be ours.

    ``breach`` says why the scope can never be called empty again; it is never cleared.
    ``contained`` and ``empty`` are the findings of the last completed look.
    """

    api: Kernel32
    path: str
    job: int
    port: int
    members: dict[int, _Member] = field(default_factory=dict)
    breach: str | None = None
    contained: bool = False
    empty: bool = False
    _since: int = 0
    _joined: Counter[int] = field(default_factory=Counter)
    _ghosts: list[_Ghost] = field(default_factory=list)
    _strangers: frozenset[ProcessEntry] = frozenset()
    _listing: _Listing | None = None

    @classmethod
    def create(cls, api: Kernel32, path: str, name: str) -> JobScope:
        """A new job that reports to a port of its own. :class:`OSError` if it exists."""
        job = api.create_job(name)
        try:
            port = api.create_port()
        except OSError:
            api.close(job)
            raise
        scope = cls(api, path, job, port)
        try:
            api.notify(job, port)
        except OSError:
            scope.close()
            raise
        return scope

    def handles(self) -> Iterator[int]:
        yield from (member.handle for member in self.members.values())
        yield self.job
        yield self.port

    def close(self) -> None:
        """Give up all handles, which ends whatever is left in the job."""
        for handle in tuple(self.handles()):
            self.api.close(handle)

    def adopt(self, pid: int) -> _Member:
        """Hold the workload's first process, which has not run yet, before it is assigned."""
        handle = self.api.open_process(pid, manage=True)
        if handle is None:
            raise ProbeError(f"process {pid} is gone")
        member = self._hold(pid, handle, inside=False)
        self._since = member.created
        return member

    def enter(self, pid: int) -> None:
        """Put an adopted process into the job."""
        member = self.members[pid]
        self.api.assign(self.job, member.handle)
        if not self.api.in_job(member.handle, self.job):
            raise ProbeError(f"process {pid} did not enter its job object")
        member.inside = True

    def look(self) -> None:
        """Bring the scope up to date, first finishing a look that failed half-way."""
        self.contained = self.empty = False
        if self._listing is not None:
            self._judge(self._listing)
            self._listing = None
        self._listing = self._list()
        self._judge(self._listing)
        self._listing = None

    def end(self) -> None:
        """Terminate the job, and again as long as something had to be put into it."""
        try:
            self.look()
        finally:
            self.api.terminate_job(self.job)
        for _ in range(_CONTAIN_ROUNDS):
            self.look()
            if not self.contained:
                return
            self.api.terminate_job(self.job)
        raise ProbeError(f"{self.path} keeps starting processes outside its job object")

    def _list(self) -> _Listing:
        present = self.api.job_pids(self.job)
        self._read_port()
        for pid in present:
            if pid not in self.members and pid not in self._joined:
                self._joined[pid] = 0
        for pid in tuple(self._joined):
            self._take_in(pid)
        idle = self.api.job_active(self.job) == 0
        ended = tuple(pid for pid, m in self.members.items() if not self.api.running(m.handle))
        ghosts = tuple(self._ghosts)
        return _Listing(self.api.processes(), idle, ended, ghosts)

    def _judge(self, listing: _Listing) -> None:
        self._read_port()
        if listing.joined is None:
            listing.joined = Counter(self._joined)
        for pid in tuple(self._joined):
            ghost = self._take_in(pid)
            if ghost is not None and listing.joined[pid]:
                listing.passing.append(ghost)
        ours = listing.descendants(self.members, self._since)
        for entry in ours:
            if entry not in self._strangers and not listing.explains(entry):
                self._resolve(entry)
        if self.breach is not None:
            self._retry()
        self._strangers = frozenset(
            entry
            for entry in listing.processes
            if entry in self._strangers or (entry not in ours and not listing.explains(entry))
        )
        self._ghosts = [ghost for ghost in self._ghosts if ghost not in listing.ghosts]
        for pid in listing.ended:
            if (member := self.members.pop(pid, None)) is not None:
                self.api.close(member.handle)
        quiet = listing.idle and not (self.members or self._ghosts)
        self.empty = quiet and self.breach is None

    def _read_port(self) -> None:
        """Collect who joined; each PID is kept until it is held or known to have ended."""
        for pid in self.api.joined(self.port):
            self._joined[pid] += 1

    def _take_in(self, pid: int) -> _Ghost | None:
        """Hold who joined with this PID; the ghost of those before it that have ended.

        A PID can have joined more than once. Only the last process with it can still be
        there, and as it keeps the PID, each further notice was about an earlier one. The
        port is read again once it is held, or its own notice might still be missing.
        """
        until = None if pid in self.members else self._hold_if_inside(pid)
        self._read_port()
        notices = self._joined[pid]
        if until is None:
            member = self.members[pid]
            until = member.created
            if notices and member.inside and not member.reported:
                member.reported = True
                notices -= 1
            ended = notices > 0
        else:
            ended = True
        del self._joined[pid]
        if not ended:
            return None
        ghost = _Ghost(pid, until)
        self._ghosts.append(ghost)
        return ghost

    def _hold_if_inside(self, pid: int) -> float | None:
        """Hold a process that joined the job, or say until when its PID can have been its own.

        Whoever runs with its PID without being in the job got it later, as did one that may
        not even be opened. One that has ended may be the process itself.
        """
        try:
            handle = self.api.open_process(pid)
        except Win32Error as exc:
            if not denied(exc) or pid in self.api.job_pids(self.job):
                raise
            return math.inf
        if handle is None:
            return math.inf
        kept = False
        try:
            if self.api.in_job(handle, self.job):
                self.members[pid] = _Member(handle, self.api.created_at(handle), inside=True)
                kept = True
                return None
            return self.api.created_at(handle) if self.api.running(handle) else math.inf
        finally:
            if not kept:
                self.api.close(handle)

    def _hold(self, pid: int, handle: int, *, inside: bool) -> _Member:
        """Take over a handle, or close it if the process cannot be dated."""
        try:
            member = _Member(handle, self.api.created_at(handle), inside)
        except OSError:
            self.api.close(handle)
            raise
        self.members[pid] = member
        return member

    def _resolve(self, entry: ProcessEntry) -> None:
        """Hold a descendant that did not report itself, and see that it is in the job."""
        held = self.members.get(entry.pid)
        if held is not None and held.created == entry.created:
            if not held.inside:
                self._contain(entry.pid, held)
            return
        parent = self.members.get(entry.parent)
        if parent is None or entry.created < parent.created:
            self._breach(entry.pid, "its parent has ended, so it cannot be told from a stranger")
            return
        try:
            handle = None if held is not None else self.api.open_process(entry.pid)
        except Win32Error as exc:
            if not denied(exc):
                raise
            self._breach(entry.pid, exc)
            return
        if handle is None:
            self._breach(entry.pid, "it ended before it could be inspected")
            return
        try:
            same = entry.created == self.api.created_at(handle)
            same = same and entry.parent == self.api.parent_of(handle)
            inside = same and self.api.in_job(handle, self.job)
        except OSError:
            self.api.close(handle)
            raise
        if not same:
            self.api.close(handle)
            self._breach(entry.pid, "it ended before it could be inspected")
            return
        member = self.members[entry.pid] = _Member(handle, entry.created, inside)
        if not inside:
            self._contain(entry.pid, member)

    def _contain(self, pid: int, member: _Member) -> None:
        """Put a held process into the job. It is a breach if Windows forbids it or it ended.

        Any other failure is raised; the process stays held and the next look tries again.
        """
        try:
            with self.api.process(pid, manage=True) as managed:
                if managed is None:
                    self._breach(pid, "it ended before it could be put into it")
                    return
                self.api.assign(self.job, managed)
                member.inside = self.contained = True
        except Win32Error as exc:
            if member.inside or (not denied(exc) and self.api.running(member.handle)):
                raise
            self._breach(pid, exc)

    def _retry(self) -> None:
        for pid, member in self.members.items():
            if not member.inside and self.api.running(member.handle):
                self._contain(pid, member)

    def _breach(self, pid: int, why: Win32Error | str) -> None:
        if self.breach is None:
            self.breach = (
                f"process {pid} escaped the job object of {self.path} and cannot be put into "
                f"it ({why}); the workload counts as running until ballastd is restarted"
            )
            _log.error("%s", self.breach)
