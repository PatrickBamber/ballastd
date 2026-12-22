"""Which processes belong to one Job Object, and whether they have all ended.

Children are created in the job of their parent, except those of packaged programs
(such as the Microsoft Store's Python), which Windows creates outside every job. A
:class:`JobScope` finds those, puts them into the job, and says when nothing the
workload started is left. It rests on four facts:

* **An open handle pins a PID.** A process we hold cannot give its PID to another one.
  Held processes are the scope's *members*; everything is derived from them. A handle is
  ours until Windows has closed it: a failure to do so is reported and tried again.
* **The kernel reports who enters a job.** A completion port receives the PID of every
  process that joins, also of one that ended long before we look.
* **One system call lists every process with its parent and creation time**, so a
  process is known by PID and creation time even if it ends before it can be opened.
* **Parents never change.** A process that was not ours once never will be.

:meth:`JobScope.look` applies them in this order:

1. Hold every process that joined since the last look. One that has ended already
   leaves a *ghost*: a PID that was ours until, at the latest, its next holder was created.
   That holds for the notices read before we looked who has the PID, or while we hold that
   process. Later ones can be about yet another process and are looked into separately.
2. Note whether the job is empty and which members have ended, then list all processes.
   Whatever an ended process started is on that list, or has ended as well.
3. Ask the port again who joined: those are in the job. One that ended meanwhile is a
   ghost until the *next* list, which is the first to show all it started. What remains of
   the descendants of members and ghosts was started outside the job. Nobody is looked for,
   and nothing concluded, before the port has no more to tell. If it always has, the look
   fails, keeping all it learned.
4. Hold those that turn out to be in the job after all, and put the others into it. Only a
   child of a *held* parent qualifies for that, and only after its own handle confirmed
   parent and creation time, so no reused PID leads to a stranger. What this look finds is
   final: no later notice explains a process that was seen outside the job, or was gone.
   It must be younger than that parent. Creation times can be as coarse as the system
   clock, so one of the same age may be the child of whoever had the parent's PID before.

A descendant that cannot be contained, or not be identified for sure, *breaches* the scope:
it counts as populated until the daemon ends. That it ended proves nothing, because what
it started may be running. A failed call is no such evidence. It fails the look, and the
next one first finishes judging the same list, so nothing seen is ever forgotten.

What Windows does not reveal, and this cannot tell:

* A child that escapes, starts a process and ends, all between two looks, is on no list,
  and its own child has a parent unknown to us.
* A process that another program starts on the workload's behalf (a service, the task
  scheduler) is that program's child, not the workload's.
* Windows does not guarantee to deliver job notifications (it can run out of kernel
  memory). A lost one, or one that arrives only after its process was looked for on the
  list or a failed look, can breach a scope needlessly: it could as well be about a later
  process with that PID. A lost one, or one that arrives after the list was judged, can hide
  an escaped process only if the parent joined and ended between two looks as well.
* A child that escapes within the same tick of the clock as its parent was created breaches
  the scope, although it is one of ours.
* A PID can pass from one process to another between the last reading of the port before a
  list and the moment a process on it is looked for. If none of them lives long enough to
  be inspected, a listed process with that PID is taken for the one that joined. What any of
  them started may breach the scope, and is missed only if its own parent was on no list.
  If the PID's present holder may not be opened, the listed process may be that one, so it
  breaches the scope if it is a descendant, even if it was the one that joined.
* A breach is not stored. Closing the job ends only what is in it, so after a restart of
  the daemon an escaped process is nobody's.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from typing import Final

from ballastd.errors import ProbeError
from ballastd.win32 import ERROR_ACCESS_DENIED, Kernel32, ProcessEntry, Win32Error

__all__ = ["JobScope", "denied"]

_ROUNDS: Final = 16
_NOTICES: Final = 100_000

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
    joined: set[int] = field(default_factory=set)
    """Who joined the job around that moment and was not looked into yet.

    Whatever the port tells during the first attempt to judge the list counts. A notice
    read by a later attempt may be about a process that got its PID in between.
    """
    fresh: bool = True
    """Whether nobody has tried to judge it yet, apart from failing to read the port."""
    passing: list[_Ghost] = field(default_factory=list)
    """Those that turned out since to have ended, before or after it was taken."""
    excuses: list[_Ghost] = field(default_factory=list)
    """Those of ``passing`` that were in ``joined``."""
    outside: dict[int, float] = field(default_factory=dict)
    """PIDs seen since to belong to a process outside the job, and when it was created.

    That is 0 if it may not be opened: then it can be any process listed with that PID.
    """

    def saw_outside(self, pid: int, created: float) -> None:
        self.outside[pid] = min(created, self.outside.get(pid, math.inf))

    def explains(self, entry: ProcessEntry) -> bool:
        """Is this taken for one of the processes that joined and ended around that moment?

        Never if it was seen outside the job, whatever the port reports later.
        """
        return entry.created < self.outside.get(entry.pid, math.inf) and any(
            g.pid == entry.pid and entry.created < g.until for g in self.excuses
        )

    def descendants(
        self, members: dict[int, _Member], since: int, strangers: frozenset[ProcessEntry]
    ) -> _Entries:
        """What the members and ghosts started, parents first, as far as anyone can tell.

        A child is not older than its parent, and no ghost is older than ``since``. One of
        the same age counts. Neither ``strangers`` nor what they started are ours. Whoever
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
                if entry in found or entry in strangers:
                    continue
                if start <= entry.created <= stop:
                    found[entry] = None
                    spans.append((entry.pid, entry.created, math.inf))
        return found


@dataclass(slots=True)
class JobScope:
    """A job we own, its notifications, and a handle to every process known to be ours.

    ``breach`` says why the scope can never be called empty again; it is never cleared.
    ``contained`` and ``empty`` are the findings of the last completed look. Every handle
    is that of a member, the job, the port, or in ``_retired`` until it has been closed.
    ``closing`` is set once the scope is being given up, for good.
    """

    api: Kernel32
    path: str
    job: int
    port: int
    members: dict[int, _Member] = field(default_factory=dict)
    breach: str | None = None
    contained: bool = False
    empty: bool = False
    closing: bool = False
    _since: int = 0
    _joined: Counter[int] = field(default_factory=Counter)
    _ghosts: list[_Ghost] = field(default_factory=list)
    _strangers: frozenset[ProcessEntry] = frozenset()
    _listing: _Listing | None = None
    _retired: list[int] = field(default_factory=list)
    _allowance: int = _NOTICES
    """How many more notices this look may read."""

    @classmethod
    def create(cls, api: Kernel32, path: str, name: str) -> JobScope:
        """A new job that reports to a port of its own. :class:`OSError` if it exists."""
        job = api.create_job(name)
        try:
            port = api.create_port()
        except OSError:
            api.discard(job)
            raise
        try:
            api.notify(job, port)
        except OSError:
            api.discard(port)
            api.discard(job)
            raise
        return cls(api, path, job, port)

    def close(self) -> None:
        """Give up all handles, the job's last, which ends whatever is left in it.

        If one cannot be closed, calling this again goes on from there. Until then the
        findings of the last look stand.
        """
        if not self.closing:
            self.closing = True
            held = (member.handle for member in self.members.values())
            self._retired = [self.job, self.port, *held, *self._retired]
        self._let_go()

    def _let_go(self) -> None:
        """Close what is not needed any more; what cannot be closed is kept for later."""
        while self._retired:
            self.api.close(self._retired[-1])
            self._retired.pop()

    def adopt(self, pid: int) -> _Member:
        """Hold the workload's first process, which has not run yet, before it is assigned."""
        handle = self.api.open_process(pid, manage=True)
        if handle is None:
            raise ProbeError(f"process {pid} is gone")
        self._retired.append(handle)
        member = self._hold(pid, inside=False)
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
        if self.closing:
            return
        self.contained = self.empty = False
        self._allowance = _NOTICES
        try:
            if self._listing is not None:
                self._judge(self._listing)
            self._listing = self._list()
            empty = self._judge(self._listing)
        finally:
            self._let_go()
        self.empty = empty

    def end(self) -> None:
        """Terminate the job, and again as long as something had to be put into it."""
        try:
            self.look()
        finally:
            self.api.terminate_job(self.job)
        for _ in range(_ROUNDS):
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

    def _judge(self, listing: _Listing) -> bool:
        """Deal with everything on the list; is the scope empty?

        Until all of it succeeded nothing is concluded, and the list stays to be judged.
        """
        self._read_port()
        fresh, listing.fresh = listing.fresh, False
        for _ in range(_ROUNDS):
            self._follow_up(listing, fresh=fresh)
            if self._joined:
                continue
            ours = listing.descendants(self.members, self._since, self._strangers)
            for entry in ours:
                if not listing.explains(entry):
                    self._resolve(entry)
            if self.breach is not None:
                self._retry()
            self._read_port()
            if not self._joined:
                break
        else:
            raise self._restless()
        self._strangers = frozenset(
            entry
            for entry in listing.processes
            if entry in self._strangers or (entry not in ours and not listing.explains(entry))
        )
        self._ghosts = [ghost for ghost in self._ghosts if ghost not in listing.ghosts]
        self._retired.extend(self.members.pop(pid).handle for pid in listing.ended)
        self._listing = None
        quiet = listing.idle and not (self.members or self._ghosts or self._joined)
        return quiet and self.breach is None

    def _follow_up(self, listing: _Listing, *, fresh: bool) -> None:
        """Look into everyone known to have joined, and ask the port who did meanwhile."""
        wave = tuple(self._joined)
        if fresh:
            listing.joined.update(wave)
        for pid in wave:
            ghost = self._take_in(pid)
            if ghost is not None:
                listing.passing.append(ghost)
                if pid in listing.joined:
                    listing.excuses.append(ghost)
            listing.joined.discard(pid)
        self._read_port()

    def _read_port(self) -> None:
        """Collect who joined; each PID is kept until it is held or known to have ended.

        A look reads a limited number of notices. What it has read by then is kept, and the
        rest stays in the port, for the next one.
        """
        for pid in self.api.notices(self.port):
            if pid is not None:
                self._joined[pid] += 1
            self._allowance -= 1
            if self._allowance <= 0:
                raise self._restless()

    def _restless(self) -> ProbeError:
        return ProbeError(f"{self.path} keeps starting processes while it is inspected")

    def _take_in(self, pid: int) -> _Ghost | None:
        """Hold who joined with this PID; the ghost of those before it that have ended.

        A PID can have joined more than once. Only the last process with it can still be
        there, and as it keeps the PID, each further notice was about an earlier one. The
        port is read again once it is held, or its own notice might still be missing.
        """
        ghost = None if pid in self.members else self._hold_if_inside(pid)
        if ghost is None:
            self._read_port()
            member = self.members[pid]
            if self._joined[pid] and member.inside and not member.reported:
                member.reported = True
                self._joined[pid] -= 1
            if not self._joined[pid]:
                del self._joined[pid]
                return None
            ghost = _Ghost(pid, member.created)
        del self._joined[pid]
        self._ghosts.append(ghost)
        return ghost

    def _hold_if_inside(self, pid: int) -> _Ghost | None:
        """Hold a process that joined the job, or return its ghost.

        Whoever runs with its PID without being in the job got it later, as did one that may
        not even be opened. One that has ended may be the process itself. The ghost is
        about the notices collected before the process was opened. Later ones can be about
        whoever had the PID after it, so the port is not read again here.
        """
        try:
            handle = self.api.open_process(pid)
        except Win32Error as exc:
            if not denied(exc) or pid in self.api.job_pids(self.job):
                raise
            if self._listing is not None:
                self._listing.saw_outside(pid, 0)
            return _Ghost(pid, math.inf)
        if handle is None:
            return _Ghost(pid, math.inf)
        self._retired.append(handle)
        created = self.api.created_at(handle)
        if self.api.in_job(handle, self.job):
            self._hold(pid, inside=True)
            return None
        if not self.api.running(handle):
            return _Ghost(pid, math.inf)
        if self._listing is not None:
            self._listing.saw_outside(pid, created)
        return _Ghost(pid, created)

    def _hold(self, pid: int, *, inside: bool) -> _Member:
        """Make the process opened last a member."""
        member = _Member(self._retired[-1], self.api.created_at(self._retired[-1]), inside)
        self.members[pid] = member
        self._retired.pop()
        return member

    def _resolve(self, entry: ProcessEntry) -> None:
        """Hold a descendant that did not report itself, and see that it is in the job.

        It is a breach if that cannot be done, and no later notice can change that: it could
        be about whoever got the PID next. So the port is asked right before. If it reports
        that PID, this is followed up first, and the process looked for again.
        """
        held = self.members.get(entry.pid)
        if held is not None and held.created == entry.created:
            if not held.inside:
                self._contain(entry.pid, held)
            return
        self._read_port()
        if entry.pid not in self._joined and (why := self._identify(entry)) is not None:
            self._breach(entry.pid, why)

    def _identify(self, entry: ProcessEntry) -> Win32Error | str | None:
        """Hold a listed process and see that it is in the job, or say why it may not be ours.

        One that is in the job already is ours, whatever became of its parent.
        """
        ended = "it ended before it could be inspected"
        try:
            handle = None if entry.pid in self.members else self.api.open_process(entry.pid)
        except Win32Error as exc:
            if not denied(exc):
                raise
            return exc
        if handle is None:
            return ended
        self._retired.append(handle)
        inside = self.api.in_job(handle, self.job)
        why = None if self._is(handle, entry) else ended
        if why is None and not inside:
            why = self._doubt(entry) if self.api.running(handle) else ended
        if why is None:
            member = self._hold(entry.pid, inside=inside)
            if not inside:
                self._contain(entry.pid, member)
        return why

    def _is(self, handle: int, entry: ProcessEntry) -> bool:
        """Is this the listed process, or one that got its PID later?"""
        created = self.api.created_at(handle)
        return created == entry.created and self.api.parent_of(handle) == entry.parent

    def _doubt(self, entry: ProcessEntry) -> str | None:
        """Why a process outside the job may be a stranger, if it may."""
        parent = self.members.get(entry.parent)
        if parent is None or entry.created < parent.created:
            return "its parent has ended, so it cannot be told from a stranger"
        if entry.created == parent.created:
            return "it is as old as its parent, so it may be a stranger"
        return None

    def _contain(self, pid: int, member: _Member) -> None:
        """Put a held process into the job. It is a breach if Windows forbids it or it ended.

        Any other failure is raised; the process stays held and the next look tries again.
        """
        try:
            managed = self.api.open_process(pid, manage=True)
            if managed is None:
                self._breach(pid, "it ended before it could be put into it")
                return
            self._retired.append(managed)
            self.api.assign(self.job, managed)
        except Win32Error as exc:
            if not denied(exc) and self.api.running(member.handle):
                raise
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
