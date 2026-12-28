"""What holds whatever the processes, the pressure, the settings and the guard's fate are."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ballastd.errors import ProbeError
from ballastd.guard import classify, holds, policy
from ballastd.guard.engine import GuardEngine, InvalidTicketTarget
from ballastd.guard.log import FILE_NAME as LOG_NAME
from ballastd.guard.model import Effect, Level, ProcessKey, ProcessRow, Tree
from ballastd.guard.settings import GuardSettings
from ballastd.guard.synthetic import SyntheticGuardHost
from ballastd.guard.wire import TicketRenewal, TicketRequest
from tests.test_guard_engine import Dog

GIB = 2**30
LOG_BYTES = 6000
NAMES = (
    "pytest",
    "pytest",
    "pytest",
    "make",
    "python",
    "gcc",
    "node",
    "ollama",
    "zsh",
    "dockerd",
    "svchost",
    "cargo",
)
OPS = (
    "step",
    "step",
    "step",
    "spawn",
    "spawn",
    "reuse",
    "exit",
    "grow",
    "base",
    "setting",
    "ticket",
    "ticket",
    "ticket",
    "launch",
    "workload",
    "refuse",
    "disk",
    "disk_later",
    "dog",
    "blind",
    "crash",
    "crash_inside",
    "restart",
)


class Crash(BaseException):
    """The daemon is gone in the middle of a change."""


class World(SyntheticGuardHost):
    """A host that checks every change of a process as it is made."""

    def __init__(self, path: Path, action: Effect, base: int) -> None:
        super().__init__(total=64 * GIB, base=base * GIB, outlives_daemon=True)
        self.path = path
        self.dog = Dog()
        self.workloads: set[int] = set()
        self.launched: dict[ProcessKey, str] = {}
        self.crash_in: int | None = None
        self.full = False
        self.saves_left: int | None = None
        self.ended = 0
        self.lost: set[ProcessKey] = set()
        """What inherited a lowered priority and cannot be restored: its parent ended or was
        released while nobody could know of it, or it runs as another user."""
        self.usual: dict[ProcessKey, int] = {}
        """The niceness that each process has without the guard."""
        self.own: set[ProcessKey] = set()
        self.config = GuardSettings.model_validate(
            {
                "unmanaged_action": action,
                "clear_s": 4.0,
                "stop_after_s": 4.0,
                "memory_budget_percent": 20.0,
            }
        ).model_copy(update={"log_max_bytes": LOG_BYTES})
        above = self.spawn("make", memory=GIB)
        self.daemon = self.spawn("python", parent=above, memory=GIB)
        self.own = {above, self.daemon, self.spawn("pytest", parent=self.daemon, memory=GIB)}
        self.engine = self.start()

    def start(self) -> GuardEngine:
        """A new run. The system closes the files of one that crashed, so this does too."""
        if hasattr(self, "engine"):
            self.engine._log.close()
        engine = GuardEngine(
            self.host,
            self.config,
            self.path,
            clock=self.clock,
            watchdog=self.dog,
            daemon_pid=self.daemon.pid,
            workload_pids=lambda: tuple(
                row.key for row in self.rows() if row.key.pid in self.workloads
            ),
            launches=lambda: dict(self.launched),
        )
        engine.recover()
        return engine

    def spawn(self, name: str, *, nice: int = 0, **more: Any) -> ProcessKey:
        """``nice``: a niceness of its own, unless a lowered process starts it, or the
        journal could not be written and still says so of one that is above it."""
        key = super().spawn(name, **more)
        parent = more.get("parent", 1)
        above = parent.pid if isinstance(parent, ProcessKey) else parent
        started_by = next(
            (row.key for row in self.rows() if row.key.pid == above and row.key != key), None
        )
        if started_by is not None and self._low(started_by):
            self.usual[key] = self.usual[started_by]
        else:
            self._find(key).nice += 0 if self._stale_above(key) else nice
            self.usual[key] = self.niceness(key)
        orphaned = any(each.pid == above for each in self.lost)
        foreign = not more.get("mine", True)
        if (orphaned or foreign or key.pid in self.forbidden()) and self._low(key):
            self.lost.add(key)
        return key

    def _stale_above(self, key: ProcessKey) -> bool:
        journal = holds.Journal(self.path / holds.FILE_NAME).load()[0]
        recorded = {each.key for each in journal if each.lowered}
        rows = {row.key.pid: row for row in self.rows()}
        above, walked = key.pid, set[int]()
        while above in rows and above not in walked:
            walked.add(above)
            if rows[above].key in recorded:
                return True
            above = rows[above].parent
        return False

    def exit(self, key: ProcessKey, *, at_s: float | None = None) -> None:
        if self.alive(key):
            self._lose_unrecorded(key)
        super().exit(key, at_s=at_s)

    def _lose_unrecorded(self, key: ProcessKey) -> None:
        journal = holds.Journal(self.path / holds.FILE_NAME).load()[0]
        recorded = {each.key for each in journal if each.lowered}
        rows = self.rows()
        queue = [key.pid]
        while queue:
            above = queue.pop()
            for row in rows:
                child = row.key
                if row.parent == above and child not in recorded and self._low(child):
                    self.lost.add(child)
                    queue.append(child.pid)

    def _low(self, key: ProcessKey) -> bool:
        return self.alive(key) and (
            self.niceness(key) != self.usual[key] or bool(self.background(key))
        )

    def rows(self) -> tuple[ProcessRow, ...]:
        """The processes, also while the guard cannot list them."""
        failing, self.fail_table = self.fail_table, None
        found = super().read()
        self.fail_table = failing
        return found

    def forbidden(self) -> set[int]:
        """Worked out here, without the guard's own code for it."""
        rows = {row.key.pid: row for row in self.rows()}
        found = {key.pid for key in self.own}
        for pid, row in rows.items():
            if not row.mine or row.name in ("dockerd", "svchost"):
                found.add(pid)
            above, walked = pid, set[int]()
            while above in rows and above not in walked:
                walked.add(above)
                if above in self.workloads:
                    found.add(pid)
                above = rows[above].parent
        return found

    def check(self, action: str, key: ProcessKey) -> None:
        engine = self.engine
        tree = _tree_of(engine, key)
        if action in ("resume", "restore"):
            return
        assert key.pid not in self.forbidden(), (action, key)
        assert tree is not None, (action, key)
        assert tree.protected is None, (action, key, tree.protected)
        config = engine.settings
        assert config.enabled, action
        if tree.guarded:
            limit = config.guarded_action
        else:
            assert tree.kind in config.act_on, (action, tree.kind)
            limit = config.unmanaged_action
        needed = {"lower": Effect.DEPRIORITISE, "pause": Effect.PAUSE, "terminate": Effect.STOP}
        assert limit.allows(needed[action]), (action, limit, tree.guarded)
        if action != "terminate":
            recorded = {
                each.key: each for each in holds.Journal(self.path / holds.FILE_NAME).load()[0]
            }
            assert key in recorded, (action, key)
            assert recorded[key].paused if action == "pause" else recorded[key].lowered
            if action == "lower":
                needed_back = super().peek(key, nice=config.renice)
                assert set(needed_back) <= set(recorded[key].previous), (key, recorded[key])

    def _change(self, action: str, key: ProcessKey) -> None:
        if self.alive(key) and (action, key.pid) not in self.refused:
            self.check(action, key)
        if self.crash_in is not None and action in ("lower", "pause"):
            self.crash_in -= 1
            if self.crash_in < 0:
                self.crash_in = None
                raise Crash

    def lower(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        self._change("lower", key)
        return super().lower(key, nice=nice)

    def restore(self, key: ProcessKey, previous: Mapping[str, int]) -> None:
        self._change("restore", key)
        if self.fail_table is not None and self.alive(key):
            self._lose_unrecorded(key)
        super().restore(key, previous)

    def pause(self, key: ProcessKey) -> None:
        self._change("pause", key)
        super().pause(key)

    def resume(self, key: ProcessKey) -> None:
        self._change("resume", key)
        super().resume(key)

    def terminate(self, key: ProcessKey) -> None:
        self._change("terminate", key)
        super().terminate(key)
        self.ended += 1

    def others(self) -> list[ProcessKey]:
        return [row.key for row in self.rows() if row.key not in self.own]

    def untouched(self) -> None:
        assert not self.paused(), self.paused()
        low = [row.key for row in self.rows() if self._low(row.key) and row.key not in self.lost]
        assert not low, low


def _tree_of(engine: GuardEngine, key: ProcessKey) -> Tree | None:
    return next(
        (tree for tree in engine._trees if any(row.key == key for row in tree.members)), None
    )


def _setting(number: int, other: int) -> dict[str, object]:
    effects = tuple(Effect)
    kinds = classify.ORDER
    changes: tuple[dict[str, object], ...] = (
        {"unmanaged_action": effects[other % 4]},
        {"guarded_action": effects[other % 4]},
        {"act_on": kinds[: other % 6]},
        {"enabled": other % 3 != 0},
        {"admission": other % 3 != 0},
        {"max_pause_s": 2.0 + other % 20},
        {"action_gap_s": float(other % 3 * 10)},
        {"min_tree_bytes": (0, GIB, 8 * GIB)[other % 3]},
        {"max_guarded": 1 + other % 3},
        {"memory_budget_percent": float(5 + other % 20)},
        {"max_workers_total": 1 + other % 8},
        {"log_max_bytes": 2000 + 500 * (other % 9)},
        {"renice": other % 2 == 0},
    )
    return changes[number % len(changes)]


def _check_grant(world: World, ticket_id: str) -> None:
    engine = world.engine
    config, book = engine.settings, engine._book
    granted = book.tickets[ticket_id]
    if not (config.enabled and config.admission and engine.state.known):
        return
    assert engine.state.level is Level.NORMAL
    assert len(book.tickets) <= config.max_guarded
    if granted.workers is not None:
        assert sum(each.workers or 0 for each in book.tickets.values()) <= config.max_workers_total
    committed = sum(max(each.memory_bytes, each.used_bytes or 0) for each in book.tickets.values())
    assert committed <= int(world.total * config.memory_budget_percent / 100)


def _ticket(world: World, key: ProcessKey | None, number: int, other: int) -> None:
    """A few callers at once, most of which do not take a place in the queue."""
    engine = world.engine
    for caller in range(3):
        before = set(engine._book.tickets)
        request = TicketRequest(
            waiter=f"{(number + caller) % 6:016x}",
            workers=1 + other % 8,
            memory_bytes=(1 + other % 12) * GIB if other % 3 else None,
            waiting=number % 5 == 0,
        )
        answer = engine.request(request)
        if answer.ticket is None:
            continue
        if answer.ticket.ticket_id not in before:
            _check_grant(world, answer.ticket.ticket_id)
        if key is not None and answer.ticket.pid is None and number % 2:
            row = next(row for row in world.rows() if row.key == key)
            if row.mine and key not in engine._book.targets():
                renewal = TicketRenewal(pid=key.pid, pid_start=key.started)
                with suppress(InvalidTicketTarget):
                    engine.renew(answer.ticket.ticket_id, renewal)


def _guard_fate(world: World, op: str, other: int) -> None:
    engine = world.engine
    match op:
        case "disk":
            world.full = not world.full
            world.saves_left = None
        case "disk_later":
            world.saves_left = 1 + other % 3
        case "dog":
            world.dog.running = False
            world.dog.works = other % 2 == 0
        case "blind":
            world.fail_table = None if world.fail_table else OSError("no list")
        case "crash":
            world.engine = world.start()
        case "crash_inside":
            world.crash_in = other % 3
        case "restart":
            engine.close()
            if not world.refused and not world.full:
                world.untouched()
            world.engine = world.start()


def _apply(world: World, op: str, number: int, other: int) -> None:
    keys = world.others()
    key = keys[number % len(keys)] if keys else None
    match op:
        case "spawn" | "reuse":
            if op == "reuse" and key is not None:
                world.exit(key)
                world.advance(0.25)
                world._next_pid, after = key.pid, world._next_pid
            parents = [1, world.daemon.pid, *(each.pid for each in keys)]
            world.spawn(
                NAMES[other % len(NAMES)],
                parent=parents[number % len(parents)],
                memory=(number % 12) * GIB,
                mine=(number + other) % 11 != 0,
                nice=3 if other % 5 == 0 else 0,
            )
            if op == "reuse" and key is not None:
                world._next_pid = after
        case "exit" if key is not None:
            world.exit(key)
        case "grow" if key is not None:
            world.set_memory(key, (other % 20) * GIB)
        case "base":
            world.base = (other % 13) * 5 * GIB
        case "setting":
            world.config = world.config.model_copy(update=_setting(number, other))
            world.engine.configure(world.config)
        case "ticket":
            _ticket(world, key, number, other)
        case "launch" if key is not None:
            world.launched[key] = f"grd-{number % 6:016x}"
        case "workload" if key is not None:
            world.workloads ^= {key.pid}
        case "refuse" if key is not None:
            actions = ("lower", "lower_half", "pause", "resume", "restore", "terminate")
            world.refused ^= {(actions[other % 6], key.pid)}
        case _:
            _guard_fate(world, op, other)


def _check_state(world: World, stepped: bool) -> None:
    engine = world.engine
    seen: list[ProcessKey] = []
    for tree in engine._trees:
        seen += [row.key for row in tree.members]
        assert tree.memory == sum(row.memory for row in tree.members)
    assert len(seen) == len(set(seen))
    logs = [world.path / LOG_NAME, world.path / f"{LOG_NAME}.1"]
    size = sum(path.stat().st_size for path in logs if path.exists())
    assert size <= engine.settings.log_max_bytes
    config = engine.settings
    quiet = stepped and not world.ended and not world.refused
    if not (quiet and config.enabled and engine.state.known):
        return
    history = engine._history
    pausable = [
        tree
        for tree in engine._trees
        if policy.ceiling(tree, config).allows(Effect.PAUSE)
        and (tree.memory >= config.min_tree_bytes or tree.root in history.held)
        and tree.root not in history.stopped
    ]
    if pausable:
        assert any(not history.held.get(tree.root, policy.Held()).paused for tree in pausable), (
            history
        )


def _run(world: World, script: list[tuple[str, int, int]]) -> None:
    save = holds.Journal.save

    def guarded_save(
        journal: holds.Journal, records: Collection[holds.Hold], earlier: str | None = None
    ) -> None:
        if world.full or world.saves_left == 0:
            raise OSError(28, "No space left on device")
        if world.saves_left is not None:
            world.saves_left -= 1
        save(journal, records, earlier)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(holds.Journal, "save", guarded_save)
        patched.setattr(os, "fsync", lambda _: None)
        for op, number, other in script:
            stepped, world.ended = False, 0
            try:
                _apply(world, op, number, other)
                world.advance(2 + other % 3)
                world.engine.step()
                stepped = True
            except Crash:
                world.engine = world.start()
            _check_state(world, stepped)
        world.full, world.crash_in, world.fail_table = False, None, None
        world.saves_left = None
        world.refused.clear()
        if len(script) % 2:
            world.engine = world.start()
        world.engine.close()
        world.untouched()


NUMBERS = st.integers(min_value=0, max_value=59)


EXAMPLES = int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "250"))


@settings(max_examples=EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    st.sampled_from(list(Effect)),
    st.sampled_from((0, 20, 40, 50, 60)),
    st.lists(st.tuples(st.sampled_from(NAMES), NUMBERS), min_size=3, max_size=8),
    st.lists(st.tuples(st.sampled_from(OPS), NUMBERS, NUMBERS), max_size=40),
)
def test_invariants(
    action: Effect, base: int, first: list[tuple[str, int]], script: list[tuple[str, int, int]]
) -> None:
    seeded = [("spawn", number, NAMES.index(name)) for name, number in first]
    with tempfile.TemporaryDirectory() as directory:
        _run(World(Path(directory), action, base), seeded + script)


def _lowering_world(path: Path) -> tuple[World, ProcessKey]:
    """A test run that is lowered, under pressure."""
    world = World(path, Effect.DEPRIORITISE, 40)
    root = world.spawn("pytest", memory=GIB)
    world.spawn("python", parent=root, memory=19 * GIB)
    return world, root


def _step(world: World, times: int = 1) -> None:
    for _ in range(times):
        world.advance(2)
        world.engine.step()


def test_a_crash_between_two_lowerings_loses_nothing(tmp_path: Path) -> None:
    for crash_at in (0, 1):
        directory = tmp_path / str(crash_at)
        directory.mkdir()
        world, _ = _lowering_world(directory)
        world.crash_in = crash_at
        with pytest.raises(Crash):
            _step(world, 3)
        world.engine = world.start()
        world.engine.close()
        world.untouched()


@pytest.mark.parametrize("saves", [1, 2])
def test_a_journal_that_fails_after_the_first_save_loses_nothing(
    tmp_path: Path, saves: int
) -> None:
    world, _ = _lowering_world(tmp_path)
    save = holds.Journal.save
    left = [saves]

    def limited(
        journal: holds.Journal, records: Collection[holds.Hold], earlier: str | None = None
    ) -> None:
        if not left[0]:
            raise OSError(28, "No space left on device")
        left[0] -= 1
        save(journal, records, earlier)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(holds.Journal, "save", limited)
        _step(world, 3)
        world.engine = world.start()
    world.engine = world.start()
    world.engine.close()
    world.untouched()


def test_a_lowering_that_fails_in_part_is_taken_back(tmp_path: Path) -> None:
    world, root = _lowering_world(tmp_path)
    world.refused.add(("lower_half", root.pid))
    _step(world, 3)
    assert not world.background(root)
    world.engine.close()
    world.untouched()


RELEASES = ("close", "switch_off", "configure", "calm", "blind", "crash")


@pytest.mark.parametrize("release", RELEASES)
def test_every_release_takes_what_was_started_since_the_last_look(
    tmp_path: Path, release: str
) -> None:
    world, root = _lowering_world(tmp_path)
    _step(world, 3)
    assert world.background(root)
    child = world.spawn("python", parent=root, memory=GIB)
    world.spawn("gcc", parent=child, memory=GIB)
    match release:
        case "switch_off":
            world.engine.configure(world.config.model_copy(update={"enabled": False}))
        case "configure":
            world.engine.configure(
                world.config.model_copy(update={"unmanaged_action": Effect.OBSERVE})
            )
        case "calm":
            world.base = 0
            _step(world, 20)
        case "blind":
            world.fail_host = ProbeError("no figures")
            _step(world, 20)
        case "crash":
            world.engine = world.start()
    if release != "close":
        world.untouched()
    world.engine.close()
    world.untouched()


def test_grandchildren_born_between_two_looks_are_restored(tmp_path: Path) -> None:
    world, root = _lowering_world(tmp_path)
    _step(world, 3)
    child = world.spawn("python", parent=root, memory=GIB)
    grandchild = world.spawn("gcc", parent=child, memory=GIB)
    _step(world)
    recorded = {each.key: each for each in holds.Journal(tmp_path / holds.FILE_NAME).load()[0]}
    assert recorded[grandchild].previous
    world.engine.close()
    world.untouched()
