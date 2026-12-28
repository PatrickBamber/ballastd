"""Which processes belong to one Job Object, and whether they have all ended.

Children are created in the job of their parent, except those of packaged programs
(such as the Microsoft Store's Python), which Windows creates outside every job. A
:class:`JobScope` finds those, puts them into the job, and says when nothing the
workload started is left. It rests on four facts:

* **An open handle pins a PID.** A process we hold cannot give its PID to another one.
  Held processes are the scope's *members*; everything is derived from them. A handle is
  ours until Windows has closed it: a failure to do so is reported and tried again.
* **The kernel reports who enters a job, and who ends in it.** A completion port receives
  the PID, also of a process that was gone long before we look. It is a queue, so a mark
  put into it tells earlier notices from later ones, whenever they are read.
* **One system call lists every process with its parent and creation time**, so a
  process is known by all three even if it ends before it can be opened.
* **Parents never change.** A process that was not ours once never will be. All that is on
  the list taken before the workload's first process runs is not.

:meth:`JobScope.look` applies them in this order:

1. Ask the job who is in it, and the port who joined or ended since the last look, and hold
   all who are left. One that has ended already leaves a *ghost*: a PID that was ours until,
   at the latest, its next holder was created. That holds for the notices read before we
   looked who has the PID, or while we hold that process. Later ones can be about yet
   another process and are looked into separately.
2. Note whether the job is empty and which members have ended, then list all processes.
   Whatever an ended process started is on that list, or has ended as well. The process
   itself can still be on it for a moment, so it is held until it is not, and disregarded.
3. Inspect every new process on the list at once, putting a mark into the port before each.
   It is in the job and held, or runs outside, or may not be opened, or has ended. What is
   seen is noted before anything else can fail, and stays true. If a call fails, the
   inspection is finished later with the same handle, so with the same process.
4. Ask the job again, and read the port until it has no more to tell; if it always has,
   the look fails, keeping all it learned. One that ended meanwhile is a ghost until the
   *next* list, which is the first to show all it started. What remains of the descendants
   of members and ghosts was started outside the job. It is held, and put into the job by a
   later look, as Windows may still be creating it, and would fail to. Only a child of
   a *held* parent qualifies for that, and only after its own handle confirmed parent and
   creation time, so no reused PID leads to a stranger. One that has ended is taken for a
   process of the job only if its PID had been reported before its mark, and if there is a
   ghost with its PID, so that whatever it started is looked for as well.

Whose child a process is follows without a clock if its parent was on the previous list,
as that has had its PID ever since. If the parent was ours by then, so is the child, which
is new. Otherwise it must be younger than its parent, and the parent ours from its start. Creation
times can be as coarse as the system clock, and that can be set back, which shows in
comparison with the uptime. Whoever may be ours, given how far it was set back since the
previous list, counts. But one that may be the child of whoever had the parent's PID
before is not touched.

A descendant that cannot be contained, or not be identified for sure, *breaches* the scope:
it counts as populated until the daemon ends, and the engine records that in the store, so its
charge stays held after a restart too, until an operator acknowledges it or Windows boots
again. That it ended proves nothing, because what
it started may be running. A failed call is no such evidence. It fails the look, and the
next one first finishes judging the same list, so nothing seen is ever forgotten. Only one
that seems to be a stranger may stay uninspected, if that fails twice. One that looks like it
on the next list is taken for new, and breaches the scope if it seems to be ours by then. A look
also fails, and is continued by the next, once it has read or looked up a fixed number of
notices, as those can pile up without limit. All else is done once for each process. If one
look after the other fails, a fixed number of ended processes stay held. Letting go of more
breaches the scope, as everything above rests on their being held until a list was judged.

What Windows does not reveal, and this cannot tell:

* A child that escapes, starts a process and ends, all between two looks, is on no list,
  and its own child has a parent unknown to us.
* A process that another program starts on the workload's behalf (a service, the task
  scheduler) is that program's child, not the workload's.
* Windows does not guarantee to deliver job notifications (it can run out of kernel
  memory). A lost one, or one that arrives only after its process was inspected, can breach a
  scope needlessly: it could as well be about a later process with that PID. So can the notice
  that a process ended right after it was seen in the job, before the port was marked. An
  escaped process can be hidden only if its parent joined and ended before it could be held,
  the notice that it ended was lost, and so was that it joined, or that the next process of
  the job with its PID did. Even that is noticed if the job was asked after the first became
  known to us, and before the next one joined.
* A child that escapes within the same tick of the clock as its parent was created, or
  while the clock is set back, breaches the scope, although it is one of ours, unless its
  parent is on an earlier list. The same goes for what escapes from a child as old as that.
  A setback of 50 ms or less cannot be told from a coarse clock. If a PID passed from a
  stranger to a process of the job within that time, a child of the stranger can seem to be
  younger than that process, and is taken for its child. A clock set back and forth again
  between two readings goes unnoticed.
* A PID can pass from one process to another between two looks, or before a listed process
  is inspected. If a listed process was in the job, but the PID's present holder may not
  be opened, it breaches the scope needlessly. If it had escaped, but the port had
  reported another process with that PID by then (or both marking and reading the port
  failed), it is taken for that one, unless that one is seen in the job; what it started
  itself is found on the next list all the same. If a stranger had the PID of a process of
  the job right before or after it, a child of the stranger that is new, too, can be taken
  for one of ours if one of the two has ended. It is left alone, but breaches the scope.
  So does what escapes from a child of that process of the job, if that process had ended
  before it could be held and the stranger was on the previous list. Its child looks like
  one of the stranger's that was put into the job, whose own children are not ours.
* Two processes with the same PID and the same parent PID look alike if they were created
  within one tick of the clock, or it was set back. The second is taken for the first
  unless we held that one, or saw that it had ended.
* A process of the job that may not be opened cannot be held. If it is still listed for a
  moment after it has ended, it is taken for the next one with its PID, and what it started
  outside the job for that one's.
* If a stranger is put into the job, a child it has started since the last look, but not in
  the job, may be older than that. It is left alone, but breaches the scope. The stranger is
  taken for one of ours from its start, and that child with it, if one of those it descends
  from was never listed, and a process of the job had the same PID.
* Closing the job ends only what is in it, so after a restart of the daemon an escaped process
  is nobody's, and nothing can prove that it ended. If no look had found it by then, no breach
  is stored either, and the scope counts as gone.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from itertools import islice
from typing import Final

from ballastd.errors import ProbeError
from ballastd.win32 import ERROR_ACCESS_DENIED, Kernel32, Mark, Notice, ProcessEntry, Win32Error

__all__ = ["BREACH_ADVICE", "JobScope", "denied"]

BREACH_ADVICE: Final = (
    "the workload counts as running until an operator acknowledges it "
    "(`ballast state breaches`) or a restart of Windows is proven"
)

_ROUNDS: Final = 16
_BUDGET: Final = 100_000
_SPARE: Final = 1_000
"""How many processes that have ended may stay held if one look after the other fails."""
_SETTLING: Final = 2_000
"""How long, in ms, a process is left alone after it was found outside the job.

The programs that Windows starts outside every job get one of their own while they are being
created. If ours came first, they would fail to start, with "access denied". That takes some
20 ms, but can take longer on a busy computer.
"""
_RESOLUTION: Final = 350_000
"""How much, in 100 ns, the uptime and creation times can be off, each by a tick of 16 ms."""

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
class _Past:
    """Whether the job has had another process with the PID of one we opened, once known.

    That is told by what was reported before a mark put into the port as soon as it was seen
    in the job. The handle keeps out later ones, so whatever is reported after that is about
    this one, also if it ends before anything else is found out about it.
    """

    other: bool | None = None


@dataclass(slots=True)
class _Member:
    """A process of the scope, whose open handle keeps its PID from being reused."""

    handle: int
    entry: ProcessEntry
    inside: bool
    past: _Past
    trusted: bool = False
    """Whether it was ours when the previous list was taken, and so is all it started since."""
    due: int | None = None
    """If it was found outside the job, the uptime from which on it is to be put into it."""


@dataclass(slots=True)
class _Clock:
    """How far the clock that dates processes was set back in some period, by the uptime.

    It counts all the same if it was only slowed down to correct it. The uptime is read
    between two times, as either can be true of it.
    """

    ahead: float = -math.inf
    setback: float = 0

    def read(self, before: int, uptime: int, after: int) -> None:
        self.ahead = max(self.ahead, after - uptime)
        self.setback = max(self.setback, self.ahead - (before - uptime))

    @property
    def leeway(self) -> float:
        """A process may seem older than another by this much, and yet be younger."""
        return self.setback + _RESOLUTION

    @property
    def shift(self) -> float:
        """The same, but 0 for what may be no setback at all."""
        return self.leeway if self.setback > _RESOLUTION else 0


@dataclass(slots=True)
class _Reported:
    """Processes that had one PID in the job and have not been dealt with yet."""

    notices: int = 0
    ended: bool = False
    """Whether one of them has ended, by the port, the job, or who has the PID now."""


@dataclass(slots=True)
class _Backlog:
    """Who joined the job and has not been dealt with yet, by PID.

    It can get long, and is dealt with from its start, so it has to forget those at once: a
    plain ``dict`` would go past all that were ever removed each time.
    """

    reported: OrderedDict[int, _Reported] = field(default_factory=OrderedDict)
    running: set[int] = field(default_factory=set)
    """The PIDs none of whose processes is known to have ended.

    Only these are compared with who is in the job, so each is written off once, however
    often the job is asked while the backlog grows.
    """

    def __bool__(self) -> bool:
        return bool(self.reported)

    def add(self, pid: int) -> _Reported:
        if pid not in self.reported:
            self.reported[pid] = _Reported()
            self.running.add(pid)
        return self.reported[pid]

    def gone(self, pid: int) -> None:
        """Remember that whoever is known to have joined with this PID so far has ended."""
        if pid in self.reported:
            self.reported[pid].ended = True
            self.running.discard(pid)

    def only(self, named: frozenset[int]) -> None:
        """Remember that all but these have ended."""
        for pid in self.running - named:
            self.reported[pid].ended = True
        self.running = self.running & named

    def first(self, count: int) -> tuple[int, ...]:
        return tuple(islice(self.reported, count))

    def drop(self, pid: int) -> None:
        del self.reported[pid]
        self.running.discard(pid)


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
    past: _Past = field(default_factory=_Past)
    """What is known about those that had the PID before that process, if it is in the job."""
    place: str | None = None
    """Where that process was."""
    escaped: bool = False
    """Whether the listed one itself was running outside the job when its PID was looked up."""
    verdict: Win32Error | str | None = None
    """What is wrong with the listed one. If nothing is, it is a member instead."""


@dataclass(slots=True)
class _Listing:
    """All processes at one moment, and what was known right before it was taken."""

    processes: tuple[ProcessEntry, ...]
    """All but the dead."""
    shown: frozenset[ProcessEntry]
    """All of them."""
    dead: frozenset[ProcessEntry]
    """Those we held that had ended before it was taken."""
    idle: bool
    ended: tuple[int, ...]
    ghosts: _Ghosts
    """Those that ended before it was taken."""
    clock: _Clock
    """The clock from right before it was taken on."""
    notices: Counter[int]
    """How often the port has reported each PID, except those reported and dealt with before."""
    sights: dict[ProcessEntry, _Sight] = field(default_factory=dict)
    held: frozenset[ProcessEntry] = frozenset()
    """The members when it was taken."""
    natives: frozenset[ProcessEntry] = frozenset()
    """Those that have been ours from the start, as far as the last round could tell."""
    passing: _Ghosts = field(default_factory=dict)
    """Those that turned out since to have ended, before or after it was taken."""

    def handles(self) -> Iterator[int]:
        return (sight.handle for sight in self.sights.values() if sight.handle is not None)

    def outlived(self, entry: ProcessEntry, held: bool) -> bool:
        """Has it ended? Then one that is held now is another, however similar.

        If it could not be opened, but one like it is ``held``, that is another as well.
        """
        sight = self.sights.get(entry)
        if sight is None:
            return False
        return sight.verdict == _ENDED or (held and isinstance(sight.verdict, Win32Error))

    def passed_on(self, pid: int) -> float:
        """By when the last ghost with this PID had ended, or minus infinity if there is none."""
        return max(ghosts.get(pid, -math.inf) for ghosts in (self.ghosts, self.passing))

    def excuses(self, entry: ProcessEntry) -> bool:
        """May a process that has ended have been in the job, going by the port?

        Only if the next list will show what it started, thanks to a ghost with its PID. That
        one lasts until the PID was found with a later process, or with this very one, which
        then ran outside the job.
        """
        sight = self.sights[entry]
        reported = sight.notices is None or sight.notices > 0
        return reported and not sight.escaped and entry.pid in self.passing

    def descendants(
        self,
        members: dict[int, _Member],
        pinned: Callable[[int], bool],
        settled: frozenset[ProcessEntry],
        leeway: float,
    ) -> _Entries:
        """What the members, and then the ghosts, started, as far as anyone can tell.

        Neither those ``settled`` by the previous list, which include all that ran before
        the workload, nor what they started count. All others are new or were ours. Whoever
        names a *pinned* member as its parent is its child. Where the PID can have had
        another holder in the meantime, a child is not older than its parent, nor younger
        than the next holder. Whoever is within the ``leeway`` of the clock counts.
        Whoever is listed with the PID of a ghost that had ended before is its successor.
        For one that was passing it can be the ghost itself, an earlier or a later holder,
        so nothing follows from that.
        Only PIDs that somebody on the list names are looked at, as ghosts can pile up.
        """
        children: defaultdict[int, list[ProcessEntry]] = defaultdict(list)
        oldest: dict[int, int] = {}
        for entry in self.processes:
            children[entry.parent].append(entry)
            oldest[entry.pid] = min(entry.created, oldest.get(entry.pid, entry.created))
        found: _Entries = {}

        def follow(spans: Iterable[tuple[int, float, float]]) -> None:
            """Add the children of each PID within a span of time, parents first."""
            ahead = deque(spans)
            while ahead:
                parent, start, stop = ahead.popleft()
                for entry in children[parent]:
                    if entry in found or entry in settled:
                        continue
                    if start - leeway <= entry.created <= stop + leeway:
                        found[entry] = None
                        ahead.append((entry.pid, entry.created, math.inf))

        parents = tuple(children)
        follow(
            (pid, -math.inf if pinned(pid) else members[pid].entry.created, math.inf)
            for pid in parents
            if pid in members
        )
        follow(
            (pid, -math.inf, min(self.ghosts[pid], oldest.get(pid, math.inf)))
            for pid in parents
            if pid in self.ghosts
        )
        follow((pid, -math.inf, self.passing[pid]) for pid in parents if pid in self.passing)
        return found


@dataclass(slots=True)
class JobScope:
    """A job we own, its notifications, and a handle to every process known to be ours.

    ``breach`` says why the scope can never be called empty again; it is never cleared.
    ``contained`` and ``empty`` are the findings of the last completed look. Every handle
    is that of a member, a sight, the job, the port, or in ``_dead``, or in
    ``_retired`` until it has been closed.
    ``ending`` is set once all of it is to end, and ``closing`` once it is given up, for good.
    """

    api: Kernel32
    path: str
    job: int
    port: int
    members: dict[int, _Member] = field(default_factory=dict)
    breach: str | None = None
    contained: bool = False
    empty: bool = False
    ending: bool = False
    closing: bool = False
    _joined: _Backlog = field(default_factory=_Backlog)
    _ghosts: _Ghosts = field(default_factory=dict)
    _settled: frozenset[ProcessEntry] = frozenset()
    """Those on the previous list that need no more attention, nor does what they start.

    They are strangers, or cannot be told from them.
    """
    _previous: frozenset[ProcessEntry] = frozenset()
    """Everyone on it but those that have ended, or may have. One that looks like them is new."""
    _dead: dict[ProcessEntry, int] = field(default_factory=dict)
    """The handles of processes that have ended, but may still be on the next list.

    Windows can list a process for a moment after it has ended. As its handle, or that of
    whoever had the PID next, pins the PID, no other one can be taken for it. It is closed
    once a list does not show the process.
    """
    _unsure: frozenset[ProcessEntry] = frozenset()
    """Those on it that could not be inspected. One that looks like them may be another."""
    _foreign: frozenset[int] = frozenset()
    """The PIDs on it of all that were not ours by then, or not for sure."""
    _listing: _Listing | None = None
    _retired: list[int] = field(default_factory=list)
    _marks: dict[int, Callable[[], None]] = field(default_factory=dict)
    """What to do once the port has been read up to each mark in it."""
    _marked: int = 0
    _awaited: set[int] = field(default_factory=set)
    """The PIDs of listed processes that were seen in the job, while their mark is in the port.

    They are pinned by the handle of their sight. That they end says nothing about others.
    """
    _clock: _Clock = field(default_factory=_Clock)
    """The clock from right before the previous list was taken on."""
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
            self._retired = [
                self.job,
                self.port,
                *held,
                *seen,
                *self._dead.values(),
                *self._retired,
            ]
        self._let_go()

    def _let_go(self) -> None:
        """Close what is not needed any more; what cannot be closed is kept for later."""
        while self._retired:
            self.api.close(self._retired[-1])
            self._retired.pop()

    def adopt(self, pid: int) -> _Member:
        """Hold the workload's first process, which has not run yet, before it is assigned.

        So all others there are now, and what they start, are strangers. It is no member until
        that is known, or a failure here would let them pass for its children.
        """
        handle = self.api.open_process(pid, manage=True)
        if handle is None:
            raise ProbeError(f"process {pid} is gone")
        self._retired.append(handle)
        past = self._recall(pid, _Past(), inside=False)
        clock = self._read_clock(_Clock())
        processes = self.api.processes()
        member = self._hold(pid, past, inside=False)
        self._conclude(processes, frozenset(), frozenset({member.entry}))
        self._clock = clock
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
        except BaseException:
            with suppress(OSError, ProbeError):
                self._shed()
            raise
        finally:
            self._let_go()
        self.empty = empty

    def _shed(self) -> None:
        """If looks go on failing, do not hold ever more processes that have ended.

        All that is known rests on each being held until a list does not show it, which takes
        a completed look. So letting go of any before that breaches the scope: whatever is
        overlooked or mistaken from then on, it is never called empty. Those that the list
        still to be judged has to do with stay held, as a completed look lets go of them.
        """
        if len(self.members) + len(self._dead) <= _SPARE:
            return
        listing = self._listing
        kept = frozenset() if listing is None else listing.dead.union(listing.processes)
        dead = [entry for entry in self._dead if entry not in kept]
        ended = [
            pid
            for pid, member in self.members.items()
            if member.inside and member.entry not in kept and not self.api.running(member.handle)
        ]
        if len(ended) + len(dead) <= _SPARE:
            return
        self._give_up(
            f"{self.path} could not be looked at while more than {_SPARE} of its processes ended, "
            "so others may have escaped its job object unseen"
        )
        self._retired.extend(self.members.pop(pid).handle for pid in ended)
        self._retired.extend(map(self._dead.pop, dead))

    def pids(self) -> frozenset[int]:
        """Who is in the job. Whoever is named is ours, even if the port never reports it.

        Whoever was named or reported before and is not named now has ended, even if the port
        never reports that either, so whoever has the PID later is another process. If we hold
        the one that has it, there is no later one, and the handle tells if it has ended. As every
        answer can prove that, nobody else may ask the job.
        """
        named = frozenset(self.api.job_pids(self.job))
        self._joined.only(named | self.members.keys() | self._awaited)
        for pid in named - self.members.keys():
            self._joined.add(pid)
        return named

    def gone(self, pid: int) -> None:
        """Whoever the job named with this PID is seen to have ended since.

        If that is a member, or about to be one, its handle tells so. Noted here, it would
        seem to be about an earlier process with its PID.
        """
        if pid not in self.members and pid not in self._awaited:
            self._joined.gone(pid)

    def end(self) -> None:
        """Terminate the job, and again as long as something had to be put into it.

        That is done at once from now on, as it does not matter if a process fails to start.
        """
        self.ending = True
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
        self.pids()
        self._read_port()
        self._settle(self._ghosts)
        idle = self.api.job_active(self.job) == 0
        ended = tuple(pid for pid, m in self.members.items() if not self.api.running(m.handle))
        notices = Counter(
            {pid: reported.notices for pid, reported in self._joined.reported.items()}
        )
        clock = self._read_clock(_Clock())
        held = frozenset(member.entry for member in self.members.values())
        shown = self.api.processes()
        dead = frozenset(self._dead.keys() | {self.members[pid].entry for pid in ended})
        return _Listing(
            tuple(entry for entry in shown if entry not in dead),
            frozenset(shown),
            dead,
            idle,
            ended,
            self._ghosts,
            clock,
            notices,
            held=held,
        )

    def _read_clock(self, clock: _Clock) -> _Clock:
        """Find out how far the clock was set back since the previous list, and since a new one.

        Of three readings the one that took least time counts, or being held up during a
        single one would look like a setback.
        """
        readings = [
            (self.api.now(), self.api.uptime_ms() * 10_000, self.api.now()) for _ in range(3)
        ]
        times = min(readings, key=lambda reading: abs(reading[2] - reading[0]))
        self._clock.read(*times)
        clock.read(*times)
        return clock

    def _conclude(
        self,
        processes: tuple[ProcessEntry, ...],
        kept: frozenset[ProcessEntry],
        trusted: frozenset[ProcessEntry],
        past: frozenset[ProcessEntry] = frozenset(),
        natives: frozenset[ProcessEntry] = frozenset(),
    ) -> None:
        """Remember of a list what the next one is compared with.

        One of the ``natives`` that ended before it could be held is not trusted, as nothing
        shows any more that it was in the job, but its PID was no stranger's.
        """
        self._previous = frozenset(processes) - past
        self._settled = self._previous - kept
        known = trusted | natives
        self._foreign = frozenset(entry.pid for entry in processes if entry not in known)
        lasting = trusted & self._previous
        for member in self.members.values():
            member.trusted = member.entry in lasting

    def _pinned(self, pid: int) -> bool:
        """Is this member on the previous list? Then nobody else has had its PID since."""
        return self.members[pid].entry in self._previous

    def _still_ours(self, listing: _Listing, entry: ProcessEntry) -> bool:
        """Is a descendant held, or certainly ours even if nothing could be done about it?"""
        return self._holds(entry) or self._doubt(listing, entry) is None

    def _may_bear(self, pid: int) -> bool:
        """Was this member ours from its start, or can that still be found out as it is new?"""
        return self.members[pid].trusted or not self._pinned(pid)

    def _natives(self, listing: _Listing, ours: _Entries) -> frozenset[ProcessEntry]:
        """Which of the descendants and members have been ours from the start.

        That is who was started by a trusted member, by a ghost, or by another one of these.
        The child of any other member can be older than its parent's time in the job, and
        whoever was on the previous list without being trusted remains in doubt. As a stranger
        can have had the PID of a new one before, its child must be younger. Nothing is known
        about that of a ghost if a stranger had the PID on the previous list. Whoever had it next
        can be a stranger or a new member, and whoever is listed with it the ghost itself, so
        the ghost's child must certainly be older than all of those that we know of.

        A PID can have had two holders among these, one on the list and one held since, and is
        looked at again for each. Whoever is the child of neither remains. So does one that was
        on the previous list, but could not be inspected: it seemed to be a stranger then.
        """
        children: defaultdict[int, list[ProcessEntry]] = defaultdict(list)
        held = (member.entry for member in self.members.values())
        for entry in dict.fromkeys((*ours, *held)):
            if not self._holds(entry) or self._may_bear(entry.pid):
                children[entry.parent].append(entry)
        since: dict[int, float] = {}
        for entry in (*listing.processes, *(member.entry for member in self.members.values())):
            since[entry.pid] = min(entry.created, since.get(entry.pid, math.inf))
        ahead: deque[tuple[int, float, float]] = deque()
        for parent in children:
            member = self.members.get(parent)
            if member is not None and member.trusted:
                ahead.append((parent, -math.inf, math.inf))
            elif parent not in self._foreign:
                until = min(since.get(parent, math.inf), listing.passed_on(parent))
                ahead.append((parent, -math.inf, until - self._clock.leeway))
        born: set[ProcessEntry] = set()
        while ahead:
            parent, start, stop = ahead.popleft()
            others: list[ProcessEntry] = []
            for entry in children.pop(parent, ()):
                if start < entry.created < stop and entry not in self._unsure:
                    born.add(entry)
                    ahead.append((entry.pid, entry.created + self._clock.shift, math.inf))
                else:
                    others.append(entry)
            if others:
                children[parent] = others
        return frozenset(born)

    def _survey(self, listing: _Listing) -> None:
        """Look at every process that is new on the list, before more of them end.

        Whatever fails here is taken up again when the list is judged.
        """
        for entry in listing.processes:
            if entry in self._settled or self._holds(entry):
                continue
            sight = listing.sights[entry] = _Sight()
            with suppress(OSError, ProbeError):
                self._mark(partial(self._count, listing, entry, sight))
            with suppress(OSError, ProbeError):
                self._inspect(listing, entry, sight)

    def _mark(self, reached: Callable[[], None]) -> None:
        """Have something done as soon as all notices posted so far, but no later ones, are read."""
        self._marked += 1
        number = self._marked
        self._marks[number] = reached
        try:
            self.api.mark(self.port, number)
        except OSError:
            del self._marks[number]
            self._read_port()
            reached()

    @staticmethod
    def _count(listing: _Listing, entry: ProcessEntry, sight: _Sight, others: int = 0) -> None:
        """Note how many notices about the PID there have been, less those about others."""
        notices = listing.notices[entry.pid] - others
        sight.notices = notices if sight.notices is None else min(sight.notices, notices)

    def _inspect(self, listing: _Listing, entry: ProcessEntry, sight: _Sight) -> None:
        """Hold a listed process if it is in the job, or find out what is wrong with it.

        A process that is not in the job was outside only if it is running after that. If the
        PID belongs to another process of the job by now, one notice is about that one. If
        that one has ended, too, and may have been in the job or not, nothing follows, but that
        the listed one has ended is certain then, whichever of them was found. If it is
        a member, that is known: two processes held at once never have the same PID.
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
            holder = self.members.get(entry.pid)
            if (holder is not None and holder.inside) or self.api.in_job(sight.handle, self.job):
                sight.place = _INSIDE
                self._awaited.add(entry.pid)
                self._recall(entry.pid, sight.past)
                self._joined.add(entry.pid)
            else:
                sight.place = _OUTSIDE if self.api.running(sight.handle) else _ENDED
        if sight.place == _ENDED:
            sight.verdict = _ENDED
        elif self._identify(entry.pid, sight.handle) != entry:
            if sight.place == _INSIDE:
                self._mark(partial(self._count, listing, entry, sight, others=1))
            sight.verdict = _ENDED
        elif sight.place == _INSIDE:
            self._keep(entry, sight, sight.handle, sight.past)
        else:
            sight.verdict = sight.place

    def _keep(
        self, entry: ProcessEntry, sight: _Sight, handle: int, past: _Past, *, inside: bool = True
    ) -> _Member:
        """Make a listed process a member, with the handle it was seen with."""
        member = self.members[entry.pid] = _Member(handle, entry, inside, past)
        sight.handle = None
        return member

    def _recall(self, pid: int, past: _Past, *, inside: bool = True) -> _Past:
        """Note what has been reported so far about the PID of a process we have opened.

        If the port cannot be marked, later reports count as well.
        """
        try:
            self._mark(partial(self._compare, pid, past, inside=inside))
        except (OSError, ProbeError):
            self._awaited.discard(pid)
        return past

    def _compare(self, pid: int, past: _Past, *, inside: bool) -> None:
        """See if anything reported is about another process: one in the job accounts for a notice.

        One that has ended is taken to be another, as the notice that it joined can be lost.
        """
        self._awaited.discard(pid)
        reported = self._joined.reported.get(pid)
        past.other = reported is not None and (reported.ended or reported.notices > int(inside))

    def _judge(self, listing: _Listing) -> bool:
        """Deal with everything on the list; is the scope empty?

        Until all of it succeeded nothing is concluded, and the list stays to be judged. The
        job is asked again, as a process may have joined it unreported right before the list
        was taken. What that has started may be ours as well.
        """
        self.pids()
        self._read_port()
        for entry in self._unseen(listing):
            with suppress(OSError, ProbeError):
                self._inspect(listing, entry, listing.sights[entry])
        for _ in range(_ROUNDS):
            self._settle(listing.passing)
            self._read_clock(listing.clock)
            ours = listing.descendants(
                self.members, self._pinned, self._settled, self._clock.leeway
            )
            listing.natives = self._natives(listing, ours)
            for entry in ours:
                sight = listing.sights.get(entry)
                if sight is not None and sight.verdict is None and not self._holds(entry):
                    self._inspect(listing, entry, sight)
            self._read_port()
            if self._joined:
                continue
            for entry in ours:
                self._resolve(listing, entry)
            self._gather()
            self._read_port()
            if not self._joined:
                break
        else:
            raise self._restless()
        kept = frozenset(entry for entry in ours if self._still_ours(listing, entry))
        self._ghosts = listing.passing
        self._unsure = frozenset(self._unseen(listing))
        ended = frozenset(e for e in listing.sights if listing.outlived(e, self._holds(e)))
        self._bury(listing)
        trusted = listing.held | (kept & listing.natives)
        past = ended | self._unsure
        self._conclude(listing.processes, kept, trusted, past, listing.natives)
        self._clock = listing.clock
        self._listing = None
        quiet = listing.idle and not (self.members or self._ghosts or self._joined)
        return quiet and self.breach is None

    def _unseen(self, listing: _Listing) -> tuple[ProcessEntry, ...]:
        """Who may have ended before the list was taken, or not, as inspecting it failed.

        It does not fail the look if they are none of ours, or a process that can never be
        inspected would do so forever. But nothing is known about them then.
        """
        sights = listing.sights.items()
        return tuple(e for e, s in sights if s.verdict is None and not self._holds(e))

    def _keep_dead(self, entry: ProcessEntry, handle: int) -> None:
        """Hold a process that has ended until a list does not show it. One handle will do."""
        if self._dead.setdefault(entry, handle) != handle:
            self._retired.append(handle)

    def _bury(self, listing: _Listing) -> None:
        """Let go of what the list was judged with, but not of those it can be wrong about."""
        for pid in listing.ended:
            member = self.members.pop(pid)
            self._keep_dead(member.entry, member.handle)
        for entry, sight in listing.sights.items():
            if sight.verdict == _ENDED and sight.handle is not None:
                self._keep_dead(entry, sight.handle)
                sight.handle = None
        for entry in listing.dead - listing.shown:
            self._retired.append(self._dead.pop(entry))
        self._retired.extend(listing.handles())

    def _read_port(self) -> None:
        """Collect who joined; each PID is kept until it is held or known to have ended.

        What it has read is kept when the look runs out of its allowance, and the rest
        stays in the port, for the next one.
        """
        if self._allowance <= 0:
            raise self._restless()
        for notice in self.api.notices(self.port):
            if isinstance(notice, Mark):
                self._marks.pop(notice.number)()
                continue
            if notice is not None:
                self._note(notice)
            self._spend()

    def _note(self, notice: Notice) -> None:
        reported = self._joined.add(notice.pid)
        if notice.ended:
            self._joined.gone(notice.pid)
            return
        reported.notices += 1
        if self._listing is not None:
            self._listing.notices[notice.pid] += 1

    def _spend(self) -> None:
        self._allowance -= 1
        if self._allowance <= 0:
            raise self._restless()

    def _restless(self) -> ProbeError:
        return ProbeError(f"{self.path} keeps starting processes while it is inspected")

    def _settle(self, ghosts: _Ghosts) -> None:
        """Hold everyone who joined, or add their ghosts.

        A process that may not be opened is none of the job, or else this fails.
        """
        refused: dict[int, Win32Error] = {}
        try:
            for pid in self._joined.first(self._allowance):
                self._spend()
                try:
                    self._take_in(pid, ghosts)
                except Win32Error as exc:
                    if not denied(exc):
                        raise
                    self._joined.gone(pid)
                    refused[pid] = exc
        finally:
            if refused:
                self._write_off(refused, ghosts)

    def _write_off(self, refused: dict[int, Win32Error], ghosts: _Ghosts) -> None:
        """Add the ghosts of those whose PID belongs to a process that may not be opened.

        The job is asked for all of them at once: whoever had such a PID in the job has ended
        if it is not named. This is done even if the look fails, or it might never get
        beyond them.
        """
        inside = self.pids()
        for pid in refused.keys() - inside:
            ghosts[pid] = math.inf
            self._joined.drop(pid)
        for pid in refused.keys() & inside:
            raise refused[pid]

    def _take_in(self, pid: int, ghosts: _Ghosts) -> None:
        """Hold who joined with this PID, or add the ghost of those before it that have ended.

        A PID can have joined more than once. Only the last process with it can still be
        there, and as it keeps the PID, each further notice was about an earlier one. The
        port is read again once it is held, or its own notice might still be missing.
        """
        until = None if pid in self.members else self._hold_if_inside(pid)
        if until is None:
            self._read_port()
            member = self.members[pid]
            if member.past.other is None:
                self._compare(pid, member.past, inside=member.inside)
            if member.past.other:
                until = member.entry.created
            member.past.other = False
        if until is not None:
            ghosts[pid] = max(until, ghosts.get(pid, until))
        self._joined.drop(pid)

    def _hold_if_inside(self, pid: int) -> float | None:
        """Hold a process that joined the job, or return until when it can have had its PID.

        Whoever runs with its PID without being in the job got it later. One that has ended
        may be the process itself. The answer is about the notices collected before the
        process was opened. Later ones can be about whoever had the PID after it, so the port
        is not read again here. That the PID has passed on is noted at once, as another
        process of the job may have it by the time a failed call is repeated.
        """
        handle = self.api.open_process(pid)
        if handle is None:
            return math.inf
        self._retired.append(handle)
        if self.api.in_job(handle, self.job):
            self._hold(pid, self._recall(pid, _Past()), inside=True)
            return None
        self._joined.gone(pid)
        running = self.api.running(handle)
        holder = self._identify(pid, handle)
        if not running:
            self._keep_dead(holder, self._retired.pop())
            return math.inf
        if self._listing is not None and holder in self._listing.sights:
            self._listing.sights[holder].escaped = True
        return holder.created

    def _hold(self, pid: int, past: _Past, *, inside: bool) -> _Member:
        """Make the process opened last a member."""
        entry = self._identify(pid, self._retired[-1])
        member = self.members[pid] = _Member(self._retired.pop(), entry, inside, past)
        return member

    def _holds(self, entry: ProcessEntry) -> bool:
        held = self.members.get(entry.pid)
        return held is not None and held.entry == entry

    def _resolve(self, listing: _Listing, entry: ProcessEntry) -> None:
        """See that a descendant is held, or breach the scope for what was found."""
        if self._holds(entry) and not listing.outlived(entry, held=True):
            return
        sight = listing.sights[entry]
        why = sight.verdict
        if why == _OUTSIDE and sight.handle is not None:
            inside = self.api.in_job(sight.handle, self.job)
            why = None if inside else self._doubt(listing, entry)
            if why is None:
                past = self._recall(entry.pid, _Past(), inside=inside)
                member = self._keep(entry, sight, sight.handle, past, inside=inside)
                if not inside:
                    member.due = self.api.uptime_ms() + _SETTLING
        elif why == _ENDED and listing.excuses(entry):
            return
        if why is not None:
            self._breach(entry.pid, why)

    def _identify(self, pid: int, handle: int) -> ProcessEntry:
        """A held process as a list shows it.

        The parent matters, as a PID can be reused within the same tick of the clock.
        """
        return ProcessEntry(pid, self.api.parent_of(handle), self.api.created_at(handle))

    def _doubt(self, listing: _Listing, entry: ProcessEntry) -> str | None:
        """Why a process outside the job may be a stranger, if it may.

        It is new since the previous list, so whoever was ours by then was so when it started
        this one. A parent that is new as well was ours from its start if we know whose child
        it is. Any other can have started this one before it was put into the job.
        """
        if entry in self._unsure:
            return "it looks like a stranger that could not be inspected"
        parent = self.members.get(entry.parent)
        if parent is None:
            return "its parent has ended, so it cannot be told from a stranger"
        if parent.trusted:
            return None
        if parent.entry not in listing.natives:
            return "its parent was put into the job, maybe after it had started it"
        return self._too_old(entry, parent.entry)

    def _too_old(self, entry: ProcessEntry, parent: ProcessEntry) -> str | None:
        """Why whoever had the PID of a new parent before may have started a process instead."""
        if entry.created < parent.created - self._clock.leeway:
            return "its parent has ended, so it cannot be told from a stranger"
        if entry.created <= parent.created + self._clock.shift:
            return "it seems as old as its parent, so it may be a stranger"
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

    def _gather(self) -> None:
        """Put the members found outside the job into it once they are due, or all are to end.

        Until then they count as running. One that ends before that breaches the scope, as it
        does if Windows forbids it. That is tried again each time.
        """
        uptime = self.api.uptime_ms()
        for pid, member in self.members.items():
            if member.inside or member.due is None:
                continue
            if not self.api.running(member.handle):
                self._breach(pid, "it ended before it could be put into it")
            elif self.ending or uptime >= member.due:
                self._contain(pid, member)

    def _breach(self, pid: int, why: Win32Error | str) -> None:
        self._give_up(
            f"process {pid} escaped the job object of {self.path} and cannot be put into it ({why})"
        )

    def _give_up(self, why: str) -> None:
        """Never call the scope empty again."""
        if self.breach is None:
            self.breach = f"{why}; {BREACH_ADVICE}"
            _log.error("%s", self.breach)
