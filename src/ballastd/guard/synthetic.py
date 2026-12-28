"""A scripted host with a virtual clock: sampler, process table and control in one.

The memory figures follow from the processes. What does not fit in RAM goes to the
compressor, then to swap; what fits nowhere is counted as :attr:`Point.exhausted`.
A paused process does not grow. Used by the fake and demo drivers, the tests and the replay.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final

from ballastd.guard.model import (
    ControlError,
    GuardHost,
    HostReading,
    ProcessGone,
    ProcessKey,
    ProcessRow,
)

__all__ = ["FIRST_PID", "Call", "Point", "SyntheticGuardHost"]

FIRST_PID: Final = 5_000_000
"""Above every real PID, so that a made-up process is never taken for the daemon."""
_GIB: Final = 2**30
_NS: Final = 1_000_000_000
_TICK_NS: Final = 250_000_000


@dataclass(frozen=True, slots=True)
class Call:
    at_s: float
    action: str
    """``lower``, ``restore``, ``pause``, ``resume`` or ``terminate``."""
    key: ProcessKey


@dataclass(frozen=True, slots=True)
class Point:
    """The host at one moment."""

    at_s: float
    resident: int
    available: int
    compressor: int
    swap_used: int
    exhausted: int


@dataclass(slots=True)
class _Process:
    key: ProcessKey
    parent: int
    name: str
    argv: tuple[str, ...]
    memory: float
    growth: float
    limit: float | None
    mine: bool
    paused: bool = False
    nice: int = 0
    background: int = 0
    ignores_terminate: bool = False


@dataclass(order=True, slots=True)
class _Event:
    at_ns: int
    number: int
    run: Callable[[], None] = field(compare=False)


class SyntheticGuardHost:
    """``total`` of RAM, of which ``base`` belongs to whatever is no process here."""

    outlives_daemon: bool

    def __init__(
        self,
        *,
        total: int = 64 * _GIB,
        base: int = 0,
        compressor_limit: int = 0,
        swap_limit: int = 0,
        swap_disk: int | None = None,
        outlives_daemon: bool = False,
        pause_problem: str | None = None,
        boot_id: str = "synthetic",
    ) -> None:
        self.total = total
        self.base = base
        self.compressor_limit = compressor_limit
        self.swap_limit = swap_limit
        self.swap_disk = swap_disk
        self.outlives_daemon = outlives_daemon
        self.boot = boot_id
        self.calls: list[Call] = []
        self.points: list[Point] = []
        self.fail_host: Exception | None = None
        self.fail_table: Exception | None = None
        self.refused: set[tuple[str, int]] = set()
        """``(action, pid)`` that raise :class:`ControlError`; ``lower_half`` does so after
        the first of the two changes of a lowering."""
        self.closed = False
        self._pause_problem = pause_problem
        self._now = _NS
        self._next_pid = FIRST_PID
        self._processes: dict[int, _Process] = {}
        self._events: list[_Event] = []
        self._numbers = 0

    @property
    def host(self) -> GuardHost:
        return GuardHost(sampler=self, table=self, control=self)

    def clock(self) -> int:
        return self._now

    @property
    def now_s(self) -> float:
        return self._now / _NS - 1

    def at(self, at_s: float, run: Callable[[], None]) -> None:
        """Run ``run`` when the clock reaches ``at_s`` seconds after the start."""
        self._numbers += 1
        self._events.append(_Event(int((at_s + 1) * _NS), self._numbers, run))
        self._events.sort()

    def spawn(
        self,
        name: str,
        *,
        argv: tuple[str, ...] = (),
        parent: ProcessKey | int = 1,
        memory: int = 0,
        growth: float = 0.0,
        limit: int | None = None,
        mine: bool = True,
        ignores_terminate: bool = False,
        at_s: float | None = None,
    ) -> ProcessKey:
        """A process that grows by ``growth`` bytes a second up to ``limit``.

        With ``at_s`` it appears then; its key is known at once."""
        pid = self._next_pid
        self._next_pid += 1
        started = self._now if at_s is None else int((at_s + 1) * _NS)
        key = ProcessKey(pid, started)
        process = _Process(
            key,
            parent.pid if isinstance(parent, ProcessKey) else parent,
            name,
            argv or (name,),
            float(memory),
            growth,
            None if limit is None else float(limit),
            mine,
            ignores_terminate=ignores_terminate,
        )

        def appear() -> None:
            above = self._processes.get(process.parent)
            if above is not None:
                process.nice, process.background = above.nice, above.background
            self._processes[pid] = process

        if at_s is None:
            appear()
        else:
            self.at(at_s, appear)
        return key

    def exit(self, key: ProcessKey, *, at_s: float | None = None) -> None:
        """End one process; its children are handed to PID 1."""

        def end() -> None:
            found = self._processes.get(key.pid)
            if found is None or found.key != key:
                return
            del self._processes[key.pid]
            for process in self._processes.values():
                if process.parent == key.pid:
                    process.parent = 1

        if at_s is None:
            end()
        else:
            self.at(at_s, end)

    def set_growth(self, key: ProcessKey, growth: float) -> None:
        self._find(key).growth = growth

    def set_memory(self, key: ProcessKey, memory: int) -> None:
        self._find(key).memory = float(memory)

    def alive(self, key: ProcessKey) -> bool:
        found = self._processes.get(key.pid)
        return found is not None and found.key == key

    def paused(self) -> frozenset[ProcessKey]:
        return frozenset(each.key for each in self._processes.values() if each.paused)

    def niceness(self, key: ProcessKey) -> int:
        return self._find(key).nice

    def background(self, key: ProcessKey) -> int:
        return self._find(key).background

    def advance(self, seconds: float) -> None:
        """Let time pass: events happen and processes grow."""
        end = self._now + int(seconds * _NS)
        while self._now < end:
            step = min(_TICK_NS, end - self._now)
            if self._events and self._events[0].at_ns <= self._now + step:
                step = max(0, self._events[0].at_ns - self._now)
            self._grow(step / _NS)
            self._now += step
            while self._events and self._events[0].at_ns <= self._now:
                self._events.pop(0).run()
            self.points.append(self.point())

    def _grow(self, seconds: float) -> None:
        for process in self._processes.values():
            if not process.paused and process.growth:
                grown = max(0.0, process.memory + process.growth * seconds)
                if process.limit is not None and process.growth > 0:
                    grown = min(grown, max(process.limit, process.memory))
                process.memory = grown

    def point(self) -> Point:
        resident = int(sum(each.memory for each in self._processes.values()))
        over = max(0, self.base + resident - self.total)
        compressor = min(over, self.compressor_limit)
        swap = min(over - compressor, self.swap_limit)
        return Point(
            self.now_s,
            resident,
            max(0, self.total - self.base - resident),
            compressor,
            swap,
            over - compressor - swap,
        )

    def read_host(self) -> HostReading:
        if self.fail_host is not None:
            raise self.fail_host
        point = self.point()
        return HostReading(
            at_ns=self._now,
            total=self.total,
            available=point.available,
            swap_used=point.swap_used if self.swap_limit else None,
            swap_disk_free=None if self.swap_disk is None else self.swap_disk - point.swap_used,
            compressor_percent=(
                100 * point.compressor / self.compressor_limit if self.compressor_limit else None
            ),
        )

    def boot_id(self) -> str:
        return self.boot

    def read(self, *, first: int | None = None) -> tuple[ProcessRow, ...]:
        if self.fail_table is not None:
            raise self.fail_table
        return tuple(
            ProcessRow(
                key=each.key,
                parent=each.parent,
                name=each.name,
                argv=each.argv,
                memory=int(each.memory),
                mine=each.mine,
                paused=each.paused,
            )
            for each in self._processes.values()
        )

    def started(self, pid: int) -> int | None:
        found = self._processes.get(pid)
        return None if found is None else found.key.started

    def key_of(self, pid: int) -> ProcessKey | None:
        found = self._processes.get(pid)
        return None if found is None else found.key

    def recorded(self, pid: int, start_time_ticks: int, boot_id: str) -> ProcessKey | None:
        return ProcessKey(pid, start_time_ticks) if boot_id == self.boot else None

    def lives(self, key: ProcessKey) -> bool:
        return self.started(key.pid) == key.started

    def pause_problem(self) -> str | None:
        return self._pause_problem

    def _find(self, key: ProcessKey) -> _Process:
        found = self._processes.get(key.pid)
        if found is None or found.key != key:
            raise ProcessGone(f"process {key.pid} is gone")
        return found

    def _act(self, action: str, key: ProcessKey) -> _Process:
        process = self._find(key)
        if (action, key.pid) in self.refused:
            raise ControlError(f"process {key.pid} could not be changed")
        self.calls.append(Call(self.now_s, action, key))
        return process

    def _before(self, process: _Process, nice: bool) -> dict[str, int]:
        previous: dict[str, int] = {}
        if not process.background:
            previous["background"] = 0
        if process.nice < (10 if nice else 5):
            previous["nice"] = process.nice
        return previous

    def peek(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        return self._before(self._find(key), nice)

    def lower(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        process = self._act("lower", key)
        previous = self._before(process, nice)
        process.background = 1
        if ("lower_half", key.pid) in self.refused:
            raise ControlError(f"process {key.pid} could only be changed in part")
        if "nice" in previous:
            process.nice = 10 if nice else 5
        return previous

    def restore(self, key: ProcessKey, previous: Mapping[str, int]) -> None:
        if not previous:
            return
        process = self._act("restore", key)
        process.background = previous.get("background", process.background)
        process.nice = min(process.nice, previous.get("nice", process.nice))

    def forget(self, key: ProcessKey) -> None:
        return None

    def pause(self, key: ProcessKey) -> None:
        self._act("pause", key).paused = True

    def resume(self, key: ProcessKey) -> None:
        self._act("resume", key).paused = False

    def terminate(self, key: ProcessKey) -> None:
        process = self._act("terminate", key)
        if not process.ignores_terminate and not process.paused:
            self.exit(key)

    def close(self) -> None:
        self.closed = True
