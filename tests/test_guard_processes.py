"""The process tables of the memory guard, and how it lists who is in a workload's scope."""

from __future__ import annotations

import ctypes
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from ballastd.errors import ProbeError
from ballastd.guard import processes, windows
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.process_group import Escapees, ProcessGroupProbe, group_scope, parse_lstart
from ballastd.probes.windows_jobs import WindowsJobProbe, job_name
from tests.test_guard_platform import BOOT, FakeLibproc, FakeWindowsApi, detail
from tests.windows_fakes import FakeWindows

SCOPE = "/ballast/workload"
US = 1_000_000


def test_the_group_of_a_workload_and_what_left_it_are_listed() -> None:
    began = "Tue Dec 22 09:05:01 2026"
    scope = "/ballast-pgrp/70-1"
    rows = [(70, 70, "S"), (71, 70, "S"), (72, 70, "Z"), (80, 80, "S"), (81, 81, "S")]
    rows += [(pid, pid, "S") for pid in (90, 91, 92)]

    def ps(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        text = "".join(f"{pid} 1 {group} {state} 100 {began}\n" for pid, group, state in rows)
        return subprocess.CompletedProcess(argv, 0, text, "")

    probe = ProcessGroupProbe(runner=ps)
    read = processes.scope_reader(probe)
    assert read is not None
    assert read(scope) == (70, 71)
    started = parse_lstart(began)
    probe._known[scope, "escapees"] = frozenset({(80, started), (81, started - 5)})
    probe._known[scope, "members"] = frozenset({(70, started), (90, started)})
    probe._known[scope, "unsure"] = frozenset({(91, started + 1), (92, started - 1)})
    assert read(scope) == (70, 71, 80, 90, 91)


def test_a_sweep_does_not_hide_who_left_the_group_while_the_records_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    began = "Tue Dec 22 09:05:01 2026"
    started = parse_lstart(began)
    scope = group_scope(70, started)

    def ps(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        text = "".join(f"{pid} 1 {pid} S 100 {began}\n" for pid in (70, 80))
        return subprocess.CompletedProcess(argv, 0, text, "")

    probe = ProcessGroupProbe(runner=ps)
    monkeypatch.setattr(probe, "group_exists", lambda _: True)
    probe._known[scope, "members"] = frozenset({(70, started), (80, started)})
    escapees = probe.escapees
    sweep = threading.Thread(target=probe.look, args=(scope,), daemon=True)

    def overtaken(of: str) -> Escapees:
        found = escapees(of)
        if threading.current_thread() is not sweep and sweep.ident is None:
            sweep.start()
            sweep.join(0.5)
        return found

    monkeypatch.setattr(probe, "escapees", overtaken)
    read = processes.scope_reader(probe)
    assert read is not None
    assert read(scope) == (70, 80)
    sweep.join(5)
    assert not sweep.is_alive()
    assert probe._known[scope, "members"] == {(70, started)}
    assert probe._known[scope, "escapees"] == {(80, started)}
    assert read(scope) == (70, 80)


def test_the_job_of_a_workload_is_listed_through_its_bookkeeping() -> None:
    host = FakeWindows()
    probe = WindowsJobProbe(host.api, boot_id=BOOT)
    probe.create(SCOPE)
    leader = host.spawn()
    probe.adopt(SCOPE, leader.pid)
    worker = host.spawn(parent=leader.pid)
    host.jobs[job_name(SCOPE)].pids.append(worker.pid)
    read = processes.scope_reader(probe)
    assert read is not None
    assert set(read(SCOPE)) == {leader.pid, worker.pid}
    assert read("/ballast/no-such") == ()


def test_a_cgroup_is_empty_only_if_it_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "cgroup.controllers").write_text("memory")
    scope = tmp_path / "a"
    child = scope / "b"
    child.mkdir(parents=True)
    (scope / "cgroup.procs").write_text("11\n")
    (child / "cgroup.procs").write_text("12\n")
    probe = CgroupV2Probe(tmp_path)
    read = processes.scope_reader(probe)
    assert read is not None
    assert read("/a") == (11, 12)
    assert read("/gone") == ()
    listed = probe.scope_pids
    failures = [ProbeError("a group below it was removed meanwhile")]

    def once(group: str) -> tuple[int, ...]:
        if failures:
            raise failures.pop()
        return listed(group)

    with monkeypatch.context() as patch:
        patch.setattr(probe, "scope_pids", once)
        assert read("/a") == (11, 12)
    (child / "cgroup.procs").write_text("damaged")
    with pytest.raises(ProbeError):
        read("/a")
    (tmp_path / "cgroup.controllers").unlink()
    with pytest.raises(ProbeError):
        read("/gone")
    assert processes.scope_reader(object()) is None


def test_a_group_whose_records_or_rows_cannot_be_read_is_not_taken_for_less(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    began = "Tue Dec 22 09:05:01 2026"
    scope = "/ballast-pgrp/70-1"
    rows = [f"70 1 70 S 100 {began}", "71 1 70 S 100 damaged", "72 1 72 S 100 damaged"]

    def ps(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, "\n".join(rows) + "\n", "")

    probe = ProcessGroupProbe(runner=ps)
    read = processes.scope_reader(probe)
    assert read is not None
    assert read(scope) == (70, 71)
    rows.append("damaged")
    with pytest.raises(ProbeError):
        read(scope)
    rows.pop()

    def unreadable(*_: object) -> Escapees:
        raise ProbeError("the launch records cannot be read")

    monkeypatch.setattr(probe, "_recorded", unreadable)
    with pytest.raises(ProbeError):
        read(scope)


def test_a_windows_process_asked_for_is_read_first_and_outside_the_budget() -> None:
    api = FakeWindowsApi()
    api.listed = [detail(8, 0, 100, memory=1), detail(16, 0, 300, memory=9)]
    ticks = iter(range(100))
    table = processes.WindowsProcessTable(
        api, boot_id=lambda: BOOT, budget_s=1.0, clock=lambda: float(next(ticks))
    )
    assert {row.key.pid: row.mine for row in table.read(first=8)} == {8: True, 16: True}
    assert api.commands == [8, 16]


def test_a_windows_table_is_read_by_one_thread_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = FakeWindowsApi()
    api.listed = [detail(8, 0, 100)]
    inside = threading.Event()
    release = threading.Event()
    running: list[int] = []
    most: list[int] = []
    listed = api.process_details

    def slow() -> tuple[windows.ProcessDetail, ...]:
        running.append(1)
        most.append(len(running))
        inside.set()
        release.wait(0.5)
        running.pop()
        return listed()

    monkeypatch.setattr(api, "process_details", slow)
    table = processes.WindowsProcessTable(api, boot_id=lambda: BOOT)
    threads = [threading.Thread(target=table.read) for _ in range(2)]
    threads[0].start()
    assert inside.wait(5)
    threads[1].start()
    threads[1].join(0.1)
    release.set()
    for thread in threads:
        thread.join(5)
    assert max(most) == 1


@pytest.mark.parametrize(("numbers", "own"), [({}, True), ({1: 5}, False), ({7: 0}, False)])
def test_a_macos_zombie_or_another_real_user_is_not_our_own(
    numbers: dict[int, int], own: bool
) -> None:
    class Library(FakeLibproc):
        def proc_pidinfo(self, pid: int, a: int, b: int, ref: Any, size: int) -> int:
            found = super().proc_pidinfo(pid, a, b, ref, size)
            ref._obj.numbers[7] = 501
            for index, value in numbers.items():
                ref._obj.numbers[index] = value
            return found

    def ps(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "")

    identity = processes.MacosIdentity(ps, library=Library({9: (501, 5 * US, 0)}), euid=501)
    assert (identity.own(9) is not None) is own


def test_the_reserved_argument_of_a_state_change_is_32_bits() -> None:
    for _, _, argtypes in windows._STATE_CHANGE:
        assert argtypes[-1] is ctypes.c_uint32


@pytest.mark.parametrize(("user", "real", "whose"), [(501, 501, 501), (501, 0, 0), (0, 501, 0)])
def test_without_libproc_the_real_user_counts_too(user: int, real: int, whose: int) -> None:
    began = "Tue Dec 22 09:05:01 2026"

    def ps(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if "comm=" in argv:
            text = "9 python\n"
        elif "-p" in argv:
            text = f"{user} {real} S {began}\n"
        else:
            text = f"9 1 {user} {real} S 100 {began} python -m pytest\n"
        return subprocess.CompletedProcess(argv, 0, text, "")

    identity = processes.MacosIdentity(ps, library=FakeLibproc({}), euid=501)
    found = identity.look(9)
    assert found is not None
    assert found[1] == whose
    identity.library = None
    (row,) = processes.MacosProcessTable(ps, identity=identity).read()
    assert (row.mine, row.memory, row.argv) == (
        whose == 501,
        100 * 1024,
        ("python", "-m", "pytest"),
    )
