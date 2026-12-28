"""The guard at work: it looks, decides with :mod:`~ballastd.guard.policy` and carries out.

Two locks, always taken in this order: one around all that changes a process, and a short
one around what is read for an answer, so that a status never waits for a slow signal.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal

from ballastd.errors import BallastError, ProbeError
from ballastd.guard import classify, holds, policy
from ballastd.guard.ancestry import Ancestry, ancestors
from ballastd.guard.log import GuardLog, scrub
from ballastd.guard.model import (
    ControlError,
    Decision,
    DecisionKind,
    GuardHost,
    HostReading,
    Level,
    ProcessGone,
    ProcessKey,
    ProcessRow,
    Relief,
    Tree,
)
from ballastd.guard.pressure import PressureState, advance
from ballastd.guard.settings import GuardSettings
from ballastd.guard.tickets import Ticket, TicketBook
from ballastd.guard.watchdog import Guardian, Watchdog
from ballastd.guard.wire import (
    GuardStatus,
    HeldView,
    LevelName,
    LogEntry,
    ReadingView,
    SignalView,
    TicketAnswer,
    TicketRenewal,
    TicketRequest,
    TicketView,
    TreeView,
)

__all__ = ["GuardEngine", "InvalidTicketTarget", "UnknownTicket", "zero"]

_NS: Final = 1_000_000_000
_CALM_TABLE_S: Final = 10.0
_SLEPT_S: Final = 30.0
_BEAT_S: Final = 5.0
_UNDOING: Final = (DecisionKind.RESUME, DecisionKind.RESTORE)
_ROUNDS: Final = 3
_LOG_TREES: Final = 10
_STATUS_TREES: Final = 50
_PROBLEMS: Final = 8
_PROBLEM_S: Final = 300.0
_JOIN_S: Final = 2.0
_LOCK_WAIT_S: Final = 5.0
"""How long all releases or changes of one kind together wait for others with the journal."""

_Kind = Literal["start", "stop", "sample", "level", "decision", "ticket", "relief", "problem"]

_logger = logging.getLogger("ballastd")


class UnknownTicket(BallastError):
    code = "unknown_ticket"


class InvalidTicketTarget(BallastError):
    code = "invalid_ticket_target"


def zero() -> int:
    return 0


@dataclass(frozen=True, slots=True)
class _Observed:
    state: PressureState
    reading: HostReading | None
    slept: bool
    rows: tuple[ProcessRow, ...] | None = None
    declared: tuple[ProcessKey, ...] = ()
    unmatched: tuple[int, ...] = ()
    members_known: bool = True
    """Whether it could be told who belongs to a declared workload or a reservation."""


@dataclass(frozen=True, slots=True)
class _Done:
    hold: holds.Hold
    root: ProcessKey


def _why(exc: Exception) -> str:
    return str(getattr(exc, "strerror", None) or exc)


def _level_name(state: PressureState) -> LevelName:
    if not state.known:
        return "unknown"
    names: Mapping[Level, LevelName] = {
        Level.NORMAL: "normal",
        Level.WARNING: "warning",
        Level.CRITICAL: "critical",
    }
    return names[state.level]


def _later(rows: Collection[ProcessRow], declared: Collection[ProcessKey]) -> frozenset[ProcessKey]:
    """Those of ``declared`` that have the PID of an earlier process of ``rows``, which were
    read before: one that is listed itself, or that a listed process names as its parent
    though it is older than the declared one."""
    listed = {row.key.pid: row.key for row in rows}
    children: dict[int, list[ProcessKey]] = {}
    for row in rows:
        if row.parent not in listed:
            children.setdefault(row.parent, []).append(row.key)

    def follows(key: ProcessKey) -> bool:
        before = listed.get(key.pid)
        if before is not None:
            return not key.may_precede(before)
        return any(not key.may_precede(child) for child in children.get(key.pid, ()))

    return frozenset(key for key in declared if follows(key))


def _no_launches() -> Mapping[ProcessKey, str]:
    return {}


class GuardEngine:
    """All methods are safe to call from any thread."""

    settings: GuardSettings
    state: PressureState
    _declared: tuple[ProcessKey, ...] = ()
    """What the last look at the declared workloads found, with the listed processes that have
    a PID of :attr:`_unmatched`."""
    _unmatched: tuple[int, ...] = ()
    """PIDs that it found and that the system did not know, or knew as a process later than
    the one that the list of just before had."""
    _found: tuple[holds.Hold, ...] = ()
    """What the run before left paused or lowered when its journal was read, until that is
    this run's. That one may be about to do what it recorded, see :meth:`_released`."""

    def __init__(
        self,
        host: GuardHost | None,
        settings: GuardSettings,
        state_dir: Path,
        *,
        workload_pids: Callable[[], Collection[ProcessKey]] = tuple,
        unmatched_pids: Callable[[], Collection[int]] = tuple,
        owed: Callable[[], int] = zero,
        clock: Callable[[], int] = time.monotonic_ns,
        watchdog: Guardian | None = None,
        wall: Callable[[], float] = time.time,
        daemon_pid: int | None = None,
        launches: Callable[[], Mapping[ProcessKey, str]] = _no_launches,
    ) -> None:
        """``workload_pids`` names the declared workloads and all that is known to be of them,
        each with its start time, so that a later process with the same PID is not taken for
        it. It raises :class:`~ballastd.errors.ProbeError` if that cannot be told.
        ``unmatched_pids`` is asked right after it: the PIDs of members that it had to leave
        out, as the system knew no start time of them."""
        self.host = host
        self.settings = settings
        self.state = PressureState()
        self._workload_pids, self._unmatched_pids = workload_pids, unmatched_pids
        self._owed = owed
        self._launches = launches
        self._launched: Mapping[ProcessKey, str] = {}
        self._clock = clock
        self._wall = wall
        self._daemon = os.getpid() if daemon_pid is None else daemon_pid
        self._ancestry = Ancestry(self._daemon)
        self._journal = holds.Journal(state_dir / holds.FILE_NAME)
        self._earlier: str | None = None
        """The run that the journal was of when it was read, the only one it may be taken over
        from. Empty if it named none or is this run's by now, ``None`` until it was read."""
        self._inherits = False
        """Whether that run left something paused or lowered that is still to be undone."""
        self._superseded = False
        """Whether another daemon has taken the journal over. That is final: this one changes
        no process any more but to undo what the other knows nothing of, and saves nothing."""
        self._watchdog = watchdog or Watchdog(
            self._journal.path,
            self._journal.owner,
            earlier=self._watched_for,
        )
        self._log = GuardLog(state_dir, settings.log_max_bytes)
        self._action = threading.RLock()
        self._lock = threading.RLock()
        self._writing = threading.Lock()
        self._pending: deque[tuple[LogEntry, bool]] = deque()
        self._fresh = self._listed = False
        self._book = TicketBook()
        self._history = policy.History()
        self._reasons: dict[ProcessKey, str] = {}
        self._holds: dict[ProcessKey, _Done] = {}
        self._unread = False
        """Set by :meth:`recover` until the journal was read, and again if the run before saved
        after that and still had it. While nobody knows what an earlier
        run left in it, it is not replaced, and no process is changed but to undo a change."""
        self._unrecovered: tuple[holds.Hold, ...] = ()
        self._owns = False
        """Whether the journal is this run's. Until then the watchdog of the run before may
        release what it lists."""
        self._apart: dict[ProcessKey, holds.Hold] = {}
        """What is below a lowered process but has nothing to restore, see :class:`Hold`."""
        self._lineage = classify.Lineage()
        self._trees: tuple[Tree, ...] = ()
        self._rows: tuple[ProcessRow, ...] = ()
        self._reading: HostReading | None = None
        self._read_at: int | None = None
        self._table_at: int | None = None
        self._stepped_at: int | None = None
        self._sampled_at: int | None = None
        self._relief: Relief | None = None
        self._problems: dict[str, int] = {}
        self._started = self._closed = False
        self._beating: threading.Thread | None = None
        self._stop_beating = threading.Event()

    def recover(self) -> None:
        """Undo what an earlier run left paused or lowered."""
        if self.host is None:
            return
        with self._action:
            self._outdate()
            self._unread = True
            self._release_earlier(self.host)

    def _read_journal(self) -> bool:
        """Takes over the records of an earlier run, once; whether nothing is left to read.

        Whose they are is looked up before they are read. If a later daemon takes the journal
        over in between, its records do not count as those of the run before. While that cannot
        be told, they count as not read, as nobody knows who may release them.

        If that run saved again before the journal was taken over, only the records are read
        anew: the journal is still taken over from that run only."""
        if not self._unread:
            return True
        try:
            earlier = self._earlier
            if earlier is None:
                earlier = self._journal.named() or ""
        except OSError as exc:
            self._problem(f"the owner of the guard's journal cannot be read: {_why(exc)}")
            return False
        try:
            records, problem = self._journal.load()
        except OSError as exc:
            self._problem(f"the guard's journal cannot be read: {exc.strerror or exc}")
            return False
        if problem is not None:
            self._problem(problem)
        self._unrecovered = tuple(each for each in records if each.paused or each.lowered)
        self._found = () if self._owns else self._unrecovered
        self._apart = {each.key: each for each in records if not each.paused and not each.lowered}
        self._earlier = earlier
        self._inherits = bool(self._unrecovered)
        self._unread = False
        return True

    def _release_earlier(self, host: GuardHost) -> None:
        """Kept, and tried again at the next step, while they cannot be read or released."""
        if self._left_to_a_later_run(host) or not self._read_journal():
            return
        if not self._unrecovered and not self._released():
            self._inherits = False
            return
        try:
            boot_id = host.table.boot_id()
        except (ProbeError, OSError) as exc:
            self._problem(f"the processes cannot be read: {exc}")
            self._watch_earlier(host)
            return
        self._apart = {key: each for key, each in self._apart.items() if each.boot_id == boot_id}
        skip = self._holds.keys() | self._apart.keys()
        try:
            left, own, problems = holds.undo(
                self._unrecovered, host, boot_id, skip, owned=self._kept()
            )
        except holds.TakenOver:
            self._give_way(host)
            return
        for each in problems:
            self._problem(each)
        self._unrecovered = left
        self._apart.update(self._alone(own - self._holds.keys(), boot_id))
        if not self._lowered():
            self._apart = {}
        self._watch_earlier(host)
        self._save()
        if self._superseded:
            self._give_way(host)
        elif not self._unrecovered and not self._released():
            self._inherits = False

    def _released(self) -> tuple[holds.Hold, ...]:
        """What this run has undone of the records of the run before while the journal was not
        its own yet. That one records a change before it makes it, so it may have made it only
        after that. Until the takeover, nobody can tell."""
        now = {each.key: each for each in self._unrecovered}
        now |= {key: done.hold for key, done in self._holds.items()}
        found: list[holds.Hold] = []
        for each in self._found:
            still = now.get(each.key, holds.Hold(each.key, each.boot_id))
            paused = each.paused and not still.paused
            lowered = each.lowered and not still.lowered
            if paused or lowered:
                found.append(replace(each, paused=paused, lowered=lowered))
        return tuple(found)

    def _release_again(self, host: GuardHost) -> bool:
        """Undoes :meth:`_released` once more, under the lock of the takeover: the run before
        can change nothing meanwhile, nor after it. Whether the takeover may go on: not if
        something is paused after all and no watchdog of this run is there for it."""
        try:
            boot_id = host.table.boot_id()
        except (ProbeError, OSError) as exc:
            self._problem(f"the processes cannot be read: {exc}")
            return False
        skip = self._holds.keys() | self._apart.keys()
        left, own, problems = holds.undo(self._released(), host, boot_id, skip)
        for problem in problems:
            self._problem(problem)
        kept = {each.key: each for each in self._unrecovered}
        for each in left:
            other = kept.get(each.key, each)
            kept[each.key] = replace(
                each,
                paused=each.paused or other.paused,
                lowered=each.lowered or other.lowered,
            )
        self._unrecovered = tuple(kept.values())
        self._apart.update(self._alone(own - self._holds.keys() - kept.keys(), boot_id))
        return self._watched() or not any(each.paused for each in self._unrecovered)

    def _kept(self) -> holds.Owned:
        """For the changes of processes that follow: each is made while no other daemon can
        take the journal over, and raises :class:`~holds.TakenOver` if one has."""
        deadline = time.monotonic() + _LOCK_WAIT_S
        return lambda: self._journal.kept(self._earlier, max(0.0, deadline - time.monotonic()))

    def _left_to_a_later_run(self, host: GuardHost) -> bool:
        """Whether another daemon has taken the journal over since it was read, or since it was
        this run's. If that cannot be told, each single change still proves it."""
        if not self._superseded and self._earlier is not None:
            with suppress(OSError):
                self._superseded = not self._journal.left_by(self._earlier)
        if self._superseded:
            self._give_way(host)
        return self._superseded

    def _give_way(self, host: GuardHost) -> None:
        """Leaves to the daemon that has the journal now all that it lists as paused or lowered:
        it has read the same records, and may have paused the same processes again.

        What it does not list, it has not changed either, and nobody but this run knows of it.
        So that is released, and tried again at the next step if it cannot be."""
        self._superseded = True
        self._problem("another guard has taken over, so this one changes nothing any more")
        with self._lock:
            self._history = policy.History()
            self._reasons = {}
            self._unrecovered = self._found = ()
            self._apart = {}
            self._inherits = self._owns = False
        if not self._holds:
            return
        try:
            with self._journal.listed(_LOCK_WAIT_S) as records:
                left = self._release_unlisted(host, {each.key: each for each in records})
        except (OSError, ValueError) as exc:
            self._problem(f"what the other guard holds cannot be read: {_why(exc)}")
            return
        with self._lock:
            self._holds = left

    def _release_unlisted(
        self, host: GuardHost, listed: Mapping[ProcessKey, holds.Hold]
    ) -> dict[ProcessKey, _Done]:
        """The records of what could not be released, in their order."""
        left: dict[ProcessKey, _Done] = {}
        for key, done in reversed(tuple(self._holds.items())):
            hold, other = done.hold, listed.get(key)
            if other is not None and other.boot_id == hold.boot_id:
                hold = replace(
                    hold,
                    paused=hold.paused and not other.paused,
                    lowered=hold.lowered and not other.lowered,
                )
            failed, problems = holds.release((hold,), host.control, hold.boot_id)
            for each in problems:
                self._problem(each)
            if failed:
                left[key] = _Done(failed[0], done.root)
            else:
                host.control.forget(key)
        return dict(reversed(left.items()))

    def _own(self) -> None:
        """The journal is this run's now, and the watchdog releases for no other."""
        if self._owns:
            return
        self._owns = True
        self._found = ()
        self._earlier = ""
        self._watchdog.beat()

    def _watch_earlier(self, host: GuardHost) -> None:
        """Has a watchdog of this run ready for what an earlier one left paused, and then
        takes the journal over for it, whether or not new records can be saved."""
        paused = any(each.paused for each in self._unrecovered)
        if not paused or not host.control.outlives_daemon:
            return
        if not self._guardian():
            self._problem("the watchdog cannot be started for what an earlier run left paused")
            return
        self._take_over()

    def _take_over(self) -> bool:
        """Whether the journal is this run's now. Its records stay as they are, but what was
        released of them is released once more first, see :meth:`_release_again`."""
        if self._owns:
            return not self._superseded
        paused = any(each.paused for each in self._unrecovered)
        if self._unread or self._superseded or (paused and not self._watched()):
            return False
        host = self.host
        last = partial(self._release_again, host) if host and self._released() else None
        try:
            claimed = self._journal.claim(self._earlier, last)
        except holds.TakenOver:
            self._superseded = True
            return False
        except holds.Changed:
            self._unread = True
            return False
        except OSError as exc:
            self._problem(f"the guard's journal cannot be taken over: {exc.strerror or exc}")
            return False
        if claimed:
            self._own()
            if not self._lowered():
                self._apart = {}
        return claimed

    def step(self) -> Relief | None:
        """One look and what follows from it. What it asks of declared workloads."""
        host = self.host
        if host is None or self._closed:
            return None
        settings = self.settings
        now = self._clock()
        if not settings.enabled:
            with self._action:
                self._outdate()
                self._switch_off()
                self._release_earlier(host)
                with self._locked():
                    self._expire(now)
            return None
        seen = self._observe(host, settings, now)
        with self._action:
            if self._closed or settings is not self.settings:
                return None
            self._outdate()
            return self._apply(host, settings, seen, now)

    def _observe(self, host: GuardHost, settings: GuardSettings, now: int) -> _Observed:
        """Reads the host and, unless all is calm and it did so lately, the processes."""
        slept = self._stepped_at is not None and now - self._stepped_at > self._gap_ns()
        with self._lock:
            base = PressureState() if slept else self.state
            calm = not self._book.tickets and not self._holds
        reading = self._look(host)
        state = advance(base, reading, settings, now)
        calm = calm and state.level is Level.NORMAL and state.level <= base.level
        due = self._table_at is None or now - self._table_at >= _CALM_TABLE_S * _NS
        if calm and not due and not slept:
            return _Observed(state, reading, slept)
        rows: tuple[ProcessRow, ...] | None = None
        declared: tuple[ProcessKey, ...] | None = None
        unmatched: tuple[int, ...] = ()
        try:
            rows = host.table.read()
        except (ProbeError, ControlError, OSError) as exc:
            self._problem(f"the processes cannot be read: {exc}")
        try:
            declared = tuple(self._workload_pids())
            unmatched = tuple(self._unmatched_pids())
        except (ProbeError, ControlError, OSError) as exc:
            self._problem(f"the processes cannot be read: {exc}")
        if rows is None or declared is None:
            blind = advance(base, None, settings, now)
            return _Observed(blind, None, slept, members_known=declared is not None)
        return _Observed(state, reading, slept, rows, declared, unmatched)

    def _apply(
        self, host: GuardHost, settings: GuardSettings, seen: _Observed, now: int
    ) -> Relief | None:
        state = seen.state
        if not self._started:
            self._started = True
            self._note("start", urgent=True)
        with self._lock:
            previous = self.state
            self.state = state
            if seen.reading is not None:
                self._reading, self._read_at = seen.reading, now
            if seen.slept:
                self._history = policy.History()
                self._book.touch(now)
        if seen.slept:
            self._settle()
        if state.level is not previous.level:
            self._note(
                "level",
                urgent=True,
                level=_level_name(state),
                reason=", ".join(each.metric for each in state.signals) or None,
            )
        self._release_earlier(host)
        self._watch_the_watchdog()
        if seen.rows is not None:
            self._table_at = now
            self._act(host, seen.rows, seen.declared, seen.unmatched, now)
        elif not state.known:
            self._release_all()
        else:
            self._end_long_pauses(host, now)
        self._sample(now)
        may_ask = seen.members_known and not self._unread and not self._superseded
        relief = policy.relief(state, settings, now) if may_ask else None
        if relief != self._relief:
            self._note("relief", urgent=True, level=_level_name(state), reason=relief or "none")
        with self._lock:
            self._relief = relief
        self._stepped_at = now
        if self._holds and host.control.outlives_daemon:
            self._watchdog.beat()
        return relief

    def _end_long_pauses(self, host: GuardHost, now: int) -> None:
        """No pause waits for a list of the processes to end in time."""
        longest = self.settings.max_pause_s * _NS
        for root, held in tuple(self._history.held.items()):
            if held.paused_at_ns is not None and now - held.paused_at_ns >= longest:
                why = "it was paused for as long as is allowed"
                self._execute(host, Decision(DecisionKind.RESUME, root, why), now)

    def _switch_off(self) -> None:
        self._release_all()
        with self._lock:
            self.state = PressureState()
            self._trees = ()
            self._relief = None

    def configure(self, settings: GuardSettings) -> None:
        with self._action:
            if self._closed:
                return
            self._outdate()
            self._log.resize(settings.log_max_bytes)
            with self._lock:
                old, self.settings = self.settings, settings
                if any(old.names(kind) != settings.names(kind) for kind in classify.ORDER):
                    self._lineage.clear()
            if self.host is None or self._closed:
                return
            if not settings.enabled:
                self._switch_off()
                return
            now = self._clock()
            launched = self._read_launches()
            with self._lock:
                self._trees = self._group(self._rows, launched)
                trees, history, state = self._trees, self._history, self.state
            for decision in policy.decide(state, trees, history, settings, now):
                if decision.kind in _UNDOING:
                    self._execute(self.host, decision, now)

    def request(self, request: TicketRequest) -> TicketAnswer:
        settings = self.settings
        now = self._clock()
        owed = self._owed()
        stale = self._read_at is None or now - self._read_at > 2 * settings.interval_s * _NS
        if self.host is not None and settings.enabled and stale:
            reading = self._look(self.host)
            with self._lock:
                self.state = advance(self.state, reading, settings, now)
                if reading is not None:
                    self._reading, self._read_at = reading, now
        with self._locked():
            if self._closed:
                return TicketAnswer(
                    admitted=False, reason="ballastd is stopping", ttl_s=settings.ticket_ttl_s
                )
            self._expire(now)
            known = self.state.known and self._reading is not None
            verdict = self._book.request(
                request,
                now_ns=now,
                settings=self.settings,
                level=self.state.level if known else None,
                reading=self._reading if known else None,
                owed=owed,
            )
            if verdict.event is not None:
                ticket = verdict.ticket
                self._queue(
                    "ticket",
                    urgent=verdict.event != "ticket_waiting",
                    event=verdict.event,
                    program=request.program,
                    tree_kind=request.kind,
                    ticket_id=None if ticket is None else ticket.ticket_id,
                    workers=None if ticket is None else ticket.workers,
                    reason=verdict.answer.reason,
                )
            return verdict.answer

    def renew(self, ticket_id: str, renewal: TicketRenewal) -> TicketView:
        target = None
        if renewal.pid is not None or renewal.pid_start is not None:
            if renewal.pid is None or renewal.pid_start is None:
                raise InvalidTicketTarget("pid and pid_start are needed together")
            target = ProcessKey(renewal.pid, renewal.pid_start)
        with self._locked():
            ticket = self._ticket(ticket_id)
            fresh = target is not None and ticket.target != target
            if fresh and ticket.target is not None:
                raise InvalidTicketTarget("the ticket already has its process")
        if target is not None and fresh and self.host is not None:
            self._check_target(self.host, target)
        with self._locked():
            ticket = self._ticket(ticket_id)
            if target is not None and self.host is not None and ticket.target != target:
                if ticket.target is not None or target in self._book.targets():
                    raise InvalidTicketTarget("the process already has a ticket")
                ticket.target = target
            now = self._clock()
            ticket.seen_ns = now
            return self._book.view(ticket, now, paused=self._paused(ticket))

    def end(self, ticket_id: str) -> None:
        with self._locked():
            ticket = self._book.end(ticket_id)
            if ticket is None:
                raise UnknownTicket("there is no such ticket")
            self._ended(ticket, "it was given back")

    def status(self) -> GuardStatus:
        with self._lock:
            now = self._clock()
            settings, state, history = self.settings, self.state, self._history
            trees = sorted(self._trees, key=lambda tree: -tree.memory)[:_STATUS_TREES]
            reading = self._reading
            names = {tree.root: tree.name for tree in self._trees}
            held = tuple(
                HeldView(
                    pid=root.pid,
                    name=names.get(root, "unknown"),
                    effect="paused" if done.paused else "lowered",
                    for_s=max(0.0, (now - (done.paused_at_ns or done.lowered_at_ns or now)) / _NS),
                    reason=self._reasons.get(root, ""),
                )
                for root, done in history.held.items()
            )
            return GuardStatus(
                enabled=settings.enabled,
                supported=self.host is not None,
                pause_problem=None if self.host is None else self.host.control.pause_problem(),
                level=_level_name(state),
                level_for_s=max(0.0, (now - state.since_ns) / _NS) if state.since_ns else 0.0,
                signals=tuple(
                    SignalView(
                        metric=each.metric,
                        value=each.value,
                        threshold=each.threshold,
                        level=_level_name(PressureState(level=each.level, known=True)),
                    )
                    for each in state.signals
                ),
                reading=None if reading is None else self._reading_view(reading, now),
                trees=tuple(self._tree_view(tree) for tree in trees),
                tickets=tuple(
                    self._book.view(each, now, paused=self._paused(each))
                    for each in self._book.tickets.values()
                ),
                waiting=self._book.waiting,
                held=held,
                relief=self._relief,
                problems=tuple(self._current_problems(now)),
            )

    def entries(self, limit: int) -> tuple[LogEntry, ...]:
        return self._log.entries(limit)

    def close(self) -> None:
        """Resume and restore everything, and stop."""
        with self._action:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
            self._outdate()
            self._release_all()
            if self.host is not None:
                self._release_earlier(self.host)
            self._stop_beating.set()
            if self._beating is not None:
                self._beating.join(_JOIN_S)
            self._watchdog.close()
            if self.host is not None:
                self.host.control.close()
            if self._started:
                self._note("stop", urgent=True)
            self._log.close()

    def _outdate(self) -> None:
        """The processes known are from before now, until they are listed again."""
        self._fresh = self._listed = False

    def _gap_ns(self) -> float:
        return max(_SLEPT_S, 3 * self.settings.interval_s) * _NS

    def _look(self, host: GuardHost) -> HostReading | None:
        try:
            return host.sampler.read_host()
        except (ProbeError, OSError) as exc:
            self._problem(f"the host cannot be read: {exc}")
            return None

    def _read_launches(self) -> Mapping[ProcessKey, str]:
        """The guarded launches without a daemon; the last known ones if they cannot be read."""
        try:
            self._launched = dict(self._launches())
        except (BallastError, OSError, RuntimeError, ValueError, TypeError, LookupError) as exc:
            self._problem(f"the guarded launches cannot be read: {type(exc).__name__}")
        return self._launched

    def _group(
        self,
        rows: tuple[ProcessRow, ...],
        launched: Mapping[ProcessKey, str],
    ) -> tuple[Tree, ...]:
        """``rows`` are those that :meth:`_trace` had last."""
        return classify.group(
            rows,
            self.settings,
            tickets={**launched, **self._book.targets()},
            untouchable=self._ancestry.untouchable,
            lineage=self._lineage,
        )

    def _trace(self, host: GuardHost, rows: tuple[ProcessRow, ...]) -> None:
        """Works out who may not be touched. It may ask the system, so not under the short
        lock."""
        ended = partial(self._ended_for_sure, host)
        self._ancestry.trace(host.table, rows, self._declared, ended, self._unmatched)

    def _expire(self, now: int) -> None:
        for ticket in self._book.expire(now, self.settings):
            self._ended(ticket, "it was not renewed")

    def _ended(self, ticket: Ticket, reason: str) -> None:
        self._queue(
            "ticket",
            urgent=True,
            event="ticket_ended",
            ticket_id=ticket.ticket_id,
            program=ticket.program,
            tree_kind=ticket.kind,
            reason=reason,
        )

    def _ticket(self, ticket_id: str) -> Ticket:
        self._expire(self._clock())
        ticket = self._book.tickets.get(ticket_id)
        if ticket is None:
            raise UnknownTicket("there is no such ticket")
        return ticket

    def _check_target(self, host: GuardHost, target: ProcessKey) -> None:
        try:
            rows = host.table.read(first=target.pid)
        except (ProbeError, ControlError, OSError) as exc:
            raise InvalidTicketTarget(scrub(f"the processes cannot be read: {exc}")) from None
        by_pid = {row.key.pid: row for row in rows}
        row = by_pid.get(target.pid)
        if row is None or row.key != target:
            raise InvalidTicketTarget("there is no live process with that start time")
        if not row.mine:
            raise InvalidTicketTarget("the process belongs to another user")
        if target.pid == self._daemon or target.pid in ancestors(by_pid, self._daemon):
            raise InvalidTicketTarget("ballastd and what started it cannot be guarded")

    def _ended_for_sure(self, host: GuardHost, key: ProcessKey) -> bool:
        """A list can miss a process; its record goes only if it is gone when asked for.
        One that cannot be read then is not known to have ended."""
        try:
            return not host.table.lives(key)
        except (ProbeError, ControlError, OSError):
            return False

    def _paused(self, ticket: Ticket) -> bool:
        if ticket.target is None:
            return False
        held = self._history.held.get(ticket.target)
        return held is not None and held.paused

    def _act(
        self,
        host: GuardHost,
        rows: tuple[ProcessRow, ...],
        declared: tuple[ProcessKey, ...],
        unmatched: tuple[int, ...],
        now: int,
    ) -> None:
        """``rows`` were read before ``unmatched`` was found. So a listed process with such a
        PID is the member itself, or had ended by then: it is declared under the start time
        that the list has. A later process with that PID has another one.

        If a declared process is such a later one, the member may have ended before its start
        time was read. Then its PID counts as unmatched, and the later one is not declared: if
        it is a member, the next look finds it in the list."""
        later = _later(rows, declared)
        declared = tuple(key for key in declared if key not in later)
        unmatched = tuple(sorted({*unmatched, *(key.pid for key in later)}))
        alive = {row.key for row in rows}
        gone = [key for key in self._holds if key not in alive and self._ended_for_sure(host, key)]
        members = {row.key for row in rows if row.key.pid in unmatched}
        self._declared, self._unmatched = (*declared, *members), unmatched
        self._trace(host, rows)
        launched = self._read_launches()
        self._fresh = self._listed = True
        with self._locked():
            self._expire(now)
            self._rows = rows
            self._trees = self._group(rows, launched)
            used = {tree.ticket_id: tree.memory for tree in self._trees if tree.ticket_id}
            for ticket in self._book.tickets.values():
                if ticket.target is not None:
                    ticket.used_bytes = used.get(ticket.ticket_id, 0)
            for key in gone:
                del self._holds[key]
            roots = {tree.root for tree in self._trees}
            roots |= {done.root for done in self._holds.values()}
            self._history = policy.forget(self._history, roots)
            trees, history, state = self._trees, self._history, self.state
        control = host.control
        for key in gone:
            control.forget(key)
        if self._prune(host) | self._set_apart() or gone:
            self._save()
        can_pause = control.pause_problem() is None
        decisions = policy.decide(state, trees, history, self.settings, now, can_pause=can_pause)
        if self._unread or self._superseded:
            decisions = tuple(each for each in decisions if each.kind in _UNDOING)
        pausing = any(each.kind is DecisionKind.PAUSE for each in decisions)
        if pausing and control.outlives_daemon and not self._guardian():
            self._problem("the watchdog cannot be started, so nothing is paused")
            decisions = policy.decide(state, trees, history, self.settings, now, can_pause=False)
            pausing = False
        stopping = any(each.kind is DecisionKind.STOP for each in decisions)
        if stopping and not self._take_over():
            decisions = tuple(each for each in decisions if each.kind is not DecisionKind.STOP)
        for decision in decisions:
            self._execute(host, decision, now)
        self._settle()
        self._enforce(host, pausing)

    def _execute(self, host: GuardHost, decision: Decision, now: int) -> None:
        root = decision.root
        with self._lock:
            tree = next((each for each in self._trees if each.root == root), None)
            before = self._history.held.get(root, policy.Held())
        done = True
        forced = False
        match decision.kind:
            case DecisionKind.PAUSE:
                done = tree is not None and self._extend(host, tree, pause=True) > 0
            case DecisionKind.DEPRIORITISE:
                done = tree is not None and self._extend(host, tree, lower=True) > 0
            case DecisionKind.RESUME:
                forced = before.paused_at_ns is not None and (
                    now - before.paused_at_ns >= self.settings.max_pause_s * _NS
                )
        with self._lock:
            self._history = policy.apply(self._history, decision, now, done=done, forced=forced)
            if done:
                self._reasons[root] = decision.reason
            self._reasons = {k: v for k, v in self._reasons.items() if k in self._history.held}
        if decision.kind in (DecisionKind.RESUME, DecisionKind.RESTORE, DecisionKind.STOP):
            self._settle()
        if decision.kind is DecisionKind.STOP and tree is not None:
            done = self._terminate(host, tree)
        name = None if tree is None else tree.name
        self._note(
            "decision",
            urgent=True,
            level=_level_name(self.state),
            event=decision.kind,
            pid=root.pid,
            program=name,
            tree_kind=None if tree is None else tree.kind,
            ticket_id=None if tree is None else tree.ticket_id,
            ok=done,
            reason=decision.reason,
        )
        if decision.kind in (DecisionKind.PAUSE, DecisionKind.STOP, DecisionKind.RESUME):
            _logger.warning(
                "guard: %s %s (pid %d): %s",
                decision.kind.value,
                name or "a process",
                root.pid,
                decision.reason,
            )

    def _extend(
        self, host: GuardHost, tree: Tree, *, pause: bool = False, lower: bool = False
    ) -> int:
        """Pauses or lowers the members that are not yet; how many of the tree are now.

        A record of an earlier run that could not be undone yet is taken over, so that what
        it says of the priority before stays the only truth. One that was undone may be
        in effect again until the journal is this run's, so nothing is read before that."""
        if self._released() and not self._take_over():
            return 0
        try:
            boot_id = host.table.boot_id()
        except (ProbeError, OSError) as exc:
            self._problem(f"the processes cannot be read: {exc}")
            return 0
        new, taken, todo, first = self._planned(host, tree, boot_id, pause=pause, lower=lower)
        if todo:
            with self._lock:
                before, unrecovered, apart = dict(self._holds), self._unrecovered, self._apart
                self._holds.update(new)
                self._unrecovered = tuple(each for each in unrecovered if each.key not in taken)
                skip = self._holds.keys() | {each.key for each in self._unrecovered}
                older = {row.key for row, _ in holds.heirs(first, self._rows, skip)}
                self._apart = {
                    key: each
                    for key, each in {**apart, **self._alone(older, boot_id)}.items()
                    if key not in new or not new[key].hold.lowered
                }
            if not self._save():
                with self._lock:
                    self._holds, self._unrecovered, self._apart = before, unrecovered, apart
                return 0
            owned = self._kept()
            try:
                for row, stop_it, lower_it in todo:
                    self._change(host, row.key, stop_it, lower_it, owned)
            except holds.TakenOver:
                self._give_way(host)
                return 0
            failed = {row.key for row, _, lower_it in todo if lower_it} - {
                key for key, done in self._holds.items() if done.hold.lowered
            }
            self._apart.update(self._alone(failed, boot_id))
            self._prune(host)
            self._save()
        now_held = [self._holds.get(row.key) for row in tree.members]
        return sum(
            1
            for each in now_held
            if each is not None and (each.hold.paused if pause else each.hold.lowered)
        )

    def _planned(
        self, host: GuardHost, tree: Tree, boot_id: str, *, pause: bool, lower: bool
    ) -> tuple[
        dict[ProcessKey, _Done],
        set[ProcessKey],
        list[tuple[ProcessRow, bool, bool]],
        set[ProcessKey],
    ]:
        """What :meth:`_extend` is about to change, with the records as they have to be on
        disk before; the records taken over from an earlier run, and what is lowered for the
        first time and did not inherit that, are named too."""
        todo: list[tuple[ProcessRow, bool, bool]] = []
        new: dict[ProcessKey, _Done] = {}
        by_pid = {key.pid: (key, done.hold) for key, done in self._holds.items()}
        heirs = {pid for pid, (_, hold) in by_pid.items() if hold.lowered}
        earlier = {each.key: each for each in self._unrecovered if each.boot_id == boot_id}
        taken: set[ProcessKey] = set()
        for row in tree.members:
            if not row.mine or row.key.pid == self._daemon:
                continue
            found = self._holds.get(row.key)
            hold = found.hold if found else earlier.get(row.key, holds.Hold(row.key, boot_id))
            stop_it = pause and not hold.paused and not row.paused
            lower_it = lower and not hold.lowered
            adopted = found is None and row.key in earlier
            if not stop_it and not lower_it and not adopted:
                continue
            previous = hold.previous
            if lower_it:
                try:
                    own = self._before(host, row, tree, by_pid, heirs)
                except ProcessGone:
                    continue
                except (ControlError, OSError) as exc:
                    self._problem(f"process {row.key.pid} could not be lowered: {exc}")
                    lower_it = False
                    if not stop_it and not adopted:
                        continue
                else:
                    previous = {**own, **previous}
            if adopted:
                taken.add(row.key)
            changed = replace(
                hold,
                paused=hold.paused or stop_it,
                lowered=hold.lowered or lower_it,
                previous=previous,
            )
            new[row.key] = _Done(changed, tree.root)
            by_pid[row.key.pid] = (row.key, changed)
            if adopted and hold.lowered:
                heirs.add(row.key.pid)
            todo.append((row, stop_it, lower_it))
        first = {row.key for row, _, lower_it in todo if lower_it and row.key.pid not in heirs}
        return new, taken, todo, first

    def _before(
        self,
        host: GuardHost,
        row: ProcessRow,
        tree: Tree,
        by_pid: Mapping[int, tuple[ProcessKey, holds.Hold]],
        heirs: set[int],
    ) -> Mapping[str, int]:
        """What to record before ``row`` is lowered. One that a lowered process started
        already has its parent's priority, so what was before that of the parent counts for
        it too; ``heirs`` are those this holds for. The same goes for an orphan in a held
        tree that needs no change."""
        own = host.control.peek(row.key, nice=self.settings.renice)
        if row.key in self._apart:
            return own
        parent = by_pid.get(row.parent)
        source = None
        if parent is not None and row.parent in heirs:
            if parent[0].started <= row.key.started:
                source = parent[1]
        elif not own and row.key != tree.root:
            top = by_pid.get(tree.root.pid)
            orphan = all(row.parent != each.key.pid for each in tree.members)
            if orphan and top is not None and top[0] == tree.root and top[0].pid in heirs:
                source = top[1]
        if source is None:
            return own
        heirs.add(row.key.pid)
        return holds.inherited(source.previous, own)

    def _alone(self, keys: Collection[ProcessKey], boot_id: str) -> dict[ProcessKey, holds.Hold]:
        return {key: holds.Hold(key, boot_id) for key in keys}

    def _never(self, row: ProcessRow) -> bool:
        return (
            row.key.pid == self._daemon
            or self._ancestry.covers(row.key)
            or classify.is_protected(row, self.settings)
        )

    def _lowered(self) -> dict[ProcessKey, holds.Hold]:
        """All that is lowered now or may be, also by an earlier run."""
        found = {each.key: each for each in self._released() if each.lowered}
        found |= {each.key: each for each in self._unrecovered if each.lowered}
        found |= {key: done.hold for key, done in self._holds.items() if done.hold.lowered}
        return found

    def _prune(self, host: GuardHost) -> bool:
        """Keeps of what is left alone only what could be taken for an heir: it is below a
        lowered process, or in the tree of one. Whether anything went.

        While something is lowered, only a new list of the processes can tell that, and a
        list can miss some. Who is missing from it stays, unless it has ended for sure. All
        others stay too while a lowered process is missing, or one above them that lives."""
        if not self._apart:
            return False
        lowered = self._lowered()
        kept: dict[ProcessKey, holds.Hold] = {}
        if lowered:
            if not self._listed:
                return False
            near = {row.key for row, _ in holds.heirs(lowered, self._rows)} | lowered.keys()
            for tree in self._trees:
                if tree.root in lowered:
                    near |= {row.key for row in tree.members}
            listed = {row.key: row for row in self._rows}
            by_pid = {row.key.pid: row for row in self._rows}
            partial = not lowered.keys() <= listed.keys()
            for key, each in self._apart.items():
                row = listed.get(key)
                if row is None:
                    keep = not self._ended_for_sure(host, key)
                else:
                    keep = key in near or partial or self._cut_off(host, row, by_pid)
                if keep:
                    kept[key] = each
        changed, self._apart = kept.keys() != self._apart.keys(), kept
        return changed

    def _cut_off(self, host: GuardHost, row: ProcessRow, by_pid: Mapping[int, ProcessRow]) -> bool:
        """Whether a live process above ``row`` is missing from the list or was not read
        exactly, so that nobody can tell what else is above."""
        seen: set[int] = set()
        while row.parent > 0 and row.parent not in seen:
            seen.add(row.parent)
            parent = by_pid.get(row.parent)
            if parent is None:
                try:
                    started = host.table.started(row.parent)
                except (ProbeError, ControlError, OSError):
                    return True
                return started is not None and started <= row.key.started
            if parent.unsure:
                return True
            if parent.key.started > row.key.started:
                return False
            row = parent
        return False

    def _set_apart(self) -> bool:
        """Records what lowered processes started and nobody may change, for a watchdog that
        knows neither the settings nor the workloads. What is below that needs no record.
        Whether there is anything new."""
        lowered = self._lowered()
        if not lowered:
            return False
        found: dict[ProcessKey, holds.Hold] = {}
        below: set[int] = set()
        skip = self._holds.keys() | self._apart.keys()
        for row, source in holds.heirs(lowered, self._rows, skip):
            if row.parent in below:
                below.add(row.key.pid)
            elif self._never(row):
                below.add(row.key.pid)
                found[row.key] = holds.Hold(row.key, lowered[source].boot_id)
        self._apart.update(found)
        return bool(found)

    def _change(
        self, host: GuardHost, key: ProcessKey, pause: bool, lower: bool, owned: holds.Owned
    ) -> None:
        done = self._holds[key]
        hold = done.hold
        try:
            if lower:
                with owned():
                    found = host.control.lower(key, nice=self.settings.renice)
                hold = replace(hold, previous={**found, **hold.previous})
        except ProcessGone:
            self._drop(host, key)
            return
        except (ControlError, OSError) as exc:
            self._problem(f"process {key.pid} could not be lowered: {exc}")
            try:
                with owned():
                    host.control.restore(key, hold.previous)
                hold = replace(hold, lowered=False, previous={})
            except ProcessGone:
                self._drop(host, key)
                return
            except (ControlError, OSError) as failed:
                self._problem(f"process {key.pid} could not be released: {failed}")
        try:
            if pause:
                with owned():
                    host.control.pause(key)
        except ProcessGone:
            self._drop(host, key)
            return
        except (ControlError, OSError) as exc:
            self._problem(f"process {key.pid} could not be paused: {exc}")
            hold = replace(hold, paused=False)
        with self._lock:
            if hold.paused or hold.lowered:
                self._holds[key] = _Done(hold, done.root)
            else:
                del self._holds[key]

    def _drop(self, host: GuardHost, key: ProcessKey) -> None:
        with self._lock:
            del self._holds[key]
        host.control.forget(key)

    def _take_children(
        self, host: GuardHost, lowered: Mapping[ProcessKey, _Done]
    ) -> dict[ProcessKey, _Done]:
        """Records what ``lowered`` started since: it inherited the priority. What was there
        before, or is never to be changed, is left alone with all below it."""
        if not self._fresh:
            self._fresh = True
            self._look_again(host)
        skip = self._holds.keys() | self._apart.keys()
        skip |= {each.key for each in self._unrecovered}
        skip |= {row.key for row in self._rows if self._never(row)}
        born: dict[ProcessKey, _Done] = {}

        def inherit(row: ProcessRow, done: _Done) -> None:
            previous = holds.shared(done.hold.previous)
            if previous:
                hold = holds.Hold(row.key, done.hold.boot_id, lowered=True, previous=previous)
                born[row.key] = _Done(hold, done.root)

        for tree in self._trees:
            top = lowered.get(tree.root)
            if top is None:
                continue
            members = {row.key.pid for row in tree.members}
            for row in tree.members:
                if row.parent not in members and row.mine and row.key not in skip:
                    inherit(row, top)
        sources = {**lowered, **born}
        for row, source in holds.heirs(sources.keys(), self._rows, skip):
            inherit(row, sources[source])
        if born:
            with self._lock:
                self._holds.update(born)
            self._save()
        return born

    def _settle(self) -> None:
        """Undoes all that the history no longer holds, the last change first, or gives way to
        a daemon that has taken over.

        Nothing that is recorded waits for a list of the processes. What the lowered ones
        started is looked for after that; until then their records stay in the journal."""
        host = self.host
        if host is None:
            return
        try:
            self._release_ended(host)
        except holds.TakenOver:
            self._superseded = True
        if self._superseded:
            self._give_way(host)

    def _release_ended(self, host: GuardHost) -> None:
        held = self._history.held
        lowered = {
            key: done
            for key, done in self._holds.items()
            if done.hold.lowered and not held.get(done.root, policy.Held()).lowered
        }
        after = self._undo(host, self._holds)
        if lowered:
            if any(key not in after or not after[key].hold.lowered for key in lowered):
                self._outdate()
            born = self._take_children(host, lowered)
            after = {**after, **self._undo(host, born)}
            for key, done in {**lowered, **born}.items():
                if key not in after or not after[key].hold.lowered:
                    self._apart[key] = holds.Hold(key, done.hold.boot_id)
        changed = after != self._holds
        with self._lock:
            self._holds = after
        if self._prune(host) or changed:
            self._save()

    def _undo(
        self, host: GuardHost, records: Mapping[ProcessKey, _Done]
    ) -> dict[ProcessKey, _Done]:
        """Releases what the history no longer holds; the records that stay, in their order."""
        left = dict(records)
        owned = self._kept()
        for key, done in reversed(tuple(records.items())):
            wanted = self._history.held.get(done.root, policy.Held())
            resume = done.hold.paused and not wanted.paused
            restore = done.hold.lowered and not wanted.lowered
            if not resume and not restore:
                continue
            hold = done.hold
            try:
                if resume:
                    with owned():
                        host.control.resume(key)
                    hold = replace(hold, paused=False)
                if restore:
                    with owned():
                        host.control.restore(key, hold.previous)
                    hold = replace(hold, lowered=False, previous={})
            except ProcessGone:
                host.control.forget(key)
                hold = replace(hold, paused=False, lowered=False)
            except (ControlError, OSError) as exc:
                self._problem(f"process {key.pid} could not be released: {exc}")
            if hold.paused or hold.lowered:
                left[key] = _Done(hold, done.root)
            else:
                del left[key]
        return left

    def _release_all(self) -> None:
        with self._lock:
            self._history = policy.History()
            self._reasons = {}
        self._settle()

    def _terminate(self, host: GuardHost, tree: Tree) -> bool:
        """Whether any process was told to end. Nothing records that and nobody can undo it, so
        it is done only by the run that has the journal, which each single one proves."""
        ended = False
        if not self._take_over():
            return ended
        owned = self._kept()
        for row in tree.members:
            if not row.mine or row.key.pid == self._daemon:
                continue
            try:
                with owned():
                    host.control.terminate(row.key)
                ended = True
            except holds.TakenOver:
                self._give_way(host)
                break
            except ProcessGone:
                host.control.forget(row.key)
                continue
            except (ControlError, OSError) as exc:
                self._problem(f"process {row.key.pid} could not be ended: {exc}")
        return ended

    def _look_again(self, host: GuardHost) -> bool:
        """Reads the processes anew; what was known stays if they cannot be read."""
        try:
            rows = host.table.read()
        except (ProbeError, ControlError, OSError) as exc:
            self._listed = False
            self._problem(f"the processes cannot be read: {exc}")
            return False
        self._listed = True
        self._trace(host, rows)
        launched = self._read_launches()
        with self._lock:
            self._rows = rows
            self._trees = self._group(rows, launched)
        return True

    def _enforce(self, host: GuardHost, relist: bool) -> None:
        """Children that appeared in a held tree get the same; after a pause the list is read
        again until no new one is found."""
        for round_ in range(_ROUNDS):
            before = len(self._holds)
            for tree in self._trees:
                held = self._history.held.get(tree.root)
                if held is not None and tree.protected is None:
                    if held.lowered:
                        self._extend(host, tree, lower=True)
                    if held.paused:
                        self._extend(host, tree, pause=True)
            if not relist or round_ + 1 == _ROUNDS or (round_ and len(self._holds) == before):
                return
            if not self._look_again(host):
                return

    def _save(self) -> bool:
        """Whether the records are on disk. Never replaces a journal that was not read yet, or
        that another daemon has taken over. One that the run before saved again since is read
        again first, at the next step.

        Taking over ends what the watchdog of an earlier run may release. So that one keeps
        the journal while something is paused and no watchdog of this run is there for it."""
        if self._unread or self._superseded or (self._released() and not self._take_over()):
            return False
        held = (done.hold for done in self._holds.values())
        records = [*self._unrecovered, *self._apart.values(), *held]
        if not self._owns and any(each.paused for each in records) and not self._watched():
            return False
        try:
            self._journal.save(records, self._earlier)
        except holds.TakenOver:
            self._superseded = True
            return False
        except holds.Changed:
            self._unread = True
            return False
        except OSError as exc:
            self._problem(f"the guard's journal cannot be written: {exc.strerror or exc}")
            return False
        self._own()
        return True

    def _watched_for(self) -> str | None:
        """The run before, while the watchdog of this one may still release what it left. One
        that only a damaged lock file names is none: that is left to this run alone."""
        earlier = self._earlier if self._inherits else None
        return earlier if earlier and holds.is_token(earlier) else None

    def _watched(self) -> bool:
        """Whether what is paused is resumed if this process ends now."""
        host = self.host
        return host is None or not host.control.outlives_daemon or self._watchdog.alive()

    def _guardian(self) -> bool:
        if not self._watchdog.ensure():
            return False
        if self._beating is None:
            self._beating = threading.Thread(target=self._beat, daemon=True, name="guard-beat")
            self._beating.start()
        self._watchdog.beat()
        return True

    def _beat(self) -> None:
        """A long interval must not look like a daemon that hangs."""
        while not self._stop_beating.wait(_BEAT_S):
            stepped = self._stepped_at
            if stepped is not None and self._clock() - stepped <= self._gap_ns():
                self._watchdog.beat()

    def _watch_the_watchdog(self) -> None:
        if self.host is None or not self.host.control.outlives_daemon:
            return
        if any(done.hold.paused for done in self._holds.values()) and not self._watchdog.alive():
            self._problem("the watchdog ended, so everything was resumed")
            self._release_all()
            self._guardian()

    def _problem(self, text: str) -> None:
        now = self._clock()
        text = scrub(text)
        with self._lock:
            new = text not in self._current_problems(now)
            self._problems.pop(text, None)
            self._problems[text] = now
            while len(self._problems) > _PROBLEMS:
                del self._problems[next(iter(self._problems))]
        if new:
            _logger.warning("guard: %s", text)
            self._note("problem", urgent=True, reason=text)

    def _current_problems(self, now: int) -> list[str]:
        found = [text for text, at in self._problems.items() if now - at <= _PROBLEM_S * _NS]
        if self._log.problem is not None:
            found.append(self._log.problem)
        return found

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """The short lock; what was noted under it is written once it is free again."""
        try:
            with self._lock:
                yield
        finally:
            self._flush()

    def _queue(self, kind: _Kind, *, urgent: bool, **fields: Any) -> None:
        if fields.get("program") is not None:
            fields["program"] = classify.shown(fields["program"])
        self._pending.append((LogEntry(at=self._wall(), kind=kind, **fields), urgent))

    def _flush(self) -> None:
        with self._writing:
            while self._pending:
                entry, urgent = self._pending.popleft()
                self._log.write(entry, urgent=urgent)

    def _note(self, kind: _Kind, *, urgent: bool, **fields: Any) -> None:
        self._queue(kind, urgent=urgent, **fields)
        self._flush()

    def _sample(self, now: int) -> None:
        state, reading = self.state, self._reading
        every = self.settings.log_every_s * _NS
        calm = state.known and state.level is Level.NORMAL
        if calm and self._sampled_at is not None and now - self._sampled_at < every:
            return
        self._sampled_at = now
        figures: dict[str, Any] = {}
        if reading is not None and state.known:
            figures = {
                "available_bytes": reading.available,
                "total_bytes": reading.total,
                "swap_used_bytes": reading.swap_used,
                "swap_disk_free_bytes": reading.swap_disk_free,
                "compressor_percent": reading.compressor_percent,
                "commit_available_bytes": reading.commit_available,
                "psi_some_percent": reading.psi_some,
                "psi_full_percent": reading.psi_full,
            }
        largest = sorted(self._trees, key=lambda tree: -tree.memory)[:_LOG_TREES]
        self._note(
            "sample",
            urgent=False,
            level=_level_name(state),
            trees=tuple(self._tree_view(tree) for tree in largest),
            **figures,
        )

    def _tree_view(self, tree: Tree) -> TreeView:
        held = self._history.held.get(tree.root, policy.Held())
        return TreeView(
            pid=tree.root.pid,
            name=tree.name,
            kind=tree.kind,
            processes=len(tree.members),
            memory_bytes=tree.memory,
            guarded=tree.guarded,
            lowered=held.lowered,
            paused=held.paused,
            protected=tree.protected,
        )

    def _reading_view(self, reading: HostReading, now: int) -> ReadingView:
        return ReadingView(
            age_s=max(0.0, (now - (self._read_at or now)) / _NS),
            total_bytes=reading.total,
            available_bytes=reading.available,
            swap_used_bytes=reading.swap_used,
            swap_disk_free_bytes=reading.swap_disk_free,
            compressor_percent=reading.compressor_percent,
            commit_limit_bytes=reading.commit_limit,
            commit_available_bytes=reading.commit_available,
            commit_of_process=reading.commit_of_process,
            psi_some_percent=reading.psi_some,
            psi_full_percent=reading.psi_full,
            kernel_level=reading.kernel_level,
            problems=reading.problems,
        )
