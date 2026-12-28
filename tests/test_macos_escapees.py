"""A process that leaves its workload's process group still belongs to the workload.

The host is a table of made-up processes behind ``ps``, ``kill`` and ``killpg``, so these
run on every system. ``tests/test_macos_process.py`` has the same with real processes.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import signal
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ballastd import hostos
from ballastd.api.runtime import Components, ServerSettings, macos_components
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig, DriverKind
from ballastd.drivers import DispatchDriver
from ballastd.drivers.macos_process import MacosProcessDriver
from ballastd.errors import DriverError, ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.orchestrator import OrchestratorConfig, ProbeSweepSource
from ballastd.orchestrator.attribution import AttributedHold, HostAttributor
from ballastd.orchestrator.verify import ReleaseVerifier
from ballastd.probes import ProcessGroupProbe
from ballastd.probes.process_group import GroupUnproven, group_scope, parse_lstart
from ballastd.probes.protocol import ScopeState
from ballastd.reservation import PidTarget
from ballastd.topology import Topology
from ballastd.workload import LaunchSpec
from tests.asgi import AsgiClient, running
from tests.fake_mac import GIB, MAC_BOOT, FakeMac, calm_mac, done

T0 = "Tue Dec 22 09:05:01 2026"
NEXT_SECOND = "Tue Dec 22 09:05:02 2026"
LATER = "Tue Dec 22 10:05:01 2026"
START = parse_lstart(T0)
LEADER, CHILD, GRANDCHILD, STRANGER = 4242, 4300, 4400, 4500
SCOPE = group_scope(LEADER, START)
DAEMON_GROUP = 999_999
SIGKILL = 9


@dataclass
class Process:
    parent: int
    pgid: int
    rss_kib: int
    started: str = T0
    stubborn: bool = False


@dataclass
class Host:
    """Processes by PID. An ended one disappears and its children go to PID 1."""

    processes: dict[int, Process] = field(default_factory=lambda: {1: Process(0, 1, 1)})
    signals: list[tuple[str, int, int]] = field(default_factory=list)
    broken: str | None = None
    """Extra output of ``ps -A``, or ``"fail"`` to let it fail."""
    now: float = START + 0.5
    """The wall clock, which only a test moves."""

    def spawn(self, pid: int, parent: int, pgid: int, rss_kib: int = 100, **more: Any) -> None:
        self.processes[pid] = Process(parent, pgid, rss_kib, **more)

    def end(self, pid: int) -> None:
        del self.processes[pid]
        for process in self.processes.values():
            if process.parent == pid:
                process.parent = 1

    def run(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        every = "-A" in argv
        if every and self.broken == "fail":
            return done(rc=2)
        rows = []
        for pid, p in sorted(self.processes.items()):
            if "-g" in argv and p.pgid != int(argv[-1]):
                continue
            if "-p" in argv and pid != int(argv[-1]):
                continue
            parent = f" {p.parent}" if every else ""
            rows.append(f"{pid}{parent} {p.pgid} S {p.rss_kib} {p.started}\n")
        if every and self.broken:
            rows.append(self.broken + "\n")
        return done("".join(rows), rc=0 if rows else 1)

    def killpg(self, pgid: int, signum: int) -> None:
        members = [pid for pid, p in self.processes.items() if p.pgid == pgid]
        if not members:
            raise ProcessLookupError
        if signum:
            self.signals.append(("group", pgid, signum))
            for pid in members:
                self._hit(pid)

    def kill(self, pid: int, signum: int) -> None:
        if pid not in self.processes:
            raise ProcessLookupError
        if signum:
            self.signals.append(("process", pid, signum))
            self._hit(pid)

    def _hit(self, pid: int) -> None:
        if pid in self.processes and not self.processes[pid].stubborn:
            self.end(pid)

    def getsid(self, pid: int) -> int:
        if pid not in self.processes:
            raise ProcessLookupError
        return self.processes[pid].pgid

    def mac(self) -> FakeMac:
        return FakeMac(run=self.run, clock=lambda: self.now)

    def probe(self) -> ProcessGroupProbe:
        return self.mac().groups()


class Launched(MacosProcessDriver):
    """The real driver but for the launch: the workload is a leader in the table."""

    def __init__(self, records: Path, host: Host, probe: ProcessGroupProbe) -> None:
        super().__init__(records, probe=probe, timeout=0.2)
        self.host = host

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        self.host.spawn(LEADER, 1, LEADER, 1000)
        self.host.spawn(CHILD, LEADER, CHILD, 500, stubborn=True)
        process = self.probe.identity(LEADER)
        self._records.mkdir(parents=True, exist_ok=True)
        self._write_record(self._record(workload_id), process)
        return process


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
    made = Host()
    monkeypatch.setattr(os, "killpg", made.killpg, raising=False)
    monkeypatch.setattr(os, "kill", made.kill)
    monkeypatch.setattr(os, "getsid", made.getsid, raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: DAEMON_GROUP, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", SIGKILL, raising=False)
    monkeypatch.setattr(hostos, "require_posix", lambda _: None)
    return made


def launched(tmp_path: Path, host: Host) -> tuple[Launched, ProcessIdentity]:
    driver = Launched(tmp_path / "launches", host, host.probe())
    return driver, driver.launch("job", LaunchSpec(argv=("server",)))


def records(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "launches").iterdir())


ESCAPEES = f"{LEADER}-{START}.escapees"
MEMBERS = f"{LEADER}-{START}.members"
UNSURE = f"{LEADER}-{START}.unsure"
OTHER_BOOT = "6f1c2c1e-0000-4000-8000-0000000000ff"


def test_a_child_that_left_the_group_keeps_the_scope_populated(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    assert not driver.is_drained(process)
    host.end(LEADER)
    assert not driver.is_drained(process)
    assert driver.probe.scope_state(SCOPE) is ScopeState.POPULATED
    assert driver.probe.read_workload_usage("job", SCOPE).usage == {"host": 500 * 1024}
    with pytest.raises(DriverError):
        driver.finalize(process)
    host.end(CHILD)
    assert driver.is_drained(process)
    assert driver.probe.scope_state(SCOPE) is ScopeState.REMOVED
    driver.finalize(process)
    assert records(tmp_path) == []


def seen_inside_then_left(host: Host, probe: ProcessGroupProbe) -> None:
    """The child is seen in the group, leaves it, and loses its parent before the next look."""
    host.processes[CHILD].pgid = LEADER
    assert {row.pid for row in probe.look(SCOPE).group} == {LEADER, CHILD}
    assert probe.escapees(SCOPE) == frozenset()
    host.processes[CHILD].pgid = CHILD
    host.end(LEADER)
    assert host.processes[CHILD].parent == 1


def test_a_member_seen_in_the_group_is_followed_out_of_it(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    seen_inside_then_left(host, driver.probe)
    assert not driver.is_drained(process)
    assert driver.probe.scope_state(SCOPE) is ScopeState.POPULATED
    assert driver.probe.escapees(SCOPE) == {(CHILD, START)}
    assert records(tmp_path) == [ESCAPEES, "job.json"]
    host.processes[CHILD].stubborn = False
    driver.kill(process)
    assert ("process", CHILD, SIGKILL) in host.signals
    assert driver.is_drained(process)


def restart(tmp_path: Path, host: Host) -> Launched:
    return Launched(tmp_path / "launches", host, host.probe())


@pytest.mark.parametrize("failed", [False, True])
def test_a_member_seen_in_the_group_is_followed_over_a_restart(
    tmp_path: Path, host: Host, failed: bool
) -> None:
    """Seen inside by one daemon; it left and lost its parent before the next one looked."""
    driver, process = launched(tmp_path, host)
    if failed:
        host.processes[CHILD].pgid = LEADER
        host.broken = f"4500 {LEADER} {LEADER} S bad"
        with pytest.raises(ProbeError):
            driver.probe.look(SCOPE)
        host.broken = None
        host.processes[CHILD].pgid = CHILD
        host.end(LEADER)
    else:
        seen_inside_then_left(host, driver.probe)
    later = restart(tmp_path, host)
    assert later.probe.group_of_pid(CHILD) == SCOPE
    targets = {"r": PidTarget(pid=CHILD, start_time_ticks=START)}
    assert later.probe.read_trees(targets, (SCOPE,)) == {}
    assert not later.is_drained(process)
    assert later.probe.escapees(SCOPE) == {(CHILD, START)}
    assert records(tmp_path) == [ESCAPEES, "job.json"]
    assert not restart(tmp_path, host).is_drained(process)
    host.processes[CHILD].stubborn = False
    last = restart(tmp_path, host)
    assert not last.reclaim_scope("job"), "it signals, and the next call finds nothing left"
    assert last.reclaim_scope("job")
    assert ("process", CHILD, SIGKILL) in host.signals
    assert records(tmp_path) == []


def test_a_member_seen_before_a_restart_does_not_prove_the_group(
    tmp_path: Path, host: Host
) -> None:
    """As before, a group without its leader is unproven to a new daemon, and not signalled."""
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].pgid = LEADER
    host.spawn(GRANDCHILD, LEADER, LEADER)
    driver.probe.look(SCOPE)
    host.end(LEADER)
    host.processes[GRANDCHILD].pgid = GRANDCHILD
    later = restart(tmp_path, host)
    for _ in range(2):
        with pytest.raises(GroupUnproven):
            later.probe.look(SCOPE)
    assert later.probe.escapees(SCOPE) == {(GRANDCHILD, START)}
    with pytest.raises(DriverError):
        later.kill(process)
    assert host.signals == [("process", GRANDCHILD, SIGKILL)]
    assert MEMBERS in records(tmp_path)
    host.processes[CHILD].pgid = CHILD
    assert not later.is_drained(process)
    host.end(CHILD)
    assert later.is_drained(process)


def test_a_member_seen_before_a_restart_is_no_proof_of_a_later_group(
    tmp_path: Path, host: Host
) -> None:
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].pgid = LEADER
    driver.probe.look(SCOPE)
    host.end(CHILD)
    host.end(LEADER)
    host.spawn(LEADER, 1, LEADER, started=LATER)
    host.spawn(CHILD, LEADER, LEADER, started=LATER)
    later = restart(tmp_path, host)
    assert later.is_drained(process)
    later.kill(process)
    assert host.signals == []
    later.finalize(process)
    assert records(tmp_path) == []


def test_a_member_is_stored_even_if_the_record_of_escapees_is_not(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, process = launched(tmp_path, host)
    host.spawn(GRANDCHILD, LEADER, LEADER)
    replace = Path.replace

    def fail(self: Path, target: Path) -> Path:
        if target.name == ESCAPEES:
            raise OSError("disk full")
        return replace(self, target)

    with monkeypatch.context() as broken:
        broken.setattr(Path, "replace", fail)
        with pytest.raises(ProbeError, match="cannot store"):
            driver.probe.look(SCOPE)
    host.end(CHILD)
    host.processes[GRANDCHILD].pgid = GRANDCHILD
    host.end(LEADER)
    assert not restart(tmp_path, host).is_drained(process)


@pytest.mark.parametrize("full", [ESCAPEES, MEMBERS])
@pytest.mark.parametrize("move", ["rejoins", "leaves"])
def test_a_failed_write_never_loses_who_moves_between_the_records(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch, move: str, full: str
) -> None:
    """Whichever record cannot be written, each process is in one of them after every write."""
    driver, process = launched(tmp_path, host)
    before, after = (CHILD, LEADER) if move == "rejoins" else (LEADER, CHILD)
    host.processes[CHILD].pgid = before
    driver.probe.look(SCOPE)
    host.processes[CHILD].pgid = after
    replace, unlink = Path.replace, Path.unlink
    stored: list[set[int]] = []

    def note() -> None:
        pids = set()
        for name in {ESCAPEES, MEMBERS} & set(records(tmp_path)):
            (rows,) = [
                value
                for value in json.loads((tmp_path / "launches" / name).read_text()).values()
                if isinstance(value, list)
            ]
            pids |= {pid for pid, _ in rows}
        stored.append(pids)

    def limited(self: Path, target: Path) -> Path:
        if target.name == full:
            raise OSError("disk full")
        done = replace(self, target)
        note()
        return done

    def noted(self: Path, missing_ok: bool = False) -> None:
        unlink(self, missing_ok=missing_ok)
        note()

    with monkeypatch.context() as broken:
        broken.setattr(Path, "replace", limited)
        broken.setattr(Path, "unlink", noted)
        for _ in range(2):
            with contextlib.suppress(ProbeError):
                driver.probe.look(SCOPE)
            note()
    assert all(pids == {LEADER, CHILD} for pids in stored)
    host.processes[CHILD].pgid = CHILD
    host.end(LEADER)
    assert not restart(tmp_path, host).is_drained(process)


def test_an_escapee_that_rejoined_an_unproven_group_is_not_forgotten(
    tmp_path: Path, host: Host
) -> None:
    driver, process = launched(tmp_path, host)
    driver.probe.look(SCOPE)
    host.processes[CHILD].pgid = LEADER
    host.end(LEADER)
    with pytest.raises(GroupUnproven):
        restart(tmp_path, host).probe.look(SCOPE)
    host.processes[CHILD].pgid = CHILD
    assert not restart(tmp_path, host).is_drained(process)


def test_a_descendant_seen_in_an_unproven_group_is_followed_out_of_it(
    tmp_path: Path, host: Host
) -> None:
    """It is known by its parent, a recorded member, and proves nothing about the group."""
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].pgid = LEADER
    driver.probe.look(SCOPE)
    host.end(LEADER)
    host.spawn(GRANDCHILD, CHILD, LEADER)
    host.spawn(STRANGER, 1, LEADER)
    later = restart(tmp_path, host)
    for _ in range(2):
        with pytest.raises(GroupUnproven):
            later.probe.look(SCOPE)
    with pytest.raises(DriverError):
        later.kill(process)
    assert host.signals == []
    host.end(CHILD)
    with pytest.raises(GroupUnproven):
        restart(tmp_path, host).probe.look(SCOPE)
    host.processes[GRANDCHILD].pgid = GRANDCHILD
    host.processes[STRANGER].pgid = STRANGER
    last = restart(tmp_path, host)
    verifier = ReleaseVerifier(last, last.probe)
    assert not verifier.check(process).verified
    assert last.probe.escapees(SCOPE) == {(GRANDCHILD, START)}
    host.end(GRANDCHILD)
    assert verifier.check(process).verified, "the stranger never was the workload's"


def test_a_descendant_seen_in_an_unproven_group_does_not_claim_a_later_group(
    tmp_path: Path, host: Host
) -> None:
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].pgid = LEADER
    driver.probe.look(SCOPE)
    host.end(LEADER)
    host.spawn(GRANDCHILD, CHILD, LEADER)
    with pytest.raises(GroupUnproven):
        restart(tmp_path, host).probe.look(SCOPE)
    host.end(GRANDCHILD)
    host.end(CHILD)
    host.spawn(LEADER, 1, LEADER, started=LATER)
    host.spawn(GRANDCHILD, LEADER, LEADER, started=LATER)
    later = restart(tmp_path, host)
    assert later.is_drained(process)
    later.kill(process)
    assert host.signals == []


@pytest.mark.parametrize("proven", [True, False])
@pytest.mark.parametrize("pgid", [LEADER, STRANGER])
def test_who_descends_from_an_unreadable_process_is_followed(
    tmp_path: Path, host: Host, proven: bool, pgid: int
) -> None:
    """Both the unreadable process and its child are known by their parents."""
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].pgid = LEADER
    driver.probe.look(SCOPE)
    if not proven:
        host.end(LEADER)
        driver = restart(tmp_path, host)
    host.broken = f"{STRANGER} {CHILD} {pgid} S bad"
    host.spawn(GRANDCHILD, STRANGER, pgid)
    with pytest.raises(ProbeError, match="cannot be read"):
        driver.probe.look(SCOPE)
    host.broken = None
    for pid in {LEADER, CHILD} & set(host.processes):
        host.end(pid)
    host.processes[GRANDCHILD].parent = 1
    host.processes[GRANDCHILD].pgid = GRANDCHILD
    assert not restart(tmp_path, host).is_drained(process)


@pytest.mark.parametrize("proven", [True, False])
@pytest.mark.parametrize("pgid", [LEADER, STRANGER])
def test_a_process_that_was_unreadable_is_followed_once_it_is_readable(
    tmp_path: Path, host: Host, proven: bool, pgid: int
) -> None:
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].pgid = LEADER
    driver.probe.look(SCOPE)
    if not proven:
        host.end(LEADER)
        driver = restart(tmp_path, host)
    host.broken = f"{STRANGER} {CHILD} {pgid} S bad"
    with pytest.raises(ProbeError, match="cannot be read"):
        driver.probe.look(SCOPE)
    for pid in {LEADER, CHILD} & set(host.processes):
        host.end(pid)
    host.broken = f"{STRANGER} 1 {STRANGER} S bad"
    with pytest.raises(DriverError):
        restart(tmp_path, host).is_drained(process)
    host.broken = None
    host.spawn(STRANGER, 1, STRANGER)
    last = restart(tmp_path, host)
    assert not last.is_drained(process)
    assert last.probe.escapees(SCOPE) == {(STRANGER, START)}
    host.end(STRANGER)
    assert last.is_drained(process)
    last.finalize(process)
    assert records(tmp_path) == []


@pytest.mark.parametrize("restarted", [False, True])
def test_an_unreadable_process_younger_than_every_readable_one_is_followed(
    tmp_path: Path, host: Host, restarted: bool
) -> None:
    driver, process = launched(tmp_path, host)
    host.now = START + 1.5
    host.broken = f"{STRANGER} {LEADER} {STRANGER} S bad"
    with pytest.raises(ProbeError, match="cannot be read"):
        driver.probe.look(SCOPE)
    host.broken = None
    host.end(LEADER)
    host.end(CHILD)
    host.spawn(STRANGER, 1, STRANGER, started=NEXT_SECOND)
    if restarted:
        driver = restart(tmp_path, host)
    assert not driver.is_drained(process)
    assert driver.probe.escapees(SCOPE) == {(STRANGER, START + 1)}
    host.end(STRANGER)
    assert driver.is_drained(process)
    driver.finalize(process)
    assert records(tmp_path) == []


@pytest.mark.parametrize("started", [NEXT_SECOND, LATER])
def test_a_later_process_with_the_pid_of_an_unreadable_one_is_a_stranger(
    tmp_path: Path, host: Host, started: str
) -> None:
    driver, process = launched(tmp_path, host)
    del host.processes[CHILD]
    host.broken = f"{STRANGER} {LEADER} {STRANGER} S bad"
    with pytest.raises(ProbeError, match="cannot be read"):
        driver.probe.look(SCOPE)
    host.broken = None
    host.end(LEADER)
    host.spawn(STRANGER, 1, STRANGER, started=started)
    later = restart(tmp_path, host)
    assert later.is_drained(process)
    later.kill(process)
    assert host.signals == []


def test_an_unreadable_process_is_stored_once_with_its_last_look(
    tmp_path: Path, host: Host
) -> None:
    driver, _ = launched(tmp_path, host)
    host.broken = f"{STRANGER} {LEADER} {STRANGER} S bad"
    for now, stored_time in ((0.5, 0), (7.9, 7), (3.0, 7)):
        host.now = START + now
        with pytest.raises(ProbeError, match="cannot be read"):
            driver.probe.look(SCOPE)
        stored = json.loads((tmp_path / "launches" / UNSURE).read_text())
        assert stored["unsure"] == [[STRANGER, START + stored_time]]


def test_a_clock_that_was_set_back_does_not_make_a_look_older_than_what_it_lists(
    tmp_path: Path, host: Host
) -> None:
    driver, _ = launched(tmp_path, host)
    host.now = START - 60.0
    host.broken = f"{STRANGER} {LEADER} {STRANGER} S bad"
    with pytest.raises(ProbeError, match="cannot be read"):
        driver.probe.look(SCOPE)
    stored = json.loads((tmp_path / "launches" / UNSURE).read_text())
    assert stored["unsure"] == [[STRANGER, START]]


def test_the_only_member_of_a_held_group_is_followed_though_unreadable(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unreaped leader proves the group, so whoever is in it belongs to the workload."""
    driver, process = launched(tmp_path, host)
    driver.probe.anchor(SCOPE)
    host.end(LEADER)
    host.end(CHILD)
    host.broken = f"{STRANGER} 1 {LEADER} S bad"
    with monkeypatch.context() as held:
        held.setattr(ProcessGroupProbe, "group_exists", staticmethod(lambda _: True))
        with pytest.raises(ProbeError, match="cannot be read"):
            driver.probe.look(SCOPE)
    host.broken = None
    host.spawn(STRANGER, 1, STRANGER)
    later = restart(tmp_path, host)
    assert later.probe.group_of_pid(STRANGER) == SCOPE
    targets = {"r": PidTarget(pid=STRANGER, start_time_ticks=START)}
    assert later.probe.read_trees(targets, (SCOPE,)) == {}
    assert not later.is_drained(process)


def test_an_escapee_is_followed_from_a_look_that_lists_no_member(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, process = launched(tmp_path, host)
    driver.probe.look(SCOPE)
    host.end(LEADER)
    host.spawn(GRANDCHILD, CHILD, GRANDCHILD)
    with monkeypatch.context() as odd:
        odd.setattr(ProcessGroupProbe, "group_exists", staticmethod(lambda _: True))
        with pytest.raises(ProbeError, match="lists no member"):
            driver.probe.look(SCOPE)
    host.end(CHILD)
    assert not restart(tmp_path, host).is_drained(process)


def test_a_member_that_left_belongs_to_the_workload_before_the_next_look(
    tmp_path: Path, host: Host
) -> None:
    driver, _ = launched(tmp_path, host)
    seen_inside_then_left(host, driver.probe)
    host.spawn(GRANDCHILD, CHILD, GRANDCHILD)
    assert driver.probe.group_of_pid(CHILD) == SCOPE
    assert driver.probe.group_of_pid(GRANDCHILD) == SCOPE
    targets = {"r": PidTarget(pid=CHILD, start_time_ticks=START)}
    assert driver.probe.read_trees(targets, (SCOPE,)) == {}


def test_a_failed_look_does_not_forget_who_was_seen(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    seen_inside_then_left(host, driver.probe)
    child = host.processes.pop(CHILD)
    host.broken = f"{CHILD} 1 {CHILD} S - {T0}"
    with pytest.raises(ProbeError):
        driver.probe.look(SCOPE)
    host.processes[CHILD] = child
    host.broken = None
    assert not driver.is_drained(process)


def test_a_look_that_fails_remembers_whom_it_identified(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    del host.processes[CHILD]
    assert [row.pid for row in driver.probe.look(SCOPE).group] == [LEADER]
    host.spawn(CHILD, LEADER, LEADER)
    host.broken = f"4500 {LEADER} {LEADER} S bad"
    for _ in range(2):
        with pytest.raises(ProbeError, match="cannot be read"):
            driver.probe.look(SCOPE)
    host.broken = None
    host.processes[CHILD].pgid = CHILD
    host.end(LEADER)
    assert not driver.is_drained(process)
    assert driver.probe.escapees(SCOPE) == {(CHILD, START)}
    host.end(CHILD)
    assert driver.is_drained(process)


def test_a_look_that_cannot_store_its_record_remembers_whom_it_identified(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, process = launched(tmp_path, host)
    host.spawn(GRANDCHILD, LEADER, LEADER)

    def full(*_: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(os, "fsync", full)
        with pytest.raises(ProbeError, match="cannot store"):
            driver.probe.look(SCOPE)
    host.end(CHILD)
    host.processes[GRANDCHILD].pgid = GRANDCHILD
    host.end(LEADER)
    assert not driver.is_drained(process)


def test_a_look_that_fails_proves_nothing_about_an_unproven_group(host: Host) -> None:
    probe = host.probe()
    host.spawn(CHILD, 1, LEADER)
    host.broken = f"4500 {LEADER} {LEADER} S bad"
    with pytest.raises(ProbeError):
        probe.look(SCOPE)
    host.broken = None
    with pytest.raises(GroupUnproven):
        probe.look(SCOPE)


def test_a_later_process_with_the_pid_of_a_member_is_a_stranger(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    seen_inside_then_left(host, driver.probe)
    host.end(CHILD)
    host.spawn(CHILD, 1, CHILD, started=LATER)
    assert driver.probe.group_of_pid(CHILD) != SCOPE
    assert driver.is_drained(process)


def test_what_an_escapee_starts_later_is_followed(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    assert not driver.is_drained(process)
    host.end(LEADER)
    host.spawn(GRANDCHILD, CHILD, GRANDCHILD)
    assert not driver.is_drained(process)
    host.end(CHILD)
    assert not driver.is_drained(process)
    host.end(GRANDCHILD)
    assert driver.is_drained(process)


def test_only_pids_and_start_times_are_stored(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    assert records(tmp_path) == [ESCAPEES, MEMBERS, "job.json"]
    for name, key, pid in ((ESCAPEES, "escapees", CHILD), (MEMBERS, "members", LEADER)):
        stored = json.loads((tmp_path / "launches" / name).read_text())
        assert stored == {"boot_id": MAC_BOOT.lower(), key: [[pid, START]]}


def test_a_reused_pid_neither_holds_the_scope_nor_is_signalled(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.end(LEADER)
    host.end(CHILD)
    host.spawn(CHILD, 1, CHILD, started=LATER)
    assert driver.is_drained(process)
    driver.kill(process)
    driver.stop(process, grace=0)
    assert host.signals == []
    assert CHILD in host.processes


@pytest.mark.parametrize("broken", ["fail", f"{CHILD} 1 {CHILD} S - {T0}", "junk"])
def test_an_unreadable_list_never_empties_the_scope(
    tmp_path: Path, host: Host, broken: str
) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.end(LEADER)
    child = host.processes.pop(CHILD)
    host.broken = broken
    with pytest.raises(ProbeError):
        driver.probe.is_drained(SCOPE)
    host.processes[CHILD] = child
    host.broken = None
    assert not driver.is_drained(process)


def test_stop_ends_an_escapee_by_its_pid(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    host.processes[CHILD].stubborn = False
    host.spawn(1234, 1, 1234)
    driver.stop(process, grace=0.1)
    assert host.signals == [("group", LEADER, signal.SIGTERM), ("process", CHILD, signal.SIGTERM)]
    assert list(host.processes) == [1, 1234]
    assert records(tmp_path) == []


def test_stop_does_not_report_release_while_an_escapee_lives(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    with pytest.raises(DriverError):
        driver.stop(process, grace=0)
    assert ("process", CHILD, SIGKILL) in host.signals
    assert not driver.is_drained(process)


def test_a_reused_group_id_is_not_signalled_while_an_escapee_lives(
    tmp_path: Path, host: Host
) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.end(LEADER)
    host.spawn(LEADER, 1, LEADER, started=LATER)
    driver.kill(process)
    assert host.signals == [("process", CHILD, SIGKILL)]
    assert LEADER in host.processes


def test_the_record_survives_a_restart(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.end(LEADER)
    restarted = Launched(tmp_path / "launches", host, host.probe())
    assert not restarted.is_drained(process)
    assert not restarted.reclaim_scope("job")
    assert ("process", CHILD, SIGKILL) in host.signals
    host.end(CHILD)
    assert restarted.reclaim_scope("job")
    assert records(tmp_path) == []


@pytest.mark.parametrize("name", [ESCAPEES, MEMBERS])
@pytest.mark.parametrize("damage", ["{", "[]", '{"boot_id": 1, "escapees": [], "members": []}'])
def test_a_damaged_record_is_unknown(tmp_path: Path, host: Host, damage: str, name: str) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.end(LEADER)
    host.end(CHILD)
    (tmp_path / "launches" / name).write_text(damage)
    restarted = Launched(tmp_path / "launches", host, host.probe())
    with pytest.raises(DriverError):
        restarted.is_drained(process)
    with pytest.raises(DriverError):
        restarted.reclaim_scope("job")


@pytest.mark.parametrize("name", [ESCAPEES, MEMBERS])
@pytest.mark.parametrize(
    ("boot_id", "rows"),
    [
        ("", [[CHILD, START]]),
        ("junk", [[CHILD, START]]),
        (MAC_BOOT, [[CHILD, START]]),
        (MAC_BOOT.lower(), []),
        (OTHER_BOOT, []),
    ],
)
def test_a_record_that_no_daemon_writes_is_unknown(
    tmp_path: Path, host: Host, boot_id: str, rows: list[list[int]], name: str
) -> None:
    driver, process = launched(tmp_path, host)
    host.end(LEADER)
    record = {"boot_id": boot_id, name.rpartition(".")[2]: rows}
    (tmp_path / "launches" / name).write_text(json.dumps(record))
    with pytest.raises(DriverError):
        driver.is_drained(process)
    with pytest.raises(DriverError):
        driver.finalize(process)
    assert name in records(tmp_path)


def test_the_record_of_another_boot_is_void_and_dropped(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.end(LEADER)
    for name in (ESCAPEES, "77-5.escapees", MEMBERS, "77-5.members"):
        old = {"boot_id": OTHER_BOOT, name.rpartition(".")[2]: [[CHILD, START]]}
        (tmp_path / "launches" / name).write_text(json.dumps(old))
    host.spawn(77, 1, 77)
    host.spawn(78, 77, 78)
    restarted = Launched(tmp_path / "launches", host, host.probe())
    assert restarted.probe.group_of_pid(78) == group_scope(78, START)
    assert restarted.is_drained(process)
    restarted.finalize(process)
    assert records(tmp_path) == []
    assert host.signals == []


def test_an_escapee_cannot_be_reserved_a_second_time(tmp_path: Path, host: Host) -> None:
    driver, process = launched(tmp_path, host)
    driver.is_drained(process)
    host.spawn(GRANDCHILD, CHILD, GRANDCHILD, 900)
    probe = driver.probe
    assert probe.group_of_pid(CHILD) == SCOPE
    assert probe.group_of_pid(GRANDCHILD) == SCOPE, "not looked at since it started"
    targets = {"r": PidTarget(pid=CHILD, start_time_ticks=START)}
    assert probe.read_trees(targets, (SCOPE,)) == {}
    host.end(LEADER)
    assert probe.group_of_pid(CHILD) == SCOPE
    assert probe.read_trees(targets, (SCOPE,)) == {}
    attributor = HostAttributor(probe)
    assert attributor.group_of(targets["r"]) == SCOPE
    mac = host.mac()
    source = ProbeSweepSource(
        Topology.unified(capacity_bytes=32 * GIB, floor_bytes=0),
        mac.memory(),
        probe,
        targets=probe,
        trees=probe,
    )
    holds = {"r": AttributedHold("unified", targets["r"])}
    assert source.read({"job": process}, holds).held == {}


def make_config(tmp_path: Path) -> DaemonConfig:
    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {
                "driver": "process",
                "sweep_interval_s": 0.1,
                "reap_interval_s": 0.1,
            },
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": "32GiB",
                        "floor_bytes": "1GiB",
                    }
                ],
                "domains": [{"id": "host", "kind": "host", "pool": "unified"}],
            },
            "workloads": [
                {
                    "name": "hog",
                    "charges": {"host": "1GiB"},
                    "stop_grace_s": 0.1,
                    "launch": {"argv": ["server"]},
                }
            ],
        }
    )


async def until(check: Callable[[], Awaitable[bool]], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("how", ["release", "drain"])
def test_the_daemon_holds_the_charge_while_an_escapee_lives(
    tmp_path: Path, host: Host, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(
        "ballastd.api.runtime.OrchestratorConfig",
        partial(OrchestratorConfig, kill_timeout_s=0.2, poll_interval_s=0.02),
    )
    config = make_config(tmp_path)

    def components(config: DaemonConfig, _driver: DriverKind) -> Components:
        probe = host.probe()
        made = macos_components(config, probe, calm_mac().pressure())
        driver = Launched(Path(config.state_dir) / "launches", host, probe)
        return dataclasses.replace(made, driver=DispatchDriver(driver, None))

    async def scenario(c: AsgiClient) -> None:
        async def debt() -> int:
            (pool,) = (await c.request("GET", "/status")).data["pools"]
            return int(pool["debt_bytes"])

        got = await c.request("POST", "/leases", {"workload": "hog", "owner": "me"})
        assert got.status in (200, 201), got.data
        path = f"/leases/{got.data['lease']['lease_id']}"
        if how == "release":
            await c.request("DELETE", path, {"owner": "me"})
        else:
            drained = (await c.request("POST", "/drain", {"close": True})).data
            assert drained["ok"] is False
            assert [e["code"] for e in drained["errors"]] == ["release_unverified"]
        assert LEADER not in host.processes
        assert CHILD in host.processes
        assert await debt() == GIB - 500 * 1024
        (row,) = (await c.request("GET", "/workloads")).data
        assert row["state"] == "stopping"

        host.end(CHILD)

        async def released() -> bool:
            return await debt() == 0

        await until(released)

    async def serve() -> None:
        settings = ServerSettings(config=config, driver="process")
        async with running(create_app(settings, components_factory=components)) as client:
            await scenario(client)

    asyncio.run(serve())
