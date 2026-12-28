"""What the guard promises about time, crashes, rivals and identity, checked from the outside.

The host is made up and records what is done to it. What is allowed is worked out here from the
readings, the clock and the files, never from the guard's own state.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import signal
import tempfile
import threading
from collections.abc import Callable, Collection, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from ballastd.errors import ProbeError
from ballastd.guard import control, holds, watchdog
from ballastd.guard.engine import GuardEngine
from ballastd.guard.log import FILE_NAME as LOG_NAME
from ballastd.guard.model import ControlError, Effect, HostReading, ProcessKey, ProcessRow
from ballastd.guard.processes import linux_alive, linux_status
from ballastd.guard.settings import FILE_NAME as SETTINGS_NAME
from ballastd.guard.settings import GuardSettings
from ballastd.guard.synthetic import SyntheticGuardHost
from tests.asgi import AsgiClient
from tests.test_guard_api import daemon
from tests.test_guard_engine import Dog
from tests.test_guard_platform import FakeLinuxCalls, linux_process
from tests.test_optimise import MUTATE, READ

GIB = 2**30
NS = 1_000_000_000
STALE_S = 15.0
"""How long the level is still known without a reading, as the reference says."""
NEEDED = {"lower": Effect.DEPRIORITISE, "pause": Effect.PAUSE, "terminate": Effect.STOP}
NUMBERS = st.integers(min_value=0, max_value=59)
CALM_BASE, WARNING_BASE, CRITICAL_BASE = 0, 46, 54
"""GiB in use next to the trees of a script, which take 6 GiB or more."""


@pytest.fixture(autouse=True)
def _no_disk_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "fsync", lambda _: None)


def _config(**changes: object) -> GuardSettings:
    return GuardSettings.model_validate({"interval_s": 2.0, "action_gap_s": 0.0, **changes})


class Pressure:
    """Since when the host has been short of memory, from its readings alone."""

    def __init__(self, below: float, clear_s: float) -> None:
        self.below, self.clear_ns = below, clear_s * NS
        self.since: int | None = None
        self._better: int | None = None
        self._read_at: int | None = None

    def read(self, now: int, percent: float | None) -> None:
        if percent is None:
            self._better = None
            if self._read_at is None or now - self._read_at > STALE_S * NS:
                self.since = None
            return
        if self._read_at is not None and now - self._read_at > STALE_S * NS:
            self.since = self._better = None
        self._read_at = now
        if percent < self.below:
            self.since = now if self.since is None else self.since
            self._better = None
        elif self.since is not None and percent < 1.2 * self.below:
            self._better = None
        elif self.since is not None:
            self._better = now if self._better is None else self._better
            if now - self._better >= self.clear_ns:
                self.since = None


@dataclass
class Group:
    """A process and what it started."""

    kind: str
    root: ProcessKey
    workers: list[ProcessKey] = field(default_factory=list)

    @property
    def keys(self) -> list[ProcessKey]:
        return [self.root, *self.workers]


class Watched(SyntheticGuardHost):
    """A host that judges each change of a process when it is made."""

    FREE = ("pytest", "make", "guarded")
    UNTOUCHABLE = ("foreign", "system", "protected", "declared", "own")

    def __init__(self, path: Path, config: GuardSettings) -> None:
        super().__init__(total=64 * GIB, base=WARNING_BASE * GIB, outlives_daemon=True)
        self.config = config
        self.groups: list[Group] = []
        self.kinds: dict[ProcessKey, str] = {}
        """What each process was started as, also after it has ended."""
        self.since_paused: dict[ProcessKey, int] = {}
        self.warning = Pressure(config.warning_available_percent, config.clear_s)
        self.critical = Pressure(config.critical_available_percent, config.clear_s)
        self.daemon = self.spawn("python")
        self.engine = GuardEngine(
            self.host,
            config,
            path,
            clock=self.clock,
            watchdog=Dog(),
            daemon_pid=self.daemon.pid,
            workload_pids=lambda: tuple(
                key for each in self.of("declared") for key in each.keys if self.alive(key)
            ),
            launches=lambda: {each.root: "grd-" + "1" * 16 for each in self.of("guarded")},
        )

    def of(self, *kinds: str) -> list[Group]:
        return [each for each in self.groups if each.kind in kinds]

    def is_free(self, group: Group) -> bool:
        """Whether it may be acted on: a tree also once the system program in it has ended."""
        return group.kind in self.FREE or (
            group.kind == "system"
            and not any(self.alive(key) and key not in self.kinds for key in group.keys)
        )

    def start(self, kind: str, memory: int) -> Group:
        name = {"make": "make", "protected": "cargo", "guarded": "python"}.get(kind, "pytest")
        parent = self.daemon if kind == "own" else 1
        root = self.spawn(name, parent=parent, memory=memory, mine=kind != "foreign")
        group = Group(kind, root)
        self.groups.append(group)
        self.kinds[root] = kind
        self.work(group, memory)
        if kind == "system":
            group.workers.append(self.spawn("dockerd", parent=root))
        return group

    def work(self, group: Group, memory: int) -> None:
        if self.alive(group.root):
            mine = group.kind != "foreign"
            worker = self.spawn("python", parent=group.root, memory=memory, mine=mine)
            group.workers.append(worker)
            self.kinds[worker] = group.kind

    def end(self, group: Group) -> None:
        for key in group.keys:
            self.exit(key)
        self.groups.remove(group)

    def read_host(self) -> HostReading:
        found = super().read_host()
        percent = 100 * found.available / found.total
        self.warning.read(self.clock(), percent)
        self.critical.read(self.clock(), percent)
        return found

    def _act(self, action: str, key: ProcessKey) -> Any:
        if action in NEEDED and self.alive(key):
            self._judge(action, key)
        found = super()._act(action, key)
        if action == "pause":
            self.since_paused[key] = self.clock()
        elif action == "resume":
            self.since_paused.pop(key, None)
        return found

    def _judge(self, action: str, key: ProcessKey) -> None:
        config, now = self.config, self.clock()
        group = next((each for each in self.groups if key in each.keys), None)
        assert group is not None, f"{action} of a process that is no heavy work"
        assert self.is_free(group), f"{action} of a {group.kind} process"
        guarded = group.kind == "guarded"
        limit = config.guarded_action if guarded else config.unmanaged_action
        assert limit.allows(NEEDED[action]), f"{action}, but only {limit} is allowed"
        if action == "terminate":
            assert self.critical.since is not None, "ended without critical pressure"
            assert now - self.critical.since >= config.stop_after_s * NS, "ended too early"
        elif not any(self.alive(each) and self._held(each, action) for each in group.keys):
            assert self.warning.since is not None, f"{action} without pressure"

    def _held(self, key: ProcessKey, action: str) -> bool:
        """Whether a member already is what a new one of its tree has to become too."""
        return key in self.paused() if action == "pause" else bool(self.background(key))

    def check(self) -> None:
        """What holds after each step. If the last tree that ran was told to end just now, the
        next step resumes another one."""
        paused = self.paused()
        longest = self.config.max_pause_s * NS
        for key in paused:
            assert self.clock() - self.since_paused[key] < longest, "paused for too long"
        if any(call.action == "terminate" and call.at_s == self.now_s for call in self.calls):
            return
        free = [
            each for each in self.groups if self.is_free(each) and any(map(self.alive, each.keys))
        ]
        assert not free or any(not paused & set(each.keys) for each in free), "nothing runs"


def _watched_op(world: Watched, op: str, number: int, other: int) -> None:
    groups = world.groups
    group = groups[number % len(groups)] if groups else None
    match op:
        case "start":
            kinds = (*Watched.FREE, *Watched.FREE, *Watched.UNTOUCHABLE)
            world.start(kinds[number % len(kinds)], (1 + other % 3) * GIB)
        case "work" if group is not None:
            world.work(group, GIB)
        case "end" if group is not None:
            world.end(group)
        case "end_worker" if group is not None and group.workers:
            world.exit(group.workers[other % len(group.workers)])
        case "end_root" if group is not None:
            world.exit(group.root)
        case "calm":
            world.base = CALM_BASE
        case "warning":
            world.base = WARNING_BASE * GIB
        case "critical":
            world.base = CRITICAL_BASE * GIB
        case "blind":
            world.fail_host = None if world.fail_host else ProbeError("no figures")
        case "no_list":
            world.fail_table = None if world.fail_table else ProbeError("no list")
        case "setting":
            changes: tuple[dict[str, object], ...] = (
                {"unmanaged_action": tuple(Effect)[other % 4]},
                {"guarded_action": tuple(Effect)[other % 4]},
                {"max_pause_s": 4.0 + other % 20},
                {"stop_after_s": float(other % 25)},
                {"action_gap_s": float(other % 7)},
                {"enabled": other % 3 != 0},
            )
            world.config = world.config.model_copy(update=changes[number % len(changes)])
            world.engine.configure(world.config)


WATCHED_OPS = (
    *("look",) * 6,
    *("start",) * 3,
    *("critical",) * 2,
    "warning",
    "calm",
    "work",
    "end",
    "end_worker",
    "end_root",
    "blind",
    "blind",
    "no_list",
    "setting",
)


def _play(world: Watched, script: list[tuple[str, int, int]]) -> None:
    for op, number, other in script:
        _watched_op(world, op, number, other)
        for _ in range(1 + other % 3):
            world.advance(2)
            if world.fail_host is not None or world.fail_table is not None:
                world.warning.read(world.clock(), None)
                world.critical.read(world.clock(), None)
            world.engine.step()
            world.check()
    world.engine.close()
    assert not world.paused()


@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    unmanaged=st.sampled_from(list(Effect)),
    guarded=st.sampled_from(list(Effect)),
    max_pause_s=st.sampled_from((3.0, 7.0, 20.0)),
    stop_after_s=st.sampled_from((0.0, 6.0, 20.0)),
    clear_s=st.sampled_from((0.0, 4.0)),
    first=st.lists(NUMBERS, min_size=2, max_size=6),
    script=st.lists(st.tuples(st.sampled_from(WATCHED_OPS), NUMBERS, NUMBERS), max_size=40),
)
def test_every_change_is_allowed_timely_and_leaves_something_running(
    *,
    unmanaged: Effect,
    guarded: Effect,
    max_pause_s: float,
    stop_after_s: float,
    clear_s: float,
    first: list[int],
    script: list[tuple[str, int, int]],
) -> None:
    config = _config(
        unmanaged_action=unmanaged,
        guarded_action=guarded,
        max_pause_s=max_pause_s,
        stop_after_s=stop_after_s,
        clear_s=clear_s,
        protected_names=("cargo",),
        act_on=("test_runner", "compiler"),
    )
    with tempfile.TemporaryDirectory() as directory:
        world = Watched(Path(directory), config)
        _play(world, [("start", number, number) for number in first] + script)
        for action in sorted({call.action for call in world.calls}):
            event(action)


@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    script=st.lists(
        st.tuples(
            st.sampled_from([each for each in WATCHED_OPS if each != "setting"]), NUMBERS, NUMBERS
        ),
        max_size=30,
    )
)
def test_by_default_undeclared_work_is_only_ever_lowered(
    script: list[tuple[str, int, int]],
) -> None:
    config = GuardSettings(protected_names=("cargo",))
    with tempfile.TemporaryDirectory() as directory:
        world = Watched(Path(directory), config)
        _play(world, [("start", 0, 0), ("start", 1, 1), ("critical", 0, 2), *script])
        undeclared = {call.action for call in world.calls if world.kinds[call.key] != "guarded"}
        assert "lower" in undeclared
        assert undeclared <= {"lower", "restore"}, undeclared


def test_a_tree_is_not_ended_for_a_time_in_which_the_level_was_unknown(tmp_path: Path) -> None:
    config = _config(unmanaged_action="stop", stop_after_s=20.0)
    world = Watched(tmp_path, config)
    root = world.start("pytest", GIB).root
    world.base = 60 * GIB

    def look(times: int) -> None:
        for _ in range(times):
            world.advance(2)
            world.engine.step()

    look(1)
    assert world.engine.status().level == "critical"
    world.fail_host = ProbeError("no figures")
    look(12)
    assert world.engine.status().level == "unknown"
    world.fail_host = None
    look(1)
    assert world.engine.status().level == "critical"
    assert world.alive(root)
    look(9)
    assert world.alive(root)
    look(1)
    assert not world.alive(root)
    world.engine.close()


def test_a_tree_is_not_ended_for_a_gap_that_no_failed_reading_marked(tmp_path: Path) -> None:
    """The last failed reading is 14 s after the last good one, the next good one 16 s after."""
    world = Watched(tmp_path, _config(unmanaged_action="stop", stop_after_s=20.0))
    root = world.start("pytest", GIB).root
    world.base = 60 * GIB

    def look(times: int) -> None:
        for _ in range(times):
            world.advance(2)
            world.engine.step()

    look(1)
    world.fail_host = ProbeError("no figures")
    look(7)
    assert world.engine.status().level == "critical"
    world.fail_host = None
    look(10)
    assert world.engine.status().level == "critical"
    assert world.alive(root)
    look(1)
    assert not world.alive(root)
    world.engine.close()


def test_a_pause_ends_in_time_also_while_the_processes_cannot_be_listed(tmp_path: Path) -> None:
    world = Watched(tmp_path, _config(unmanaged_action="pause", max_pause_s=6.0))
    world.start("pytest", 4 * GIB)
    world.advance(1)
    new = world.start("pytest", 4 * GIB)
    world.advance(2)
    world.engine.step()
    assert world.paused() == set(new.keys)
    world.fail_table = ProbeError("no list")
    for _ in range(2):
        world.advance(2)
        world.engine.step()
        assert world.paused() == set(new.keys)
    world.advance(2)
    world.engine.step()
    assert world.engine.status().level != "unknown"
    assert not world.paused()
    world.engine.close()


def test_what_a_protected_program_left_behind_is_still_protected(tmp_path: Path) -> None:
    world = Watched(tmp_path, _config(unmanaged_action="stop", protected_names=("cargo",)))
    left = world.start("protected", 4 * GIB)
    other = world.start("pytest", 4 * GIB)
    world.advance(2)
    world.engine.step()
    world.exit(left.root)
    world.base = CRITICAL_BASE * GIB
    for _ in range(15):
        world.advance(2)
        world.engine.step()
    assert not world.alive(other.root)
    assert world.alive(left.workers[0])
    assert not [call for call in world.calls if call.key in left.keys]
    world.engine.close()


@pytest.mark.parametrize(
    "owner", [b"\x80", b"\0" * 32, b"\xff" * 70], ids=["one byte", "zeros", "too long"]
)
def test_a_damaged_lock_file_leaves_nothing_paused(tmp_path: Path, owner: bytes) -> None:
    host = SyntheticGuardHost(outlives_daemon=True)
    key = host.spawn("sleep")
    host.pause(key)
    held = holds.Hold(key, host.boot_id(), paused=True)
    holds.Journal(tmp_path / holds.FILE_NAME).save([held])
    _private(tmp_path / holds.LOCK_NAME, owner)
    engine = GuardEngine(host.host, _config(), tmp_path, clock=host.clock, watchdog=Dog())
    engine.recover()
    assert not host.paused()
    engine.close()


class Crash(BaseException):
    """The daemon is gone at this very moment."""


class Leash(Dog):
    """The watchdog process of one run: what it was told, for the moment that run is lost."""

    def __init__(self) -> None:
        super().__init__()
        self.engine: GuardEngine | None = None
        self.earlier: str | None = None

    def _told(self) -> str | None:
        engine = self.engine
        assert engine is not None
        return (engine._earlier if engine._inherits else None) or None

    def ensure(self) -> bool:
        fresh = not self.running
        if super().ensure() and fresh:
            self.earlier = self._told()
        return self.running

    def beat(self) -> None:
        super().beat()
        if self.running and self._told() is None:
            self.earlier = None


@dataclass(eq=False)
class Run:
    """One daemon and its watchdog, in the order in which they were started."""

    number: int
    engine: GuardEngine
    dog: Leash

    @property
    def owner(self) -> str:
        return self.engine._journal.owner


class Arena(SyntheticGuardHost):
    """Several daemons, one after another or at once, on one host and one state directory."""

    def __init__(self, path: Path) -> None:
        super().__init__(total=64 * GIB, base=CRITICAL_BASE * GIB, outlives_daemon=True)
        self.path = path
        self.config = _config(unmanaged_action="pause", clear_s=0.0)
        self.runs: list[Run] = []
        self.alive_runs: list[Run] = []
        self.lost: list[Run] = []
        """Those that crashed and whose watchdog has not acted yet."""
        self.gave_up = False
        """Whether a watchdog ended while something could not be resumed."""
        self.acting: list[Run] = []
        self.owners: list[str] = []
        self.crash_in: int | None = None
        self.turns: Turns | None = None
        self.groups: list[Group] = []

    def start(self) -> None:
        dog = Leash()
        engine = GuardEngine(
            self.host, self.config, self.path, clock=self.clock, watchdog=dog, daemon_pid=2
        )
        dog.engine = engine
        run = Run(len(self.runs), engine, dog)
        self.runs.append(run)
        self.alive_runs.append(run)
        self.during(run, engine.recover)

    def during(self, run: Run, call: Callable[[], object]) -> None:
        def act() -> None:
            try:
                call()
            except Crash:
                self.lose(run)
            self.note_owner()

        if self.turns is None:
            self.acting.append(run)
            act()
            self.acting.pop()
        else:
            self.turns.begin(run, act)

    def step(self, run: Run) -> None:
        self.during(run, run.engine.step)

    def finish(self, run: Run) -> None:
        self.alive_runs.remove(run)
        self.during(run, run.engine.close)

    def lose(self, run: Run) -> None:
        """The system closes its files; its watchdog, if one runs, will notice."""
        run.engine._log.close()
        if run in self.alive_runs:
            self.alive_runs.remove(run)
        if run.dog.running:
            self.lost.append(run)

    def bark(self, run: Run) -> None:
        """The watchdog of a lost run does what it is for."""
        self.lost.remove(run)
        self.gave_up = self.gave_up or bool(self.refused)
        path, stream = self.path / holds.FILE_NAME, io.BytesIO(b"")
        earlier = run.dog.earlier
        self.during(
            run, lambda: watchdog.watch(path, self.host, stream, run.owner, earlier=earlier)
        )

    def stick(self, stuck: bool) -> None:
        """Whether nothing can be resumed for now."""
        pids = {key.pid for each in self.groups for key in each.keys}
        self.refused = {("resume", pid) for pid in pids} if stuck else set()

    def owner(self) -> Run | None:
        """Read without the first byte, which nobody else can read on Windows while a run has the
        lock."""
        lock = self.path / holds.LOCK_NAME
        if not lock.exists():
            return None
        with lock.open("rb", buffering=0) as file:
            file.seek(1)
            name = file.read().decode("ascii")
        return next((run for run in self.runs if run.owner[1:] == name), None)

    def note_owner(self) -> None:
        found = self.owner()
        if found is not None and self.owners[-1:] != [found.owner]:
            assert found.owner not in self.owners, "a run took the journal back"
            self.owners.append(found.owner)

    def moment(self) -> None:
        """Between two things that a daemon does: it may crash, or another may act."""
        if self.turns is not None:
            self.turns.wait()
        if self.crash_in is not None:
            self.crash_in -= 1
            if self.crash_in < 0:
                self.crash_in = None
                raise Crash

    def _act(self, action: str, key: ProcessKey) -> Any:
        run, owner = self.acting[-1], self.owner()
        self.note_owner()
        if self.alive(key):
            self._judge(action, key, run, owner)
        found = super()._act(action, key)
        if action in NEEDED and self.crash_in is not None:
            self.crash_in -= 1
            if self.crash_in < 0:
                self._apply_and_crash(action, found)
        return found

    def _apply_and_crash(self, action: str, process: Any) -> None:
        """The daemon ends right after the change, before it can note that it was made."""
        self.crash_in = None
        if action == "pause":
            process.paused = True
        else:
            process.background, process.nice = 1, max(process.nice, 5)
        raise Crash

    def _judge(self, action: str, key: ProcessKey, run: Run, owner: Run | None) -> None:
        listed = {
            each.key: each for each in holds.Journal(self.path / holds.FILE_NAME).read() or ()
        }
        if action in NEEDED:
            assert owner is run, f"{action} by a run that does not have the journal"
            assert key in listed, f"{action} of a process that is not recorded"
            hold = listed[key]
            assert hold.paused if action == "pause" else hold.lowered, f"{action} not recorded"
        elif owner is not None and owner.number > run.number and key in listed:
            hold = listed[key]
            theirs = hold.paused if action == "resume" else hold.lowered
            assert not theirs, f"{action} of what a later run holds"

    def spawn_group(self, memory: int) -> None:
        root = self.spawn("pytest", memory=memory)
        self.groups.append(Group("pytest", root, [self.spawn("python", parent=root)]))

    def resting(self) -> None:
        assert not self.paused(), "something stayed paused"
        low = [
            key
            for each in self.groups
            for key in each.keys
            if self.alive(key) and (self.background(key) or self.niceness(key))
        ]
        assert not low, "something stayed lowered"


MOST_AT_ONCE = 8


class Turns:
    """Lets several daemons and watchdogs act at once, one at a time and in a given order.

    Each has a thread, which stops wherever :meth:`Arena.moment` is and goes on only when it is
    told to. So whatever one does may come between any two things that another one does."""

    def __init__(self, arena: Arena) -> None:
        self.arena = arena
        self.waiting: dict[Run, threading.Event] = {}
        self._crashing: set[Run] = set()
        self._current: Run | None = None
        self._back = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=MOST_AT_ONCE)
        self._acts: dict[Run, Future[None]] = {}

    def begin(self, run: Run, act: Callable[[], None]) -> None:
        assert run not in self.waiting
        self._current = run
        self.arena.acting.append(run)
        self._acts[run] = self._pool.submit(act)
        self._acts[run].add_done_callback(lambda _: self._back.set())
        self._until_it_stops()

    def wait(self) -> None:
        """Called in the thread of the one that acts."""
        run = self._current
        assert run is not None
        going = threading.Event()
        self.waiting[run] = going
        self._back.set()
        assert going.wait(20), "nobody let this one go on"
        if run in self._crashing:
            self._crashing.discard(run)
            raise Crash

    def go(self, run: Run, *, crash: bool = False) -> None:
        going = self.waiting.pop(run)
        if crash:
            self._crashing.add(run)
        self._current = run
        self.arena.acting.append(run)
        going.set()
        self._until_it_stops()

    def _until_it_stops(self) -> None:
        assert self._back.wait(20), "this one never stopped"
        self._back.clear()
        run = self.arena.acting.pop()
        if self._acts[run].done():
            self._acts.pop(run).result()

    def finish(self) -> None:
        while self.waiting:
            self.go(next(iter(self.waiting)))

    def abandon(self) -> None:
        """After a failure: ends the threads that still wait."""
        while self.waiting:
            with suppress(Exception):
                self.go(next(iter(self.waiting)), crash=True)
        self._pool.shutdown()


@contextmanager
def _moments(arena: Arena) -> Iterator[None]:
    """Lets the arena act whenever a daemon is about to take the lock of the journal, and right
    after it saved."""
    kept, claim, save = holds.Journal.kept, holds.Journal.claim, holds.Journal.save
    owned = holds.Journal.owned

    def new_owned(
        journal: holds.Journal, owner: str, wait_s: float, earlier: str | None = None
    ) -> AbstractContextManager[None]:
        arena.moment()
        return owned(journal, owner, wait_s, earlier)

    def new_kept(
        journal: holds.Journal, earlier: str | None, wait_s: float
    ) -> AbstractContextManager[None]:
        arena.moment()
        return kept(journal, earlier, wait_s)

    def new_claim(
        journal: holds.Journal,
        earlier: str | None = None,
        last: Callable[[], bool] | None = None,
    ) -> bool:
        arena.moment()
        return claim(journal, earlier, last)

    def new_save(
        journal: holds.Journal, records: Collection[holds.Hold], earlier: str | None = None
    ) -> None:
        arena.moment()
        save(journal, records, earlier)
        arena.note_owner()
        arena.moment()

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(watchdog, "_RETRY_S", 0.0)
        patched.setattr(holds.Journal, "owned", new_owned)
        patched.setattr(holds.Journal, "kept", new_kept)
        patched.setattr(holds.Journal, "claim", new_claim)
        patched.setattr(holds.Journal, "save", new_save)
        yield


@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    trees=st.integers(min_value=2, max_value=4),
    crashes=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=30) | st.integers(min_value=0, max_value=8),
            st.booleans(),
            st.booleans(),
        ),
        min_size=1,
        max_size=5,
    ),
    order=st.randoms(use_true_random=False),
)
def test_a_crash_at_any_moment_leaves_nothing_held(
    trees: int, crashes: list[tuple[int, bool, bool]], order: Any
) -> None:
    """Of any number of runs, each lost at any moment: the watchdogs end every pause without a
    new daemon, before the next one starts or after that, and the next daemon puts all
    priorities back.

    If nothing can be resumed for a while, a watchdog may give up. Then that of a later run
    does it, or the next daemon."""
    with tempfile.TemporaryDirectory() as directory:
        arena = Arena(Path(directory))
        with _moments(arena):
            for number in range(trees):
                arena.spawn_group((2 + number) * GIB)
                arena.advance(1)
            for crash_in, first, stuck in crashes:
                arena.stick(stuck)
                while first and arena.lost:
                    arena.bark(arena.lost[0])
                arena.crash_in = crash_in
                arena.start()
                for _ in range(6):
                    if not arena.alive_runs:
                        break
                    arena.advance(2)
                    arena.step(arena.alive_runs[0])
                event("crashed in a change" if not arena.alive_runs else "crashed at rest")
                if arena.alive_runs:
                    arena.lose(arena.alive_runs[0])
                arena.crash_in = None
            arena.stick(stuck=False)
            last_is_watched = arena.runs[-1] in arena.lost
            while arena.lost:
                arena.bark(order.choice(arena.lost))
            if last_is_watched or not arena.gave_up:
                assert not arena.paused(), "the watchdogs left something paused"
            else:
                event("left to the next daemon")
            arena.start()
            arena.finish(arena.alive_runs[0])
        arena.resting()


RIVAL_OPS = (
    *("go",) * 12,
    *("step",) * 6,
    *("start",) * 3,
    *("crash",) * 2,
    "close",
    "lose",
    "bark",
    "bark",
    "spawn",
    "end",
    "calm",
    "critical",
    "stick",
)


def _rival_op(arena: Arena, turns: Turns, op: str, number: int) -> None:
    waiting = list(turns.waiting)
    idle = [each for each in arena.alive_runs if each not in waiting]
    run = idle[number % len(idle)] if idle else None
    lost = [each for each in arena.lost if each not in waiting]
    match "go" if len(waiting) == MOST_AT_ONCE else op:
        case "go" | "crash" if waiting:
            turns.go(waiting[number % len(waiting)], crash=op == "crash")
        case "start" if len(arena.alive_runs) < 3:
            arena.start()
        case "step" if run is not None:
            arena.step(run)
        case "close" if run is not None:
            arena.finish(run)
        case "lose" if run is not None:
            arena.lose(run)
        case "bark" if lost:
            arena.bark(lost[number % len(lost)])
        case "spawn" if len(arena.groups) < 5:
            arena.spawn_group((1 + number % 3) * GIB)
        case "end" if len(arena.groups) > 2:
            for key in arena.groups.pop(number % len(arena.groups)).keys:
                arena.exit(key)
        case "calm":
            arena.base = CALM_BASE
        case "critical":
            arena.base = CRITICAL_BASE * GIB
        case "stick":
            arena.stick(number % 3 == 0)


@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    script=st.lists(st.tuples(st.sampled_from(RIVAL_OPS), NUMBERS), min_size=10, max_size=80),
)
def test_rivals_never_undo_what_a_later_one_holds(script: list[tuple[str, int]]) -> None:
    """Daemons and watchdogs that act at once, each also in the middle of what others do."""
    with tempfile.TemporaryDirectory() as directory:
        arena = Arena(Path(directory))
        with _moments(arena):
            for number in range(3):
                arena.spawn_group((2 + number) * GIB)
                arena.advance(1)
            turns = arena.turns = Turns(arena)
            try:
                most = 0
                for op, number in (("start", 0), ("step", 0), *script):
                    _rival_op(arena, turns, op, number)
                    arena.advance(0.5)
                    most = max(most, len(turns.waiting))
                event(f"up to {most} at once")
                event(f"{min(len(arena.owners), 4)} owners")
                arena.stick(stuck=False)
                turns.finish()
            finally:
                turns.abandon()
            arena.turns = None
            for run in tuple(arena.alive_runs):
                (arena.finish if run.number % 2 else arena.lose)(run)
            while arena.lost:
                arena.bark(arena.lost[0])
            if not arena.gave_up:
                assert not arena.paused(), "something stayed paused without any daemon"
            arena.start()
            arena.finish(arena.alive_runs[0])
        arena.resting()


class Reusing(FakeLinuxCalls):
    """A kernel that may give the PID to a later process between any two calls.

    A pidfd stays with the process it was opened for."""

    PID = 10

    def __init__(self, root: Path, moments: Mapping[int, str]) -> None:
        super().__init__()
        self.root = root
        self.moments = dict(moments)
        self.passed = 0
        self.started: int | None = 500
        self.handles: dict[int, int] = {}
        self.reached: list[tuple[int, int]] = []
        """Start time of the process that a signal reached, and the signal."""
        linux_process(root, self.PID, started=500)

    def tick(self) -> None:
        what = self.moments.get(self.passed)
        self.passed += 1
        if what is None:
            return
        shutil.rmtree(self.root / str(self.PID), ignore_errors=True)
        if what == "ended":
            self.started = None
            return
        self.started = 501 + self.passed
        uid = 0 if what == "reused by another user" else 1000
        linux_process(self.root, self.PID, started=self.started, uid=uid)

    def pidfd_open(self, pid: int) -> int:
        self.tick()
        if self.started is None:
            raise ProcessLookupError(3, "no such process")
        handle = super().pidfd_open(pid)
        self.handles[handle] = self.started
        self.tick()
        return handle

    def pidfd_send_signal(self, pidfd: int, number: int) -> None:
        self.tick()
        if self.handles[pidfd] != self.started:
            raise ProcessLookupError(3, "no such process")
        self.reached.append((self.handles[pidfd], number))


SIGNALS = {
    "pause": getattr(signal, "SIGSTOP", 19),
    "resume": getattr(signal, "SIGCONT", 18),
    "terminate": signal.SIGTERM,
}


@settings(deadline=None)
@given(
    action=st.sampled_from(sorted(SIGNALS)),
    asked=st.sampled_from((499, 500, 501)),
    moments=st.dictionaries(
        st.integers(min_value=0, max_value=6),
        st.sampled_from(("ended", "reused", "reused by another user")),
        max_size=3,
    ),
)
def test_a_signal_reaches_the_process_that_was_meant_or_none(
    action: str, asked: int, moments: dict[int, str]
) -> None:
    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patched:
        root = Path(directory)
        calls = Reusing(root, moments)

        def looked(where: Path, pid: int) -> Any:
            calls.tick()
            return linux_alive(where, pid)

        def owned(where: Path, pid: int) -> Any:
            calls.tick()
            return linux_status(where, pid)

        patched.setattr(control, "linux_alive", looked)
        patched.setattr(control, "linux_status", owned)
        guard = control.LinuxControl(root, calls=calls)
        refused = False
        try:
            getattr(guard, action)(ProcessKey(Reusing.PID, asked))
        except ControlError:
            refused = True
        event("refused" if refused else "sent")
        assert calls.reached == ([] if refused else [(asked, SIGNALS[action])])
        assert calls.open == [], "a pidfd was left open"
        if asked == 500 and not moments:
            assert not refused


RAW_FIELDS: st.SearchStrategy[object] = (
    st.none() | st.booleans() | st.integers() | st.text(max_size=5) | st.just([])
)


def _records(pids: st.SearchStrategy[int]) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries(
        {
            "pid": pids,
            "started": st.sampled_from((NS, NS + 1, 0)),
            "boot_id": st.sampled_from(("synthetic", "another")),
            "paused": st.booleans(),
            "lowered": st.booleans(),
            "previous": st.dictionaries(
                st.sampled_from(("background", "nice", "io", "sched", "?")),
                st.integers(min_value=0, max_value=3),
                max_size=3,
            ),
        }
    )


@st.composite
def _journals(draw: st.DrawFn) -> bytes:
    """A list of records, some of which may be damaged, or anything at all."""
    if draw(st.integers(min_value=0, max_value=3)) == 0:
        return draw(st.binary(max_size=60))
    first = 5_000_000
    pids = st.integers(min_value=first - 1, max_value=first + 4) | st.integers(-2, 2)
    records = draw(st.lists(_records(pids), max_size=6))
    damaged = draw(st.booleans())
    if records and damaged:
        name = draw(st.sampled_from(sorted(records[0])))
        records[-1][name] = draw(RAW_FIELDS)
    data = json.dumps(records).encode()
    return data[: draw(st.integers(0, len(data)))] if draw(st.integers(0, 4)) == 0 else data


def _private(path: Path, data: bytes) -> None:
    path.write_bytes(data)
    path.chmod(0o600)


@settings(deadline=None)
@given(data=_journals(), owner=st.none() | st.binary(max_size=70))
def test_a_journal_of_any_content_changes_only_what_it_names(
    data: bytes, owner: bytes | None
) -> None:
    """A damaged one is moved aside as a whole. A record counts only for the very process of
    this boot that it names, and never leads to anything but a release."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        host = SyntheticGuardHost(outlives_daemon=True)
        keys = [host.spawn("sleep") for _ in range(4)]
        for key in keys:
            host.pause(key)
        host.calls.clear()
        _private(path / holds.FILE_NAME, data)
        if owner is not None:
            _private(path / holds.LOCK_NAME, owner)
        try:
            listed = holds.Journal(path / holds.FILE_NAME).read() or ()
        except ValueError:
            listed = ()
            event("damaged")
        engine = GuardEngine(host.host, _config(), path, clock=host.clock, watchdog=Dog())
        engine.recover()
        host.advance(2)
        engine.step()
        engine.close()
        named = {each.key for each in listed if each.boot_id == host.boot_id() and each.paused}
        assert {call.action for call in host.calls} <= {"resume", "restore"}
        assert {call.key for call in host.calls} <= {each.key for each in listed}
        assert host.paused() == set(keys) - named
        event(f"{len(named & set(keys))} released")


HOLDS = st.lists(
    st.builds(
        holds.Hold,
        st.builds(
            ProcessKey,
            st.integers(min_value=2, max_value=2**31),
            st.integers(min_value=0, max_value=2**62),
            st.sampled_from((None, True, False)),
        ),
        st.text(max_size=8),
        st.booleans(),
        st.booleans(),
        st.dictionaries(st.text(max_size=8), st.integers(-(2**63), 2**63 - 1), max_size=4),
    ),
    max_size=8,
)


@settings(deadline=None)
@given(HOLDS)
def test_what_is_recorded_is_read_again_exactly(records: list[holds.Hold]) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / holds.FILE_NAME
        holds.Journal(path).save(records)
        found, problem = holds.Journal(path).load()
        assert problem is None
        assert found == tuple(records)
        assert [each.key.exact for each in found] == [each.key.exact for each in records]


class Counted(SyntheticGuardHost):
    """Counts how often the guard looked at the processes."""

    looks = 0

    def read(self, *, first: int | None = None) -> tuple[ProcessRow, ...]:
        self.looks += 1
        return super().read(first=first)


async def _ledger(client: AsgiClient) -> list[object]:
    """All that the daemon says about room: its pools, its reservations and a plan.

    Two reservations of one clock tick are listed in the order of their random IDs, and a tick
    of Windows takes 16 ms before Python 3.13. So they are compared by their owners."""
    status = (await client.request("GET", "/status", token=READ)).data
    plan = (await client.request("POST", "/plan", {"workload": "one"}, token=READ)).data
    headroom = (await client.request("GET", "/headroom", token=READ)).data
    held = (await client.request("GET", "/reservations", token=READ)).data
    sizes = sorted((each["owner"], each["bytes"]) for each in held)
    headroom.pop("observed_age_s")
    return [status["pools"], plan, headroom, sizes]


def _admitted(
    sizes: list[int], action: str, heavy: list[int], *, enabled: bool
) -> tuple[list[object], set[str]]:
    host = Counted(base=30 * GIB)
    for gib in heavy:
        host.spawn("pytest", memory=gib * GIB)
    found: list[object] = []

    async def scenario(client: AsgiClient) -> None:
        async with asyncio.timeout(20):
            while enabled and not (host.calls and host.looks >= 4):
                await asyncio.sleep(0.02)
        found.append(await _ledger(client))
        for number, gib in enumerate(sizes):
            body = {"size": f"{gib}GiB", "owner": f"job-{number}", "evict": False}
            reply = await client.request("POST", "/reservations", body, token=MUTATE)
            found.append(reply.status)
            if reply.status == 201 and number % 2:
                name = reply.data["reservation"]["reservation_id"]
                path, owner = f"/reservations/{name}", {"owner": f"job-{number}"}
                released = await client.request("DELETE", path, owner, token=MUTATE)
                assert released.status == 200
            found.append(await _ledger(client))

    with tempfile.TemporaryDirectory() as directory:
        section = {
            "enabled": enabled,
            "unmanaged_action": action,
            "interval_s": 0.2,
            "action_gap_s": 0.0,
            "stop_after_s": 0.0,
        }
        daemon(Path(directory), scenario, lambda: host.host, guard=section)
    return found, {call.action for call in host.calls}


@settings(max_examples=8, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    sizes=st.lists(st.integers(min_value=1, max_value=40), min_size=1, max_size=4),
    action=st.sampled_from(("deprioritise", "pause", "stop")),
    heavy=st.lists(st.integers(min_value=15, max_value=30), min_size=2, max_size=3),
)
def test_the_ledger_is_the_same_with_and_without_the_guard(
    sizes: list[int], action: str, heavy: list[int]
) -> None:
    """The trees that the guard sees take more than the pool has. None of it is ever charged."""
    without, nothing = _admitted(sizes, action, heavy, enabled=False)
    with_it, done = _admitted(sizes, action, heavy, enabled=True)
    assert not nothing
    assert "lower" in done
    assert with_it == without


STATE_FILES = (SETTINGS_NAME, holds.FILE_NAME, holds.LOCK_NAME, LOG_NAME)


@settings(max_examples=12, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    contents=st.fixed_dictionaries(
        {name: st.none() | st.just("directory") | st.binary(max_size=40) for name in STATE_FILES}
    )
)
def test_the_daemon_serves_whatever_the_files_of_the_guard_hold(
    contents: dict[str, bytes | str | None],
) -> None:
    async def scenario(client: AsgiClient) -> None:
        assert (await client.request("GET", "/health")).status == 200
        assert (await client.request("GET", "/status", token=READ)).status == 200
        plan = await client.request("POST", "/plan", {"workload": "one"}, token=READ)
        assert plan.status == 200
        assert (await client.request("GET", "/guard", token=READ)).status in (200, 503)

    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory) / "state"
        state.mkdir(mode=0o700)
        for name, content in contents.items():
            if isinstance(content, bytes):
                _private(state / name, content)
            elif content is not None:
                (state / name).mkdir()
        host = SyntheticGuardHost(base=62 * GIB)
        daemon(Path(directory), scenario, lambda: host.host)
        for name, content in contents.items():
            if content == "directory":
                with suppress(FileNotFoundError):
                    assert (state / name).is_dir()
