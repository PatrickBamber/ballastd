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
   leaves a *ghost*: a PID that did belong to us and may name another process by now.
2. Note whether the job is empty and which members have ended, then list all processes.
   Whatever an ended process started is on that list, or has ended as well.
3. Ask the port again who joined: those are in the job. What remains of the members'
   descendants was started outside it.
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
* A PID that passes from an escaped process to one in the job (or back) between the two
  readings of the port around one list is taken for a single process.
* A breach is not stored. Closing the job ends only what is in it, so after a restart of
  the daemon an escaped process is nobody's.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict, deque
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


@dataclass(slots=True)
class _Listing:
    """All processes at one moment, and what was known right before it was taken."""

    processes: tuple[ProcessEntry, ...]
    idle: bool
    ended: tuple[int, ...]
    ghosts: frozenset[int]
    joined: frozenset[int] | None = None
    """Who joined the job around that moment; ``None`` until the port was read again."""

    def descendants(self, members: dict[int, int], ghosts: set[int], since: int) -> _Entries:
        """What the members (PID to creation time) and ghosts started, parents first.

        A child is not older than its parent. A ghost is not older than ``since``, and its
        PID stopped being its own when the next process with that PID was created.
        """
        children: defaultdict[int, list[ProcessEntry]] = defaultdict(list)
        created: dict[int, int] = {}
        for entry in self.processes:
            children[entry.parent].append(entry)
            created[entry.pid] = min(entry.created, created.get(entry.pid, entry.created))
        joined = self.joined or frozenset()
        known = members | {pid: created[pid] for pid in joined if pid in created}
        gone = (ghosts & self.ghosts) | {pid for pid in ghosts & joined if pid not in created}
        spans: deque[tuple[int, int, float]] = deque(
            (pid, start, math.inf) for pid, start in known.items()
        )
        spans.extend((pid, since, created.get(pid, math.inf)) for pid in gone)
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
    _joined: set[int] = field(default_factory=set)
    _ghosts: set[int] = field(default_factory=set)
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
        self._read_port()
        self._joined.update(self.api.job_pids(self.job))
        self._hold_joined()
        idle = self.api.job_active(self.job) == 0
        ended = tuple(pid for pid, m in self.members.items() if not self.api.running(m.handle))
        ghosts = frozenset(self._ghosts)
        return _Listing(self.api.processes(), idle, ended, ghosts)

    def _judge(self, listing: _Listing) -> None:
        self._read_port()
        if listing.joined is None:
            listing.joined = frozenset(self._joined)
        self._hold_joined()
        held = {pid: member.created for pid, member in self.members.items()}
        ours = listing.descendants(held, self._ghosts, self._since)
        for entry in ours:
            if entry not in self._strangers and entry.pid not in listing.joined:
                self._resolve(entry)
        if self.breach is not None:
            self._retry()
        self._strangers = frozenset(
            entry
            for entry in listing.processes
            if entry not in ours and entry.pid not in listing.joined
        )
        self._ghosts -= listing.ghosts
        for pid in listing.ended:
            if (member := self.members.pop(pid, None)) is not None:
                self.api.close(member.handle)
        quiet = listing.idle and not (self.members or self._ghosts)
        self.empty = quiet and self.breach is None

    def _read_port(self) -> None:
        """Collect who joined; each PID is kept until it is held or known to have ended."""
        for pid in self.api.joined(self.port):
            self._joined.add(pid)

    def _hold_joined(self) -> None:
        for pid in tuple(self._joined):
            if pid not in self.members and not self._hold_if_inside(pid):
                self._ghosts.add(pid)
            self._joined.discard(pid)

    def _hold_if_inside(self, pid: int) -> bool:
        """Hold a process that joined the job; ``False`` if it has ended.

        Whoever has its PID now without being in the job, or may not even be opened,
        got it later.
        """
        try:
            handle = self.api.open_process(pid)
        except Win32Error as exc:
            if not denied(exc) or pid in self.api.job_pids(self.job):
                raise
            return False
        if handle is None:
            return False
        try:
            inside = self.api.in_job(handle, self.job)
        except OSError:
            self.api.close(handle)
            raise
        if inside:
            self._hold(pid, handle, inside=True)
        else:
            self.api.close(handle)
        return inside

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
        """Put a held process into the job; one that is outside for good is a breach."""
        try:
            with self.api.process(pid, manage=True) as managed:
                if managed is None:
                    self._breach(pid, "it ended before it could be put into it")
                    return
                self.api.assign(self.job, managed)
        except Win32Error as exc:
            self._breach(pid, exc)
            return
        member.inside = self.contained = True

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
