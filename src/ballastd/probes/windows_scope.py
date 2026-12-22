"""Which processes belong to one Job Object, and whether they have all ended.

Children are created in the job of their parent, except those of packaged programs
(such as the Microsoft Store's Python), which Windows creates outside every job. A
:class:`JobScope` finds those, puts them into the job, and says when nothing the
workload started is left. It rests on four facts:

* **An open handle pins a PID.** A process we hold cannot give its PID to another one.
  Held processes are the scope's *members*; everything is derived from them. A handle is
  ours until Windows has closed it: a failure to do so is reported and tried again.
* **The kernel reports who enters a job.** A completion port receives the PID of every
  process that joins, also of one that ended long before we look. It is a queue, so a mark
  put into it tells earlier notices from later ones, whenever they are read.
* **One system call lists every process with its parent and creation time**, so a
  process is known by PID and creation time even if it ends before it can be opened.
* **Parents never change.** A process that was not ours once never will be.

:meth:`JobScope.look` applies them in this order:

1. Ask the job who is in it, and the port who joined since the last look, and hold them all.
   One that has ended already leaves a *ghost*: a PID that was ours until, at the latest,
   its next holder was created. That holds for the notices read before we looked who has
   the PID, or while we hold that process. Later ones can be about yet another process and
   are looked into separately.
2. Note whether the job is empty and which members have ended, then list all processes.
   Whatever an ended process started is on that list, or has ended as well.
3. Inspect every new process on the list at once, putting a mark into the port before each.
   It is in the job and held, or runs outside, or may not be opened, or has ended. What is
   seen is noted before anything else can fail, and stays true. If a call fails, the
   inspection is finished later with the same handle, so with the same process.
4. Read the port until it has no more to tell; if it always has, the look fails, keeping all
   it learned. One that ended meanwhile is a ghost until the *next* list, which is the first
   to show all it started. What remains of the descendants of members and ghosts was started
   outside the job, and is put into it. Only a child of a *held* parent qualifies for that,
   and only after its own handle confirmed parent and creation time, so no reused PID leads
   to a stranger. It must be younger than that parent. Creation times can be as coarse as the
   system clock, so one of the same age may be the child of whoever had the parent's PID
   before. One that has ended is taken for a process of the job only if its PID had been
   reported before its mark, and if there is a ghost with its PID, so that whatever it
   started is looked for as well.

A descendant that cannot be contained, or not be identified for sure, *breaches* the scope:
it counts as populated until the daemon ends. That it ended proves nothing, because what
it started may be running. A failed call is no such evidence. It fails the look, and the
next one first finishes judging the same list, so nothing seen is ever forgotten. A look
also fails, and is continued by the next, once it has read or looked up a fixed number of
notices, as those can pile up without limit. All else is done once for each process.

What Windows does not reveal, and this cannot tell:

* A child that escapes, starts a process and ends, all between two looks, is on no list,
  and its own child has a parent unknown to us.
* A process that another program starts on the workload's behalf (a service, the task
  scheduler) is that program's child, not the workload's.
* Windows does not guarantee to deliver job notifications (it can run out of kernel
  memory). A lost one, or one that arrives only after its process was inspected, can breach a
  scope needlessly: it could as well be about a later process with that PID. It can hide an
  escaped process only if the parent joined and ended between two looks as well, without
  being in the job when either asked who is.
* A child that escapes within the same tick of the clock as its parent was created breaches
  the scope, although it is one of ours.
* A PID can pass from one process to another between two looks, or before a listed process is
  inspected. If a listed process was in the job, but the PID's present holder may not be
  opened, it breaches the scope needlessly. If it had escaped, but the port had reported an
  earlier process with that PID (or both marking and reading the port failed), it is taken
  for that one; what it started is found on the next list all the same. If a stranger and a
  process of the job had the same PID and both have ended, a child of the stranger can be
  taken for one of ours. It is left alone, but breaches the scope.
* A breach is not stored. Closing the job ends only what is in it, so after a restart of
  the daemon an escaped process is nobody's.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Final

from ballastd.errors import ProbeError
from ballastd.win32 import ERROR_ACCESS_DENIED, Kernel32, Mark, ProcessEntry, Win32Error

__all__ = ["JobScope", "denied"]

_ROUNDS: Final = 16
_BUDGET: Final = 100_000

_log = logging.getLogger("ballastd")

_ENDED: Final = "it ended before it could be inspected"
_INSIDE: Final = "it is in the job"
_OUTSIDE: Final = "it runs outside the job"

_Entries = dict[ProcessEntry, None]
_Ghosts = dict[int, float]
"""Processes that joined the job and ended before they could be held: PID, until when.

The PID was theirs until then at the latest, when a process outside the job, or one held by
now, was created with it. Of several with the same PID, the last one counts.
"""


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


@dataclass(slots=True)
class _Reported:
    """Processes that had one PID in the job and have not been dealt with yet."""

    notices: int = 0
    seen: float = math.inf
    """When the job was first asked who is in it and named one of them, noticed or not."""


@dataclass(slots=True, eq=False)
class _Sight:
    """What was seen of a listed process, from right after the list was taken.

    Everything is noted as soon as it is known, and stays true. If a call fails, the
    inspection goes on later from there, with the very process it began with.
    """

    notices: int | None = None
    """How often the port had reported its PID before it was looked for, once that is known."""
    handle: int | None = None
    """Whoever had its PID then, and so has it still."""
    place: str | None = None
    """Where that process was."""
    verdict: Win32Error | str | None = None
    """What is wrong with the listed one. If nothing is, it is a member instead."""


@dataclass(slots=True)
class _Listing:
    """All processes at one moment, and what was known right before it was taken."""

    processes: tuple[ProcessEntry, ...]
    idle: bool
    ended: tuple[int, ...]
    ghosts: _Ghosts
    """Those that ended before it was taken."""
    notices: Counter[int]
    """How often the port has reported each PID, except those reported and dealt with before."""
    sights: dict[ProcessEntry, _Sight] = field(default_factory=dict)
    marks: list[tuple[_Sight, int, int]] = field(default_factory=list)
    """Whom each mark in the port is about, its PID, and how many notices do not count."""
    passing: _Ghosts = field(default_factory=dict)
    """Those that turned out since to have ended, before or after it was taken."""

    def reached(self, number: int) -> None:
        """Every notice older than this mark has been read, and no later one."""
        sight, pid, others = self.marks[number - 1]
        notices = self.notices[pid] - others
        sight.notices = notices if sight.notices is None else min(sight.notices, notices)

    def handles(self) -> Iterator[int]:
        return (sight.handle for sight in self.sights.values() if sight.handle is not None)

    def excuses(self, entry: ProcessEntry) -> bool:
        """May a process that has ended have been in the job, going by the port?

        Only if the next list will show what it started, thanks to a ghost with its PID.
        """
        notices = self.sights[entry].notices
        ghostly = entry.created < self.passing.get(entry.pid, -math.inf)
        return ghostly and (notices is None or notices > 0)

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
        spans.extend(
            (pid, since, min(until, oldest.get(pid, math.inf)))
            for pid, until in self.ghosts.items()
        )
        spans.extend((pid, since, until) for pid, until in self.passing.items())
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
    is that of a member, a sight, the job, the port, or in ``_retired`` until it has been closed.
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
    _joined: dict[int, _Reported] = field(default_factory=dict)
    _ghosts: _Ghosts = field(default_factory=dict)
    _strangers: frozenset[ProcessEntry] = frozenset()
    _listing: _Listing | None = None
    _retired: list[int] = field(default_factory=list)
    _allowance: int = _BUDGET
    """How many more notices this look may read, and how many reported PIDs look up.

    Both can pile up without limit. The rest is done once for each listed process at most.
    """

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
            held = [member.handle for member in self.members.values()]
            seen = [] if self._listing is None else self._listing.handles()
            self._retired = [self.job, self.port, *held, *seen, *self._retired]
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
        self._allowance = _BUDGET
        try:
            if self._listing is not None:
                self._judge(self._listing)
            self._listing = self._list()
            self._survey(self._listing)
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
        now = self.api.now()
        for pid in self.api.job_pids(self.job):
            if pid not in self.members:
                reported = self._joined.setdefault(pid, _Reported())
                reported.seen = min(reported.seen, now)
        self._read_port()
        self._settle(self._ghosts)
        idle = self.api.job_active(self.job) == 0
        ended = tuple(pid for pid, m in self.members.items() if not self.api.running(m.handle))
        notices = Counter({pid: reported.notices for pid, reported in self._joined.items()})
        return _Listing(self.api.processes(), idle, ended, self._ghosts, notices)

    def _survey(self, listing: _Listing) -> None:
        """Look at every process that is new on the list, before more of them end.

        Whatever fails here is taken up again if it turns out to matter.
        """
        for entry in listing.processes:
            if entry.created < self._since or entry in self._strangers or self._holds(entry):
                continue
            sight = listing.sights[entry] = _Sight()
            with suppress(OSError, ProbeError):
                self._mark(listing, entry, sight)
            with suppress(OSError, ProbeError):
                self._inspect(listing, entry, sight)

    def _mark(self, listing: _Listing, entry: ProcessEntry, sight: _Sight, others: int = 0) -> None:
        """Make sure that the notices posted so far can be told from later ones."""
        listing.marks.append((sight, entry.pid, others))
        number = len(listing.marks)
        try:
            self.api.mark(self.port, number)
        except OSError:
            self._read_port()
            listing.reached(number)

    def _inspect(self, listing: _Listing, entry: ProcessEntry, sight: _Sight) -> None:
        """Hold a listed process if it is in the job, or find out what is wrong with it.

        A process that is not in the job was outside only if it is running after that. If the
        PID belongs to another process of the job by now, one notice is about that one.
        """
        if sight.handle is None:
            try:
                sight.handle = self.api.open_process(entry.pid)
            except Win32Error as exc:
                if not denied(exc):
                    raise
                sight.verdict = exc
                return
            if sight.handle is None:
                sight.verdict = _ENDED
                return
        if sight.place is None:
            if self.api.in_job(sight.handle, self.job):
                sight.place = _INSIDE
            else:
                sight.place = _OUTSIDE if self.api.running(sight.handle) else _ENDED
        if not self._is(sight.handle, entry):
            if sight.place != _OUTSIDE:
                self._mark(listing, entry, sight, others=1)
            sight.verdict = _ENDED
        elif sight.place == _INSIDE:
            self._keep(entry, sight, sight.handle, inside=True)
        else:
            sight.verdict = sight.place

    def _keep(self, entry: ProcessEntry, sight: _Sight, handle: int, *, inside: bool) -> _Member:
        """Make a listed process a member, with the handle it was seen with."""
        member = self.members[entry.pid] = _Member(handle, entry.created, inside)
        sight.handle = None
        return member

    def _judge(self, listing: _Listing) -> bool:
        """Deal with everything on the list; is the scope empty?

        Until all of it succeeded nothing is concluded, and the list stays to be judged.
        """
        self._read_port()
        for _ in range(_ROUNDS):
            self._settle(listing.passing)
            ours = listing.descendants(self.members, self._since, self._strangers)
            for entry in ours:
                sight = listing.sights.get(entry)
                if sight is not None and sight.verdict is None and not self._holds(entry):
                    self._inspect(listing, entry, sight)
            self._read_port()
            if self._joined:
                continue
            for entry in ours:
                self._resolve(listing, entry)
            if self.breach is not None:
                self._retry()
            self._read_port()
            if not self._joined:
                break
        else:
            raise self._restless()
        self._strangers = frozenset(
            entry for entry in listing.processes if entry in self._strangers or entry not in ours
        )
        self._ghosts = listing.passing
        self._retired.extend(self.members.pop(pid).handle for pid in listing.ended)
        self._retired.extend(listing.handles())
        self._listing = None
        quiet = listing.idle and not (self.members or self._ghosts or self._joined)
        return quiet and self.breach is None

    def _read_port(self) -> None:
        """Collect who joined; each PID is kept until it is held or known to have ended.

        What it has read is kept when the look runs out of its allowance, and the rest
        stays in the port, for the next one.
        """
        for notice in self.api.notices(self.port):
            if isinstance(notice, Mark):
                if self._listing is not None:
                    self._listing.reached(notice.number)
                continue
            if notice is not None:
                self._joined.setdefault(notice, _Reported()).notices += 1
                if self._listing is not None:
                    self._listing.notices[notice] += 1
            self._spend()

    def _spend(self) -> None:
        self._allowance -= 1
        if self._allowance <= 0:
            raise self._restless()

    def _restless(self) -> ProbeError:
        return ProbeError(f"{self.path} keeps starting processes while it is inspected")

    def _settle(self, ghosts: _Ghosts) -> None:
        """Hold everyone who joined, or add their ghosts.

        A process that may not be opened is none of the job, or else this fails. The job is
        asked for all of them at once: whoever had such a PID in the job has ended if it is
        not named.
        """
        refused: dict[int, Win32Error] = {}
        for pid in tuple(self._joined):
            self._spend()
            try:
                self._take_in(pid, ghosts)
            except Win32Error as exc:
                if not denied(exc):
                    raise
                refused[pid] = exc
        if not refused:
            return
        inside = frozenset(self.api.job_pids(self.job))
        for pid in refused.keys() - inside:
            ghosts[pid] = math.inf
            del self._joined[pid]
        for pid in refused.keys() & inside:
            raise refused[pid]

    def _take_in(self, pid: int, ghosts: _Ghosts) -> None:
        """Hold who joined with this PID, or add the ghost of those before it that have ended.

        A PID can have joined more than once. Only the last process with it can still be
        there, and as it keeps the PID, each further notice was about an earlier one, and so
        was what the job said before that process was created. The port is read again once it
        is held, or its own notice might still be missing.
        """
        reported = self._joined[pid]
        until = None if pid in self.members else self._hold_if_inside(pid)
        if until is None:
            self._read_port()
            member = self.members[pid]
            if reported.notices and member.inside and not member.reported:
                member.reported = True
                reported.notices -= 1
            if reported.notices or member.created > reported.seen:
                until = member.created
        if until is not None:
            ghosts[pid] = max(until, ghosts.get(pid, until))
        del self._joined[pid]

    def _hold_if_inside(self, pid: int) -> float | None:
        """Hold a process that joined the job, or return until when it can have had its PID.

        Whoever runs with its PID without being in the job got it later. One that has ended
        may be the process itself. The answer is about the notices collected before the
        process was opened. Later ones can be about whoever had the PID after it, so the port
        is not read again here.
        """
        handle = self.api.open_process(pid)
        if handle is None:
            return math.inf
        self._retired.append(handle)
        if self.api.in_job(handle, self.job):
            self._hold(pid, inside=True)
            return None
        return self.api.created_at(handle) if self.api.running(handle) else math.inf

    def _hold(self, pid: int, *, inside: bool) -> _Member:
        """Make the process opened last a member."""
        member = _Member(self._retired[-1], self.api.created_at(self._retired[-1]), inside)
        self.members[pid] = member
        self._retired.pop()
        return member

    def _holds(self, entry: ProcessEntry) -> bool:
        held = self.members.get(entry.pid)
        return held is not None and held.created == entry.created

    def _resolve(self, listing: _Listing, entry: ProcessEntry) -> None:
        """See that a descendant is in the job, or breach the scope for what was found."""
        if self._holds(entry):
            member = self.members[entry.pid]
            if not member.inside:
                self._contain(entry.pid, member)
            return
        sight = listing.sights[entry]
        why = sight.verdict
        if why == _OUTSIDE and sight.handle is not None:
            inside = self.api.in_job(sight.handle, self.job)
            why = None if inside else self._doubt(entry)
            if why is None:
                member = self._keep(entry, sight, sight.handle, inside=inside)
                if not inside:
                    self._contain(entry.pid, member)
        elif why == _ENDED and listing.excuses(entry):
            return
        if why is not None:
            self._breach(entry.pid, why)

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
