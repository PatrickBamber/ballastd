"""Who belongs to the daemon or a declared workload, remembered over partial lists.

A list of the processes can miss some that live, and says of an orphan only who took it in.
So what was once seen below a protected process stays protected while it lives, with all that
it starts. A process whose parent is not in the list is of unknown descent: nobody may touch
it until that same parent was seen, and shown to be nobody's. If the system says that there
is no such parent, that counts only for one that cannot be of a declared workload.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum, auto
from typing import Final

from ballastd.errors import ProbeError
from ballastd.guard import classify
from ballastd.guard.model import ControlError, ProcessKey, ProcessRow, ProcessTable

__all__ = ["Ancestry", "ancestors"]

_NO_PARENT: Final = 1
"""PID 1 takes in orphans, and 0 stands for no parent; neither is expected in the list."""


class _Descent(Enum):
    OURS = auto()
    OTHER = auto()
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class _Claim:
    """The parent that a process of unknown descent named when it was first seen."""

    parent: int
    absent: bool
    """The system knew no such process when it was asked after that, and every declared
    process was in the list, so that it was none of them."""
    protected: bool
    """Its PID was that of a protected process that was not in the list. Then only a list
    that has the parent can tell whose it is."""


def ancestors(by_pid: Mapping[int, ProcessRow], pid: int) -> set[int]:
    found: set[int] = set()
    row = by_pid.get(pid)
    while row is not None and row.parent not in found and row.parent != row.key.pid:
        parent = by_pid.get(row.parent)
        if parent is None or not parent.key.may_precede(row.key):
            break
        found.add(parent.key.pid)
        row = parent
    return found


class _Index:
    """Finds a process also under the less exact start time that one list had of it."""

    def __init__(self, keys: Iterable[ProcessKey]) -> None:
        self._keys: dict[int, list[ProcessKey]] = {}
        for key in keys:
            self._keys.setdefault(key.pid, []).append(key)

    def find(self, key: ProcessKey) -> ProcessKey | None:
        return next((each for each in self._keys.get(key.pid, ()) if each.may_be(key)), None)

    def __contains__(self, key: ProcessKey) -> bool:
        return self.find(key) is not None


class Ancestry:
    """Not safe to call from several threads at once."""

    def __init__(self, daemon: int) -> None:
        self._daemon = daemon
        self.untouchable: frozenset[int] = frozenset()
        """PIDs of the last list that nobody may touch: the daemon, what is above it, its other
        children, any other ballastd, the declared workloads, all that these started, and what
        is of unknown descent."""
        self.spared: frozenset[ProcessKey] = frozenset()
        """All that was untouchable for sure, until it is known to have ended."""
        self._ours: frozenset[ProcessKey] = frozenset()
        """Those of ``spared`` whose children are too. What is above the daemon is not."""
        self._unknown: dict[ProcessKey, _Claim] = {}
        self._others: frozenset[ProcessKey] = frozenset()
        """What was in the last list and is nobody's. Its parent may be missing now."""
        self._declared: frozenset[ProcessKey] = frozenset()
        self._unmatched: frozenset[int] = frozenset()
        self._newest = 0
        """The latest start in the last list. If one that is not later is declared only now,
        what was known to be nobody's may be below it. The same goes for a new unmatched PID."""

    def covers(self, key: ProcessKey) -> bool:
        return key in self.spared or key in self._unknown

    def trace(
        self,
        table: ProcessTable,
        rows: Collection[ProcessRow],
        declared: Collection[ProcessKey],
        ended: Callable[[ProcessKey], bool],
        unmatched: Collection[int] = (),
    ) -> None:
        """Works out :attr:`untouchable` for a new list. ``ended`` tells whether a process that
        is missing from it has ended for sure; only then it is forgotten. ``unmatched`` are
        PIDs of declared workloads whose start time is not known. A listed process with such
        a PID that is not in ``declared`` is of unknown descent, and so is what is below it.
        They count for this list only."""
        self._forget(rows, ended)
        before = self._unmatched | {key.pid for key in self._declared}
        self._unmatched = frozenset(unmatched)
        now = frozenset(declared)
        appeared = self._unmatched - before - {key.pid for key in now}
        if appeared or any(key.started <= self._newest for key in now - self._declared):
            self._others = frozenset()
        self._declared = now
        self._newest = max((row.key.started for row in rows), default=0)
        by_pid = {row.key.pid: row for row in rows}
        found = self._walk(table, by_pid)
        ours = {pid for pid, descent in found.items() if descent is _Descent.OURS}
        above = ancestors(by_pid, self._daemon)
        spared = _Index(self.spared)
        kept = {row.key.pid for row in rows if row.key in spared} | ours | above
        unknown = {pid for pid, descent in found.items() if descent is _Descent.UNKNOWN}
        self.untouchable = frozenset(kept | unknown | {self._daemon})
        self.spared |= {by_pid[pid].key for pid in kept}
        self._ours |= {by_pid[pid].key for pid in ours}
        self._others = frozenset(
            by_pid[pid].key for pid, descent in found.items() if descent is _Descent.OTHER
        )

    def _forget(self, rows: Collection[ProcessRow], ended: Callable[[ProcessKey], bool]) -> None:
        """One that a listed process still names as its parent is kept, whatever ``ended``
        says, unless a later process has its PID."""
        missing = (self.spared | self._unknown.keys()) - {row.key for row in rows}
        gone = {key for key in missing if ended(key)}
        pids = {row.key.pid for row in rows}
        children: dict[int, list[ProcessKey]] = {}
        for row in rows:
            if row.parent not in pids:
                children.setdefault(row.parent, []).append(row.key)
        gone = {
            key
            for key in gone
            if not any(key.may_precede(child) for child in children.get(key.pid, ()))
        }
        self.spared -= gone
        self._ours -= gone
        self._unknown = {key: each for key, each in self._unknown.items() if key not in gone}

    def _walk(self, table: ProcessTable, by_pid: Mapping[int, ProcessRow]) -> dict[int, _Descent]:
        """The descent of every process of the list, parents before their children."""
        children: dict[int, list[ProcessRow]] = {}
        tops: list[ProcessRow] = []
        for row in by_pid.values():
            parent = by_pid.get(row.parent)
            if parent is None or parent is row or not parent.key.may_precede(row.key):
                tops.append(row)
            else:
                children.setdefault(row.parent, []).append(row)
        ours, others = _Index((*self._ours, *self._declared)), _Index(self._others)
        claims = _Index(self._unknown)
        declared = {key.pid for key in self._declared} | self._unmatched
        matched = declared <= by_pid.keys()
        protected = {key.pid for key in self._ours} | declared | {self._daemon}
        found: dict[int, _Descent] = {}

        def settle(row: ProcessRow, above: _Descent | None) -> _Descent:
            known = claims.find(row.key)
            claim = None if known is None else self._unknown.pop(known, None)
            daemon = row.key.pid == self._daemon or classify.is_daemon(row)
            if above is _Descent.OURS or daemon or row.key in ours:
                return _Descent.OURS
            if row.key.pid in self._unmatched:
                self._unknown[row.key] = claim or _Claim(row.parent, False, False)
                return _Descent.UNKNOWN
            if row.key in others:
                return _Descent.OTHER
            if claim is None or claim.parent == row.parent:
                if above is _Descent.OTHER or (above is None and row.parent <= _NO_PARENT):
                    return _Descent.OTHER
                listed = row.parent in by_pid
                before = claim is not None and claim.protected
                shielded = before or (not listed and row.parent in protected)
                absent = matched and not listed and not shielded and _absent(table, row.parent)
                if claim is not None and claim.absent and absent:
                    return _Descent.OTHER
                claim = _Claim(row.parent, absent, shielded)
            self._unknown[row.key] = claim
            return _Descent.UNKNOWN

        queue: list[tuple[ProcessRow, _Descent | None]] = [(row, None) for row in tops]
        while queue:
            row, above = queue.pop()
            descent = found[row.key.pid] = settle(row, above)
            queue.extend((child, descent) for child in children.get(row.key.pid, ()))
        for pid, row in by_pid.items():
            if pid not in found:
                found[pid] = settle(row, _Descent.UNKNOWN)
        return found


def _absent(table: ProcessTable, pid: int) -> bool:
    """Whether the system knows no such process. If one is absent, still named as the parent
    in the next list and absent again, it is one that this user may not see, not one that the
    list missed."""
    try:
        return table.started(pid) is None
    except (ProbeError, ControlError, OSError):
        return False
