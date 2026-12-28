"""The guard at work on a scripted host."""

from __future__ import annotations

import errno
import io
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ballastd import hostos
from ballastd.errors import ProbeError
from ballastd.flightlog import read_log
from ballastd.guard import engine as engine_module
from ballastd.guard import holds, watchdog
from ballastd.guard.engine import GuardEngine, InvalidTicketTarget, UnknownTicket
from ballastd.guard.log import GuardLog
from ballastd.guard.model import (
    ControlError,
    Effect,
    GuardHost,
    ProcessKey,
    ProcessRow,
    Relief,
)
from ballastd.guard.platforms import host_for_this_system
from ballastd.guard.processes import LinuxProcessTable, MacosIdentity, MacosProcessTable
from ballastd.guard.settings import GuardSettings
from ballastd.guard.synthetic import SyntheticGuardHost
from ballastd.guard.wire import LogEntry, TicketRenewal, TicketRequest
from tests.test_guard_platform import FakeLibproc, damage, linux_process, lstart

GIB = 2**30
CONFIG = GuardSettings.model_validate({"unmanaged_action": "pause", "clear_s": 4.0})


class Dog:
    def __init__(self) -> None:
        self.running = False
        self.starts = 0
        self.works = True
        self.beats = 0

    def ensure(self) -> bool:
        if not self.running and self.works:
            self.running = True
            self.starts += 1
        return self.running

    def beat(self) -> None:
        self.beats += 1

    def alive(self) -> bool:
        return self.running

    def close(self) -> None:
        self.running = False


def engine_for(
    host: SyntheticGuardHost, path: Path, config: GuardSettings = CONFIG, **more: Any
) -> GuardEngine:
    return GuardEngine(host.host, config, path, clock=host.clock, **more)


def run(engine: GuardEngine, host: SyntheticGuardHost, seconds: float) -> list[Relief | None]:
    found = []
    for _ in range(int(seconds / 2)):
        host.advance(2)
        found.append(engine.step())
    return found


def heavy(host: SyntheticGuardHost, gib: int = 20) -> list[ProcessKey]:
    """A test run with two workers, together ``gib``."""
    root = host.spawn("pytest", memory=GIB)
    return [
        root,
        *(host.spawn("python", parent=root, memory=(gib - 1) * GIB // 2) for _ in range(2)),
    ]


def pressed(**more: Any) -> SyntheticGuardHost:
    return SyntheticGuardHost(total=64 * GIB, base=15 * GIB, **more)


@pytest.fixture
def host() -> SyntheticGuardHost:
    return pressed()


def test_pauses_the_newest_tree_and_resumes_when_it_is_over(
    host: SyntheticGuardHost, tmp_path: Path
) -> None:
    old, new = heavy(host), heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused() == set(new)
    assert [hold.key for hold in holds.Journal(tmp_path / holds.FILE_NAME).load()[0]]
    status = engine.status()
    assert status.level == "warning"
    assert [each.effect for each in status.held if each.pid == new[0].pid] == ["paused"]
    assert [call.key for call in host.calls if call.action == "pause"] == new
    for key in old:
        host.exit(key)
    run(engine, host, 40)
    assert not host.paused()
    assert all(host.niceness(key) == 0 for key in new)
    assert [call.key for call in host.calls if call.action == "resume"] == new[::-1]
    assert holds.Journal(tmp_path / holds.FILE_NAME).load()[0] == ()
    kinds = {entry.event for entry in engine.entries(1000) if entry.kind == "decision"}
    assert {"deprioritise", "pause", "resume", "restore"} <= {str(each) for each in kinds}
    engine.close()


def test_new_children_of_a_paused_tree_are_paused_and_orphans_stay(
    host: SyntheticGuardHost, tmp_path: Path
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    child = host.spawn("cc", parent=new[1], memory=GIB)
    host.exit(new[0])
    run(engine, host, 2)
    assert child in host.paused()
    assert set(new[1:]) <= host.paused()
    engine.close()
    assert not host.paused()


def test_a_process_someone_else_suspended_is_not_woken(
    host: SyntheticGuardHost, tmp_path: Path
) -> None:
    heavy(host)
    new = heavy(host, 22)
    host.pause(new[1])
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    engine.close()
    assert host.paused() == {new[1]}


def test_stop_and_relief_when_critical_lasts(tmp_path: Path) -> None:
    host = pressed()
    heavy(host, 24)
    new = heavy(host, 22)
    config = GuardSettings.model_validate(
        {"unmanaged_action": "stop", "declared_action": "idle", "stop_after_s": 6.0}
    )
    engine = engine_for(host, tmp_path, config)
    relief = run(engine, host, 30)
    assert "idle" in relief
    assert not any(host.alive(key) for key in new)
    assert not host.paused()
    engine.close()


def test_without_a_watchdog_nothing_is_paused_and_a_dead_one_resumes_all(
    tmp_path: Path,
) -> None:
    host = pressed(outlives_daemon=True)
    heavy(host)
    new = heavy(host, 22)
    dog = Dog()
    dog.works = False
    engine = engine_for(host, tmp_path, watchdog=dog)
    run(engine, host, 10)
    assert not host.paused()
    dog.works = True
    run(engine, host, 10)
    assert host.paused() == set(new)
    assert dog.beats
    dog.running = False
    host.calls.clear()
    run(engine, host, 2)
    turns = [call.action for call in host.calls if call.action in ("pause", "resume")]
    assert turns[:3] == ["resume"] * 3
    assert dog.starts == 2
    engine.close()
    assert not host.paused()
    assert not dog.running


def test_a_journal_that_cannot_be_written_stops_pauses_but_never_resumes(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)

    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(holds.Journal, "save", full)
        run(engine, host, 10)
        assert not host.paused()
        assert not host.calls
    run(engine, host, 10)
    assert host.paused() == set(new)
    monkeypatch.setattr(holds.Journal, "save", full)
    engine.close()
    assert not host.paused()


def test_a_failed_member_does_not_stop_the_others_and_is_retried(
    host: SyntheticGuardHost, tmp_path: Path
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    host.refused.add(("resume", new[1].pid))
    engine.configure(CONFIG.model_copy(update={"enabled": False}))
    assert host.paused() == {new[1]}
    host.refused.clear()
    run(engine, host, 2)
    assert not host.paused()


def test_unknown_pressure_resumes_everything(host: SyntheticGuardHost, tmp_path: Path) -> None:
    heavy(host)
    heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused()
    host.fail_table = ProbeError("no list")
    run(engine, host, 20)
    assert not host.paused()
    assert engine.status().level == "unknown"
    assert engine.status().problems


def test_after_a_sleep_it_begins_anew(host: SyntheticGuardHost, tmp_path: Path) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused()
    host.advance(600)
    host.calls.clear()
    engine.step()
    assert next(call.action for call in host.calls if call.key == new[0]) == "resume"
    assert not any(call.action == "terminate" for call in host.calls)


def test_a_long_interval_is_no_sleep(host: SyntheticGuardHost, tmp_path: Path) -> None:
    heavy(host)
    heavy(host, 22)
    engine = engine_for(host, tmp_path, CONFIG.model_copy(update={"interval_s": 60.0}))
    for _ in range(2):
        host.advance(60)
        engine.step()
    assert not any(call.action == "resume" for call in host.calls)


def test_recover_undoes_what_an_earlier_run_left(tmp_path: Path) -> None:
    host = pressed()
    key = host.spawn("pytest")
    host.pause(key)
    holds.Journal(tmp_path / holds.FILE_NAME).save(
        [holds.Hold(key, host.boot_id(), paused=True, lowered=True, previous={"nice": 0})]
    )
    engine = engine_for(host, tmp_path)
    engine.recover()
    assert not host.paused()
    assert holds.Journal(tmp_path / holds.FILE_NAME).load() == ((), None)


def test_the_daemon_and_its_children_are_never_touched(tmp_path: Path) -> None:
    host = SyntheticGuardHost(total=64 * GIB)
    above = host.spawn("make", memory=10 * GIB)
    daemon = host.spawn("python", parent=above, memory=GIB)
    child = host.spawn("vllm", parent=daemon, memory=20 * GIB)
    engine = engine_for(host, tmp_path, daemon_pid=daemon.pid)
    engine.step()
    ticket = engine.request(TicketRequest(waiter="a" * 16)).ticket
    assert ticket is not None
    with pytest.raises(InvalidTicketTarget):
        engine.renew(ticket.ticket_id, TicketRenewal(pid=above.pid, pid_start=above.started))
    engine.end(ticket.ticket_id)
    host.set_memory(child, 45 * GIB)
    run(engine, host, 20)
    assert not host.calls
    assert host.alive(child)
    assert all(tree.protected for tree in engine.status().trees)


def test_a_guarded_launch_from_request_to_end(tmp_path: Path) -> None:
    host = pressed()
    engine = engine_for(host, tmp_path, GuardSettings(clear_s=4.0))
    engine.step()
    answer = engine.request(TicketRequest(waiter="a" * 16, program="make", workers=2))
    assert answer.ticket is not None
    ticket_id = answer.ticket.ticket_id
    command = host.spawn("sh", memory=GIB)
    host.spawn("tool", parent=command, memory=GIB)
    with pytest.raises(InvalidTicketTarget):
        engine.renew(ticket_id, TicketRenewal(pid=command.pid, pid_start=1))
    view = engine.renew(ticket_id, TicketRenewal(pid=command.pid, pid_start=command.started))
    assert view.pid == command.pid
    run(engine, host, 4)
    (seen,) = engine.status().tickets
    assert seen.used_bytes == 2 * GIB
    assert engine.status().trees[0].guarded
    engine.end(ticket_id)
    with pytest.raises(UnknownTicket):
        engine.end(ticket_id)
    with pytest.raises(UnknownTicket):
        engine.renew(ticket_id, TicketRenewal())
    events = [entry.event for entry in engine.entries(100) if entry.kind == "ticket"]
    assert [str(each) for each in events] == ["ticket_granted", "ticket_ended"]


def test_calm_reads_the_processes_only_now_and_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SyntheticGuardHost()
    reads: list[int] = []
    read = host.read

    def counted() -> tuple[ProcessRow, ...]:
        reads.append(1)
        return read()

    monkeypatch.setattr(host, "read", counted)
    engine = engine_for(host, tmp_path)
    run(engine, host, 40)
    assert len(reads) <= 5


def test_no_host_and_closed(tmp_path: Path) -> None:
    engine = GuardEngine(None, CONFIG, tmp_path)
    assert engine.step() is None
    assert not engine.status().supported
    assert engine.request(TicketRequest(waiter="a" * 16)).admitted
    engine.close()
    assert not engine.request(TicketRequest(waiter="b" * 16)).admitted


def test_close_while_a_step_has_read_the_processes(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    heavy(host, 22)
    engine = engine_for(host, tmp_path)
    reading, closed = threading.Event(), threading.Event()
    read = host.read

    def slow() -> Any:
        found = read()
        reading.set()
        closed.wait(1)
        return found

    monkeypatch.setattr(host, "read", slow)
    step = threading.Thread(target=engine.step)
    host.advance(2)
    step.start()
    assert reading.wait(1)
    engine.close()
    closed.set()
    step.join()
    assert not host.paused()
    assert not host.calls


ACTIONS = st.sampled_from(["grow", "shrink", "spawn", "exit", "off", "on", "blind", "see"])


@settings(max_examples=25, deadline=None)
@given(st.lists(st.tuples(ACTIONS, st.integers(min_value=1, max_value=8)), max_size=30))
def test_after_close_nothing_is_paused(
    tmp_path_factory: pytest.TempPathFactory, script: list[tuple[str, int]]
) -> None:
    host = pressed()
    keys = heavy(host) + heavy(host, 22)
    engine = engine_for(host, tmp_path_factory.mktemp("guard"))
    for action, number in script:
        key = keys[number % len(keys)]
        match action:
            case "grow" | "shrink" if host.alive(key):
                host.set_memory(key, (number if action == "grow" else 1) * 3 * GIB)
            case "spawn" if host.alive(key):
                keys.append(host.spawn("gcc", parent=key, memory=GIB))
            case "exit":
                host.exit(key)
            case "off" | "on":
                engine.configure(CONFIG.model_copy(update={"enabled": action == "on"}))
            case "blind":
                host.fail_table = ProbeError("no list")
            case "see":
                host.fail_table = None
        run(engine, host, 2 * number)
    engine.close()
    assert not host.paused()


@pytest.fixture(autouse=True)
def quiet(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(100, logger="ballastd")


def test_a_list_that_misses_a_paused_process_does_not_lose_it(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert new[1] in host.paused()
    read = host.read
    with monkeypatch.context() as patched:
        patched.setattr(host, "read", lambda: tuple(r for r in read() if r.key != new[1]))
        run(engine, host, 2)
    engine.close()
    assert not host.paused()


def missing(
    host: SyntheticGuardHost, patch: pytest.MonkeyPatch, proc: Path, keys: Collection[ProcessKey]
) -> None:
    """Leaves ``keys`` out of the list; when asked for, a Linux table looks for them in
    ``proc``."""
    read, started = host.read, host.started
    table = LinuxProcessTable(proc, euid=1000)
    pids = {key.pid for key in keys}

    def without(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        return tuple(row for row in read(first=first) if row.key not in keys)

    def looked_up(pid: int) -> int | None:
        return table.started(pid) if pid in pids else started(pid)

    patch.setattr(host, "read", without)
    patch.setattr(host, "started", looked_up)


def on_macos(
    host: SyntheticGuardHost, patch: pytest.MonkeyPatch, silent: Collection[ProcessKey]
) -> None:
    """The processes of ``host`` as a macOS table gives them while ``libproc`` does not answer
    for ``silent``. A start time of the host counts as microseconds."""

    def ps(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        listed = [each for each in host._processes.values() if "-p" not in argv]
        if "-p" in argv:
            wanted = host._processes.get(int(argv[argv.index("-p") + 1]))
            listed = [] if wanted is None else [wanted]
        lines = []
        for each in listed:
            state = "T" if each.paused else "S"
            begun = lstart(each.key.started // 1_000_000)
            if "comm=" in argv:
                lines.append(f"{each.key.pid} {each.name}")
            elif "-p" in argv:
                lines.append(f"501 501 {state} {begun}")
            else:
                size = int(each.memory) // 1024
                head = f"{each.key.pid} {each.parent} 501 501 {state} {size}"
                lines.append(f"{head} {begun} {' '.join(each.argv)}")
        return subprocess.CompletedProcess(argv, 0 if lines else 1, "\n".join(lines), "")

    class Library(FakeLibproc):
        def proc_pidinfo(self, pid: int, a: int, b: int, ref: Any, size: int) -> int:
            self.processes = {
                each.key.pid: (501, each.key.started, int(each.memory))
                for each in host._processes.values()
                if each.key not in silent
            }
            return super().proc_pidinfo(pid, a, b, ref, size)

    def kill(pid: int, _: int) -> None:
        if pid not in host._processes:
            raise ProcessLookupError

    identity = MacosIdentity(ps, library=Library({}), euid=501)
    identity.kill = kill
    table = MacosProcessTable(ps, identity=identity)
    patch.setattr(host, "read", table.read)
    patch.setattr(host, "started", table.started)
    patch.setattr(host, "lives", getattr(table, "lives", None), raising=False)


def test_paused_processes_stay_recorded_while_libproc_does_not_answer(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.advance(5e-7)
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    with monkeypatch.context() as patch:
        on_macos(host, patch, ())
        run(engine, host, 10)
    assert host.paused() == set(new)
    host.refused |= {("resume", key.pid) for key in new}
    with monkeypatch.context() as patch:
        on_macos(host, patch, new)
        run(engine, host, 2)
        assert set(new) <= engine._holds.keys()
        assert set(new) <= {each.key for each in journal.load()[0] if each.paused}
    host.refused.clear()
    engine.close()
    assert not host.paused()
    assert journal.load()[0] == ()


@pytest.mark.parametrize("apart_s", [0, 2])
@pytest.mark.parametrize("which", ["root", "between", "precious"])
def test_who_is_left_alone_stays_so_while_libproc_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, apart_s: int
) -> None:
    """The lowered process, one between that is not recorded, or the one left alone. They
    began in the same second or not."""
    host = pressed()
    host.advance(5e-7)
    root = host.spawn("node", memory=40 * GIB)
    engine = lowering(host, tmp_path, act_on=["node"], protected_names=["precious"])
    host.advance(apart_s)
    between = host.spawn("pytest", parent=root, memory=GIB)
    host.advance(apart_s)
    precious = host.spawn("precious", parent=between, memory=GIB)
    with monkeypatch.context() as patch:
        on_macos(host, patch, ())
        run(engine, host, 4)
    assert precious in engine._apart
    hidden = {"root": root, "between": between, "precious": precious}[which]
    host.refused.add(("restore", hidden.pid))
    with monkeypatch.context() as patch:
        on_macos(host, patch, [hidden])
        run(engine, host, 2)
    assert root in engine._holds
    assert precious in engine._apart


def unreadable(proc: Path, keys: Collection[ProcessKey], how: str) -> None:
    for key in keys:
        linux_process(proc, key.pid, started=key.started)
        damage(proc, key.pid, "stat", how)


@pytest.mark.parametrize("how", ["refused", "garbled"])
def test_paused_processes_that_cannot_be_read_are_not_lost(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused() == set(new)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    unreadable(tmp_path / "proc", new, how)
    host.refused |= {("resume", key.pid) for key in new}
    with monkeypatch.context() as patch:
        missing(host, patch, tmp_path / "proc", new)
        run(engine, host, 2)
        assert host.paused() == set(new)
        assert set(new) <= engine._holds.keys()
        assert set(new) <= {each.key for each in journal.load()[0] if each.paused}
    host.refused.clear()
    engine.close()
    assert not host.paused()
    assert all(host.niceness(key) == 0 for key in new)
    assert journal.load()[0] == ()


@pytest.mark.parametrize("how", ["gone", "zombie", "reused"])
def test_paused_processes_that_have_ended_are_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    host = _Forgetting(total=64 * GIB, base=15 * GIB)
    host.forgotten = []
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused() == set(new)
    for key in new:
        host.exit(key)
        if how == "zombie":
            linux_process(tmp_path / "proc", key.pid, started=key.started, state="Z")
        elif how == "reused":
            linux_process(tmp_path / "proc", key.pid, started=key.started + 1)
    with monkeypatch.context() as patch:
        missing(host, patch, tmp_path / "proc", new)
        run(engine, host, 2)
    assert not engine._holds.keys() & set(new)
    recorded = {each.key for each in holds.Journal(tmp_path / holds.FILE_NAME).load()[0]}
    assert not recorded & set(new)
    assert set(new) <= set(host.forgotten)
    engine.close()


def test_records_of_an_earlier_run_are_kept_until_they_can_be_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = pressed()
    key = host.spawn("pytest")
    host.pause(key)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([holds.Hold(key, host.boot_id(), paused=True)])
    engine = engine_for(host, tmp_path)

    def broken() -> str:
        raise ProbeError("not now")

    with monkeypatch.context() as patched:
        patched.setattr(host, "boot_id", broken)
        engine.recover()
    assert [each.key for each in journal.load()[0]] == [key]
    run(engine, host, 2)
    assert not host.paused()
    assert journal.load()[0] == ()


def test_launches_without_a_daemon_are_guarded(tmp_path: Path) -> None:
    host = pressed()
    heavy(host)
    new = heavy(host, 22)
    config = GuardSettings.model_validate({"unmanaged_action": "observe"})
    launched = {new[0]: "grd-0123456789abcdef"}
    fail: list[bool] = []

    def launches() -> dict[ProcessKey, str]:
        if fail:
            raise OSError("/srv/someone/slots cannot be read")
        return launched

    engine = engine_for(host, tmp_path, config, launches=launches)
    run(engine, host, 4)
    assert [tree.guarded for tree in engine.status().trees] == [True, False]
    assert not host.paused()
    launched[heavy(host, 4)[0]] = "grd-fedcba9876543210"
    run(engine, host, 4)
    assert host.paused()
    fail.append(True)
    run(engine, host, 4)
    assert host.paused()
    (problem,) = engine.status().problems
    assert "guarded launches" in problem
    assert "someone" not in problem
    engine.close()
    assert not host.paused()


def test_an_orphan_of_a_declared_workload_stays_untouchable(tmp_path: Path) -> None:
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    middle = host.spawn("python", parent=workload, memory=GIB)
    worker = host.spawn("pytest", parent=middle, memory=24 * GIB)
    engine = engine_for(host, tmp_path, workload_pids=lambda: (workload,))
    run(engine, host, 12)
    host.exit(middle)
    run(engine, host, 12)
    assert not host.calls
    assert host.alive(worker)
    engine.close()


@pytest.mark.parametrize("unreadable", [False, True])
def test_an_orphan_that_one_list_missed_stays_untouchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: bool
) -> None:
    """Nobody ended: one list left it out, and it may not even be readable when asked for."""
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    middle = host.spawn("python", parent=workload, memory=GIB)
    worker = host.spawn("pytest", parent=middle, memory=46 * GIB)
    config = GuardSettings.model_validate({"unmanaged_action": "stop", "stop_after_s": 6.0})
    engine = engine_for(host, tmp_path, config, workload_pids=lambda: (workload,))
    run(engine, host, 4)
    read = host.read

    def without(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        return tuple(row for row in read(first=first) if row.key != worker)

    def refused(_: ProcessKey) -> bool:
        raise ProbeError("not now")

    with monkeypatch.context() as patch:
        patch.setattr(host, "read", without)
        if unreadable:
            patch.setattr(host, "lives", refused)
        run(engine, host, 2)
    assert host.lives(worker)
    host.exit(middle)
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(worker)
    assert host.alive(workload)
    engine.close()


@pytest.mark.parametrize("reused", [False, True])
def test_one_that_was_untouchable_is_forgotten_once_it_has_ended(
    tmp_path: Path, reused: bool
) -> None:
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    worker = host.spawn("pytest", parent=workload, memory=GIB)
    config = GuardSettings.model_validate({"unmanaged_action": "stop", "stop_after_s": 6.0})
    engine = engine_for(host, tmp_path, config, workload_pids=lambda: (workload,))
    run(engine, host, 4)
    assert worker in engine._ancestry.spared
    host.exit(worker)
    host.advance(1)
    if reused:
        host._next_pid = worker.pid
    later = host.spawn("pytest", memory=46 * GIB)
    assert (later.pid == worker.pid) is reused
    run(engine, host, 2)
    assert worker not in engine._ancestry.spared
    assert later not in engine._ancestry.spared
    run(engine, host, 16)
    assert not host.alive(later)
    assert host.alive(workload)
    engine.close()


def test_every_entry_the_guard_writes_is_read_by_the_flight_recorder(tmp_path: Path) -> None:
    host = pressed()
    heavy(host, 24)
    heavy(host, 22)
    config = GuardSettings.model_validate(
        {
            "unmanaged_action": "stop",
            "declared_action": "idle",
            "stop_after_s": 6.0,
            "clear_s": 4.0,
            "max_guarded": 1,
        }
    )
    gentle = config.model_copy(update={"unmanaged_action": Effect.PAUSE})
    engine = engine_for(host, tmp_path, gentle)
    run(engine, host, 10)
    host.base = 0
    run(engine, host, 30)
    engine.configure(config)
    host.base = 15 * GIB
    run(engine, host, 30)
    host.base = 0
    run(engine, host, 30)
    engine.request(TicketRequest(waiter="a" * 16, program="make"))
    engine.request(TicketRequest(waiter="b" * 16, program="make"))
    engine.request(TicketRequest(waiter="c" * 16, memory_bytes=60 * GIB))
    host.fail_table = ProbeError("/proc/1/stat cannot be read")
    run(engine, host, 20)
    run(engine, host, 40)
    engine.close()
    entries = engine.entries(10_000)
    assert {entry.kind for entry in entries} == {
        "start",
        "stop",
        "sample",
        "level",
        "decision",
        "ticket",
        "relief",
        "problem",
    }
    assert {str(entry.event) for entry in entries if entry.event is not None} >= {
        "deprioritise",
        "pause",
        "stop",
        "resume",
        "ticket_granted",
        "ticket_waiting",
        "ticket_refused",
    }
    read = read_log(tmp_path / "telemetry", guard=tmp_path)
    assert read.unreadable_lines == 0
    assert not read.failed
    assert read.records


def test_a_step_over_a_thousand_processes_is_quick(tmp_path: Path) -> None:
    host = SyntheticGuardHost(total=512 * GIB, base=450 * GIB)
    for _ in range(10):
        root = host.spawn("pytest", memory=GIB)
        for _ in range(99):
            host.spawn("python", argv=("python", "-c", "x"), parent=root, memory=2**20)
    engine = engine_for(host, tmp_path)
    spent = []
    for _ in range(5):
        host.advance(2)
        before = time.perf_counter()
        rows = host.read()
        table = time.perf_counter() - before
        before = time.perf_counter()
        engine.step()
        spent.append(time.perf_counter() - before - table)
    assert len(rows) == 1000
    assert host.paused()
    assert sorted(spent)[2] < 0.5
    engine.close()


class _Forgetting(SyntheticGuardHost):
    forgotten: list[ProcessKey]

    def forget(self, key: ProcessKey) -> None:
        self.forgotten.append(key)


def test_the_control_is_told_of_a_held_process_that_ended(tmp_path: Path) -> None:
    host = _Forgetting(total=64 * GIB, base=15 * GIB)
    host.forgotten = []
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert new[1] in host.paused()
    host.exit(new[1])
    run(engine, host, 2)
    assert new[1] in host.forgotten
    engine.close()


def test_the_process_of_a_ticket_is_looked_at_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = pressed()
    engine = engine_for(host, tmp_path, GuardSettings(clear_s=4.0))
    engine.step()
    ticket = engine.request(TicketRequest(waiter="a" * 16)).ticket
    assert ticket is not None
    command = host.spawn("sh")
    asked: list[int | None] = []
    read = host.read

    def seen(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        asked.append(first)
        return read()

    monkeypatch.setattr(host, "read", seen)
    engine.renew(ticket.ticket_id, TicketRenewal(pid=command.pid, pid_start=command.started))
    assert asked == [command.pid]
    engine.close()


def test_the_log_is_not_written_under_the_short_lock(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    heavy(host, 22)
    engine = engine_for(host, tmp_path)
    blocked: list[str] = []

    def free(what: str) -> None:
        answered = threading.Event()

        def ask() -> None:
            engine.status()
            answered.set()

        threading.Thread(target=ask, daemon=True).start()
        if not answered.wait(1):
            blocked.append(what)

    write, resize = GuardLog.write, GuardLog.resize

    def slow_write(log: GuardLog, entry: LogEntry, *, urgent: bool) -> None:
        free(entry.kind)
        write(log, entry, urgent=urgent)

    def slow_resize(log: GuardLog, max_bytes: int) -> None:
        free("resize")
        resize(log, max_bytes)

    monkeypatch.setattr(GuardLog, "write", slow_write)
    monkeypatch.setattr(GuardLog, "resize", slow_resize)
    run(engine, host, 10)
    ticket = engine.request(TicketRequest(waiter="a" * 16)).ticket
    if ticket is not None:
        engine.end(ticket.ticket_id)
    engine.configure(CONFIG.model_copy(update={"enabled": False}))
    engine.close()
    assert not blocked


def test_no_beat_is_under_way_once_the_engine_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beating = threading.Event()
    late: list[bool] = []

    class Slow(Dog):
        def beat(self) -> None:
            if threading.current_thread().name != "guard-beat":
                return
            beating.set()
            time.sleep(0.3)
            late.append(not self.running)

    monkeypatch.setattr(engine_module, "_BEAT_S", 0.01)
    host = pressed(outlives_daemon=True)
    heavy(host)
    heavy(host, 22)
    engine = engine_for(host, tmp_path, watchdog=Slow())
    run(engine, host, 10)
    assert beating.wait(2)
    engine.close()
    finished = len(late)
    time.sleep(0.5)
    assert len(late) == finished
    assert not any(late)


def lowering(host: SyntheticGuardHost, path: Path, **more: Any) -> GuardEngine:
    config = GuardSettings.model_validate({"unmanaged_action": "deprioritise", **more})
    return engine_for(host, path, config)


def test_nothing_that_was_not_lowered_gets_another_priority(tmp_path: Path) -> None:
    host = pressed()
    root = host.spawn("node", memory=20 * GIB)
    older = host.spawn("ollama", parent=root, memory=20 * GIB)
    host.lower(older, nice=True)
    engine = lowering(host, tmp_path, act_on=["node"], protected_names=["precious"])
    run(engine, host, 4)
    assert host.niceness(root) == 5
    later = host.spawn("ollama", parent=root, memory=GIB)
    precious = host.spawn("precious", parent=root, memory=GIB)
    engine.close()
    assert [host.niceness(key) for key in (root, later)] == [0, 0]
    assert [host.niceness(key) for key in (older, precious)] == [10, 5]


def test_after_a_crash_the_journal_still_tells_who_is_left_alone(tmp_path: Path) -> None:
    host = pressed()
    root = host.spawn("node", memory=20 * GIB)
    older = host.spawn("ollama", parent=root, memory=20 * GIB)
    host.lower(older, nice=True)
    run(lowering(host, tmp_path, act_on=["node"]), host, 4)
    again = lowering(host, tmp_path, act_on=["node"])
    again.recover()
    assert (host.niceness(root), host.niceness(older)) == (0, 10)
    again.close()


def test_all_that_is_recorded_is_released_before_the_processes_are_listed(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused() == set(new)
    states: list[tuple[int, int]] = []
    read = host.read

    def seen(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        states.append((len(host.paused()), host.niceness(new[0])))
        return read(first=first)

    monkeypatch.setattr(host, "read", seen)
    engine.close()
    assert states == [(0, 0)]


def test_a_child_of_a_process_taken_over_gets_its_priority_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It appears in the list of a step, but not in that of the release before."""
    host = pressed()
    root = host.spawn("pytest", memory=40 * GIB)
    run(lowering(host, tmp_path), host, 4)
    host.refused.add(("restore", root.pid))
    engine = lowering(host, tmp_path)
    engine.recover()
    child = host.spawn("python", parent=root, memory=GIB)
    read, calls = host.read, [0]

    def every_other(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        calls[0] += 1
        if calls[0] % 2 == 0:
            raise ProbeError("no list")
        return read(first=first)

    monkeypatch.setattr(host, "read", every_other)
    run(engine, host, 2)
    monkeypatch.undo()
    assert root in engine._holds
    host.refused.clear()
    engine.close()
    assert (host.niceness(root), host.niceness(child)) == (0, 0)


def test_after_close_nothing_opens_the_log_again(tmp_path: Path) -> None:
    host = pressed()
    engine = engine_for(host, tmp_path)
    run(engine, host, 4)
    engine.close()
    size = (tmp_path / "guard-log.jsonl").stat().st_size
    engine._note("problem", urgent=True, reason="late")
    engine.configure(CONFIG.model_copy(update={"log_max_bytes": 2**20, "enabled": False}))
    engine.step()
    assert engine._log._fd is None
    assert (tmp_path / "guard-log.jsonl").stat().st_size == size


@pytest.mark.parametrize("crash", [False, True])
def test_a_child_that_was_put_back_is_no_heir_of_a_parent_that_was_not(
    tmp_path: Path, crash: bool
) -> None:
    host = pressed()
    root = host.spawn("pytest", memory=20 * GIB)
    child = host.spawn("python", parent=root, memory=20 * GIB)
    host._find(child).nice = 3
    engine = lowering(host, tmp_path)
    run(engine, host, 4)
    assert (host.niceness(root), host.niceness(child)) == (5, 5)
    host.refused.add(("restore", root.pid))
    if crash:
        engine = lowering(host, tmp_path)
        engine.recover()
    else:
        engine.configure(engine.settings.model_copy(update={"enabled": False}))
    assert (host.niceness(root), host.niceness(child)) == (5, 3)
    run(engine, host, 4)
    host.refused.clear()
    engine.close()
    assert (host.niceness(root), host.niceness(child)) == (0, 3)


@pytest.mark.parametrize("steps", [1, 2])
def test_who_is_left_alone_stays_so_when_an_earlier_record_is_taken_over(
    tmp_path: Path, steps: int
) -> None:
    host = pressed()
    root = host.spawn("node", memory=20 * GIB)
    older = host.spawn("ollama", parent=root, memory=20 * GIB)
    host.lower(older, nice=True)
    run(lowering(host, tmp_path, act_on=["node"]), host, 4)
    host.refused.add(("restore", root.pid))
    engine = lowering(host, tmp_path, act_on=["node"])
    engine.recover()
    run(engine, host, 2 * steps)
    assert root in engine._holds
    host.refused.clear()
    engine.close()
    assert (host.niceness(root), host.niceness(older)) == (0, 10)


def unrecovered(
    host: SyntheticGuardHost, path: Path, **more: Any
) -> tuple[GuardEngine, ProcessKey, ProcessKey]:
    """An engine that could not undo the lowering of an earlier run, the process that is
    still lowered, and its child that has to be left alone."""
    root = host.spawn("node", memory=20 * GIB)
    older = host.spawn("ollama", parent=root, memory=20 * GIB)
    host.lower(older, nice=True)
    run(lowering(host, path, act_on=["node"]), host, 4)
    host.refused.add(("restore", root.pid))
    engine = lowering(host, path, act_on=["node"], **more)
    engine.recover()
    assert (host.niceness(root), host.niceness(older)) == (5, 10)
    return engine, root, older


def test_who_is_left_alone_stays_so_at_a_close_after_a_failed_recovery(tmp_path: Path) -> None:
    host = pressed()
    engine, root, older = unrecovered(host, tmp_path)
    host.refused.clear()
    engine.close()
    assert (host.niceness(root), host.niceness(older)) == (0, 10)


def test_who_is_left_alone_stays_so_if_the_first_list_cannot_be_read(tmp_path: Path) -> None:
    host = pressed()
    engine, root, older = unrecovered(host, tmp_path)
    host.fail_table = ProbeError("no list")
    run(engine, host, 2)
    host.fail_table = None
    host.refused.clear()
    run(engine, host, 2)
    engine.close()
    assert (host.niceness(root), host.niceness(older)) == (0, 10)


def test_who_is_left_alone_stays_so_after_a_restart_with_the_guard_off(tmp_path: Path) -> None:
    host = pressed()
    engine, root, older = unrecovered(host, tmp_path, enabled=False)
    run(engine, host, 4)
    recorded = {each.key for each in holds.Journal(tmp_path / holds.FILE_NAME).load()[0]}
    host.refused.clear()
    engine.close()
    assert (host.niceness(root), host.niceness(older)) == (0, 10)
    assert recorded == {root, older}


def test_who_is_left_alone_stays_so_if_a_list_misses_it_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = pressed()
    engine, _, older = unrecovered(host, tmp_path)
    read = host.read

    def without(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        return tuple(row for row in read(first=first) if row.key != older)

    with monkeypatch.context() as patch:
        patch.setattr(host, "read", without)
        run(engine, host, 2)
    assert older in engine._apart
    run(engine, host, 2)
    host.exit(older)
    run(engine, host, 2)
    assert engine._apart == {}
    engine.close()


def test_who_is_left_alone_stays_so_if_a_list_misses_its_lowered_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = pressed()
    engine, root, older = unrecovered(host, tmp_path)
    read = host.read

    def without(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        return tuple(row for row in read(first=first) if row.key != root)

    with monkeypatch.context() as patch:
        patch.setattr(host, "read", without)
        run(engine, host, 4)
    host.refused.clear()
    engine.close()
    assert (host.niceness(root), host.niceness(older)) == (0, 10)


def test_who_is_left_alone_stays_so_after_a_crash_if_a_list_misses_one_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one that is missing is neither lowered by us nor recorded."""
    host = pressed()
    root = host.spawn("node", memory=40 * GIB)
    engine = lowering(host, tmp_path, act_on=["node"], protected_names=["precious"])
    run(engine, host, 4)
    between = host.spawn("pytest", parent=root, memory=GIB)
    precious = host.spawn("precious", parent=between, memory=GIB)
    run(engine, host, 2)
    assert precious in engine._apart
    assert between not in engine._apart.keys() | engine._holds.keys()
    read = host.read

    def without(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        return tuple(row for row in read(first=first) if row.key != between)

    with monkeypatch.context() as patch:
        patch.setattr(host, "read", without)
        run(engine, host, 4)
    again = lowering(host, tmp_path, act_on=["node"])
    again.recover()
    assert [host.niceness(key) for key in (root, between, precious)] == [0, 0, 5]
    again.close()


@pytest.mark.parametrize("how", ["refused", "garbled"])
@pytest.mark.parametrize("which", ["root", "between", "precious"])
def test_who_is_left_alone_stays_so_after_a_crash_if_one_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, how: str
) -> None:
    """The lowered process, one between that is not recorded, or the one left alone."""
    host = pressed()
    root = host.spawn("node", memory=40 * GIB)
    engine = lowering(host, tmp_path, act_on=["node"], protected_names=["precious"])
    run(engine, host, 4)
    between = host.spawn("pytest", parent=root, memory=GIB)
    precious = host.spawn("precious", parent=between, memory=GIB)
    run(engine, host, 2)
    assert precious in engine._apart
    hidden = {"root": root, "between": between, "precious": precious}[which]
    unreadable(tmp_path / "proc", [hidden], how)
    host.refused.add(("restore", hidden.pid))
    with monkeypatch.context() as patch:
        missing(host, patch, tmp_path / "proc", [hidden])
        run(engine, host, 4)
    host.refused.clear()
    assert precious in engine._apart
    again = lowering(host, tmp_path, act_on=["node"])
    again.recover()
    assert [host.niceness(key) for key in (root, between, precious)] == [0, 0, 5]
    again.close()


def test_what_an_unrecovered_process_started_is_not_left_alone_below_a_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child appears in the list of a step, but not in that of the release before."""
    host = pressed()
    root = host.spawn("node", memory=20 * GIB)
    child = host.spawn("ollama", parent=root, memory=20 * GIB)
    run(lowering(host, tmp_path, act_on=["model_server"], renice=True), host, 4)
    assert (host.niceness(root), host.niceness(child)) == (0, 10)
    host.refused.add(("restore", child.pid))
    engine = lowering(host, tmp_path, act_on=["node"], renice=True)
    engine.recover()
    grandchild = host.spawn("python", parent=child, memory=GIB)
    read, calls = host.read, [0]

    def every_other(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        calls[0] += 1
        if calls[0] % 2 == 0:
            raise ProbeError("no list")
        return read(first=first)

    with monkeypatch.context() as patch:
        patch.setattr(host, "read", every_other)
        run(engine, host, 2)
    assert root in engine._holds
    assert [each.key for each in engine._unrecovered] == [child]
    assert [host.niceness(key) for key in (root, child, grandchild)] == [10, 10, 10]
    host.refused.clear()
    engine.close()
    assert [host.niceness(key) for key in (root, child, grandchild)] == [0, 0, 0]


def test_an_earlier_parent_that_is_released_leaves_a_child_taken_over_alone(
    tmp_path: Path,
) -> None:
    host = pressed()
    root = host.spawn("node", memory=20 * GIB)
    child = host.spawn("ollama", parent=root, memory=20 * GIB)
    host._find(child).nice = 3
    both = ["node", "model_server"]
    run(lowering(host, tmp_path, act_on=both), host, 4)
    host.refused |= {("restore", root.pid), ("restore", child.pid)}
    engine = lowering(host, tmp_path, act_on=["model_server"])
    engine.recover()
    run(engine, host, 2)
    assert child in engine._holds
    host.refused.clear()
    run(engine, host, 2)
    assert (host.niceness(root), host.niceness(child)) == (0, 5)
    engine.close()
    assert (host.niceness(root), host.niceness(child)) == (0, 3)


def test_who_failed_to_be_lowered_and_was_paused_is_still_left_alone(tmp_path: Path) -> None:
    host = pressed()
    host.spawn("pytest", memory=GIB)
    root = host.spawn("pytest", memory=20 * GIB)
    child = host.spawn("python", parent=root, memory=20 * GIB)
    host._find(child).nice = 3
    host.refused.add(("lower", child.pid))
    engine = engine_for(host, tmp_path, watchdog=Dog())
    run(engine, host, 10)
    assert host.paused() == {root, child}
    assert child in engine._apart
    engine.close()
    assert (host.niceness(root), host.niceness(child)) == (0, 3)


def test_only_what_is_near_a_lowered_process_is_recorded_as_left_alone(tmp_path: Path) -> None:
    host = pressed()
    host.spawn("cargo", memory=20 * GIB)
    root = host.spawn("pytest", memory=20 * GIB)
    for _ in range(5):
        host.spawn("python", parent=root, memory=GIB)
    engine = lowering(host, tmp_path)
    run(engine, host, 4)
    assert len(engine._holds) == 7
    engine.configure(engine.settings.model_copy(update={"act_on": ("compiler",)}))
    run(engine, host, 2)
    assert (len(engine._holds), engine._apart) == (1, {})
    engine.close()
    assert holds.Journal(tmp_path / holds.FILE_NAME).load() == ((), None)


def test_a_lowering_that_fails_leaves_no_record_behind(tmp_path: Path) -> None:
    host = pressed()
    root = host.spawn("pytest", memory=40 * GIB)
    host.refused.add(("lower", root.pid))
    engine = lowering(host, tmp_path)
    run(engine, host, 2)
    assert engine.status().problems
    engine.close()
    assert holds.Journal(tmp_path / holds.FILE_NAME).load() == ((), None)


def _left_paused(host: SyntheticGuardHost, path: Path) -> tuple[set[ProcessKey], holds.Journal]:
    """A run that ended without a close, with a tree of three paused."""
    heavy(host)
    new = heavy(host, 22)
    run(engine_for(host, path), host, 10)
    journal = holds.Journal(path / holds.FILE_NAME)
    assert host.paused() == set(new)
    assert len(journal.load()[0]) == 6
    return set(new), journal


def _unreadable_journal(patch: pytest.MonkeyPatch) -> None:
    opened = hostos.open_private

    def refused(path: Path, flags: int, feature: str) -> int:
        if path.name == holds.FILE_NAME and not flags & (os.O_WRONLY | os.O_RDWR):
            raise OSError(errno.EMFILE, "Too many open files")
        return opened(path, flags, feature)

    patch.setattr(hostos, "open_private", refused)


@pytest.mark.parametrize("enabled", [True, False])
def test_a_journal_that_could_not_be_read_at_the_start_is_read_later(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    _, journal = _left_paused(host, tmp_path)
    engine = lowering(host, tmp_path, enabled=enabled)
    with monkeypatch.context() as patch:
        _unreadable_journal(patch)
        engine.recover()
    assert len(journal.load()[0]) == 6
    run(engine, host, 10)
    assert not host.paused()
    engine.close()
    assert not host.paused()
    assert journal.load() == ((), None)


def test_a_close_reads_a_journal_that_could_not_be_read_at_the_start(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, journal = _left_paused(host, tmp_path)
    engine = lowering(host, tmp_path)
    with monkeypatch.context() as patch:
        _unreadable_journal(patch)
        engine.recover()
    engine.close()
    assert not host.paused()
    assert journal.load() == ((), None)


def test_a_journal_that_was_never_read_is_never_replaced(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new, journal = _left_paused(host, tmp_path)
    before = journal.path.read_bytes()
    engine = lowering(host, tmp_path)
    host.calls.clear()
    with monkeypatch.context() as patch:
        _unreadable_journal(patch)
        engine.recover()
        run(engine, host, 10)
        assert any("cannot be read" in each for each in engine.status().problems)
        engine.close()
    assert journal.path.read_bytes() == before
    assert not host.calls
    assert host.paused() == new
    again = lowering(host, tmp_path)
    again.recover()
    assert not host.paused()
    again.close()


@pytest.mark.parametrize("action", ["stop", "pause", "deprioritise"])
def test_nothing_is_changed_or_asked_until_the_journal_was_read(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([])
    before = journal.path.read_bytes()
    heavy(host, 24)
    new = heavy(host, 22)
    config = GuardSettings.model_validate(
        {"unmanaged_action": action, "declared_action": "idle", "stop_after_s": 6.0}
    )
    dog = Dog()
    engine = engine_for(host, tmp_path, config, watchdog=dog)
    with monkeypatch.context() as patch:
        _unreadable_journal(patch)
        engine.recover()
        asked = run(engine, host, 30)
        assert not host.calls
        assert all(host.alive(key) for key in new)
        assert set(asked) == {None}
        status = engine.status()
        assert status.level == "critical"
        assert status.trees
        assert status.relief is None
        assert not status.held
        assert any("cannot be read" in each for each in status.problems)
        assert not any(entry.kind in ("decision", "relief") for entry in engine.entries(100))
    assert not dog.starts
    assert journal.path.read_bytes() == before
    assert "idle" in run(engine, host, 30)
    assert host.calls
    engine.close()


def _refused_recovery(
    path: Path,
) -> tuple[SyntheticGuardHost, ProcessKey, holds.Journal]:
    """A run that ended with one process paused, which cannot be resumed for now."""
    host = pressed(outlives_daemon=True)
    key = host.spawn("pytest")
    host.pause(key)
    journal = holds.Journal(path / holds.FILE_NAME)
    journal.save([holds.Hold(key, host.boot_id(), paused=True)])
    host.refused.add(("resume", key.pid))
    return host, key, journal


def _owner(path: Path) -> str:
    return (path / holds.LOCK_NAME).read_text(encoding="ascii")


def _owner_after_the_lock(path: Path) -> str:
    """All but its first byte. The lock is on that one, and on Windows nobody but its holder
    can read what is locked, not even the same process through another handle."""
    with (path / holds.LOCK_NAME).open("rb", buffering=0) as handle:
        handle.seek(1)
        return handle.read().decode("ascii")


def _daemon_lost(
    host: SyntheticGuardHost, journal: holds.Journal, owner: str, earlier: str | None = None
) -> None:
    """What the watchdog of ``owner`` does then, once processes can be resumed again."""
    host.refused.clear()
    more: dict[str, Any] = {} if earlier is None else {"earlier": earlier}
    watchdog.watch(journal.path, host.host, io.BytesIO(b""), owner, **more)


def test_a_watchdog_guards_what_recovery_could_not_resume_before_the_journal_changes_hands(
    tmp_path: Path,
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    owners: list[str] = []

    class Noting(Dog):
        def ensure(self) -> bool:
            owners.append(_owner(tmp_path))
            return super().ensure()

    dog = Noting()
    engine = engine_for(host, tmp_path, watchdog=dog)
    engine.recover()
    assert host.paused() == {key}
    assert dog.alive()
    assert owners[0] == journal.owner
    assert _owner(tmp_path) != journal.owner
    _daemon_lost(host, journal, journal.owner)
    assert host.paused() == {key}
    _daemon_lost(host, journal, _owner(tmp_path))
    assert not host.paused()


def _full(monkeypatch: pytest.MonkeyPatch, *, lock_too: bool = False) -> None:
    """No new file can be written, and with ``lock_too`` the owner cannot change either."""
    original = hostos.open_private

    def opened(path: Path, flags: int, feature: str) -> int:
        new = path.name.startswith(".guard-held-")
        if new or (lock_too and path.name == holds.LOCK_NAME and flags & os.O_CREAT):
            raise OSError(errno.ENOSPC, "No space left on device")
        return original(path, flags, feature)

    monkeypatch.setattr(hostos, "open_private", opened)


@pytest.mark.parametrize("steps", [0, 2])
@pytest.mark.parametrize("fault", ["boot", "disk"])
def test_a_new_watchdog_can_release_an_earlier_pause_though_nothing_could_be_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, steps: int
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    before = journal.path.read_bytes()
    dog = Dog()
    engine = engine_for(host, tmp_path, watchdog=dog)

    def broken() -> str:
        raise ProbeError("not now")

    with monkeypatch.context() as patch:
        if fault == "boot":
            patch.setattr(host, "boot_id", broken)
        else:
            _full(patch)
        engine.recover()
        run(engine, host, 2 * steps)
    assert host.paused() == {key}
    assert dog.alive()
    assert journal.path.read_bytes() == before
    _daemon_lost(host, journal, journal.owner)
    assert host.paused() == {key}
    _daemon_lost(host, journal, engine._journal.owner)
    assert not host.paused()


def test_a_new_watchdog_releases_for_the_run_before_while_the_journal_cannot_be_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    dog = Dog()
    engine = engine_for(host, tmp_path, watchdog=dog)
    with monkeypatch.context() as patch:
        _full(patch, lock_too=True)
        engine.recover()
    assert host.paused() == {key}
    assert dog.alive()
    assert _owner(tmp_path) == journal.owner
    assert any("cannot be taken over" in each for each in engine.status().problems)
    _daemon_lost(host, journal, engine._journal.owner, journal.owner)
    assert not host.paused()


def test_a_watchdog_that_may_release_for_the_run_before_leaves_a_later_run_alone(
    tmp_path: Path,
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    second, third = holds.Journal(journal.path), holds.Journal(journal.path)
    third.save([holds.Hold(key, host.boot_id(), paused=True)])
    _daemon_lost(host, journal, second.owner, journal.owner)
    assert host.paused() == {key}


@pytest.mark.parametrize("fault", ["once", "rest", "undo"])
def test_a_short_write_of_the_owner_leaves_no_pause_that_no_watchdog_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """The rest can be written, or only the owner before can be put back, or not even that."""
    host, key, journal = _refused_recovery(tmp_path)
    dog = Dog()
    engine = engine_for(host, tmp_path, watchdog=dog)
    own = engine._journal.owner
    write = os.write
    cut: list[int] = []

    def short(fd: int, data: bytes) -> int:
        if data == own.encode() and not (cut and fault == "once"):
            cut.append(fd)
            return write(fd, data[:10])
        failing = fault == "undo" or (fault == "rest" and own.encode().endswith(data))
        if cut and data and failing:
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(fd, data)

    with monkeypatch.context() as patch:
        _full(patch)
        patch.setattr(os, "write", short)
        engine.recover()
    assert cut
    assert host.paused() == {key}
    assert dog.alive()
    if fault != "undo":
        assert _owner(tmp_path) == (own if fault == "once" else journal.owner)
    _daemon_lost(host, journal, own, journal.owner)
    assert not host.paused()


def test_a_claim_that_was_cut_short_is_finished_at_the_next_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    engine = engine_for(host, tmp_path, watchdog=Dog())
    own = engine._journal.owner
    write = os.write
    cut: list[int] = []

    def short(fd: int, data: bytes) -> int:
        if data == own.encode():
            cut.append(fd)
            return write(fd, data[:10])
        if cut:
            raise OSError(errno.ENOSPC, "No space left on device")
        return write(fd, data)

    with monkeypatch.context() as patch:
        _full(patch)
        patch.setattr(os, "write", short)
        engine.recover()
    assert _owner(tmp_path) == own[:10] + journal.owner[10:]
    run(engine, host, 2)
    assert host.paused() == {key}
    assert _owner(tmp_path) == own


def _damage(path: Path, how: str) -> bytes:
    """What the lock file holds once it was damaged ``how``."""
    lock = path / holds.LOCK_NAME
    token = lock.read_bytes()
    found = {
        "one byte": token[:7] + b"\xff" + token[8:],
        "printable": token[:7] + b"~" + token[8:],
        "zeros": bytes(len(token)),
        "too long": b"\xff" * 70,
        "cut short": token[:7],
        "empty": b"",
    }[how]
    lock.write_bytes(found)
    return found


DAMAGES = ("one byte", "printable", "zeros", "too long", "cut short", "empty")


@pytest.mark.parametrize("ending", ["release", "step", "close"])
@pytest.mark.parametrize("how", DAMAGES)
def test_a_daemon_that_was_overtaken_changes_nothing_once_the_lock_is_damaged(
    host: SyntheticGuardHost, tmp_path: Path, how: str, ending: str
) -> None:
    """It has not noticed the takeover before the token of the later one was damaged."""
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused() == set(new)
    later = holds.Journal(tmp_path / holds.FILE_NAME)
    later.save(later.load()[0])
    damaged = _damage(tmp_path, how)
    listed = _bytes(tmp_path)
    host.calls.clear()
    if ending == "release":
        engine._release_all()
    elif ending == "step":
        run(engine, host, 200)
    engine.close()
    assert host.paused() == set(new)
    assert not host.calls
    assert _bytes(tmp_path) == listed
    assert (tmp_path / holds.LOCK_NAME).read_bytes() == damaged


@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("how", DAMAGES)
def test_a_new_daemon_takes_over_from_a_damaged_lock_and_leaves_nothing_paused(
    tmp_path: Path, how: str, refused: bool
) -> None:
    """Also if the process cannot be resumed until the journal was taken over."""
    host, key, journal = _refused_recovery(tmp_path)
    _damage(tmp_path, how)
    if not refused:
        host.refused.clear()
    engine = engine_for(host, tmp_path, watchdog=Dog())
    engine.recover()
    assert _owner(tmp_path) == engine._journal.owner
    assert host.paused() == ({key} if refused else set())
    host.refused.clear()
    run(engine, host, 2)
    assert not host.paused()
    assert journal.load() == ((), None)
    assert not engine.status().problems or refused
    engine.close()


@pytest.mark.parametrize("how", DAMAGES)
def test_a_daemon_that_took_over_from_a_damaged_lock_pauses_and_resumes(
    host: SyntheticGuardHost, tmp_path: Path, how: str
) -> None:
    holds.Journal(tmp_path / holds.FILE_NAME).save([])
    _damage(tmp_path, how)
    old, new = heavy(host), heavy(host, 22)
    engine = engine_for(host, tmp_path)
    engine.recover()
    run(engine, host, 10)
    assert host.paused() == set(new)
    assert _owner(tmp_path) == engine._journal.owner
    for key in old:
        host.exit(key)
    run(engine, host, 40)
    assert not host.paused()
    assert _owner(tmp_path) == engine._journal.owner
    engine.close()


@pytest.mark.parametrize("how", [*DAMAGES, "gone"])
def test_what_a_daemon_with_a_damaged_lock_left_paused_is_resumed_by_the_next(
    host: SyntheticGuardHost, tmp_path: Path, how: str
) -> None:
    """Nobody overtook it, but it cannot tell, so it leaves all as it is."""
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    if how == "gone":
        (tmp_path / holds.LOCK_NAME).unlink()
    else:
        _damage(tmp_path, how)
    run(engine, host, 4)
    engine.close()
    assert host.paused() == set(new)
    following = engine_for(host, tmp_path)
    following.recover()
    assert not host.paused()
    assert _owner(tmp_path) == following._journal.owner
    following.close()


def test_a_real_watchdog_starts_for_what_a_damaged_lock_left_paused(tmp_path: Path) -> None:
    """The name of what is in a damaged lock need not be one that a command line can hold."""
    host, key, _ = _refused_recovery(tmp_path)
    _damage(tmp_path, "zeros")
    engine = engine_for(host, tmp_path)
    engine.recover()
    assert engine._watchdog.alive()
    assert _owner(tmp_path) == engine._journal.owner
    assert host.paused() == {key}
    host.refused.clear()
    run(engine, host, 2)
    assert not host.paused()
    engine.close()


@pytest.mark.parametrize("how", DAMAGES)
def test_the_watchdog_is_never_told_the_name_in_a_damaged_lock(tmp_path: Path, how: str) -> None:
    host, _, _ = _refused_recovery(tmp_path)
    _damage(tmp_path, how)
    told: list[str | None] = []

    class Told(Dog):
        def ensure(self) -> bool:
            told.append(engine._watched_for())
            return super().ensure()

    engine = engine_for(host, tmp_path, watchdog=Told())
    engine.recover()
    assert told
    assert not any(told)
    engine.close()


class _Stopped:
    """A real process that a run of the daemon left stopped, and the next daemon, which
    cannot resume it for now."""

    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = path / holds.FILE_NAME
        self.patch = monkeypatch
        self.hosts: list[GuardHost] = []
        self.child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        first = self.host()
        self.key = next(row.key for row in first.table.read() if row.key.pid == self.child.pid)
        self.records = [holds.Hold(self.key, first.table.boot_id(), paused=True)]
        self.first = holds.Journal(self.path)
        self.first.save(self.records)
        first.control.pause(self.key)
        assert self.waits_for(stopped=True)
        self.second = self.host()
        self.refuse(True)
        self.engine = GuardEngine(self.second, CONFIG, path)

    def host(self) -> GuardHost:
        found = host_for_this_system()
        assert found is not None
        self.hosts.append(found)
        return found

    def refuse(self, refused: bool) -> None:
        resume = self.hosts[0].control.resume

        def refusing(key: ProcessKey) -> None:
            if refused:
                raise ControlError("not now")
            resume(key)

        self.patch.setattr(self.second.control, "resume", refusing)

    def blind(self) -> None:
        def broken() -> str:
            raise ProbeError("not now")

        self.patch.setattr(self.second.table, "boot_id", broken)

    def later_daemon(self) -> holds.Journal:
        """It resumes the process, takes the journal over and stops the process again."""
        later, control = holds.Journal(self.path), self.hosts[0].control
        control.resume(self.key)
        assert self.waits_for(stopped=False)
        later.save(self.records)
        control.pause(self.key)
        assert self.waits_for(stopped=True)
        return later

    def stopped(self) -> bool:
        stat = Path(f"/proc/{self.child.pid}/stat").read_text(encoding="utf-8")
        return stat.rpartition(")")[2].split()[0] == "T"

    def waits_for(self, *, stopped: bool) -> bool:
        deadline = time.monotonic() + 5
        while self.stopped() != stopped and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.stopped() == stopped

    def end(self) -> None:
        self.child.kill()
        self.child.wait()
        self.engine.close()
        for each in self.hosts:
            each.control.close()


@pytest.fixture
def left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stopped]:
    if not sys.platform.startswith("linux"):
        pytest.skip("reads the state from /proc")
    found = _Stopped(tmp_path, monkeypatch)
    yield found
    found.end()


@pytest.mark.parametrize("blind", [True, False])
@pytest.mark.parametrize("watched", [True, False])
def test_a_daemon_that_ends_leaves_the_pause_of_a_later_one_alone(
    left: _Stopped, blind: bool, watched: bool
) -> None:
    left.engine.recover()
    assert left.first.named() == left.engine._journal.owner
    dog = left.engine._watchdog
    assert isinstance(dog, watchdog.Watchdog)
    assert dog.alive()
    if not watched:
        process = dog._process
        assert process is not None
        process.kill()
        process.wait()
    later = left.later_daemon()
    left.refuse(False)
    if blind:
        left.blind()
    left.engine.close()
    assert left.stopped()
    assert left.first.named() == later.owner


def test_a_daemon_with_pauses_of_its_own_does_not_take_the_journal_back_when_it_ends(
    tmp_path: Path,
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    heavy(host, 24)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path, watchdog=Dog())
    engine.recover()
    run(engine, host, 10)
    assert host.paused() == {key, *new}
    later = holds.Journal(journal.path)
    records = later.load()[0]
    later.save(records)
    host.refused.clear()
    engine.close()
    assert host.paused() == {key, *new}
    assert _owner(tmp_path) == later.owner
    assert later.load()[0] == records


def _bytes(path: Path) -> bytes:
    return (path / holds.FILE_NAME).read_bytes()


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("steps", [0, 5])
def test_a_superseded_daemon_takes_nothing_back(
    host: SyntheticGuardHost, tmp_path: Path, inherited: bool, steps: int
) -> None:
    """Also one that started with an empty journal, or has undone all that it inherited."""
    if inherited:
        new, _ = _left_paused(host, tmp_path)
    else:
        heavy(host)
        new = set(heavy(host, 22))
    first = engine_for(host, tmp_path)
    first.recover()
    assert not host.paused()
    run(first, host, 10)
    assert host.paused() == new
    second = engine_for(host, tmp_path)
    second.recover()
    assert not host.paused()
    run(second, host, 10)
    assert host.paused() == new
    owner, listed = _owner(tmp_path), _bytes(tmp_path)
    assert owner == second._journal.owner
    host.calls.clear()
    assert set(run(first, host, 2 * steps)) <= {None}
    first.close()
    assert not host.calls
    assert host.paused() == new
    assert _owner(tmp_path) == owner
    assert _bytes(tmp_path) == listed
    second.close()
    assert not host.paused()


@pytest.mark.parametrize("action", ["stop", "pause", "deprioritise"])
def test_a_daemon_that_never_held_anything_changes_nothing_once_another_took_over(
    host: SyntheticGuardHost, tmp_path: Path, action: str
) -> None:
    config = GuardSettings.model_validate(
        {"unmanaged_action": action, "declared_action": "idle", "stop_after_s": 6.0}
    )
    engine = engine_for(host, tmp_path, config)
    engine.recover()
    later = holds.Journal(tmp_path / holds.FILE_NAME)
    later.save([])
    heavy(host, 24)
    heavy(host, 22)
    assert set(run(engine, host, 30)) == {None}
    assert not host.calls
    assert any("another guard has taken over" in each for each in engine.status().problems)
    engine.close()
    assert _owner(tmp_path) == later.owner


def test_a_daemon_that_drops_what_it_inherited_does_not_take_the_journal_in_the_same_step(
    tmp_path: Path,
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    dog = Dog()
    dog.works = False
    engine = engine_for(host, tmp_path, watchdog=dog)
    engine.recover()
    later = holds.Journal(journal.path)
    later.save(journal.load()[0])
    listed = _bytes(tmp_path)
    heavy(host, 24)
    heavy(host, 22)
    dog.works = True
    host.refused.clear()
    run(engine, host, 10)
    engine.close()
    assert host.paused() == {key}
    assert _owner(tmp_path) == later.owner
    assert _bytes(tmp_path) == listed


@pytest.mark.parametrize("ending", ["step", "close"])
def test_a_superseded_daemon_releases_what_the_later_one_knows_nothing_of(
    host: SyntheticGuardHost, tmp_path: Path, ending: str
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    assert host.paused() == set(new)
    later = holds.Journal(tmp_path / holds.FILE_NAME)
    records = {each.key: each for each in later.load()[0]}
    later.save([records[new[0]], replace(records[new[1]], paused=False)])
    listed = _bytes(tmp_path)
    if ending == "step":
        run(engine, host, 2)
    else:
        engine.close()
    assert host.paused() == {new[0]}
    assert host.niceness(new[2]) == 0
    assert _owner(tmp_path) == later.owner
    assert _bytes(tmp_path) == listed


def test_a_superseded_daemon_waits_until_it_can_tell_what_the_later_one_holds(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    run(engine, host, 10)
    holds.Journal(tmp_path / holds.FILE_NAME).save([])
    with monkeypatch.context() as patch:
        _unreadable_journal(patch)
        run(engine, host, 4)
        assert host.paused() == set(new)
    host.refused.add(("resume", new[1].pid))
    run(engine, host, 2)
    assert host.paused() == {new[1]}
    host.refused.clear()
    run(engine, host, 2)
    assert not host.paused()


@pytest.mark.parametrize("change", ["inherited", "pause", "resume"])
def test_no_daemon_can_take_over_while_a_process_is_changed(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    if change == "inherited":
        _left_paused(host, tmp_path)
    else:
        heavy(host)
        heavy(host, 22)
    engine = engine_for(host, tmp_path)
    if change == "resume":
        run(engine, host, 10)
    monkeypatch.setattr(holds, "_LOCK_WAIT_S", 0.0)
    tried: list[str] = []
    act = host._act

    def meanwhile(action: str, key: ProcessKey) -> Any:
        if action in ("pause", "resume"):
            tried.append(action)
            with pytest.raises(BlockingIOError):
                holds.Journal(tmp_path / holds.FILE_NAME).claim()
        return act(action, key)

    monkeypatch.setattr(host, "_act", meanwhile)
    if change == "inherited":
        engine.recover()
    elif change == "pause":
        run(engine, host, 10)
    else:
        engine.close()
    times = 6 if change == "inherited" else 3
    assert tried == ["pause" if change == "pause" else "resume"] * times


def test_a_daemon_that_is_overtaken_between_two_pauses_stops_and_releases_the_first(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy(host)
    new = heavy(host, 22)
    engine = engine_for(host, tmp_path)
    later = holds.Journal(tmp_path / holds.FILE_NAME)
    change = engine._change

    def overtaken(on: GuardHost, key: ProcessKey, pause: bool, *more: Any) -> None:
        change(on, key, pause, *more)
        if pause and later.named() != later.owner:
            later.save([])

    monkeypatch.setattr(engine, "_change", overtaken)
    run(engine, host, 10)
    turns = [each for each in host.calls if each.action in ("pause", "resume")]
    assert [each.key for each in turns if each.action == "pause"] == new[:1]
    assert not host.paused()
    assert _owner(tmp_path) == later.owner
    assert later.load() == ((), None)


STOPPING = GuardSettings.model_validate(
    {"unmanaged_action": "stop", "declared_action": "idle", "stop_after_s": 4.0}
)


def _ended(host: SyntheticGuardHost) -> list[ProcessKey]:
    return [each.key for each in host.calls if each.action == "terminate"]


def test_a_daemon_that_is_overtaken_while_it_ends_a_tree_ends_no_more_of_it(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = heavy(host, 45)
    engine = engine_for(host, tmp_path, STOPPING)
    engine.recover()
    later = holds.Journal(tmp_path / holds.FILE_NAME)
    end = host.terminate
    threads: list[threading.Thread] = []

    def overtaken(key: ProcessKey) -> None:
        """The later one waits for the lock, if this run has it, and gets it right after."""
        end(key)
        if not threads:
            threads.append(threading.Thread(target=later.save, args=([],)))
            threads[0].start()
            threads[0].join(0.2)

    kept = holds.Journal.kept

    @contextmanager
    def one_by_one(journal: holds.Journal, *more: Any) -> Iterator[None]:
        for each in threads:
            each.join()
        with kept(journal, *more):
            yield

    monkeypatch.setattr(host, "terminate", overtaken)
    monkeypatch.setattr(holds.Journal, "kept", one_by_one)
    run(engine, host, 20)
    assert _ended(host) == new[:1]
    assert _owner(tmp_path) == later.owner
    engine.close()


def test_no_daemon_can_take_over_while_a_process_is_ended(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = heavy(host, 45)
    engine = engine_for(host, tmp_path, STOPPING)
    engine.recover()
    monkeypatch.setattr(holds, "_LOCK_WAIT_S", 0.0)
    act = host._act

    def meanwhile(action: str, key: ProcessKey) -> Any:
        if action == "terminate":
            assert _owner_after_the_lock(tmp_path) == engine._journal.owner[1:]
            with pytest.raises(BlockingIOError):
                holds.Journal(tmp_path / holds.FILE_NAME).claim()
        return act(action, key)

    monkeypatch.setattr(host, "_act", meanwhile)
    run(engine, host, 20)
    assert _ended(host) == new
    engine.close()


def test_a_tree_is_ended_once_the_journal_could_be_taken_over(
    host: SyntheticGuardHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new = heavy(host, 45)
    engine = engine_for(host, tmp_path, STOPPING)
    engine.recover()
    with monkeypatch.context() as patch:
        _full(patch, lock_too=True)
        run(engine, host, 20)
        assert not _ended(host)
    run(engine, host, 10)
    assert _ended(host) == new
    engine.close()


def _paused_after_the_look(
    host: SyntheticGuardHost, path: Path
) -> tuple[GuardEngine, holds.Journal, ProcessKey]:
    """A daemon that found an empty journal, whose owner has paused something since."""
    earlier = holds.Journal(path / holds.FILE_NAME)
    earlier.save([])
    engine = engine_for(host, path, watchdog=Dog())
    engine.recover()
    key = host.spawn("pytest")
    earlier.save([holds.Hold(key, host.boot_id(), paused=True)])
    host.pause(key)
    return engine, earlier, key


@pytest.mark.parametrize("ending", ["lost", "step"])
def test_what_the_run_before_paused_after_its_journal_was_read_is_not_forgotten(
    tmp_path: Path, ending: str
) -> None:
    host = pressed(outlives_daemon=True)
    engine, earlier, key = _paused_after_the_look(host, tmp_path)
    listed = _bytes(tmp_path)
    assert not engine._save()
    assert _owner(tmp_path) == earlier.owner
    assert _bytes(tmp_path) == listed
    assert host.paused() == {key}
    if ending == "lost":
        _daemon_lost(host, earlier, earlier.owner)
    else:
        run(engine, host, 2)
        assert _owner(tmp_path) == engine._journal.owner
        assert earlier.load() == ((), None)
    assert not host.paused()
    engine.close()


def test_a_daemon_that_reads_the_journal_again_takes_it_from_no_later_one(tmp_path: Path) -> None:
    host = pressed(outlives_daemon=True)
    engine, earlier, key = _paused_after_the_look(host, tmp_path)
    assert not engine._save()
    later = holds.Journal(earlier.path)
    later.save(earlier.load()[0])
    listed = _bytes(tmp_path)
    run(engine, host, 6)
    engine.close()
    assert host.paused() == {key}
    assert _owner(tmp_path) == later.owner
    assert _bytes(tmp_path) == listed


def test_a_real_process_paused_after_the_journal_was_read_runs_again(left: _Stopped) -> None:
    """The daemon before is still alive when the next one starts, and dies later."""
    control = left.hosts[0].control
    control.resume(left.key)
    left.first.save([])
    left.refuse(False)
    left.engine.recover()
    left.first.save(left.records)
    control.pause(left.key)
    assert left.waits_for(stopped=True)
    left.engine._save()
    assert left.first.load() == (tuple(left.records), None)
    watchdog.watch(left.path, left.host(), io.BytesIO(b""), left.first.owner)
    assert left.waits_for(stopped=False)


def _before_the_takeover(patch: pytest.MonkeyPatch, act: Callable[[], None]) -> None:
    """Has ``act`` done right before the journal is asked for the first time to change hands."""
    original = holds.Journal._locked
    done: list[bool] = []

    @contextmanager
    def locked(journal: holds.Journal, flags: int, wait_s: float) -> Iterator[int]:
        if flags & os.O_CREAT and not done:
            done.append(True)
            act()
        with original(journal, flags, wait_s) as fd:
            yield fd

    patch.setattr(holds.Journal, "_locked", locked)


def test_a_real_process_paused_after_its_record_was_released_runs_again(
    left: _Stopped, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run before has saved the record, and pauses only once the next one released it."""
    control = left.hosts[0].control
    control.resume(left.key)
    assert left.waits_for(stopped=False)
    left.refuse(False)
    paused: list[bool] = []

    def pause() -> None:
        with left.first.kept("", 1.0):
            control.pause(left.key)
        paused.append(left.waits_for(stopped=True))

    _before_the_takeover(monkeypatch, pause)
    left.engine.recover()
    assert paused == [True]
    assert left.first.named() == left.engine._journal.owner
    assert left.waits_for(stopped=False)
    assert left.first.load() == ((), None)


def _changed_after_the_release(
    patch: pytest.MonkeyPatch, path: Path, **more: Any
) -> tuple[SyntheticGuardHost, ProcessKey, holds.Journal]:
    """A run that changes what it has recorded only once the next one has undone that."""
    host = pressed(outlives_daemon=True)
    key = host.spawn("pytest")
    earlier = holds.Journal(path / holds.FILE_NAME)
    hold = holds.Hold(key, host.boot_id(), **more)
    earlier.save([hold])

    def change() -> None:
        with earlier.kept("", 1.0):
            if hold.paused:
                host.pause(key)
            if hold.lowered:
                host.lower(key, nice=True)

    _before_the_takeover(patch, change)
    return host, key, earlier


def test_a_process_lowered_after_its_record_was_released_gets_its_priority_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = {"background": 0, "nice": 0}
    host, key, earlier = _changed_after_the_release(
        monkeypatch, tmp_path, lowered=True, previous=previous
    )
    engine = engine_for(host, tmp_path, watchdog=Dog())
    engine.recover()
    assert "lower" in [each.action for each in host.calls]
    assert (host.background(key), host.niceness(key)) == (0, 0)
    assert earlier.load() == ((), None)
    engine.close()


@pytest.mark.parametrize("ending", ["lost", "step"])
def test_a_late_pause_that_cannot_be_ended_stays_with_the_run_before_until_it_is_watched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    host, key, earlier = _changed_after_the_release(monkeypatch, tmp_path, paused=True)
    pause = host.pause

    def for_good(each: ProcessKey) -> None:
        pause(each)
        host.refused.add(("resume", each.pid))

    monkeypatch.setattr(host, "pause", for_good)
    dog = Dog()
    listed = _bytes(tmp_path)
    engine = engine_for(host, tmp_path, watchdog=dog)
    engine.recover()
    assert host.paused() == {key}
    assert _owner(tmp_path) == earlier.owner
    assert _bytes(tmp_path) == listed
    if ending == "lost":
        _daemon_lost(host, earlier, earlier.owner)
        assert not host.paused()
        return
    run(engine, host, 2)
    assert dog.alive()
    assert _owner(tmp_path) == engine._journal.owner
    assert [each.key for each in earlier.load()[0]] == [key]
    host.refused.clear()
    run(engine, host, 2)
    assert not host.paused()
    assert earlier.load() == ((), None)
    engine.close()


def test_what_was_released_before_a_takeover_that_failed_is_released_again_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = pressed(outlives_daemon=True)
    key = host.spawn("pytest")
    earlier = holds.Journal(tmp_path / holds.FILE_NAME)
    earlier.save([holds.Hold(key, host.boot_id(), paused=True)])
    engine = engine_for(host, tmp_path, watchdog=Dog())
    with monkeypatch.context() as patch:
        _full(patch, lock_too=True)
        engine.recover()
    assert _owner(tmp_path) == earlier.owner
    host.pause(key)
    run(engine, host, 2)
    assert not host.paused()
    assert _owner(tmp_path) == engine._journal.owner
    assert earlier.load() == ((), None)
    engine.close()


def test_a_late_pause_of_a_later_daemon_is_not_ended_by_the_takeover(
    left: _Stopped, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It took the journal over from the same run, so this one may not release once more."""
    left.refuse(False)
    later: list[holds.Journal] = []
    _before_the_takeover(monkeypatch, lambda: later.append(left.later_daemon()))
    left.engine.recover()
    assert len(later) == 1
    assert left.stopped()
    left.engine.close()
    assert left.stopped()
    assert left.first.named() == later[0].owner
    assert left.first.load() == (tuple(left.records), None)


@pytest.mark.parametrize("lowered", [False, True])
def test_recovery_leaves_alone_what_a_later_daemon_paused_meanwhile(
    left: _Stopped, monkeypatch: pytest.MonkeyPatch, lowered: bool
) -> None:
    if lowered:
        left.records = [replace(left.records[0], lowered=True, previous={"nice": 0})]
        left.first.save(left.records)
    left.refuse(False)
    boot_id = left.second.table.boot_id
    later: list[holds.Journal] = []

    def slow() -> str:
        if not later:
            later.append(left.later_daemon())
        return boot_id()

    monkeypatch.setattr(left.second.table, "boot_id", slow)
    before = _bytes(left.path.parent)
    left.engine.recover()
    assert len(later) == 1
    assert left.stopped()
    left.engine.close()
    assert left.stopped()
    assert left.first.named() == later[0].owner
    assert _bytes(left.path.parent) == before


@pytest.mark.skipif(sys.platform == "win32", reason="needs the modes of a directory")
@pytest.mark.parametrize("locked", [True, False])
def test_recovery_resumes_in_a_directory_that_is_read_only(tmp_path: Path, locked: bool) -> None:
    if hostos.geteuid("a test") == 0:
        pytest.skip("root may write anyway")
    host, _, journal = _refused_recovery(tmp_path)
    host.refused.clear()
    lock = tmp_path / holds.LOCK_NAME
    if locked:
        lock.chmod(0o400)
    else:
        lock.unlink()
    engine = engine_for(host, tmp_path, watchdog=Dog())
    tmp_path.chmod(0o500)
    try:
        engine.recover()
        assert not host.paused()
        assert lock.exists() == locked
        assert len(journal.load()[0]) == 1
    finally:
        tmp_path.chmod(0o700)


def _unknown_owner(patch: pytest.MonkeyPatch) -> None:
    opened = hostos.open_private

    def refused(path: Path, flags: int, feature: str) -> int:
        if path.name == holds.LOCK_NAME and not flags & (os.O_WRONLY | os.O_RDWR):
            raise OSError(errno.EMFILE, "Too many open files")
        return opened(path, flags, feature)

    patch.setattr(hostos, "open_private", refused)


def test_a_failed_look_at_the_owner_does_not_let_a_daemon_take_over_from_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, key, journal = _refused_recovery(tmp_path)
    dog = Dog()
    engine = engine_for(host, tmp_path, watchdog=dog)
    later = holds.Journal(journal.path)
    ensure = dog.ensure

    def overtaken() -> bool:
        later.save(journal.load()[0])
        return ensure()

    monkeypatch.setattr(dog, "ensure", overtaken)
    with monkeypatch.context() as patch:
        _unknown_owner(patch)
        engine.recover()
        run(engine, host, 4)
        assert _owner(tmp_path) == journal.owner
        assert any("owner" in each for each in engine.status().problems)
    run(engine, host, 4)
    host.refused.clear()
    engine.close()
    assert _owner(tmp_path) == later.owner
    assert host.paused() == {key}


@pytest.mark.parametrize("lost", [True, False])
def test_a_failed_look_at_the_owner_leaves_no_pause_that_nobody_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """The watchdog of the run before still may, and this run does once it can look."""
    host, key, journal = _refused_recovery(tmp_path)
    dog = Dog()
    engine = engine_for(host, tmp_path, watchdog=dog)
    with monkeypatch.context() as patch:
        _unknown_owner(patch)
        engine.recover()
    assert host.paused() == {key}
    if lost:
        _daemon_lost(host, journal, journal.owner)
    else:
        run(engine, host, 2)
        assert dog.alive()
        assert _owner(tmp_path) == engine._journal.owner
        host.refused.clear()
        run(engine, host, 2)
    assert not host.paused()


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_daemon_that_takes_over_while_the_watchdog_starts_keeps_its_pause(
    left: _Stopped, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    spawn: Callable[..., subprocess.Popen[bytes]] = watchdog._spawn
    later: list[holds.Journal] = []

    def overtaken(*names: Any) -> subprocess.Popen[bytes]:
        if when == "before":
            later.append(left.later_daemon())
        process = spawn(*names)
        if when == "after":
            later.append(left.later_daemon())
        return process

    monkeypatch.setattr(left.engine._watchdog, "_spawn", overtaken)
    left.blind()
    left.engine.recover()
    assert len(later) == 1
    assert left.first.named() == later[0].owner
    left.engine.close()
    assert left.stopped()
    assert left.first.named() == later[0].owner


@pytest.mark.parametrize("claimed", [True, False])
def test_a_real_watchdog_ends_an_inherited_pause_though_the_new_daemon_saved_nothing(
    left: _Stopped, monkeypatch: pytest.MonkeyPatch, claimed: bool
) -> None:
    left.blind()
    with monkeypatch.context() as patch:
        _full(patch, lock_too=not claimed)
        left.engine.recover()
        owner = left.engine._journal.owner if claimed else left.first.owner
        assert left.first.named() == owner
        assert left.stopped()
        left.engine.close()
    assert left.waits_for(stopped=False)


@pytest.mark.parametrize("steps", [0, 5])
def test_without_a_watchdog_the_journal_stays_with_the_one_of_the_run_before(
    tmp_path: Path, steps: int
) -> None:
    """Also if the priority of the paused process is about to be lowered meanwhile."""
    host, key, journal = _refused_recovery(tmp_path)
    heavy(host, 24)
    host.spawn("python", parent=key, memory=22 * GIB)
    dog = Dog()
    dog.works = False
    engine = engine_for(host, tmp_path, watchdog=dog)
    engine.recover()
    run(engine, host, 2 * steps)
    assert host.paused() == {key}
    assert _owner(tmp_path) == journal.owner
    assert any("watchdog cannot be started" in each for each in engine.status().problems)
    _daemon_lost(host, journal, journal.owner)
    assert not host.paused()


def test_without_any_watchdog_what_an_earlier_run_paused_is_tried_again(tmp_path: Path) -> None:
    host, _, journal = _refused_recovery(tmp_path)
    dog = Dog()
    dog.works = False
    engine = engine_for(host, tmp_path, watchdog=dog)
    engine.recover()
    host.refused.clear()
    run(engine, host, 2)
    assert not host.paused()
    assert journal.load() == ((), None)
    assert _owner(tmp_path) != journal.owner


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("blind", [True, False])
def test_a_watchdog_that_ended_is_replaced_while_an_earlier_pause_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, blind: bool
) -> None:
    host, key, _ = _refused_recovery(tmp_path)
    dog = Dog()
    config = CONFIG.model_copy(update={"enabled": enabled})
    engine = engine_for(host, tmp_path, config, watchdog=dog)
    engine.recover()
    dog.running = False

    def broken() -> str:
        raise ProbeError("not now")

    with monkeypatch.context() as patch:
        if blind:
            patch.setattr(host, "boot_id", broken)
        run(engine, host, 2)
    assert host.paused() == {key}
    assert dog.starts == 2
    assert dog.alive()


@pytest.mark.parametrize("processes_too", [False, True])
def test_no_room_is_asked_for_while_it_is_unknown_who_belongs_to_a_workload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, processes_too: bool
) -> None:
    host = pressed()
    heavy(host, 24)
    heavy(host, 22)
    unknown = [False]

    def members() -> tuple[ProcessKey, ...]:
        if unknown[0]:
            raise ProbeError("a scope cannot be listed")
        return ()

    def broken(*_: object, **__: object) -> tuple[ProcessRow, ...]:
        raise ProbeError("not now")

    config = CONFIG.model_copy(update={"declared_action": "idle"})
    engine = engine_for(host, tmp_path, config, workload_pids=members)
    assert run(engine, host, 20)[-1] == "idle"
    unknown[0] = True
    with monkeypatch.context() as patch:
        if processes_too:
            patch.setattr(host, "read", broken)
        host.advance(2)
        assert engine.step() is None
        assert engine.status().level == "critical"
        assert engine.status().relief is None
        assert set(run(engine, host, 20)) == {None}
    unknown[0] = False
    assert "idle" in run(engine, host, 30)
    engine.close()
