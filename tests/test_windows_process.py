"""Windows workloads: job objects, the process driver and the daemon on top of them.

Most tests run on every host against :class:`~tests.windows_fakes.FakeWindows`, which
stands in for ``kernel32`` below the real ctypes wrapper. The last section needs Windows.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import tracemalloc
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest
from click.testing import CliRunner
from hypothesis import example, given, settings
from hypothesis import strategies as st

from ballastd import cli, hostos, win32
from ballastd.api import runtime as runtime_module
from ballastd.api.runtime import DaemonRuntime, ServerSettings, build_components
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig, windows_problem
from ballastd.doctor import CheckStatus, run_doctor
from ballastd.drivers.protocol import Driver, Finalizer, ScopeOwner
from ballastd.drivers.windows_process import (
    WindowsProcessDriver,
    is_batch_file,
    launch_environment,
)
from ballastd.errors import (
    DriverError,
    LaunchRejected,
    ProbeError,
    ReservationInvalid,
    ScopeGone,
    StateStoreLocked,
)
from ballastd.lease import ProcessIdentity
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator.attribution import HostAttributor
from ballastd.probes.protocol import (
    CgroupProbe,
    MemInfoProbe,
    ScopeState,
    TargetProbe,
    WorkloadUsageProbe,
)
from ballastd.probes.windows_gpu import (
    ADAPTER_DEDICATED,
    PROCESS_LOCAL,
    PdhCounters,
    WindowsGpuProbe,
)
from ballastd.probes.windows_jobs import (
    UNMANAGED_GROUP,
    WindowsJobProbe,
    job_name,
    read_boot_id,
    scope_bytes,
)
from ballastd.probes.windows_memory import WindowsMemoryProbe, parse_physical_memory
from ballastd.probes.windows_scope import _Backlog, _Clock
from ballastd.store import StateStore
from ballastd.store.lock import StateDirLock
from ballastd.win32 import (
    Kernel32,
    PhysicalMemory,
    ProcessMemory,
    Win32Error,
)
from ballastd.workload import LaunchSpec
from tests import conftest
from tests.windows_fakes import (
    CLOCKS,
    GIB,
    WIN_BOOT,
    FakeMsvcrt,
    FakePdh,
    FakePopen,
    FakeProcess,
    FakeWindows,
    driver_entry,
    registry,
)

ON_WINDOWS = sys.platform == "win32"
STORE_PREFIX = r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.11_3.11.9_x64"
SPEC = LaunchSpec(argv=("server.exe", "--port", "8080"), env={"Path": "C:\\tools"})


@pytest.fixture
def host() -> FakeWindows:
    return FakeWindows()


@pytest.fixture
def jobs(host: FakeWindows) -> WindowsJobProbe:
    return WindowsJobProbe(host.api, boot_id=WIN_BOOT)


@pytest.fixture
def driver(host: FakeWindows, jobs: WindowsJobProbe) -> WindowsProcessDriver:
    return make_driver(host, jobs)


@pytest.fixture
def at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """What is found outside the job is put into it by the same look, however new it is."""
    monkeypatch.setattr("ballastd.probes.windows_scope._SETTLING", 0)


def unpackaged() -> bool:
    """These tests run on simulated processes, whatever Python runs the tests."""
    return False


def make_driver(host: FakeWindows, jobs: WindowsJobProbe) -> WindowsProcessDriver:
    environ = {"SystemRoot": "C:\\Windows", "PATH": "C:\\bin", "BALLASTD_MUTATE_TOKEN": "secret"}
    popen: Any = partial(FakePopen, host)
    return WindowsProcessDriver(
        jobs, popen=popen, environ=environ, timeout=0.1, packaged=unpackaged
    )


def test_structure_sizes_match_the_64_bit_sdk() -> None:
    sizes = {
        win32.MemoryStatusEx: 64,
        win32.ProcessMemoryCountersEx: 80,
        win32.ProcessMemoryCountersEx2: 96,
        win32.JobAccounting: 48,
        win32.ExtendedLimitInformation: 144,
        win32.ThreadEntry32: 28,
        win32.CompletionPortAssociation: 16,
        win32.SystemProcessInformation: 96,
        win32.ProcessBasicInformation: 48,
    }
    assert {s: ctypes.sizeof(s) for s in sizes} == sizes
    assert win32.JobAccounting.ActiveProcesses.offset == 40
    assert win32.SystemProcessInformation.CreateTime.offset == 32
    assert win32.SystemProcessInformation.UniqueProcessId.offset == 80
    assert win32.SystemProcessInformation.InheritedFromUniqueProcessId.offset == 88
    assert win32.ProcessBasicInformation.InheritedFromUniqueProcessId.offset == 40


def test_protocols(jobs: WindowsJobProbe, driver: WindowsProcessDriver) -> None:
    assert isinstance(jobs, CgroupProbe)
    assert isinstance(jobs, WorkloadUsageProbe)
    assert isinstance(jobs, TargetProbe)
    assert isinstance(driver, Driver)
    assert isinstance(driver, ScopeOwner)
    assert isinstance(driver, Finalizer)
    assert isinstance(WindowsMemoryProbe(), MemInfoProbe)


@pytest.mark.skipif(ON_WINDOWS, reason="kernel32 exists here")
def test_libraries_are_missing_off_windows() -> None:
    with pytest.raises(OSError, match="only available on Windows"):
        Kernel32().uptime_ms()
    with pytest.raises(ProbeError, match="only available on Windows"):
        WindowsMemoryProbe().read_meminfo()


def test_posix_modules_are_skipped_on_windows_even_if_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def marks(platform: str) -> list[list[str]]:
        monkeypatch.setattr(sys, "platform", platform)
        added: list[list[str]] = [[], []]
        items: Any = [
            SimpleNamespace(
                path=Path(name),
                add_marker=lambda mark, to=to: to.append(mark.name),
                get_closest_marker=lambda _: None,
            )
            for name, to in zip(
                ("test_windows_portability.py", "test_ledger.py"), added, strict=True
            )
        ]
        conftest.pytest_collection_modifyitems(items)
        return added

    assert marks("win32") == [["skip"], []]
    assert marks("linux") == [[], []]


def test_missing_export_is_an_os_error() -> None:
    with pytest.raises(OSError, match="does not export"):
        Kernel32(lambda _: object()).uptime_ms()


def test_physical_memory(host: FakeWindows) -> None:
    info = WindowsMemoryProbe(host.api).read_meminfo()
    assert (info.mem_total, info.mem_available) == (64 * GIB, 40 * GIB)
    assert (info.swap_total, info.swap_free) == (8 * GIB, 5 * GIB)
    host.fail["GlobalMemoryStatusEx"] = 5
    with pytest.raises(ProbeError, match="error 5"):
        WindowsMemoryProbe(host.api).read_meminfo()


def test_physical_memory_edge_cases() -> None:
    info = parse_physical_memory(PhysicalMemory(8, 9, 4, 1))
    assert (info.mem_available, info.swap_total, info.swap_free) == (8, 0, 0)
    with pytest.raises(ProbeError):
        parse_physical_memory(PhysicalMemory(0, 0, 0, 0))


@pytest.mark.parametrize(
    ("processes", "expected"),
    [
        ([], 0),
        ([(10, 4)], 10),
        ([(10, 4), (12, 5)], 16),
        ([(10, None), (12, None)], 12),
        ([(3, 9)], 3),
    ],
)
def test_scope_usage_never_counts_a_shared_page_twice(
    processes: list[tuple[int, int | None]], expected: int
) -> None:
    assert scope_bytes(ProcessMemory(ws, private) for ws, private in processes) == expected


def test_boot_id_follows_the_boot_counter_then_the_boot_time(host: FakeWindows) -> None:
    def boot(count: int | None, now: float = 0.0, machine: str = "machine-a") -> str:
        return read_boot_id(
            host.api, machine=lambda: machine, counter=lambda: count, now=lambda: now
        )

    assert boot(41) == boot(41)
    assert boot(41) != boot(42)
    assert boot(None, 1_000_000.0) == boot(None, 1_000_010.0)
    assert boot(None, 1_000_000.0) != boot(None, 1_001_000.0)
    host.fail["GetTickCount64"] = 1
    assert WindowsJobProbe(host.api, boot_id=WIN_BOOT).boot_id == WIN_BOOT


@pytest.mark.parametrize("count", [42, None])
def test_boot_ids_of_two_hosts_never_collide(host: FakeWindows, count: int | None) -> None:
    def boot(machine: str) -> str:
        return read_boot_id(
            host.api, machine=lambda: machine, counter=lambda: count, now=lambda: 1e6
        )

    ids = {boot(machine) for machine in ("machine-a", "machine-b", "MACHINE-B ")}
    assert len(ids) == 2
    assert not any("machine" in i for i in ids)


@pytest.mark.parametrize("machine", [None, "", " "])
def test_a_host_without_identity_has_no_boot_id(host: FakeWindows, machine: str | None) -> None:
    with pytest.raises(ProbeError, match="MachineGuid"):
        read_boot_id(host.api, machine=lambda: machine, counter=lambda: 42)


def test_launch_joins_the_job_before_it_runs(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    fake = host.processes[process.pid]
    job = host.jobs[job_name("/ballast/w1")]
    assert host.calls.index("AssignProcessToJobObject") < host.calls.index("ResumeThread")
    assert not fake.suspended
    assert job.pids == [process.pid]
    assert job.limits == win32.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    assert process == ProcessIdentity(
        boot_id=WIN_BOOT,
        pid=fake.pid,
        start_time_ticks=fake.created,
        cgroup_path="/ballast/w1",
    )
    assert driver.is_alive(process)
    assert not driver.is_drained(process)
    assert driver.exit_status(process) is None
    assert len(host.open_handles()) == 3


def test_popen_gets_argv_and_a_minimal_environment(
    host: FakeWindows, jobs: WindowsJobProbe
) -> None:
    seen: list[FakePopen] = []

    def popen(argv: list[str], **kwargs: Any) -> Any:
        seen.append(FakePopen(host, argv, **kwargs))
        return seen[-1]

    WindowsProcessDriver(
        jobs,
        popen=popen,
        environ={"systemroot": "C:\\Windows", "PATH": "x", "HF_TOKEN": "t"},
        packaged=unpackaged,
    ).launch("w1", SPEC)
    assert seen[0].argv == ["server.exe", "--port", "8080"]
    assert seen[0].kwargs["env"] == {"SYSTEMROOT": "C:\\Windows", "Path": "C:\\tools"}
    assert seen[0].kwargs["creationflags"] == 0x204
    assert "shell" not in seen[0].kwargs


def test_environment_names_ignore_case() -> None:
    merged = launch_environment({"Path": "a", "Temp": "t", "SECRET": "s"}, {"path": "b", "X": "1"})
    assert merged == {"TEMP": "t", "path": "b", "X": "1"}


def test_of_several_spellings_of_a_variable_the_last_one_is_kept() -> None:
    assert launch_environment({}, {"Path": "first", "PATH": "second"}) == {"PATH": "second"}
    assert launch_environment({"path": "base"}, {"PATH": "1", "Path": "2"}) == {"Path": "2"}


def test_a_daemon_crash_right_after_process_creation_leaves_nothing(host: FakeWindows) -> None:
    created: list[FakePopen] = []

    def crash(argv: list[str], **kwargs: Any) -> Any:
        created.append(FakePopen(host, argv, **kwargs))
        host.close_all()
        raise SystemExit("the daemon is gone")

    jobs = WindowsJobProbe(host.api, boot_id=WIN_BOOT)
    with pytest.raises(SystemExit):
        WindowsProcessDriver(jobs, popen=crash, packaged=unpackaged).launch("w1", SPEC)
    assert created[0].process.suspended
    assert created[0].process.exit_code is not None


def test_the_guard_job_is_joined_once(host: FakeWindows, driver: WindowsProcessDriver) -> None:
    driver.launch("w1", SPEC)
    driver.launch("w2", SPEC)
    (guard,) = [job for name, job in host.jobs.items() if name not in host.workload_jobs()]
    assert guard.limits == win32.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    assert guard.pids == [host.own.pid, *host.processes]


def test_nothing_is_launched_without_the_guard_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    host.fail["AssignProcessToJobObject"] = 5
    with pytest.raises(LaunchRejected, match="AssignProcessToJobObject"):
        driver.launch("w1", SPEC)
    assert not host.processes
    assert not host.handles


def test_a_daemon_whose_children_escape_launches_nothing(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    host.inherits_jobs = False
    with pytest.raises(DriverError, match="Microsoft Store"):
        driver.launch("w1", SPEC)
    (child,) = host.processes.values()
    assert child.suspended
    assert child.exit_code is not None
    assert driver.reclaim_scope("w1")
    assert not host.workload_jobs()


def test_a_packaged_python_is_refused_before_anything_starts(
    host: FakeWindows, jobs: WindowsJobProbe, monkeypatch: pytest.MonkeyPatch
) -> None:
    popen: Any = partial(FakePopen, host)
    injected = WindowsProcessDriver(jobs, popen=popen, packaged=lambda: True)
    default = WindowsProcessDriver(jobs, popen=popen)
    monkeypatch.setattr(sys, "base_prefix", STORE_PREFIX)
    for driver in (injected, default):
        with pytest.raises(LaunchRejected, match=r"error 5.*python\.org or uv"):
            driver.launch("w1", SPEC)
    assert not host.processes
    assert not host.jobs
    monkeypatch.setattr(sys, "base_prefix", "C:\\Python312")
    assert default.launch("w1", SPEC).pid in host.processes


@pytest.mark.usefixtures("at_once")
def test_descendants_created_outside_the_job_are_put_into_it(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True, working_set=GIB, private=GIB)
    grandchild = host.fork(child.pid, escapes=True, working_set=GIB, private=GIB)
    outsider = host.spawn(parent=4)
    job = host.jobs[job_name(process.cgroup_path)]
    assert job.pids == [process.pid]
    usage = driver.jobs.read_workload_usage("w1", process.cgroup_path)
    assert usage.usage == {"host": 2 * GIB}
    assert job.pids == [process.pid, child.pid, grandchild.pid]
    host.close_all()
    assert None not in (child.exit_code, grandchild.exit_code)
    assert outsider.exit_code is None


def test_an_escaped_child_is_found_after_its_parent_has_ended(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    host.exit(process.pid)
    assert not driver.is_drained(process)
    driver.kill(process)
    assert child.exit_code == 1
    assert driver.is_drained(process)
    driver.finalize(process)
    assert not host.open_handles()


def test_stopping_ends_escaped_children_and_those_they_start_meanwhile(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    late: list[Any] = []
    terminate = host.api.terminate_job

    def racing(job: int, exit_code: int = 1) -> None:
        if not late:
            late.append(host.fork(process.pid, escapes=True))
        terminate(job, exit_code)

    monkeypatch.setattr(host.api, "terminate_job", racing)
    child = host.fork(process.pid, escapes=True)
    driver.kill(process)
    assert child.exit_code == 1
    assert late[0].exit_code == 1
    assert driver.is_drained(process)


@pytest.mark.parametrize("ahead", [0, 100])
def test_a_child_older_than_the_member_with_its_parents_pid_is_not_ours(
    host: FakeWindows, driver: WindowsProcessDriver, ahead: int
) -> None:
    """However late the clock says it was created: it ran before the workload."""
    foreign = host.spawn(parent=host.next_pid + 4)
    foreign.created += ahead
    process = driver.launch("w1", SPEC)
    assert foreign.parent == process.pid
    driver.kill(process)
    assert foreign.exit_code is None
    assert driver.is_drained(process)


def breached(driver: WindowsProcessDriver, process: ProcessIdentity) -> None:
    """However often one asks, the scope is neither drained nor removable."""
    workload = process.cgroup_path.rpartition("/")[2]
    for _ in range(2):
        assert not driver.is_drained(process)
        assert driver.jobs.scope_state(process.cgroup_path) is ScopeState.POPULATED
        with pytest.raises(DriverError, match="running until an operator acknowledges it"):
            driver.kill(process)
        with pytest.raises(DriverError, match="running until an operator acknowledges it"):
            driver.finalize(process)
        with pytest.raises(DriverError, match="running until an operator acknowledges it"):
            driver.reclaim_scope(workload)


def test_an_escaped_child_that_exits_leaves_its_grandchild_undrained(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True, unassignable=True)
    assert not driver.is_drained(process)
    grandchild = host.fork(child.pid, escapes=True, unassignable=True)
    host.exit(child.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert grandchild.exit_code is None


def test_a_grandchild_nobody_saw_start_still_counts(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True, unassignable=True)
    assert not driver.is_drained(process)
    between = host.fork(child.pid, escapes=True, unassignable=True)
    unseen = host.fork(between.pid, escapes=True, unassignable=True)
    for pid in (between.pid, child.pid, process.pid):
        host.exit(pid)
    breached(driver, process)
    host.exit(unseen.pid)
    breached(driver, process)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("step", ["AssignProcessToJobObject", "OpenProcess"])
def test_a_breach_outlives_its_cause(
    host: FakeWindows, driver: WindowsProcessDriver, step: str, caplog: pytest.LogCaptureFixture
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    host.fail[step] = 5
    assert not driver.is_drained(process)
    host.fail.clear()
    breached(driver, process)
    assert child.exit_code == 1
    assert [r.levelname for r in caplog.records] == ["ERROR"]
    assert f"process {child.pid} escaped the job object of /ballast/w1" in caplog.text


def test_what_an_unassignable_child_starts_is_contained_if_possible(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True, unassignable=True)
    grandchild = host.fork(child.pid, escapes=True)
    with pytest.raises(DriverError, match=f"process {child.pid} escaped"):
        driver.kill(process)
    assert (child.exit_code, grandchild.exit_code) == (None, 1)


@pytest.mark.parametrize("terminate_fails", [False, True])
def test_an_unassignable_child_neither_saves_the_others_nor_goes_unreported(
    host: FakeWindows, driver: WindowsProcessDriver, terminate_fails: bool
) -> None:
    process = driver.launch("w1", SPEC)
    stuck = host.fork(process.pid, escapes=True, unassignable=True)
    other = host.fork(process.pid, escapes=True)
    if terminate_fails:
        host.fail["TerminateJobObject"] = 6
    with pytest.raises(DriverError, match=rf"process {stuck.pid} escaped .*error 5"):
        driver.kill(process)
    host.fail.clear()
    assert (other.exit_code, host.processes[process.pid].exit_code) == (
        (None, None) if terminate_fails else (1, 1)
    )
    breached(driver, process)


def test_a_breached_workload_does_not_fail_the_sweep_for_others(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process, healthy = driver.launch("w1", SPEC), driver.launch("w2", SPEC)
    host.processes[process.pid].working_set = GIB
    host.fork(process.pid, escapes=True, unassignable=True, working_set=5 * GIB)
    usage = driver.jobs.read_workload_usage("w1", process.cgroup_path)
    assert (usage.usage, usage.populated) == ({"host": GIB}, True)
    host.exit(process.pid)
    usage = driver.jobs.read_workload_usage("w1", process.cgroup_path)
    assert (usage.usage, usage.populated) == ({"host": 0}, True)
    driver.kill(healthy)
    assert driver.is_drained(healthy)
    driver.finalize(healthy)


def during(host: FakeWindows, call: str, action: Callable[[], object], nth: int = 1) -> None:
    """Let something happen once, right before the ``nth`` next library call of that name."""
    left = nth

    def meanwhile(name: str) -> None:
        nonlocal left
        left -= name == call
        if left == 0:
            left = -1
            action()

    host.meanwhile = meanwhile


def after_this(host: FakeWindows, action: Callable[[], object]) -> None:
    """Let something happen right before the library call after the one about to be made."""

    def meanwhile(_name: str) -> None:
        host.meanwhile = lambda _: None
        action()

    host.meanwhile = meanwhile


JOB_QUERY: Final = "QueryInformationJobObject"


def fail_now(host: FakeWindows, call: str, then: Callable[[], object] = lambda: None) -> None:
    """Let the library call about to be made fail, and something happen after it."""
    host.fail[call] = 0xC0000001 if call.startswith("Nt") else 31

    def recover(_name: str) -> None:
        host.fail.clear()
        host.meanwhile = lambda _: None
        then()

    host.meanwhile = recover


def fail_once(
    host: FakeWindows, call: str, then: Callable[[], object] = lambda: None, nth: int = 1
) -> None:
    """Let the ``nth`` next library call of that name fail, and something happen after it."""
    during(host, call, lambda: fail_now(host, call, then), nth)


def fail_repeatedly(
    host: FakeWindows, call: str, times: int, then: Callable[[], object] = lambda: None
) -> None:
    """Let the next library calls of that name fail, and something happen after the last one."""
    more = then if times == 1 else lambda: fail_repeatedly(host, call, times - 1, then)
    fail_once(host, call, more)


def leave_behind(host: FakeWindows, pid: int) -> Any:
    """A running grandchild of a process, whose own parent was never on any list."""
    between = host.fork(pid)
    left = host.fork(between.pid)
    host.vanish(between.pid)
    return left


def end(host: FakeWindows, process: Any) -> None:
    """End a process; its PID can be reused unless somebody holds it."""
    (host.exit if process in host.handles.values() else host.vanish)(process.pid)


def around_the_list(
    host: FakeWindows,
    before: Callable[[], object] = lambda: None,
    after: Callable[[], object] = lambda: None,
) -> None:
    """Let something happen right before and right after the next process list is taken."""

    def follow() -> None:
        before()

        after_this(host, after)

    during(host, "NtQuerySystemInformation", follow)


def healthy(host: FakeWindows, driver: WindowsProcessDriver, process: ProcessIdentity) -> None:
    """The scope was not breached: once ended it is released, and nothing stays open."""
    assert driver.jobs._scopes[process.cgroup_path].breach is None
    driver.kill(process)
    assert driver.is_drained(process)
    driver.finalize(process)
    assert not host.open_handles()


def test_a_chain_of_escapes_that_outruns_every_look_is_not_a_release(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    chain = [process.pid]

    def move_on(name: str) -> None:
        if name == "NtQuerySystemInformation":
            chain.append(host.fork(chain[-1], escapes=True).pid)
        elif name == "AssignProcessToJobObject":
            host.exit(chain[-1])

    host.exit(process.pid)
    host.meanwhile = move_on
    breached(driver, process)


def test_starting_processes_faster_than_they_are_ended_is_an_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    chain = [process.pid]

    def move_on(name: str) -> None:
        if name == "TerminateJobObject":
            chain.append(host.fork(chain[-1], escapes=True).pid)

    host.meanwhile = move_on
    with pytest.raises(DriverError, match="keeps starting processes"):
        driver.kill(process)
    host.meanwhile = lambda _: None
    healthy(host, driver, process)


@pytest.mark.parametrize("reuse", [False, True])
def test_a_stray_that_ends_before_it_is_opened_is_a_breach(
    host: FakeWindows, driver: WindowsProcessDriver, reuse: bool
) -> None:
    """Nothing is done to its child, which can no longer be told from a stranger."""
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    grandchild = host.fork(child.pid, escapes=True)
    host.exit(process.pid)
    strangers = []

    def end() -> None:
        host.vanish(child.pid)
        if reuse:
            strangers.append(host.spawn(pid=child.pid))
            strangers.append(host.fork(child.pid))

    around_the_list(host, after=end)
    assert not driver.is_drained(process)
    breached(driver, process)
    assert [p.exit_code for p in (grandchild, *strangers)] == [None] * (1 + len(strangers))


def test_a_vanished_stray_is_a_breach_even_if_nothing_else_is_seen(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    between = host.fork(child.pid, escapes=True)
    unseen = host.fork(between.pid, escapes=True)
    host.vanish(between.pid)
    host.exit(process.pid)
    around_the_list(host, after=lambda: host.vanish(child.pid))
    breached(driver, process)
    assert unseen.exit_code is None


def test_short_lived_children_in_the_job_are_no_breach(
    host: FakeWindows, driver: WindowsProcessDriver, caplog: pytest.LogCaptureFixture
) -> None:
    process = driver.launch("w1", SPEC)
    children: list[Any] = []

    def end_two() -> None:
        for child in children[:2]:
            host.vanish(child.pid)

    around_the_list(
        host, lambda: children.extend(host.fork(process.pid) for _ in range(3)), end_two
    )
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert not caplog.records


@pytest.mark.parametrize("ends", [False, True])
@pytest.mark.parametrize("listed", [False, True])
def test_a_vanished_stray_is_not_mistaken_for_a_child_in_the_job(
    host: FakeWindows, driver: WindowsProcessDriver, listed: bool, ends: bool
) -> None:
    """Whatever else joins the job during the look, and whether that has ended by then."""
    process = driver.launch("w1", SPEC)
    stray = host.fork(process.pid, escapes=True)

    def start() -> None:
        child = host.fork(process.pid)
        if ends:
            host.vanish(child.pid)

    def after() -> None:
        if not listed:
            start()
        host.vanish(stray.pid)

    around_the_list(host, start if listed else lambda: None, after)
    assert not driver.is_drained(process)
    breached(driver, process)


def test_a_child_whose_notification_is_lost_is_recognised_by_its_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    job = host.jobs[job_name(process.cgroup_path)]

    def silently() -> None:
        job.pids.append(host.spawn(parent=process.pid).pid)

    around_the_list(host, silently)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_a_process_that_windows_may_still_be_creating_is_left_alone(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """Put into our job too early, it would fail to start. Until then it counts as running."""
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    host.exit(process.pid)
    inside = host.jobs[job_name(process.cgroup_path)].pids
    for _ in range(4):
        assert not driver.is_drained(process)
        assert child.pid not in inside
        host.go_on(490)
    grandchild = host.fork(child.pid, escapes=True)
    host.go_on(100)
    assert not driver.is_drained(process)
    assert child.pid in inside
    assert grandchild.pid not in inside
    host.go_on(2_016)
    assert not driver.is_drained(process)
    assert grandchild.pid in inside
    healthy(host, driver, process)


def test_a_process_that_is_to_end_anyway_is_put_into_the_job_at_once(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    children = [host.fork(process.pid, escapes=True)]
    assert not driver.is_drained(process)
    children.append(host.fork(process.pid, escapes=True))
    healthy(host, driver, process)
    assert [child.exit_code for child in children] == [1, 1]


@pytest.mark.parametrize("ends", [False, True])
def test_one_that_cannot_be_put_into_the_job_once_it_is_due_is_a_breach(
    host: FakeWindows, driver: WindowsProcessDriver, ends: bool
) -> None:
    """If it ends before, what it started may have been missed."""
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True, unassignable=True)
    assert not driver.is_drained(process)
    assert driver.jobs._scopes[process.cgroup_path].breach is None
    if ends:
        host.exit(child.pid)
    else:
        host.go_on(2_016)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("step", ["OpenProcess", "AssignProcessToJobObject"])
def test_a_stray_that_ends_before_it_is_contained_is_a_breach(
    host: FakeWindows, driver: WindowsProcessDriver, step: str
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    grandchild = host.fork(child.pid, escapes=True, unassignable=True)
    during(
        host,
        "IsProcessInJob",
        lambda: during(host, step, lambda: host.exit(child.pid)),
    )
    assert not driver.is_drained(process)
    assert f"process {child.pid} " in str(driver.jobs._scopes[process.cgroup_path].breach)
    host.exit(grandchild.pid)
    breached(driver, process)


def test_a_pid_reused_before_it_is_opened_does_not_lead_to_a_stranger(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stray = host.fork(process.pid, escapes=True)
    strangers: list[Any] = []

    def reuse() -> None:
        host.vanish(stray.pid)
        strangers.append(host.spawn(pid=stray.pid, parent=4))

    during(host, "OpenProcess", reuse)
    breached(driver, process)
    assert strangers[0].exit_code is None
    assert strangers[0].pid not in host.jobs[job_name(process.cgroup_path)].pids


def test_a_pid_reused_inside_the_job_does_not_hide_the_stray_that_had_it(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stray = host.fork(process.pid, escapes=True)

    def reuse() -> None:
        host.vanish(stray.pid)
        host.fork(process.pid, pid=stray.pid)

    during(host, "OpenProcess", reuse)
    breached(driver, process)


@pytest.mark.parametrize("holder_ends", [False, True])
def test_the_children_of_whoever_gets_a_pid_of_the_job_are_left_alone(
    host: FakeWindows, driver: WindowsProcessDriver, holder_ends: bool
) -> None:
    """With the holder gone nobody can tell whose child it is: a breach, but no kill."""
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    host.vanish(worker.pid)
    holder = host.spawn(pid=worker.pid, parent=4)
    child = host.fork(holder.pid)
    if holder_ends:
        host.vanish(holder.pid)
    assert not driver.is_drained(process)
    if holder_ends:
        breached(driver, process)
    else:
        healthy(host, driver, process)
        assert holder.exit_code is None
    assert child.exit_code is None


def test_a_pid_of_the_job_reused_by_a_system_process_fails_no_sweep(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    host.vanish(worker.pid)
    host.spawn(pid=worker.pid, parent=4, denied=True)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_an_older_process_whose_parent_had_the_pid_of_a_member_is_no_breach(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    launcher = host.spawn(parent=4)
    older = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    process = driver.launch("w1", SPEC)
    member = host.fork(process.pid, pid=launcher.pid)
    around_the_list(host, after=lambda: host.vanish(older.pid))
    assert not driver.is_drained(process)
    assert member.pid in driver.jobs._scopes[process.cgroup_path].members
    healthy(host, driver, process)


def test_a_process_once_known_as_a_stranger_stays_one(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    launcher = host.spawn(parent=4)
    orphan = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    assert not driver.is_drained(process)
    host.fork(process.pid, pid=launcher.pid)
    host.vanish(launcher.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert orphan.exit_code is None


@pytest.mark.parametrize("escapes", [False, True])
@pytest.mark.parametrize(
    ("step", "code"),
    [
        ("GetProcessTimes", 31),
        ("NtQueryInformationProcess", 0xC0000001),
        ("IsProcessInJob", 31),
        ("OpenProcess", 1450),
        ("GetQueuedCompletionStatus", 31),
    ],
)
def test_a_failed_look_forgets_nothing(
    host: FakeWindows, driver: WindowsProcessDriver, step: str, code: int, escapes: bool
) -> None:
    """A child seen by a look that failed, and gone by the next: breach only if it escaped."""
    process = driver.launch("w1", SPEC)
    children: list[Any] = []
    around_the_list(
        host,
        lambda: children.append(host.fork(process.pid, escapes=escapes)),
        lambda: host.fail.update({step: code}),
    )
    with suppress(DriverError):
        driver.is_drained(process)
    host.fail.clear()
    assert driver.jobs._scopes[process.cgroup_path].breach is None
    end(host, children[0])
    host.exit(process.pid)
    if escapes:
        breached(driver, process)
    else:
        healthy(host, driver, process)


def test_a_process_that_cannot_be_waited_for_has_not_ended(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fail["WaitForSingleObject"] = 6
    with pytest.raises(DriverError, match="error 6"):
        driver.is_drained(process)
    host.fail.clear()
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_a_transient_failure_to_ask_for_the_job_is_no_breach(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fork(process.pid)
    host.fail["IsProcessInJob"] = 31
    with pytest.raises(DriverError, match="error 31"):
        driver.is_drained(process)
    host.fail.clear()
    assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.parametrize("step", ["OpenProcess", "IsProcessInJob"])
def test_an_escaped_child_of_a_process_that_just_left_the_job_is_not_a_release(
    host: FakeWindows, driver: WindowsProcessDriver, step: str
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    during(host, step, lambda: host.exit(worker.pid) if step[0] == "I" else host.vanish(worker.pid))
    assert not driver.is_drained(process)
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.usefixtures("at_once")
def test_what_starts_after_the_list_was_taken_is_not_overlooked(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """The last process of the job starts another one outside it and ends during the look."""
    process = driver.launch("w1", SPEC)
    late: list[Any] = []

    def hand_over() -> None:
        late.append(host.fork(process.pid, escapes=True))
        host.exit(process.pid)

    around_the_list(host, after=hand_over)
    assert not driver.is_drained(process)
    assert not driver.is_drained(process)
    assert late[0].pid in host.jobs[job_name(process.cgroup_path)].pids
    healthy(host, driver, process)


def test_a_process_that_joins_and_ends_during_a_look_is_followed_up_by_the_next(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    late: list[Any] = []

    def hand_over() -> None:
        worker = host.fork(process.pid)
        late.append(host.fork(worker.pid, escapes=True))
        host.vanish(worker.pid)

    around_the_list(host, after=hand_over)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert late[0].exit_code is None


def test_who_joined_is_not_asked_again_when_a_look_is_resumed(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stray = host.fork(process.pid, escapes=True)
    host.fail["OpenProcess"] = 1450
    with pytest.raises(DriverError, match="error 1450"):
        driver.is_drained(process)
    host.fail.clear()
    host.vanish(stray.pid)
    host.fork(process.pid, pid=stray.pid)
    assert not driver.is_drained(process)
    breached(driver, process)


def test_what_a_process_put_into_the_job_by_others_started_is_ours(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    started: list[Any] = []

    def start() -> None:
        guest = host.spawn(parent=4)
        host.jobs[job_name(process.cgroup_path)].add(guest.pid)
        started.extend((guest, host.fork(guest.pid, escapes=True)))

    def end() -> None:
        for process in started:
            host.vanish(process.pid)

    around_the_list(host, start, end)
    assert not driver.is_drained(process)
    breached(driver, process)


@pytest.mark.parametrize("escapes", [False, True])
def test_whoever_reuses_a_pid_of_the_job_before_the_list_neither_adds_nor_hides_children(
    host: FakeWindows, driver: WindowsProcessDriver, escapes: bool
) -> None:
    process = driver.launch("w1", SPEC)
    left: list[Any] = []

    def hand_over() -> None:
        worker = host.fork(process.pid)
        if escapes:
            left.append(host.fork(worker.pid, escapes=True))
        host.vanish(worker.pid)
        left.append(host.spawn(pid=worker.pid, parent=4))
        if not escapes:
            left.append(host.fork(worker.pid))

    around_the_list(host, hand_over)
    assert not driver.is_drained(process)
    if escapes:
        host.exit(process.pid)
        breached(driver, process)
    else:
        healthy(host, driver, process)
    assert {p.exit_code for p in left} == {None}


def test_the_children_of_whoever_had_a_pid_before_the_job_are_not_ours(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    child = host.fork(stranger.pid)

    def hand_over() -> None:
        host.vanish(stranger.pid)
        host.fork(process.pid, pid=stranger.pid)

    around_the_list(host, after=hand_over)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code is None


def test_a_second_ghost_with_the_same_pid_is_followed_up_as_well(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    host.vanish(worker.pid)
    late: list[Any] = []

    def again() -> None:
        host.fork(process.pid, pid=worker.pid)
        late.append(host.fork(worker.pid, escapes=True))
        host.vanish(worker.pid)

    around_the_list(host, after=again)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert late[0].exit_code is None


def test_a_known_stranger_stays_one_while_a_ghost_has_the_pid_of_its_parent(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    launcher = host.spawn(parent=4)
    orphan = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    assert not driver.is_drained(process)

    def reuse() -> None:
        host.fork(process.pid, pid=launcher.pid)
        host.vanish(launcher.pid)

    around_the_list(host, after=reuse)
    for _ in range(3):
        assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert orphan.exit_code is None


@pytest.mark.parametrize("listed", [False, True])
def test_a_pid_that_joined_twice_was_two_processes(
    host: FakeWindows, driver: WindowsProcessDriver, listed: bool
) -> None:
    process = driver.launch("w1", SPEC)
    left: list[Any] = []

    def reuse() -> None:
        worker = host.fork(process.pid)
        left.append(host.fork(worker.pid, escapes=True))
        host.vanish(worker.pid)
        host.fork(process.pid, pid=worker.pid)

    around_the_list(host, reuse if listed else lambda: None, lambda: None if listed else reuse())
    assert not driver.is_drained(process)
    breached(driver, process)
    assert left[0].exit_code is None


def test_a_pid_reused_within_the_job_after_the_port_was_read_is_no_breach(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    workers: list[Any] = []

    def reuse() -> None:
        host.vanish(workers[0].pid)
        host.fork(process.pid, pid=workers[0].pid)

    around_the_list(
        host,
        lambda: workers.append(host.fork(process.pid)),
        lambda: during(host, "OpenProcess", reuse),
    )
    assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.usefixtures("at_once")
def test_an_escaped_child_with_the_pid_of_one_that_joined_is_put_into_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    strays: list[Any] = []

    def reuse() -> None:
        worker = host.fork(process.pid)
        host.vanish(worker.pid)
        strays.append(host.fork(process.pid, pid=worker.pid, escapes=True))

    around_the_list(host, reuse)
    assert not driver.is_drained(process)
    assert strays[0].pid in host.jobs[job_name(process.cgroup_path)].pids
    healthy(host, driver, process)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("ends", [False, True])
@pytest.mark.parametrize("step", ["OpenProcess", "AssignProcessToJobObject", "CloseHandle"])
def test_a_transient_failure_to_contain_a_child_is_tried_again(
    host: FakeWindows, driver: WindowsProcessDriver, step: str, ends: bool
) -> None:
    """It is a breach only if the child ended outside the job in the meantime."""
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    job = host.jobs[job_name(process.cgroup_path)]
    during(host, "IsProcessInJob", lambda: host.fail.update({step: 1450}))
    with pytest.raises(DriverError, match="error 1450"):
        driver.is_drained(process)
    host.fail.clear()
    assert driver.jobs._scopes[process.cgroup_path].breach is None
    contained = child.pid in job.pids
    assert contained is (step == "CloseHandle")
    if ends:
        host.exit(child.pid)
    assert not driver.is_drained(process)
    if ends and not contained:
        breached(driver, process)
        return
    assert ends or child.pid in job.pids
    driver.kill(process)
    assert driver.is_drained(process)
    assert driver.jobs._scopes[process.cgroup_path].breach is None


def test_a_ghost_is_not_dated_by_a_process_that_had_its_pid_before(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """The PID goes from the job to a stranger and back as soon as nobody holds the stranger."""
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    host.vanish(worker.pid)
    stranger = host.spawn(pid=worker.pid, parent=4)
    late: list[Any] = []
    inspected = False

    def meanwhile(_name: str) -> None:
        nonlocal inspected
        held = stranger in host.handles.values()
        inspected |= held
        if inspected and not held and not late:
            host.vanish(stranger.pid)
            host.fork(process.pid, pid=stranger.pid)
            late.append(host.fork(stranger.pid, escapes=True))
            host.vanish(stranger.pid)

    host.meanwhile = meanwhile
    for _ in range(2):
        assert not driver.is_drained(process)
    assert late
    host.exit(process.pid)
    breached(driver, process)
    assert late[0].exit_code is None


@pytest.mark.parametrize("seen", [False, True])
def test_who_joins_between_two_attempts_to_judge_a_list_explains_nothing_on_it(
    host: FakeWindows, driver: WindowsProcessDriver, seen: bool
) -> None:
    """Whether the first attempt has seen the stray outside the job or could not open it."""
    process = driver.launch("w1", SPEC)
    strays: list[Any] = []

    def reuse() -> None:
        worker = host.fork(process.pid) if seen else None
        if worker is not None:
            host.vanish(worker.pid)
        pid = worker.pid if worker is not None else None
        strays.append(host.fork(process.pid, pid=pid, escapes=True))

    around_the_list(
        host,
        reuse,
        lambda: during(
            host, "OpenProcess", lambda: host.fail.update(OpenProcess=1450), nth=1 + seen
        ),
    )
    with pytest.raises(DriverError, match="error 1450"):
        driver.is_drained(process)
    host.fail.clear()
    stray = strays[0]
    between = host.fork(stray.pid)
    left = host.fork(between.pid)
    host.vanish(between.pid)
    end(host, stray)
    if stray.pid not in host.processes:
        host.fork(process.pid, pid=stray.pid)
        host.vanish(stray.pid)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert left.exit_code is None


@pytest.mark.parametrize("ours", [False, True])
def test_a_process_as_old_as_its_parent_is_neither_ended_nor_overlooked(
    host: FakeWindows, driver: WindowsProcessDriver, ours: bool
) -> None:
    """It can be a child of the member or of whoever had the member's PID before."""
    process = driver.launch("w1", SPEC)
    launcher = host.spawn(parent=4)
    if ours:
        host.vanish(launcher.pid)
        member = host.fork(process.pid, pid=launcher.pid)
        host.same_tick = True
        child = host.fork(member.pid, escapes=True)
    else:
        child = host.fork(launcher.pid)
        host.vanish(launcher.pid)
        host.same_tick = True
        member = host.fork(process.pid, pid=launcher.pid)
    assert child.created == member.created
    assert not driver.is_drained(process)
    assert child.pid not in host.jobs[job_name(process.cgroup_path)].pids
    breached(driver, process)
    assert (child.exit_code, member.exit_code) == (None, 1)


def test_a_process_as_old_as_its_parent_is_ours_if_it_is_in_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    job = host.jobs[job_name(process.cgroup_path)]

    def silently() -> None:
        host.same_tick = True
        job.pids.append(host.spawn(parent=process.pid).pid)

    around_the_list(host, silently)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_what_a_known_stranger_starts_is_not_ours_either(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    launcher = host.spawn(parent=4)
    orphan = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def reuse() -> None:
        host.fork(process.pid, pid=launcher.pid)
        host.vanish(launcher.pid)
        started.append(host.fork(orphan.pid))

    around_the_list(host, reuse)
    for _ in range(2):
        assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert (orphan.exit_code, started[0].exit_code) == (None, None)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("ending", ["member", "stranger", "contained"])
@pytest.mark.parametrize("recovers", [False, True])
def test_a_handle_that_could_not_be_closed_is_closed_later(
    host: FakeWindows, driver: WindowsProcessDriver, ending: str, recovers: bool
) -> None:
    """By the next look, or at the latest with the scope."""
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid, escapes=ending == "contained")
    if ending == "member":
        assert not driver.is_drained(process)
        host.exit(worker.pid)
    elif ending == "stranger":
        host.vanish(worker.pid)
        host.spawn(pid=worker.pid, parent=4)
    host.fail["CloseHandle"] = 6
    with pytest.raises(DriverError, match="error 6"):
        driver.is_drained(process)
    host.fail.clear()
    if recovers:
        assert not driver.is_drained(process)
        healthy(host, driver, process)
    else:
        driver.jobs._scopes[process.cgroup_path].close()
        assert not host.open_handles()


@pytest.mark.parametrize("nth", [1, 2])
def test_a_scope_that_could_not_be_closed_completely_can_be_removed_later(
    host: FakeWindows, driver: WindowsProcessDriver, nth: int
) -> None:
    process = driver.launch("w1", SPEC)
    driver.kill(process)
    assert driver.is_drained(process)
    during(host, "CloseHandle", lambda: host.fail.update(CloseHandle=6), nth)
    with pytest.raises(DriverError, match="error 6"):
        driver.finalize(process)
    assert host.workload_jobs()
    host.fail.clear()
    assert driver.is_drained(process)
    driver.finalize(process)
    assert not host.open_handles()
    assert not host.workload_jobs()


@pytest.mark.parametrize("last", [False, True])
def test_a_stray_that_may_not_be_opened_is_not_taken_for_the_process_whose_pid_it_got(
    host: FakeWindows, driver: WindowsProcessDriver, last: bool
) -> None:
    """Its parent ends before the list is taken, so no later look would find it."""
    process = driver.launch("w1", SPEC)
    parent = host.processes[process.pid] if last else host.fork(process.pid)
    assert not driver.is_drained(process)
    strays: list[Any] = []

    def reuse() -> None:
        worker = host.fork(parent.pid)
        host.vanish(worker.pid)
        strays.append(host.fork(parent.pid, pid=worker.pid, escapes=True, denied=True))
        host.exit(parent.pid)

    during(host, "QueryInformationJobObject", reuse, nth=3)
    assert not driver.is_drained(process)
    if not last:
        host.exit(process.pid)
    breached(driver, process)
    assert strays[0].exit_code is None


@pytest.mark.parametrize("ends", [False, True])
def test_a_notice_that_arrives_while_a_list_is_judged_is_followed_up_on_that_list(
    host: FakeWindows, driver: WindowsProcessDriver, ends: bool
) -> None:
    process = driver.launch("w1", SPEC)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    host.vanish(worker.pid)
    if ends:
        host.exit(process.pid)
    port.queue.clear()

    def deliver() -> None:
        port.queue.append((6, process.pid))
        during(
            host,
            "GetQueuedCompletionStatus",
            lambda: port.queue.append((6, worker.pid)),
            nth=2,
        )

    around_the_list(host, after=deliver)
    assert not driver.is_drained(process)
    if not ends:
        host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize(
    ("step", "nth"),
    [
        ("SetInformationJobObject", 1),
        ("CreateIoCompletionPort", 1),
        ("SetInformationJobObject", 2),
    ],
)
def test_a_job_that_could_neither_be_set_up_nor_closed_does_not_keep_its_name(
    host: FakeWindows, driver: WindowsProcessDriver, step: str, nth: int
) -> None:
    driver.jobs.guard()
    during(host, step, lambda: host.fail.update({step: 8, "CloseHandle": 6}), nth)
    with pytest.raises(LaunchRejected, match="error 8"):
        driver.launch("w1", SPEC)
    assert host.workload_jobs()
    host.fail.clear()
    healthy(host, driver, driver.launch("w1", SPEC))
    assert not host.workload_jobs()


def test_a_scope_whose_removal_failed_can_be_created_again(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def popen(*_args: Any, **_kwargs: Any) -> Any:
        host.fail["CloseHandle"] = 6
        raise FileNotFoundError("missing")

    with monkeypatch.context() as patched:
        patched.setattr(driver, "popen", popen)
        with pytest.raises(DriverError, match="error 6"):
            driver.launch("w1", SPEC)
    host.fail.clear()
    healthy(host, driver, driver.launch("w1", SPEC))


def test_a_handle_nobody_owns_is_closed_as_soon_as_possible(host: FakeWindows) -> None:
    process = host.spawn(parent=4)
    host.fail["CloseHandle"] = 6
    with host.api.process(process.pid) as opened:
        assert opened is not None
    assert host.open_handles() == [opened]
    host.fail.clear()
    assert host.api.open_job("missing") is None
    assert not host.open_handles()


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("ends", [False, True])
@pytest.mark.parametrize("step", ["OpenProcess", "AssignProcessToJobObject"])
def test_nothing_is_concluded_before_the_port_has_no_more_to_tell(
    host: FakeWindows, driver: WindowsProcessDriver, step: str, ends: bool
) -> None:
    """The last notice arrives while another process is looked into, or put into the job."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    first, second = host.fork(process.pid), host.fork(process.pid)
    child = host.fork(second.pid, escapes=True)
    host.vanish(first.pid)
    host.vanish(second.pid)
    if step != "OpenProcess":
        host.fork(process.pid, escapes=True)
    if ends:
        host.exit(process.pid)
    port.queue.clear()

    def deliver() -> None:
        port.queue.append((6, first.pid))
        during(host, step, lambda: port.queue.append((6, second.pid)))

    around_the_list(host, after=deliver)
    assert not driver.is_drained(process)
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize(
    "step", ["GetQueuedCompletionStatus", "OpenProcess", "AssignProcessToJobObject"]
)
def test_a_late_notice_explains_a_listed_child_that_was_not_looked_for_yet(
    host: FakeWindows, driver: WindowsProcessDriver, step: str
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    children: list[Any] = []

    def start() -> None:
        if step[0] == "A":
            host.fork(process.pid, escapes=True)
        children.extend(host.fork(process.pid) for _ in range(2))
        port.queue.clear()

    def arrive() -> None:
        port.queue.append((6, children[1].pid))
        end(host, children[1])

    def deliver() -> None:
        port.queue.append((6, children[0].pid))
        during(host, step, arrive, nth=2 if step[0] == "G" else 1)

    around_the_list(host, start, deliver)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def judged_with_a_late_notice(nth: int, *, escapes: bool, orphaned: bool) -> bool | None:
    """Report a short-lived job process right before the ``nth`` call after the list was taken.

    Was that in time, that is before the port was read for the last time? If the process ends
    at that moment, it has to be read before the process is looked for. ``None`` if the look
    needs fewer calls.
    """
    host = FakeWindows()
    driver = make_driver(host, WindowsJobProbe(host.api, boot_id=WIN_BOOT))
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []
    calls = 0
    unread = False

    def start() -> None:
        started.append(host.fork(process.pid))
        started.append(host.fork(started[0].pid if orphaned else process.pid))
        if orphaned:
            host.vanish(started[0].pid)
        if escapes:
            started.append(host.fork(started[1].pid, escapes=True))
            host.vanish(started[1].pid)
        port.queue.clear()
        port.queue.append((6, started[0].pid))

    def meanwhile(name: str) -> None:
        nonlocal calls, unread
        if started:
            calls += 1
            if calls == nth:
                port.queue.append((6, started[1].pid))
                if not escapes:
                    host.exit(started[1].pid)
            reported = (6, started[1].pid) in port.queue
            unread |= reported and name in {"OpenProcess", "GetProcessTimes", "IsProcessInJob"}
        elif name == "NtQuerySystemInformation":
            start()

    host.meanwhile = meanwhile
    assert not driver.is_drained(process)
    host.meanwhile = lambda _: None
    if calls < nth:
        return None
    if unread and not escapes and driver.jobs._scopes[process.cgroup_path].breach is not None:
        return False
    in_time = (6, started[1].pid) not in port.queue
    if not escapes:
        healthy(host, driver, process)
    elif in_time:
        breached(driver, process)
        assert started[2].exit_code is None
    return in_time


@pytest.mark.parametrize("escapes", [False, True])
@pytest.mark.parametrize("orphaned", [False, True])
def test_a_notice_may_arrive_at_any_moment_while_a_list_is_judged(
    escapes: bool, orphaned: bool
) -> None:
    """Only a real escape breaches, and it does unless it is reported too late to be read.

    The only other breach is a process that ends, and is reported, right after the port was
    asked about it, or while it is being inspected.
    """
    outcomes = [
        judged_with_a_late_notice(nth, escapes=escapes, orphaned=orphaned) for nth in range(1, 60)
    ]
    judged = [in_time for in_time in outcomes if in_time is not None]
    assert outcomes[-1] is None
    assert judged.count(True) >= 5
    assert judged.count(False) <= 2


def test_a_stray_replaced_by_a_job_process_while_a_list_is_judged_is_followed_up(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """It is taken for the job process, but not what it left behind."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        other = host.fork(process.pid)
        stray = host.fork(process.pid, escapes=True)
        started.extend((other, stray, host.fork(stray.pid)))

    def replace() -> None:
        stray = started[1]
        host.vanish(stray.pid)
        host.fork(process.pid, pid=stray.pid)
        host.vanish(stray.pid)

    around_the_list(host, start, lambda: during(host, "OpenProcess", replace))
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert started[2].exit_code is None


class LateStray:
    """An escaped process with the PID of an ended worker leaves another one behind and ends.

    It does so before the call number ``leave`` after the list was taken. The worker is
    reported before the call number ``notice``; ``twice`` if another one had the PID as well
    and is reported at once. What is left has a parent that was never listed, so only the
    escaped process itself can tell of it.
    """

    def __init__(self, kind: str, notice: int, leave: int, *, twice: bool) -> None:
        self.kind, self.notice, self.leave = kind, notice, leave
        self.host = FakeWindows()
        self.driver = make_driver(self.host, WindowsJobProbe(self.host.api, boot_id=WIN_BOOT))
        self.process = self.driver.launch("w1", SPEC)
        assert not self.driver.is_drained(self.process)
        port = self.host.jobs[job_name(self.process.cgroup_path)].port
        assert port is not None
        self.queue = port.queue
        self.parent: Any = None
        self.stray: Any = None
        self.left: Any = None
        self.calls = 0
        self.previous = ""
        self.reported, self.answered, self.unknown = twice, False, False

    def start(self) -> None:
        host, root = self.host, self.process.pid
        worker, parent = host.fork(root), host.fork(root)
        host.vanish(worker.pid)
        self.parent = parent
        host.same_tick = self.kind == "tie"
        denied = self.kind == "denied"
        self.stray = host.fork(parent.pid, pid=worker.pid, escapes=True, denied=denied)
        if self.kind == "orphan":
            host.vanish(parent.pid)
        self.queue.clear()
        self.queue.extend((6, pid) for pid in (parent.pid, worker.pid)[: 1 + self.reported])
        host.looked_up.clear()

    def go(self) -> None:
        between = self.host.fork(self.stray.pid)
        self.left = self.host.fork(between.pid)
        self.host.vanish(between.pid)
        end(self.host, self.stray)

    def meanwhile(self, name: str) -> None:
        if self.stray is None:
            if name == "NtQuerySystemInformation":
                self.start()
            return
        self.calls += 1
        looked_for = self.stray.pid in self.host.looked_up
        asked = self.kind == "denied" or self.previous == "WaitForSingleObject"
        self.answered |= looked_for and asked
        self.previous = name
        if self.calls == self.notice:
            self.queue.append((6, self.stray.pid))
            self.reported |= not looked_for
        if self.calls == self.leave:
            self.go()
            self.unknown = not self.answered

    def hidden(self) -> bool | None:
        """Was the scope released with a process of it running?

        ``None`` if the look needs fewer calls, or if the PID was reported before anyone
        looked for the process, which was gone before Windows had answered what it is: then
        nothing tells it from a worker.
        """
        self.host.meanwhile = self.meanwhile
        assert not self.driver.is_drained(self.process)
        self.host.meanwhile = lambda _: None
        if self.calls < max(self.notice, self.leave) or (self.reported and self.unknown):
            return None
        for pid in {self.process.pid, self.parent.pid} & self.host.processes.keys():
            self.host.exit(pid)
        released = any(self.driver.is_drained(self.process) for _ in range(3))
        return released and self.left.exit_code is None


@pytest.mark.parametrize("twice", [False, True])
@pytest.mark.parametrize("kind", ["plain", "orphan", "tie", "denied"])
def test_no_notice_excuses_a_stray_that_was_looked_for(kind: str, twice: bool) -> None:
    outcomes = [
        LateStray(kind, notice, leave, twice=twice).hidden()
        for notice in range(1, 25)
        for leave in range(1, 25)
    ]
    assert outcomes.count(False) > 20
    assert True not in outcomes


def test_a_pid_reused_in_the_job_after_it_was_found_free_excuses_nobody(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    stray = host.fork(process.pid, escapes=True)
    left: list[Any] = []

    def go() -> None:
        between = host.fork(stray.pid)
        left.append(host.fork(between.pid))
        host.vanish(between.pid)
        host.vanish(stray.pid)
        during(host, "GetQueuedCompletionStatus", reuse)

    def reuse() -> None:
        host.fork(process.pid, pid=stray.pid)
        host.vanish(stray.pid)

    around_the_list(host, after=lambda: during(host, "OpenProcess", go))
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert left[0].exit_code is None


def test_a_stray_that_could_not_be_opened_stays_one_if_the_look_fails_next(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """Its PID goes to a job process before the job can be asked who is in it."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    left: list[Any] = []
    workers: list[Any] = []

    def start() -> None:
        worker = host.fork(process.pid)
        host.vanish(worker.pid)
        host.fork(process.pid, pid=worker.pid, escapes=True, denied=True)
        workers.append(worker)

    def reuse() -> None:
        pid = workers[0].pid
        between = host.fork(pid)
        left.append(host.fork(between.pid))
        host.vanish(between.pid)
        host.vanish(pid)
        host.fork(process.pid, pid=pid)

    around_the_list(host, start, lambda: during(host, "QueryInformationJobObject", reuse))
    with suppress(DriverError):
        assert not driver.is_drained(process)
    assert left
    end(host, host.processes[workers[0].pid])
    host.exit(process.pid)
    breached(driver, process)
    assert left[0].exit_code is None


def test_who_was_in_the_job_is_not_forgotten_if_the_port_cannot_be_read(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """A process whose notice was lost ends right after it was seen in the job."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    port.queue.clear()
    host.fail["GetQueuedCompletionStatus"] = 31
    with pytest.raises(DriverError, match="error 31"):
        driver.is_drained(process)
    host.fail.clear()
    host.vanish(worker.pid)
    host.exit(process.pid)
    port.queue.clear()
    breached(driver, process)
    assert child.exit_code is None


def inspected_with_a_failure(end_at: int, fail_at: int) -> tuple[int, str | None]:
    """An ordinary child ends, and a call fails, that many calls after it was listed.

    How many calls there were, and why the scope was breached, if it was.
    """
    host = FakeWindows()
    driver = make_driver(host, WindowsJobProbe(host.api, boot_id=WIN_BOOT))
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    children: list[Any] = []
    calls = 0

    def meanwhile(name: str) -> None:
        nonlocal calls
        host.fail.clear()
        if children and name not in CLOCKS:
            calls += 1
            if calls == end_at:
                end(host, children[0])
            if calls == fail_at:
                host.fail[name] = 0xC0000001 if name.startswith("Nt") else 31
        elif name == "NtQuerySystemInformation":
            children.append(host.fork(process.pid))

    host.meanwhile = meanwhile
    with suppress(DriverError):
        assert not driver.is_drained(process)
    host.meanwhile = lambda _: None
    host.fail.clear()
    assert not driver.is_drained(process)
    breach = driver.jobs._scopes[process.cgroup_path].breach
    if breach is None:
        healthy(host, driver, process)
    return calls, breach


def test_a_failed_call_while_an_ordinary_child_is_inspected_is_no_breach() -> None:
    results = [inspected_with_a_failure(e, f) for e in range(1, 30) for f in range(1, 30)]
    assert {breach for _, breach in results} == {None}
    assert max(calls for calls, _ in results) < 30


def replaced_by_a_stray(host: FakeWindows, parent: int, *, silently: bool = False) -> Any:
    """An escaped process with the PID of one that was in the job right before it.

    Is the notice lost that the first one has ended?
    """
    worker = host.fork(parent)
    host.vanish(worker.pid)
    if silently:
        for job in host.jobs.values():
            if job.port is not None:
                job.port.queue.remove((7, worker.pid))
    return host.fork(parent, pid=worker.pid, escapes=True)


def test_a_stray_is_taken_for_a_job_process_only_if_its_children_can_be_found(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """The one notice is about an earlier process, but looks like that of the next one."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []

    def leave() -> None:
        stray = started[0]
        started.append(host.fork(stray.pid))
        host.vanish(stray.pid)
        during(host, "OpenProcess", reuse)

    def reuse() -> None:
        started.append(host.fork(process.pid, pid=started[0].pid))
        port.queue.clear()

    around_the_list(
        host,
        lambda: started.append(replaced_by_a_stray(host, process.pid, silently=True)),
        lambda: during(host, "OpenProcess", leave),
    )
    assert not driver.is_drained(process)
    host.exit(started[2].pid)
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_a_stray_seen_running_outside_stays_one_if_the_next_call_fails(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def leave() -> None:
        started.append(leave_behind(host, started[0].pid))
        end(host, started[0])

    around_the_list(
        host,
        lambda: started.append(replaced_by_a_stray(host, process.pid)),
        lambda: fail_once(host, "GetProcessTimes", leave),
    )
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_the_notice_of_the_job_process_that_has_its_pid_now_excuses_no_stray(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        started.append(host.fork(process.pid, escapes=True))
        during(host, "PostQueuedCompletionStatus", reuse)

    def reuse() -> None:
        stray = started[0]
        started.append(leave_behind(host, stray.pid))
        host.vanish(stray.pid)
        worker = host.fork(process.pid, pid=stray.pid)
        during(host, "OpenProcess", lambda: end(host, worker), nth=2)

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_a_child_seen_in_the_job_is_no_stray_if_the_next_call_fails(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """It ends before that call can be tried again, and is reported only then."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []

    def start() -> None:
        started.append(host.fork(process.pid))
        port.queue.clear()

    def report() -> None:
        end(host, started[0])
        port.queue.append((6, started[0].pid))

    around_the_list(host, start, lambda: fail_once(host, "GetProcessTimes", report))
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_a_child_is_no_stray_if_the_port_could_not_tell_and_does_so_later(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """Its notice arrives while another process that joined is being looked up."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []

    def start() -> None:
        started.append(host.fork(process.pid))
        port.queue.clear()
        fail_once(
            host,
            "PostQueuedCompletionStatus",
            lambda: fail_now(host, "GetQueuedCompletionStatus", leave),
        )

    def leave() -> None:
        host.vanish(started[0].pid)
        port.queue.remove((7, started[0].pid))
        during(host, "GetQueuedCompletionStatus", join)

    def join() -> None:
        host.vanish(host.fork(process.pid).pid)
        during(host, "OpenProcess", lambda: port.queue.append((6, started[0].pid)))

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_of_two_job_processes_with_one_pid_the_last_one_counts(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """A stranger had the PID in between, and the look that met it got no list."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    worker = host.fork(process.pid)
    host.vanish(worker.pid)
    host.spawn(parent=4, pid=worker.pid)
    host.fail["NtQuerySystemInformation"] = 0xC0000001
    with pytest.raises(DriverError):
        driver.is_drained(process)
    host.fail.clear()
    host.vanish(worker.pid)
    host.fork(process.pid, pid=worker.pid)
    left = host.fork(worker.pid, escapes=True)
    host.vanish(worker.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert left.exit_code is None


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("same_tick", [False, True])
def test_who_was_seen_in_the_job_is_not_mistaken_for_the_next_with_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver, fails: bool, same_tick: bool
) -> None:
    """Its own notice was lost; that of its successor is not about it."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    port.queue.clear()

    def reuse() -> None:
        host.vanish(worker.pid)
        host.same_tick = same_tick
        host.fork(process.pid, pid=worker.pid)

    if fails:
        fail_once(host, "GetQueuedCompletionStatus")
        with pytest.raises(DriverError, match="error 31"):
            driver.is_drained(process)
        reuse()
    else:
        during(host, "GetQueuedCompletionStatus", reuse)
    assert not driver.is_drained(process)
    end(host, host.processes[worker.pid])
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


def test_a_look_that_runs_out_of_its_allowance_inspects_every_listed_process(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stray is known to have ended unreported, whoever has its PID before the next look."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        for _ in range(100):
            host.vanish(host.fork(process.pid).pid)
        started.append(host.fork(process.pid, escapes=True))

    def leave() -> None:
        started.append(leave_behind(host, started[0].pid))
        host.vanish(started[0].pid)

    around_the_list(host, start, leave)
    with monkeypatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._BUDGET", 50)
        with pytest.raises(DriverError, match="keeps starting processes while"):
            driver.is_drained(process)
    host.fork(process.pid, pid=started[0].pid)
    host.vanish(started[0].pid)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


@pytest.mark.parametrize("call", ["GetQueuedCompletionStatus", "PostQueuedCompletionStatus"])
def test_a_job_process_that_took_the_pid_of_a_stray_never_excuses_it(
    host: FakeWindows, driver: WindowsProcessDriver, call: str
) -> None:
    """Not even if a call fails between finding out whose PID it is and noting it."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        started.append(host.fork(process.pid, escapes=True))
        during(host, "PostQueuedCompletionStatus", reuse)

    def reuse() -> None:
        stray = started[0]
        started.append(leave_behind(host, stray.pid))
        host.vanish(stray.pid)
        started.append(host.fork(process.pid, pid=stray.pid))
        fail_once(host, call, lambda: end(host, started[2]))

    during(host, "NtQuerySystemInformation", start)
    with suppress(DriverError):
        assert not driver.is_drained(process)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


@pytest.mark.parametrize("silently", [False, True])
def test_a_stray_is_not_excused_by_a_held_process_that_ends_during_a_second_attempt(
    host: FakeWindows, driver: WindowsProcessDriver, silently: bool
) -> None:
    """That one was seen in the job before, so its notice says nothing about the stray."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []

    def start() -> None:
        started.append(host.fork(process.pid, escapes=True))
        during(host, "PostQueuedCompletionStatus", reuse)

    def reuse() -> None:
        stray = started[0]
        started.append(leave_behind(host, stray.pid))
        host.vanish(stray.pid)
        started.append(host.fork(process.pid, pid=stray.pid))
        fail_once(host, "OpenProcess", lambda: during(host, "OpenProcess", leave, nth=2))

    def leave() -> None:
        host.exit(started[2].pid)
        if silently:
            port.queue.remove((7, started[2].pid))

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    assert started[2].exit_code == 0
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_a_stray_is_not_excused_only_because_the_port_could_not_tell(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        started.append(host.fork(process.pid, escapes=True))
        fail_once(host, "PostQueuedCompletionStatus", vanish)

    def vanish() -> None:
        started.append(leave_behind(host, started[0].pid))
        host.vanish(started[0].pid)
        fail_now(host, "GetQueuedCompletionStatus")

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_a_job_process_replaced_by_another_before_a_second_attempt_is_no_stray(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def reuse() -> None:
        host.vanish(started[0].pid)
        host.fork(process.pid, pid=started[0].pid)

    def start() -> None:
        started.append(host.fork(process.pid))
        fail_once(host, "OpenProcess", reuse)

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_who_is_named_when_the_job_is_asked_about_others_is_not_forgotten(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """A worker whose notice was lost starts a process outside the job and ends at once."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    replaced = host.fork(process.pid)
    host.vanish(replaced.pid)
    host.spawn(parent=4, pid=replaced.pid, denied=True)
    started: list[Any] = []

    def join() -> None:
        started.append(host.fork(process.pid))
        port.queue.remove((6, started[0].pid))
        during(host, "QueryInformationJobObject", leave, nth=3)

    def leave() -> None:
        started.append(host.fork(started[0].pid, escapes=True))
        host.vanish(started[0].pid)

    during(host, "OpenProcess", join)
    assert not driver.is_drained(process)
    assert started[1].exit_code is None
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_a_stranger_that_got_a_pid_and_ended_as_well_makes_nobody_a_stray(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    children: list[Any] = []

    def reuse() -> None:
        host.vanish(children[0].pid)
        stranger = host.spawn(parent=4, pid=children[0].pid)
        during(host, "IsProcessInJob", lambda: host.exit(stranger.pid))

    def start() -> None:
        children.append(host.fork(process.pid))
        during(host, "OpenProcess", reuse)

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_what_ran_before_the_workload_is_not_ours_if_its_parent_is_put_into_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    guest = host.spawn(parent=4)
    older = host.fork(guest.pid)
    process = driver.launch("w1", SPEC)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    assert not driver.is_drained(process)
    younger = host.fork(guest.pid, escapes=True)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert (older.exit_code, younger.exit_code) == (None, 1)


@pytest.mark.parametrize("orphaned", [False, True])
def test_a_clock_that_is_set_back_hides_no_escaped_process(
    host: FakeWindows, driver: WindowsProcessDriver, orphaned: bool
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    worker = host.fork(process.pid) if orphaned else host.processes[process.pid]
    host.set_back(1)
    child = host.fork(worker.pid, escapes=True)
    assert child.created < worker.created
    if orphaned:
        host.vanish(worker.pid)
        breached(driver, process)
        assert child.exit_code is None
    else:
        assert not driver.is_drained(process)
        healthy(host, driver, process)
        assert child.exit_code == 1


@pytest.mark.parametrize("during_the_look", [False, True])
def test_a_clock_that_is_set_back_makes_no_stranger_ours(
    host: FakeWindows, driver: WindowsProcessDriver, during_the_look: bool
) -> None:
    """Its parent's PID went to a job process, which now seems to be the older one."""
    process = driver.launch("w1", SPEC)
    launcher = host.spawn(parent=4)
    assert not driver.is_drained(process)
    foreign = host.fork(launcher.pid)

    def reuse() -> None:
        host.vanish(launcher.pid)
        host.set_back(1)
        worker = host.fork(process.pid, pid=launcher.pid)
        assert foreign.created > worker.created

    if during_the_look:
        around_the_list(host, after=reuse)
    else:
        reuse()
    for _ in range(3):
        assert not driver.is_drained(process)
        with suppress(DriverError):
            driver.kill(process)
    assert foreign.exit_code is None


def test_a_clock_that_is_set_back_a_little_hides_no_escaped_process(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """Too little to be told from a coarse clock."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    host.pace_ms = 1
    worker = host.fork(process.pid)
    host.set_back(0.01)
    child = host.fork(worker.pid, escapes=True)
    assert child.created < worker.created
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_clock_that_is_set_back_right_after_a_list_hides_nothing_from_the_next(
    host: FakeWindows, driver: WindowsProcessDriver, interrupted: bool
) -> None:
    """Nor if time passes between reading the clock and the uptime."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    children: list[Any] = []

    def start() -> None:
        worker = host.fork(process.pid)
        host.set_back(1)
        children.append(host.fork(worker.pid, escapes=True))

    if interrupted:

        def wait() -> None:
            host.go_on(500)
            around_the_list(host, after=start)

        during(host, "GetTickCount64", wait)
    else:
        around_the_list(host, after=start)
    assert not driver.is_drained(process)
    breached(driver, process)
    assert children[0].exit_code is None


def test_a_strangers_child_is_not_ours_if_its_parents_pid_went_to_a_job_process(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    launcher = host.spawn(parent=4)
    orphan = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    host.fork(process.pid, pid=launcher.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert orphan.exit_code is None


def test_a_child_that_joined_while_another_was_taken_in_is_no_stray_if_it_ends_at_once(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    host.fork(process.pid)
    children: list[Any] = []
    during(host, "OpenProcess", lambda: children.append(host.fork(process.pid)))
    listed = host.meanwhile

    def meanwhile(name: str) -> None:
        if children and name == "NtQuerySystemInformation":
            during(host, "PostQueuedCompletionStatus", lambda: host.vanish(children[0].pid))
        else:
            listed(name)

    host.meanwhile = meanwhile
    assert not driver.is_drained(process)
    assert children[0].pid not in host.processes
    healthy(host, driver, process)


def test_being_held_up_while_the_clock_is_read_is_no_setback(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)

    def start() -> None:
        tool = host.fork(process.pid, escapes=True)
        host.fork(tool.pid)
        during(host, "GetTickCount64", lambda: host.go_on(1000))

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_a_clock_that_is_set_back_before_a_pid_passes_on_does_not_hide_what_its_holder_started(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    workers: list[Any] = []

    def work() -> None:
        workers.append(host.fork(process.pid))
        workers.append(host.fork(workers[0].pid, escapes=True))
        host.vanish(workers[0].pid)
        host.exit(process.pid)

    def pass_on() -> None:
        host.set_back(60)
        host.spawn(parent=4, pid=workers[0].pid)

    around_the_list(host, before=work, after=pass_on)
    assert not driver.is_drained(process)
    assert not driver.is_drained(process)
    assert workers[1].exit_code is None


def passing_by(
    host: FakeWindows, driver: WindowsProcessDriver, process: ProcessIdentity, parent: int
) -> Any:
    """A process of the job that was listed, but had ended before it was looked at."""
    started: list[Any] = []

    def start() -> None:
        host.same_tick = True
        started.append(host.fork(parent))

    around_the_list(host, before=start, after=lambda: host.vanish(started[0].pid))
    assert not driver.is_drained(process)
    assert driver.jobs._scopes[process.cgroup_path].breach is None
    return started[0]


def test_an_escaped_process_does_not_pass_for_one_that_has_ended_however_similar(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    child = passing_by(host, driver, process, worker.pid)
    twin = host.twin(child, escapes=True)
    assert identity(twin) == identity(child)
    host.exit(worker.pid)
    host.exit(process.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert twin.exit_code == 1


def test_what_a_process_started_is_found_although_it_was_like_one_that_has_ended(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    child = passing_by(host, driver, process, process.pid)
    twin = host.twin(child, escapes=True)
    started: list[Any] = []

    def leave() -> None:
        started.append(host.fork(twin.pid, escapes=True))
        host.vanish(twin.pid)
        host.exit(process.pid)

    around_the_list(host, after=leave)
    assert not driver.is_drained(process)
    breached(driver, process)
    assert started[0].exit_code is None


def test_an_unreported_escape_is_not_forgotten_for_a_similar_process_in_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    escaped = host.fork(process.pid, escapes=True)

    def pass_on() -> None:
        host.vanish(escaped.pid)
        during(host, "QueryInformationJobObject", lambda: host.twin(escaped))

    around_the_list(host, after=pass_on)
    assert not driver.is_drained(process)
    assert identity(host.processes[escaped.pid]) == identity(escaped)
    breached(driver, process)


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("call", ["NtQueryInformationProcess", "GetProcessTimes"])
def test_a_process_seen_to_have_ended_is_not_forgotten_if_the_next_call_fails(
    host: FakeWindows, driver: WindowsProcessDriver, call: str, failures: int
) -> None:
    """Or an escaped process that looks like it would be taken for the stranger it was."""
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        host.same_tick = True
        started.append(host.fork(stranger.pid))

    def end() -> None:
        host.exit(started[0].pid)
        fail_repeatedly(host, call, failures)

    around_the_list(host, before=start, after=lambda: during(host, "WaitForSingleObject", end))
    assert not driver.is_drained(process)
    host.meanwhile = lambda _: None
    held = started[0] in host.handles.values()
    if held:
        assert not driver.is_drained(process)
    host.vanish(started[0].pid)
    host.jobs[job_name(process.cgroup_path)].add(stranger.pid)
    twin = host.twin(started[0], escapes=True)
    assert identity(twin) == identity(started[0])
    host.exit(stranger.pid)
    host.exit(process.pid)
    for _ in range(3):
        assert not driver.is_drained(process) or twin.exit_code is not None
    assert held


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize(
    "call",
    [
        "OpenProcess",
        "IsProcessInJob",
        "WaitForSingleObject",
        "NtQueryInformationProcess",
        "GetProcessTimes",
    ],
)
def test_a_stranger_that_could_not_be_inspected_does_not_hide_a_similar_escape(
    host: FakeWindows, driver: WindowsProcessDriver, call: str, failures: int
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    started: list[Any] = []
    failed = 0

    def meanwhile(name: str) -> None:
        nonlocal failed
        host.fail.clear()
        if name == "NtQuerySystemInformation" and not started:
            host.same_tick = True
            started.append(host.fork(stranger.pid))
        elif name == "OpenProcess" and len(started) == 1:
            host.vanish(started[0].pid)
            started.append(host.spawn(parent=4, pid=started[0].pid))
        if name == call and len(started) == 2 and failed < failures:
            failed += 1
            host.fail[name] = 0xC0000001 if name.startswith("Nt") else 31

    host.meanwhile = meanwhile
    assert not driver.is_drained(process)
    assert failed == failures
    host.meanwhile = lambda _: None
    host.fail.clear()
    if started[1] in host.handles.values():
        assert not driver.is_drained(process)
    host.vanish(started[1].pid)
    host.jobs[job_name(process.cgroup_path)].add(stranger.pid)
    twin = host.twin(started[0], escapes=True)
    assert identity(twin) == identity(started[0])
    host.exit(stranger.pid)
    host.exit(process.pid)
    for _ in range(3):
        assert not driver.is_drained(process)
    assert twin.exit_code is None


def test_a_stranger_that_could_be_inspected_only_the_second_time_stays_one(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    fail_once(host, "OpenProcess")
    assert not driver.is_drained(process)
    host.jobs[job_name(process.cgroup_path)].add(stranger.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code is None


def test_a_stranger_that_could_not_be_inspected_is_never_put_into_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """Not even if the clock makes it look younger than a job process with its parent's PID."""
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    host.go_on(60_000)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.set_back(30)
    fail_repeatedly(host, "OpenProcess", 2)
    assert not driver.is_drained(process)
    host.fork(process.pid, pid=stranger.pid)
    with suppress(DriverError):
        driver.kill(process)
    assert child.exit_code is None


def test_a_stranger_that_can_never_be_inspected_fails_no_look(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    stranger = host.spawn(parent=4)
    child = host.fork(stranger.pid)
    really = host.OpenProcess

    def refuse(access: int, inherit: bool, pid: int) -> int:
        known = pid not in (stranger.pid, child.pid)
        return really(access, inherit, pid) if known else host._failed(31)

    monkeypatch.setattr(host, "OpenProcess", refuse)
    for _ in range(3):
        assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert (stranger.exit_code, child.exit_code) == (None, None)


def test_that_a_member_ends_while_its_memory_is_read_says_nothing_about_earlier_ones(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.go_on(10_000)
    successor = host.fork(process.pid, pid=stranger.pid)
    members = driver.jobs._scopes[process.cgroup_path].members

    def fail_when_held(name: str) -> None:
        if name == "GetQueuedCompletionStatus" and successor.pid in members:
            fail_now(host, name)

    host.meanwhile = fail_when_held
    with pytest.raises(DriverError):
        driver.is_drained(process)
    host.fail.clear()
    assert members[successor.pid].past.other is None
    during(host, "IsProcessInJob", lambda: host.exit(successor.pid))
    driver.jobs.read_scope_memory(process.cgroup_path)
    assert successor.exit_code is not None
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code is None


def test_a_pid_that_two_descendants_had_does_not_hide_the_children_of_the_first(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """The second one is nearer to the workload's first process, so it is looked at first."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        between = host.fork(process.pid)
        first = host.fork(between.pid)
        child = host.fork(first.pid)
        started.extend((first, host.fork(child.pid, escapes=True)))

    def pass_on() -> None:
        host.vanish(started[0].pid)
        host.fork(process.pid, pid=started[0].pid)

    around_the_list(host, before=start, after=pass_on)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert started[1].exit_code == 1


@pytest.mark.parametrize("listed", [False, True])
def test_a_ghosts_child_is_ours_even_if_a_job_process_has_the_pid_by_now(
    host: FakeWindows, driver: WindowsProcessDriver, listed: bool
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    ghost = host.fork(process.pid)
    child = host.fork(ghost.pid)
    escaped = host.fork(child.pid, escapes=True)
    host.vanish(ghost.pid)

    def reuse() -> None:
        host.fork(process.pid, pid=ghost.pid)

    if listed:
        reuse()
    else:
        around_the_list(host, after=reuse)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert escaped.exit_code == 1


def test_a_ghosts_child_is_ours_even_if_a_descendant_of_it_has_the_pid_by_now(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    ghost = host.fork(process.pid)
    child = host.fork(ghost.pid)
    host.vanish(ghost.pid)
    escaped = host.fork(child.pid, pid=ghost.pid, escapes=True)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert escaped.exit_code == 1


@pytest.mark.parametrize("call", ["PostQueuedCompletionStatus", "OpenProcess", "IsProcessInJob"])
def test_what_two_short_lived_launchers_leave_behind_is_put_into_the_job(
    host: FakeWindows, driver: WindowsProcessDriver, call: str
) -> None:
    """The first one ended before the list was taken, the second before it was inspected."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def start() -> None:
        first = host.fork(process.pid)
        started.append(host.fork(first.pid))
        host.vanish(first.pid)

    def leave() -> None:
        child = host.fork(started[0].pid)
        end(host, started[0])
        started.append(host.fork(child.pid, escapes=True))

    around_the_list(host, before=start, after=lambda: during(host, call, leave))
    for _ in range(2):
        assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert started[1].exit_code == 1


def test_a_guest_as_old_as_the_job_process_with_its_parents_pid_vouches_for_nobody(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """It may be the child of that one, which may have been a guest itself, or of the ghost."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    ghost = host.fork(process.pid)
    host.vanish(ghost.pid)
    host.go_on(10_000)
    guests = [host.spawn(parent=4, pid=ghost.pid)]
    host.same_tick = True
    guests.append(host.fork(guests[0].pid))
    child = host.fork(guests[1].pid)
    for guest in guests:
        host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    assert not driver.is_drained(process)
    with pytest.raises(DriverError, match="escaped"):
        driver.kill(process)
    assert child.exit_code is None


@pytest.mark.parametrize("failures", [0, 2])
def test_a_guest_that_could_not_be_inspected_vouches_for_nobody(
    host: FakeWindows, driver: WindowsProcessDriver, failures: int
) -> None:
    """A process of the job had the PID of its parent, but only after it was on a list."""
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    guest = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    if failures:
        fail_repeatedly(host, "OpenProcess", failures)
    assert not driver.is_drained(process)
    host.meanwhile = lambda _: None
    child = host.fork(guest.pid)
    host.go_on(10_000)
    launcher = host.fork(process.pid, pid=stranger.pid)
    host.vanish(launcher.pid)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    assert not driver.is_drained(process)
    with suppress(DriverError):
        driver.kill(process)
    assert guest.exit_code == 1
    assert child.exit_code is None


def test_what_a_launcher_with_the_pid_of_a_listed_stranger_leaves_is_not_touched(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """Its child could as well be one of the stranger's that was put into the job."""
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    host.vanish(stranger.pid)
    host.go_on(10_000)
    launcher = host.fork(process.pid, pid=stranger.pid)
    child = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    escaped = host.fork(child.pid, escapes=True)
    assert not driver.is_drained(process)
    with pytest.raises(DriverError, match="escaped"):
        driver.kill(process)
    assert child.exit_code == 1
    assert escaped.exit_code is None
    host.exit(escaped.pid)
    assert not driver.is_drained(process)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("failing", ["list", "member", "stray"])
@pytest.mark.parametrize("gone", [False, True])
def test_looks_that_go_on_failing_do_not_hold_ever_more_processes(
    host: FakeWindows,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    gone: bool,
) -> None:
    """Whatever fails, and whether they end before (``gone``) or after they are held."""
    monkeypatch.setattr("ballastd.probes.windows_scope._SPARE", 5)
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    if failing == "list":
        host.fail["NtQuerySystemInformation"] = 0xC0000001
    elif failing == "member":
        barred = host.fork(process.pid)
        barred.denied = True
    else:
        host.fork(process.pid, escapes=True)
        host.fail["AssignProcessToJobObject"] = 31
    held: list[int] = []
    for _ in range(40):
        child = host.fork(process.pid)
        if gone:
            keep = host.OpenProcess(0x1000, False, child.pid)
            host.exit(child.pid)
        with pytest.raises(DriverError):
            driver.is_drained(process)
        if gone:
            host.CloseHandle(keep)
        else:
            host.exit(child.pid)
        held.append(len(host.handles))
    assert max(held) <= held[0] + 12
    host.fail.clear()
    if failing == "member":
        barred.denied = False
    escaped = host.fork(process.pid, escapes=True)
    for _ in range(2):
        assert not driver.is_drained(process)
    with pytest.raises(DriverError, match="more than 5 of its processes ended"):
        driver.kill(process)
    assert escaped.exit_code == 1
    breached(driver, process)


def test_a_scope_is_not_breached_while_all_that_have_ended_are_still_held(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.probes.windows_scope._SPARE", 5)
    process = driver.launch("w1", SPEC)
    children = [host.fork(process.pid) for _ in range(5)]
    assert not driver.is_drained(process)
    escaped = host.fork(children[0].pid, escapes=True)
    for child in children:
        host.exit(child.pid)
    host.fail["NtQuerySystemInformation"] = 0xC0000001
    for _ in range(3):
        with pytest.raises(DriverError):
            driver.is_drained(process)
    assert driver.jobs._scopes[process.cgroup_path].breach is None
    host.fail.clear()
    host.exit(escaped.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("failing", ["NtQuerySystemInformation", "AssignProcessToJobObject"])
def test_a_scope_that_let_go_of_what_started_an_escaped_process_is_never_released(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The next list may only come after the present one was judged."""
    monkeypatch.setattr("ballastd.probes.windows_scope._SPARE", 0)
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    host.fork(process.pid, escapes=True)
    host.fail[failing] = 0xC0000001 if failing.startswith("Nt") else 31
    with pytest.raises(DriverError):
        driver.is_drained(process)
    child = host.fork(process.pid)
    with pytest.raises(DriverError):
        driver.is_drained(process)
    assert child in host.handles.values()
    escaped = host.fork(child.pid, escapes=True)
    host.exit(child.pid)
    with pytest.raises(DriverError):
        driver.is_drained(process)
    assert child not in host.handles.values()
    host.fail.clear()
    for _ in range(3):
        assert not driver.is_drained(process)
        for pid in {*host.jobs[job_name(process.cgroup_path)].pids} - {escaped.pid}:
            host.exit(pid)
    assert escaped.exit_code is None


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("known", [False, True])
def test_one_that_is_listed_after_it_was_let_go_of_does_not_hide_what_it_started(
    host: FakeWindows,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    first: bool,
    known: bool,
) -> None:
    """It ends while no list can be taken, and is still on the next one: it has no successor."""
    monkeypatch.setattr("ballastd.probes.windows_scope._SPARE", 0)
    process = driver.launch("w1", SPEC)
    root = host.processes[process.pid]
    parent = root if first else host.fork(process.pid)
    if known:
        assert not driver.is_drained(process)
    host.go_on(10_000)
    escaped = host.fork(parent.pid, escapes=True)
    for ended in {root, parent}:
        host.lingering.append(ended)
        host.exit(ended.pid)
    host.fail["NtQuerySystemInformation"] = 0xC0000001
    with pytest.raises(DriverError):
        driver.is_drained(process)
    assert root not in host.handles.values()
    assert parent not in host.handles.values()
    host.fail.clear()
    assert not driver.is_drained(process)
    host.lingering.clear()
    breached(driver, process)
    assert escaped.exit_code is None


def test_one_that_looks_like_a_process_that_was_let_go_of_is_not_taken_for_it(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first is held, and its parent has ended before. The second runs outside the job."""
    monkeypatch.setattr("ballastd.probes.windows_scope._SPARE", 0)
    process = driver.launch("w1", SPEC)
    parent = host.fork(process.pid)
    worker = host.fork(parent.pid)
    assert not driver.is_drained(process)
    end(host, parent)
    for _ in range(2):
        assert not driver.is_drained(process)
    host.exit(worker.pid)
    host.fail["NtQuerySystemInformation"] = 0xC0000001
    with pytest.raises(DriverError):
        driver.is_drained(process)
    assert worker not in host.handles.values()
    host.fail.clear()
    del host.processes[worker.pid]
    host.processes.pop(parent.pid, None)
    host.fork(process.pid, pid=parent.pid)
    twin = host.twin(worker, escapes=True)
    assert not driver.is_drained(process)
    host.exit(parent.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert twin.exit_code is None


@pytest.mark.parametrize("reused", ["after the list", "but the list fails", "before the list"])
def test_a_guest_whose_parent_got_the_pid_of_a_ghost_vouches_for_nobody(
    host: FakeWindows, driver: WindowsProcessDriver, reused: str
) -> None:
    """That one was seen to run outside the job, but ended before it was on a list."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    ghost: Any = None
    job = host.jobs[job_name(process.cgroup_path)]
    started: list[Any] = []

    def pass_by() -> None:
        nonlocal ghost
        ghost = host.fork(process.pid)
        host.vanish(ghost.pid)

    def reuse() -> None:
        host.go_on(10_000)
        started.append(host.spawn(parent=4, pid=ghost.pid))

    def leave() -> None:
        host.go_on(10_000)
        started.append(host.fork(started[0].pid))
        host.go_on(10_000)
        started.append(host.fork(started[1].pid))
        end(host, started[0])
        job.add(started[1].pid)

    if reused == "after the list":
        around_the_list(host, before=pass_by, after=reuse)
        assert not driver.is_drained(process)
        leave()
    else:
        pass_by()
        reuse()
        if reused == "but the list fails":
            fail_once(host, "NtQuerySystemInformation")
            with pytest.raises(DriverError):
                driver.is_drained(process)
            host.fail.clear()
            leave()
        else:
            around_the_list(host, before=leave)
    assert not driver.is_drained(process)
    host.meanwhile = lambda _: None
    with suppress(DriverError):
        driver.kill(process)
    assert started[1].exit_code == 1
    assert started[2].exit_code is None


@pytest.mark.parametrize("free", [False, True])
def test_a_guest_whose_parent_is_held_but_not_listed_vouches_for_nobody(
    host: FakeWindows, driver: WindowsProcessDriver, free: bool
) -> None:
    """Its parent was put into the job as well, and has the PID of a ghost.

    That PID may have been ``free`` when the ghost was found.
    """
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    ghost: Any = None

    def pass_by() -> None:
        nonlocal ghost
        ghost = host.fork(process.pid)
        host.vanish(ghost.pid)

    if free:
        around_the_list(host, before=pass_by)
        assert not driver.is_drained(process)
    else:
        pass_by()
    host.go_on(10_000)
    guests = [host.spawn(parent=4, pid=ghost.pid)]
    host.go_on(10_000)
    guests.append(host.fork(guests[0].pid))
    host.go_on(10_000)
    child = host.fork(guests[1].pid)
    for guest in guests:
        host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    during(host, JOB_QUERY, lambda: host.exit(guests[0].pid), nth=3)
    assert not driver.is_drained(process)
    with pytest.raises(DriverError, match="escaped"):
        driver.kill(process)
    assert child.exit_code is None


@pytest.mark.parametrize("ends", ["at once", "then the look fails", "while memory is read"])
def test_that_a_listed_process_ends_before_it_is_held_says_nothing_about_earlier_ones(
    host: FakeWindows, driver: WindowsProcessDriver, ends: str
) -> None:
    """It was seen in the job already, but could not be identified at first."""
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.go_on(10_000)
    started: list[Any] = []

    def reuse() -> None:
        started.append(host.fork(process.pid, pid=stranger.pid))
        host.meanwhile = identify

    def identify(name: str) -> None:
        if name == "NtQueryInformationProcess" and started[0] in host.handles.values():
            fail_now(host, name, leave)

    def leave() -> None:
        if ends != "while memory is read":
            host.exit(started[0].pid)
        if ends != "at once":
            fail_once(host, JOB_QUERY)

    during(host, "NtQuerySystemInformation", reuse)
    if ends != "at once":
        with pytest.raises(DriverError, match="error 31"):
            driver.is_drained(process)
        host.fail.clear()
        host.meanwhile = lambda _: None
        if ends == "while memory is read":
            during(host, "IsProcessInJob", lambda: host.exit(started[0].pid))
        driver.jobs.read_scope_memory(process.cgroup_path)
    assert not driver.is_drained(process)
    assert started[0].exit_code == 0
    healthy(host, driver, process)
    assert child.exit_code is None


def test_a_process_like_one_that_has_ended_is_not_the_parent_of_a_strangers_child(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    ended = passing_by(host, driver, process, process.pid)
    stranger = host.spawn(parent=4, pid=ended.pid)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    twin = host.twin(ended)
    assert identity(twin) == identity(ended)
    with suppress(DriverError):
        driver.kill(process)
    assert twin.exit_code == 1
    assert child.exit_code is None


@pytest.mark.parametrize("seconds", [0, 10])
def test_that_a_held_process_ends_says_nothing_about_earlier_ones_with_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver, seconds: int
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.go_on(seconds * 1000)
    successor = host.fork(process.pid, pid=stranger.pid)
    around_the_list(host, after=lambda: host.exit(successor.pid))
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize(
    "call",
    ["NtQueryInformationProcess", "GetProcessTimes"],
)
def test_that_a_process_ends_while_it_is_identified_says_nothing_about_earlier_ones(
    host: FakeWindows, driver: WindowsProcessDriver, call: str, listed: bool
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.go_on(10_000)
    held: list[Any] = []

    def follow() -> None:
        successor = host.fork(process.pid, pid=stranger.pid)

        def end(name: str) -> None:
            if name == call and not held and successor in host.handles.values():
                held.append(successor)
                host.exit(successor.pid)

        host.meanwhile = end

    if listed:
        during(host, "NtQuerySystemInformation", follow)
    else:
        follow()
    assert not driver.is_drained(process)
    assert held
    healthy(host, driver, process)
    assert child.exit_code is None


def test_a_stranger_that_is_listed_again_after_it_has_ended_is_not_new(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    stranger = host.spawn(parent=4)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.fork(process.pid, pid=stranger.pid)
    host.lingering.append(child)
    around_the_list(host, after=lambda: host.exit(child.pid))
    for _ in range(3):
        assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_an_escape_closed_to_us_is_not_forgotten_for_a_similar_process_in_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    escaped = host.fork(process.pid, escapes=True, denied=True)

    def pass_on() -> None:
        between = host.fork(escaped.pid)
        host.fork(between.pid)
        host.vanish(between.pid)
        host.vanish(escaped.pid)
        host.twin(escaped)

    around_the_list(host, after=lambda: during(host, JOB_QUERY, pass_on))
    assert not driver.is_drained(process)
    assert host.processes[escaped.pid] in host.handles.values()
    host.exit(escaped.pid)
    host.exit(process.pid)
    breached(driver, process)


def test_a_process_that_joins_and_ends_while_a_list_is_judged_may_be_on_the_next(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)

    def pass_by() -> None:
        host.lingering.append(host.fork(process.pid))
        host.exit(host.lingering[0].pid)

    around_the_list(host, after=pass_by)
    for _ in range(2):
        assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.parametrize("held", [False, True])
def test_a_process_that_is_listed_again_after_it_has_ended_is_no_escape(
    host: FakeWindows, driver: WindowsProcessDriver, held: bool
) -> None:
    process = driver.launch("w1", SPEC)
    ended: list[Any] = []

    def start() -> None:
        ended.append(host.fork(process.pid))
        host.lingering.append(ended[0])

    if held:
        start()
        assert not driver.is_drained(process)
        host.exit(ended[0].pid)
    else:
        around_the_list(host, before=start, after=lambda: host.exit(ended[0].pid))
    for _ in range(3):
        assert not driver.is_drained(process)
    host.lingering.clear()
    assert not driver.is_drained(process)
    assert ended[0] not in host.handles.values()
    del host.processes[ended[0].pid]
    healthy(host, driver, process)


def test_a_process_like_one_that_was_listed_after_it_had_ended_is_ours_from_its_start(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    assert not driver.is_drained(process)
    host.lingering.append(worker)
    host.exit(worker.pid)
    assert not driver.is_drained(process)
    host.lingering.clear()
    assert not driver.is_drained(process)
    del host.processes[worker.pid]
    twin = host.twin(worker)
    host.go_on(5000)
    child = host.fork(twin.pid, escapes=True)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code == 1


def test_an_escape_like_one_that_has_ended_is_not_excused_for_that(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    ended = passing_by(host, driver, process, process.pid)
    twin = host.twin(ended, escapes=True)
    between = host.fork(twin.pid)
    unseen = host.fork(between.pid)
    host.vanish(between.pid)
    around_the_list(host, after=lambda: host.vanish(twin.pid))
    assert not driver.is_drained(process)
    host.exit(process.pid)
    breached(driver, process)
    assert unseen.exit_code is None


@pytest.mark.parametrize("reused", [False, True])
def test_what_a_listed_stranger_started_is_not_that_of_a_ghost_with_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver, reused: bool
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    pid = None
    if reused:
        worker = host.fork(process.pid)
        host.vanish(worker.pid)
        pid = worker.pid
    guest = host.spawn(parent=4, pid=pid)
    host.go_on(5)
    host.same_tick = True
    child = host.fork(guest.pid)
    grandchild = host.fork(child.pid)
    job = host.jobs[job_name(process.cgroup_path)]

    def join() -> None:
        job.add(child.pid)
        if not reused:
            job.add(guest.pid)
            host.vanish(guest.pid)

    around_the_list(host, after=join)
    assert not driver.is_drained(process)
    with suppress(DriverError):
        driver.kill(process)
    assert child.exit_code == 1
    assert grandchild.exit_code is None


@pytest.mark.parametrize("setback", [0, 25])
def test_an_older_process_is_not_the_child_of_a_new_one_with_its_parents_pid(
    host: FakeWindows, driver: WindowsProcessDriver, setback: int
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    host.pace_ms = 5
    stranger = host.spawn(parent=4)
    guest = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    if setback:
        host.go_on(30_000)
        grandchild = host.fork(guest.pid)
        host.set_back(setback)
        host.fork(process.pid, pid=stranger.pid)
    else:
        host.fork(process.pid, pid=stranger.pid)
        grandchild = host.fork(guest.pid)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    with suppress(DriverError):
        driver.kill(process)
    assert guest.exit_code == 1
    assert grandchild.exit_code is None


@pytest.mark.parametrize("call", ["WaitForSingleObject", "NtQuerySystemInformation"])
@pytest.mark.parametrize("between", [False, True])
def test_what_escaped_from_a_child_that_ended_before_the_list_was_taken_is_ours(
    host: FakeWindows, driver: WindowsProcessDriver, call: str, between: bool
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    child = host.fork(process.pid)
    parent = host.fork(child.pid) if between else child
    escaped = host.fork(parent.pid, escapes=True)

    def end() -> None:
        assert child in host.handles.values()
        host.exit(child.pid)

    during(host, call, end)
    assert not driver.is_drained(process)
    assert child.exit_code == 0
    healthy(host, driver, process)
    assert escaped.exit_code == 1


def test_a_process_put_into_the_job_is_not_that_of_a_ghost_for_an_unknown_parent(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    stranger = host.spawn(parent=4)
    guest = host.fork(stranger.pid)
    child = host.fork(guest.pid)
    host.vanish(stranger.pid)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    with suppress(DriverError):
        driver.kill(process)
    assert guest.exit_code == 1
    assert child.exit_code is None


@pytest.mark.usefixtures("at_once")
@pytest.mark.parametrize("held", ["by the port", "by the list", "by the scope"])
def test_that_a_process_ends_right_after_it_is_held_says_nothing_about_earlier_ones(
    host: FakeWindows, driver: WindowsProcessDriver, held: str
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host.go_on(10_000)
    started: list[Any] = []

    def start() -> None:
        escapes = held == "by the scope"
        started.append(host.fork(process.pid, pid=stranger.pid, escapes=escapes))

    def end() -> None:
        assert started[0] in host.handles.values()
        host.exit(started[0].pid)

    if held == "by the port":
        start()
        during(host, "PostQueuedCompletionStatus", lambda: after_this(host, end))
    elif held == "by the list":
        around_the_list(host, before=start, after=lambda: during(host, JOB_QUERY, end))
    else:
        start()
        during(host, "AssignProcessToJobObject", lambda: after_this(host, end))
    assert not driver.is_drained(process)
    assert started[0].exit_code == 0
    healthy(host, driver, process)
    assert child.exit_code is None


def test_a_clock_set_back_within_a_tick_of_the_uptime_makes_no_stranger_ours(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """The setback seems smaller than it was by the time that went by unseen."""
    process = driver.launch("w1", SPEC)
    launcher = host.spawn(parent=4)
    assert host.uptime_ms % 16 == 8
    host.go_on(8)
    assert not driver.is_drained(process)
    host.pace_ms = 1
    host.go_on(12)
    foreign = host.fork(launcher.pid)
    host.vanish(launcher.pid)
    host.set_back(0.5)
    worker = host.fork(process.pid, pid=launcher.pid)
    assert foreign.created - worker.created > 10_000 * 490
    for _ in range(3):
        assert not driver.is_drained(process)
        with suppress(DriverError):
            driver.kill(process)
    assert foreign.exit_code is None


def test_a_member_older_than_the_workload_is_a_parent_whatever_the_clock_says(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    guest = host.spawn(parent=4)
    host.set_back(1)
    process = driver.launch("w1", SPEC)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    child = host.fork(guest.pid, escapes=True)
    assert child.created < guest.created
    assert not driver.is_drained(process)
    host.exit(guest.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


def test_a_setback_is_taken_to_be_as_large_as_it_can_have_been() -> None:
    """Time can pass before and after the uptime is read, and the clock can go ahead again."""
    clock = _Clock()
    for before, uptime, after in ((100, 0, 100), (150, 50, 150)):
        clock.read(before, uptime, after)
        assert clock.setback == 0
    clock.read(150, 100, 900)
    assert clock.setback == 750
    clock.read(2000, 200, 2000)
    assert clock.setback == 750
    clock.read(1000, 300, 1000)
    assert clock.setback == 1100


def test_a_clock_that_is_slowed_down_still_dates_processes(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    host.go_on(10_000)
    host.set_back(0.05)
    tool = host.fork(process.pid, escapes=True)
    child = host.fork(tool.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code == 1


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_the_notice_of_a_process_is_not_taken_for_that_of_the_next_with_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver, fails: bool, late: bool
) -> None:
    """The next one's own is lost or late, but the first was reported to have ended."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    if fails:
        fail_once(host, "GetQueuedCompletionStatus")
        with pytest.raises(DriverError, match="error 31"):
            driver.is_drained(process)
    host.vanish(worker.pid)
    successor = host.fork(process.pid, pid=worker.pid)
    port.queue.pop()
    assert not driver.is_drained(process)
    if late:
        port.queue.append((6, successor.pid))
    end(host, successor)
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_a_process_the_job_no_longer_names_has_ended_whoever_joins_with_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver, named: bool, before: bool
) -> None:
    """The port never reports that it did, and says of only one of the two that it joined."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []
    if before:
        around_the_list(host, before=lambda: started.append(host.fork(process.pid)))
        assert not driver.is_drained(process)
        host.exit(started[0].pid)
        for _ in range(3):
            assert not driver.is_drained(process)
        host.vanish(started[0].pid)
    worker = host.fork(process.pid, pid=started[0].pid if started else None)
    child = host.fork(worker.pid, escapes=True)
    if named:
        port.queue.clear()
    fail_once(host, "GetQueuedCompletionStatus" if named else "OpenProcess")
    with pytest.raises(DriverError, match="error 31"):
        driver.is_drained(process)
    host.fail.clear()
    host.vanish(worker.pid)
    port.queue.clear()

    def reuse() -> None:
        host.fork(process.pid, pid=worker.pid)
        if not named:
            port.queue.clear()

    during(host, "GetQueuedCompletionStatus", reuse)
    assert not driver.is_drained(process)
    host.exit(worker.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize("sees", ["memory", "group", "gone", "reused", "denied"])
def test_whoever_asks_the_job_notes_who_has_ended(
    host: FakeWindows, driver: WindowsProcessDriver, sees: str
) -> None:
    """Between two looks, of which the first fails; the port says only that the next one joined."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    port.queue.clear()
    fail_once(host, "OpenProcess")
    with pytest.raises(DriverError, match="error 31"):
        driver.is_drained(process)
    host.fail.clear()
    host.meanwhile = lambda _: None

    def leave() -> None:
        host.vanish(worker.pid)
        port.queue.clear()
        if sees in ("reused", "denied"):
            host.spawn(parent=4, pid=worker.pid, denied=sees == "denied")

    if sees in ("memory", "group"):
        leave()
    else:
        during(host, "OpenProcess", leave)
    if sees == "group":
        assert driver.jobs.group_of_pid(worker.pid) is None
    else:
        driver.jobs.read_scope_memory(process.cgroup_path)
    if sees in ("reused", "denied"):
        host.vanish(worker.pid)
    host.fork(process.pid, pid=worker.pid)
    assert not driver.is_drained(process)
    host.exit(worker.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


@pytest.mark.parametrize("denied", [False, True])
def test_a_stranger_that_got_the_pid_proves_an_end_even_if_the_next_call_fails(
    host: FakeWindows, driver: WindowsProcessDriver, denied: bool
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    host.vanish(worker.pid)
    port.queue.remove((7, worker.pid))

    def reuse() -> None:
        host.spawn(parent=4, pid=worker.pid, denied=denied)
        call = "QueryInformationJobObject" if denied else "GetProcessTimes"
        during(host, "OpenProcess", lambda: fail_once(host, call))

    during(host, "GetQueuedCompletionStatus", reuse)
    with pytest.raises(DriverError, match="error 31"):
        driver.is_drained(process)
    host.fail.clear()
    host.meanwhile = lambda _: None
    host.vanish(worker.pid)
    host.fork(process.pid, pid=worker.pid)
    port.queue.clear()
    assert not driver.is_drained(process)
    host.exit(worker.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


def test_a_process_that_was_only_reported_to_have_ended_was_in_the_job(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    port.queue.clear()
    host.vanish(worker.pid)
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


def test_a_stray_with_the_pid_of_a_ghost_is_dealt_with_before_its_children(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """They are found by way of the ghost, too, which says nothing about their parent."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    worker = host.fork(process.pid)
    host.vanish(worker.pid)
    children: list[Any] = []

    def start() -> None:
        first = host.fork(process.pid, escapes=True)
        second = host.fork(first.pid, pid=worker.pid)
        host.pace_ms = 10
        children.append(host.fork(second.pid))

    around_the_list(host, start)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert children[0].exit_code == 1


def test_a_stray_is_not_excused_by_the_first_of_two_processes_that_got_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def reuse() -> None:
        pid = started[0].pid
        started.append(leave_behind(host, pid))
        host.vanish(pid)
        host.fork(process.pid, pid=pid)
        host.vanish(pid)
        started.append(host.fork(process.pid, pid=pid))

    def start() -> None:
        started.append(host.fork(process.pid, escapes=True))
        during(host, "OpenProcess", reuse)

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    end(host, started[2])
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_the_rest_of_the_list_is_inspected_if_the_port_neither_takes_a_mark_nor_ends(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    strays: list[Any] = []

    def start() -> None:
        strays.extend(host.fork(process.pid, escapes=True) for _ in range(2))
        during(host, "OpenProcess", reuse)

    def reuse() -> None:
        host.vanish(strays[0].pid)
        host.fork(process.pid, pid=strays[0].pid)
        for _ in range(100):
            host.vanish(host.fork(process.pid).pid)

    during(host, "NtQuerySystemInformation", start)
    host.fail["PostQueuedCompletionStatus"] = 1450
    with monkeypatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._BUDGET", 50)
        with pytest.raises(DriverError, match="keeps starting processes while"):
            driver.is_drained(process)
    assert strays[1] in host.handles.values()
    host.fail.clear()
    assert not driver.is_drained(process)
    breached(driver, process)


@pytest.mark.parametrize("dropped", [False, True])
def test_a_backlog_costs_nothing_for_those_already_written_off(dropped: bool) -> None:
    def cost(former: int) -> float:
        backlog = _Backlog()
        for pid in range(former + 40):
            backlog.add(pid)
        for pid in range(former if dropped else 0):
            backlog.drop(pid)
        backlog.only(frozenset())
        times = []
        for _ in range(5):
            start = time.perf_counter()
            for _ in range(100):
                assert len(backlog.first(40)) == 40
                backlog.only(frozenset())
            times.append(time.perf_counter() - start)
        return min(times)

    assert cost(200_000) < 20 * cost(0)


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("failures", [0, 1, 3])
def test_a_stranger_that_joins_unreported_right_before_the_list_is_a_parent(
    host: FakeWindows, driver: WindowsProcessDriver, known: bool, failures: int
) -> None:
    """What it starts then is ours, whether it was on the list before or is new, too."""
    process = driver.launch("w1", SPEC)
    strangers = [host.spawn(parent=4)] if known else []
    assert not driver.is_drained(process)
    job = host.jobs[job_name(process.cgroup_path)]
    port = job.port
    assert port is not None
    children: list[Any] = []
    call = JOB_QUERY if known else "GetProcessTimes"

    def join() -> None:
        if not known:
            strangers.append(host.spawn(parent=4))
        job.add(strangers[0].pid)
        port.queue.clear()
        children.append(host.fork(strangers[0].pid, escapes=True, unassignable=True))
        if failures:
            fail_once(host, call, leave)

    def leave() -> None:
        end(host, strangers[0])
        if not known:
            port.queue.clear()
        if failures > 1:
            fail_repeatedly(host, call, failures - 1)

    during(host, "NtQuerySystemInformation", join)
    for _ in range(failures):
        with suppress(DriverError):
            assert not driver.is_drained(process)
    assert not driver.is_drained(process)
    if strangers[0].exit_code is None:
        host.exit(strangers[0].pid)
    host.exit(process.pid)
    breached(driver, process)
    assert children[0].exit_code is None


def test_a_stray_is_not_taken_for_a_job_process_as_old_with_its_pid(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    other = host.fork(process.pid)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def reuse() -> None:
        stray = started[0]
        started.append(leave_behind(host, stray.pid))
        host.vanish(stray.pid)
        host._clock = stray.created
        host.same_tick = True
        started.append(host.fork(other.pid, pid=stray.pid))
        assert started[2].created == stray.created

    def start() -> None:
        started.append(host.fork(process.pid, escapes=True))
        during(host, "OpenProcess", reuse)

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    for ended in (started[2], other, process):
        host.exit(ended.pid)
    breached(driver, process)
    assert started[1].exit_code is None


def test_a_job_process_as_old_as_a_known_stranger_with_its_pid_is_not_its_childrens_parent(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    child = host.fork(stranger.pid)
    host.vanish(stranger.pid)
    host._clock = stranger.created
    host.same_tick = True
    assert host.fork(process.pid, pid=stranger.pid).created == stranger.created
    driver.is_drained(process)
    with suppress(DriverError):
        driver.kill(process)
    assert child.exit_code is None


@pytest.mark.parametrize("earlier", [0, 1])
def test_a_child_is_no_stray_if_the_next_with_its_pid_does_not_seem_younger(
    host: FakeWindows, driver: WindowsProcessDriver, earlier: int
) -> None:
    """The clock is coarse, or was set back."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    started: list[Any] = []

    def reuse() -> None:
        child = started[0]
        host.vanish(child.pid)
        host._clock = child.created - earlier * 10_000_000
        host.same_tick = True
        host.spawn(parent=4, pid=child.pid)

    around_the_list(host, lambda: started.append(host.fork(process.pid)), reuse)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.parametrize("failures", [1, 2])
def test_a_stray_that_was_seen_running_is_not_excused_once_it_has_ended(
    host: FakeWindows, driver: WindowsProcessDriver, failures: int
) -> None:
    """The process that had its PID before was reported only after the list.

    The stray ends between being looked up for that notice and being inspected at last.
    """
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None
    started: list[Any] = []

    def start() -> None:
        worker = host.fork(process.pid)
        host.vanish(worker.pid)
        started.append(host.fork(process.pid, escapes=True, pid=worker.pid))
        ends = partial(during, host, "OpenProcess", leave, nth=3 - failures)
        fail_repeatedly(host, "OpenProcess", failures, ends)

    def leave() -> None:
        host.go_on(60_000)
        started.append(leave_behind(host, started[0].pid))
        end(host, started[0])

    during(host, "NtQuerySystemInformation", start)
    assert not driver.is_drained(process)
    assert len(started) == 2
    host.exit(process.pid)
    breached(driver, process)
    assert started[1].exit_code is None


@pytest.mark.parametrize("call", ["read_scope_memory", "scope_state"])
def test_a_scope_is_not_touched_while_another_thread_uses_it(
    host: FakeWindows, driver: WindowsProcessDriver, call: str
) -> None:
    """Not even if it is created only after its name was looked up in vain."""
    jobs = driver.jobs
    created = threading.Event()

    def create() -> None:
        jobs.create("/ballast/w1")
        created.set()

    other = threading.Thread(target=create)

    def meanwhile() -> None:
        other.start()
        assert not created.wait(0.2)

    during(host, "OpenJobObjectW", meanwhile)
    with suppress(ScopeGone):
        getattr(jobs, call)("/ballast/w1")
    other.join(5)
    assert created.is_set()


def test_the_memory_of_a_job_process_that_may_not_be_opened_is_an_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fork(process.pid, denied=True)
    with pytest.raises(ProbeError, match="error 5"):
        driver.jobs.read_scope_memory(process.cgroup_path)


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_what_a_stranger_started_before_it_was_put_into_the_job_is_not_touched(
    host: FakeWindows, driver: WindowsProcessDriver, known: bool, late: bool
) -> None:
    """Not even if both happen after the list, and the child is seen only on the next one."""
    process = driver.launch("w1", SPEC)
    strangers = [host.spawn(parent=4)] if known else []
    assert not driver.is_drained(process)
    children: list[Any] = []

    def join() -> None:
        if not known:
            strangers.append(host.spawn(parent=4))
        children.append(host.fork(strangers[0].pid))
        host.jobs[job_name(process.cgroup_path)].add(strangers[0].pid)

    if late:
        around_the_list(host, after=join)
        assert not driver.is_drained(process)
    else:
        join()
    with suppress(DriverError):
        driver.kill(process)
    assert strangers[0].exit_code == 1
    assert children[0].exit_code is None


@pytest.mark.parametrize("ended", [False, True])
def test_a_strangers_child_put_into_the_job_is_not_that_of_the_next_with_its_parents_pid(
    host: FakeWindows, driver: WindowsProcessDriver, ended: bool
) -> None:
    process = driver.launch("w1", SPEC)
    host.pace_ms = 5
    stranger = host.spawn(parent=4)
    assert not driver.is_drained(process)
    guest = host.fork(stranger.pid)
    child = host.fork(guest.pid)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    host.vanish(stranger.pid)
    successor = host.fork(process.pid, pid=stranger.pid)
    if ended:
        host.vanish(successor.pid)
    with suppress(DriverError):
        driver.kill(process)
    assert guest.exit_code == 1
    assert child.exit_code is None


@pytest.mark.parametrize("late", [False, True])
def test_a_family_put_into_the_job_does_not_make_their_earlier_children_ours(
    host: FakeWindows, driver: WindowsProcessDriver, late: bool
) -> None:
    process = driver.launch("w1", SPEC)
    guest = host.spawn(parent=4)
    assert not driver.is_drained(process)
    second = host.fork(guest.pid)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    children: list[Any] = []

    def join() -> None:
        children.append(host.fork(second.pid))
        host.jobs[job_name(process.cgroup_path)].add(second.pid)

    if late:
        around_the_list(host, after=join)
    else:
        join()
    assert not driver.is_drained(process)
    with suppress(DriverError):
        driver.kill(process)
    assert (guest.exit_code, second.exit_code) == (1, 1)
    assert children[0].exit_code is None


def test_a_process_put_into_the_job_is_a_parent_like_any_other_from_the_next_look_on(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    guest = host.spawn(parent=4)
    assert not driver.is_drained(process)
    host.jobs[job_name(process.cgroup_path)].add(guest.pid)
    assert not driver.is_drained(process)
    child = host.fork(guest.pid, escapes=True)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert child.exit_code == 1


@pytest.mark.parametrize("ended", [False, True])
def test_a_chain_started_within_one_look_is_ours(
    host: FakeWindows, driver: WindowsProcessDriver, ended: bool
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    first = host.fork(process.pid)
    second = host.fork(first.pid)
    third = host.fork(second.pid, escapes=True)
    fourth = host.fork(third.pid)
    if ended:
        host.vanish(first.pid)
    assert not driver.is_drained(process)
    fifth = host.fork(fourth.pid, escapes=True)
    assert not driver.is_drained(process)
    healthy(host, driver, process)
    assert [p.exit_code for p in (second, third, fourth, fifth)] == [1] * 4


def test_a_backlog_makes_no_look_slower_than_the_one_before(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everyone in it is written off once, not each time the job is asked."""
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    for _ in range(400):
        host.vanish(host.fork(process.pid).pid)
    monkeypatch.setattr("ballastd.probes.windows_scope._BUDGET", 40)
    calls: list[int] = []

    def count(_frame: Any, event: str, _arg: Any) -> None:
        calls[-1] += event == "call"

    for _ in range(40):
        calls.append(0)
        sys.setprofile(count)
        try:
            driver.is_drained(process)
        except DriverError:
            continue
        else:
            break
        finally:
            sys.setprofile(None)
    assert len(calls) > 20
    assert max(calls[2:-1]) <= 1.5 * min(calls[2:-1])
    healthy(host, driver, process)


@pytest.mark.usefixtures("at_once")
def test_a_backlog_is_not_copied_each_time_a_look_is_repeated(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    """The memory taken for that is a measure of the time spent under the lock."""

    def repeated(ended: int) -> int:
        process = driver.launch("w1", SPEC)
        assert not driver.is_drained(process)
        for _ in range(ended):
            host.vanish(host.fork(process.pid).pid)
        for _ in range(5):
            host.fork(process.pid, escapes=True)
        host.fail["AssignProcessToJobObject"] = 1450
        for _ in range(3):
            with pytest.raises(DriverError):
                driver.is_drained(process)
        tracemalloc.start()
        try:
            with pytest.raises(DriverError):
                driver.is_drained(process)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
            host.fail.clear()
            healthy(host, driver, process)

    assert repeated(10_000) < 2 * repeated(0) + 20_000


def test_marks_that_fail_do_not_read_more_notices_than_allowed(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None

    def start() -> None:
        for _ in range(100):
            host.spawn(parent=4)
        port.queue.extend([(4, 0)] * 200)

    during(host, "NtQuerySystemInformation", start)
    host.fail["PostQueuedCompletionStatus"] = 1450
    with monkeypatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._BUDGET", 10)
        with pytest.raises(DriverError, match="keeps starting processes while"):
            driver.is_drained(process)
    assert len(port.queue) >= 190
    host.fail.clear()
    healthy(host, driver, process)


def test_a_process_of_the_job_that_may_not_be_opened_is_an_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid, denied=True)
    for _ in range(2):
        with pytest.raises(DriverError, match="error 5"):
            driver.is_drained(process)
    host.vanish(worker.pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


def test_a_scope_given_up_in_the_middle_of_a_look_keeps_no_handle(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fork(process.pid, escapes=True)
    host.fail["IsProcessInJob"] = 31
    with pytest.raises(DriverError, match="error 31"):
        driver.is_drained(process)
    host.fail.clear()
    driver.jobs._scopes[process.cgroup_path].close()
    assert not host.open_handles()


def test_pids_taken_over_by_processes_closed_to_us_are_settled_with_one_question(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    for _ in range(50):
        worker = host.fork(process.pid)
        host.vanish(worker.pid)
        host.spawn(parent=4, pid=worker.pid, denied=True)
    host.calls.clear()
    assert not driver.is_drained(process)
    assert host.calls.count("QueryInformationJobObject") <= 8
    healthy(host, driver, process)


def test_a_look_that_runs_out_of_its_allowance_gets_past_pids_it_may_not_open(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    for _ in range(50):
        worker = host.fork(process.pid)
        host.vanish(worker.pid)
        host.spawn(parent=4, pid=worker.pid, denied=True)
    monkeypatch.setattr("ballastd.probes.windows_scope._BUDGET", 20)
    for _ in range(12):
        with suppress(DriverError):
            driver.is_drained(process)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.parametrize("seconds", [0, 60])
def test_a_launch_that_fails_before_the_first_list_touches_no_stranger(
    host: FakeWindows, driver: WindowsProcessDriver, seconds: int
) -> None:
    """A stranger's child, whose parent's PID the workload got, seems to be its child."""
    other = host.spawn(parent=4)
    stranger = host.fork(other.pid)
    host.vanish(other.pid)
    host.next_pid = other.pid
    host.set_back(seconds)
    host.pace_ms = 1
    fail_once(host, "NtQuerySystemInformation")
    with pytest.raises(DriverError):
        driver.launch("w1", SPEC)
    host.next_pid = stranger.pid + 4
    assert stranger.exit_code is None
    assert driver.reclaim_scope("w1")
    process = driver.launch("w1", SPEC)
    healthy(host, driver, process)


@pytest.mark.parametrize("spawns", [1, 2])
@pytest.mark.parametrize("call", ["OpenProcess", "GetQueuedCompletionStatus"])
def test_a_storm_of_processes_fails_the_look_and_hides_nothing(
    host: FakeWindows,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    call: str,
    spawns: int,
) -> None:
    """However long it lasts, each look does limited work, piles up no handles, forgets nobody."""
    monkeypatch.setattr("ballastd.probes.windows_scope._BUDGET", 2000)
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    handles: set[int] = set()
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    host.vanish(worker.pid)

    def storm(name: str) -> None:
        assert len(host.calls) < 20_000
        if name == call:
            for _ in range(spawns):
                host.vanish(host.fork(process.pid).pid)

    host.meanwhile = storm
    for _ in range(40):
        host.calls.clear()
        with pytest.raises(DriverError, match="keeps starting processes while"):
            driver.is_drained(process)
        handles.add(len(host.open_handles()))
        assert host.calls.count("OpenProcess") <= 2000
    host.meanwhile = lambda _: None
    assert len(handles) == 1
    for _ in range(200):
        host.calls.clear()
        with suppress(DriverError):
            assert not driver.is_drained(process)
            break
        assert host.calls.count("OpenProcess") <= 2000
    host.exit(process.pid)
    breached(driver, process)
    assert child.exit_code is None


def test_notices_of_any_kind_count_towards_the_limit(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    port = host.jobs[job_name(process.cgroup_path)].port
    assert port is not None

    def report(_name: str) -> None:
        assert len(host.calls) < 5000
        port.queue.append((7, 0))

    with monkeypatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._BUDGET", 500)
        host.meanwhile = report
        with pytest.raises(DriverError, match="keeps starting processes while"):
            driver.is_drained(process)
    host.meanwhile = lambda _: None
    healthy(host, driver, process)


def test_a_burst_of_processes_between_two_looks_is_no_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    assert not driver.is_drained(process)
    for _ in range(5000):
        host.vanish(host.fork(process.pid).pid)
    assert not driver.is_drained(process)
    healthy(host, driver, process)


@pytest.mark.usefixtures("at_once")
def test_a_workload_that_never_lets_a_look_finish_is_an_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fork(process.pid, escapes=True, unassignable=True)

    def storm(name: str) -> None:
        if name == "AssignProcessToJobObject":
            host.vanish(host.fork(process.pid).pid)

    host.meanwhile = storm
    with pytest.raises(DriverError, match="keeps starting processes while"):
        driver.is_drained(process)
    host.meanwhile = lambda _: None
    breached(driver, process)


def identity(process: Any) -> win32.ProcessEntry:
    return win32.ProcessEntry(process.pid, process.parent, process.created)


SETTLING = st.sampled_from([0, 200, 2_000])
"""How long what is found outside the job is left alone; about 100 ms pass between two starts."""


class Race:
    """Random processes that come and go before any library call, and what is true of them.

    ``lost`` is set by the one thing nobody can tell us: that a process started another one
    and ended without ever being listed or reported by the job. PIDs are reused at
    any time, by the workload and by strangers, processes can be as old as their parents, or
    seem younger after the clock was set back, those outside the job can be closed to us,
    notices get lost, any call can fail, and processes can look just like earlier ones; that
    excuses nothing.
    """

    def __init__(self, steps: list[tuple[int, str, int, bool]]) -> None:
        self.host = FakeWindows()
        self.jobs = WindowsJobProbe(self.host.api, boot_id=WIN_BOOT)
        self.driver = make_driver(self.host, self.jobs)
        self.process = self.driver.launch("w1", SPEC)
        self.root = self.host.processes[self.process.pid]
        self.ours = [self.root]
        self.strangers = [self.host.spawn(parent=4)]
        self.bystanders: list[tuple[Any, set[int]]] = []
        self.starters: dict[FakeProcess, FakeProcess] = {}
        self.listed: set[FakeProcess] = set()
        self.free: list[int] = []
        self.dead: list[FakeProcess] = []
        self.parents: set[FakeProcess] = set()
        self.steps = list(steps)
        self.wait = self.steps[0][0] if self.steps else 0
        self.lost = self.escaped = self.reused = self.veiled = self.muted = self.nudged = False
        self.hushed = self.lingers = self.blinded = False
        self.unreported = False
        self.joined_unreported: set[FakeProcess] = set()
        self.ended_unreported: set[int] = set()

    def inside(self, process: Any) -> bool:
        job = self.host.jobs[job_name(self.process.cgroup_path)]
        return process.exit_code is None and process.pid in job.pids

    def before(self, name: str) -> None:
        self.host.fail.clear()
        self.free_pids()
        while self.steps and self.wait == 0:
            _, kind, index, flag = self.steps.pop(0)
            getattr(self, kind)(name, index, flag)
            self.wait = self.steps[0][0] if self.steps else 0
        self.wait -= 1
        if name == "NtQuerySystemInformation":
            if self.blinded:
                self.host.fail[name] = 0xC0000001
                self.blinded = False
            if name not in self.host.fail:
                alive = (p for p in self.host.processes.values() if p.exit_code is None)
                self.listed.update(alive)

    def untouchable(self) -> list[Any]:
        """The strangers, and what one had started that was put into the job afterwards.

        Nobody can tell if one that was never listed was a process of the job with the same PID.
        """
        pids = {p.pid for p in self.ours}
        return self.strangers + [p for p, unlisted in self.bystanders if not unlisted & pids]

    def ancestors(self, process: Any) -> list[FakeProcess]:
        found: list[FakeProcess] = []
        ancestor = self.starters.get(process)
        while ancestor is not None:
            found.append(ancestor)
            ancestor = self.starters.get(ancestor)
        return found

    def pick(self, group: list[Any], index: int) -> Any:
        alive = [p for p in group if p.exit_code is None]
        return alive[index % len(alive)] if alive else None

    def start(self, group: list[Any], index: int, *, escapes: bool, reuse: bool) -> None:
        parent = self.pick(group, index)
        if parent is not None:
            pid = self.free.pop(0) if reuse and self.free else None
            self.start_from(parent, group, escapes=escapes, pid=pid)

    def start_from(
        self,
        parent: Any,
        group: list[Any],
        *,
        escapes: bool,
        pid: int | None,
        like: FakeProcess | None = None,
    ) -> Any:
        self.reused |= pid is not None or like is not None
        self.parents.add(parent)
        inside = self.inside(parent)
        outside = escapes or not inside
        denied = self.veiled and outside
        if like is None:
            child = self.host.fork(parent.pid, escapes=escapes, pid=pid, denied=denied)
        else:
            child = self.host.twin(like, escapes=escapes, denied=denied)
        self.veiled = False
        self.starters[child] = parent
        port = self.host.jobs[job_name(self.process.cgroup_path)].port
        if self.muted and self.inside(child) and port is not None:
            port.queue.remove((6, child.pid))
            self.unreported = True
            self.joined_unreported.add(child)
            self.lost |= child.pid in self.ended_unreported
        self.muted = False
        group.append(child)
        self.escaped |= inside and escapes
        return child

    def twin(self, _name: str, index: int, escapes: bool) -> None:
        """Start a process that looks just like one that has ended.

        If that one was a stranger and has been listed, nobody can tell that this one is not.
        The clock may be set back for it, but not ahead, which could hide an earlier setback.
        """
        now = self.host._clock
        parents = {p.pid: p for p in self.ours + self.strangers if p.exit_code is None}
        dead = (p for p in self.dead if p.pid in self.free and p.created <= now)
        fit = [p for p in dead if p.parent in parents]
        if not fit:
            return
        like = fit[index % len(fit)]
        parent = parents[like.parent]
        group = self.ours if parent in self.ours else self.strangers
        self.start_from(parent, group, escapes=escapes, pid=None, like=like)
        self.free.remove(like.pid)
        self.nudged |= now - like.created <= 500_000
        self.lost |= group is self.ours and like not in self.ours and like in self.listed

    def swap(self, _name: str, index: int, muted: bool) -> None:
        """A process of the job that started another one is replaced by a new one of the job."""
        self.replace(self.ours, index, muted=muted)

    def intrude(self, _name: str, index: int, muted: bool) -> None:
        """A stranger that started another one is replaced by a new process of the job."""
        self.replace(self.strangers, index, muted=muted)

    def replace(self, group: list[Any], index: int, *, muted: bool) -> None:
        held = [self.root, *self.host.handles.values()]
        victim = self.pick([p for p in group if p not in held], index)
        if victim is None or self.root.exit_code is not None or self.lingers:
            return
        self.start_from(victim, group, escapes=True, pid=None)
        self.stop(victim, foreign=group is self.strangers)
        self.free.remove(victim.pid)
        self.muted |= muted
        self.start_from(self.root, self.ours, escapes=False, pid=victim.pid)

    def enlist(self, _name: str, index: int, muted: bool) -> None:
        """A stranger is put into the job and starts a process. What it had started is nobody's."""
        process = self.pick(self.strangers + [p for p, _ in self.bystanders], index)
        job = self.host.jobs[job_name(self.process.cgroup_path)]
        if process is None or self.root.exit_code is not None or job.port is None:
            return
        unlisted = {a.pid for a in self.ancestors(process) if a not in self.listed}
        family = [p for p in self.strangers if process in self.ancestors(p)]
        self.bystanders = [
            (p, known | unlisted if process in self.ancestors(p) else known)
            for p, known in self.bystanders
            if p is not process
        ]
        self.bystanders += [(p, unlisted) for p in family]
        self.strangers = [p for p in self.strangers if p is not process and p not in family]
        self.ours.append(process)
        self.parents.discard(process)
        self.escaped = True
        job.add(process.pid)
        if muted:
            job.port.queue.remove((6, process.pid))
            self.unreported = True
            self.joined_unreported.add(process)
            self.lost |= process.pid in self.ended_unreported
        self.start_from(process, self.ours, escapes=True, pid=None)

    def fork(self, _name: str, index: int, reuse: bool) -> None:
        self.start(self.ours, index, escapes=False, reuse=reuse)

    def escape(self, _name: str, index: int, reuse: bool) -> None:
        self.start(self.ours, index, escapes=True, reuse=reuse)

    def stranger(self, _name: str, index: int, reuse: bool) -> None:
        self.start(self.strangers, index, escapes=False, reuse=reuse)

    def end(self, _name: str, index: int, foreign: bool) -> None:
        process = self.pick(self.strangers if foreign else self.ours, index)
        if process is not None:
            self.stop(process, foreign=foreign)

    def stop(self, process: Any, *, foreign: bool) -> None:
        key = process
        inside = self.inside(process)
        unseen = key not in self.listed and not foreign and not inside
        self.host.exit(process.pid)
        if inside and self.hushed:
            port = self.host.jobs[job_name(self.process.cgroup_path)].port
            assert port is not None
            port.queue.remove((7, process.pid))
            self.unreported = True
            self.hushed = False
            unseen = key in self.joined_unreported
            if key in self.parents:
                self.ended_unreported.add(process.pid)
        self.lost |= unseen and key in self.parents
        if self.lingers and not process.denied:
            self.host.lingering.append(process)
        self.free_pids()

    def free_pids(self) -> None:
        """The PIDs of those that have ended can be used again once no handle to them is open."""
        pinned = [*self.host.lingering, *self.host.handles.values()]
        for process in [p for p in self.host.processes.values() if p.exit_code is not None]:
            if process not in pinned:
                del self.host.processes[process.pid]
                self.freed(process).append(process.pid)
                self.dead.append(process)

    def freed(self, _process: FakeProcess) -> list[int]:
        """Where the PID of one that has ended waits to be used again."""
        return self.free

    def linger(self, _name: str, _index: int, on: bool) -> None:
        """Those that end from now on stay on the list for a while, or not any more."""
        self.lingers = on
        if not on:
            self.host.lingering.clear()
            self.free_pids()

    def fault(self, name: str, _index: int, _flag: bool) -> None:
        self.host.fail[name] = 0xC0000001 if name.startswith("Nt") else 31

    def blind(self, _name: str, _index: int, _flag: bool) -> None:
        """The next list of all processes cannot be taken."""
        self.blinded = True

    def tie(self, _name: str, _index: int, _flag: bool) -> None:
        self.host.same_tick = True

    def setback(self, _name: str, _index: int, small: bool) -> None:
        self.host.set_back(0.01 if small else 1)
        self.nudged |= small
        if small:
            self.host.pace_ms = 1

    def mute(self, _name: str, _index: int, _flag: bool) -> None:
        self.muted = True

    def hush(self, _name: str, _index: int, _flag: bool) -> None:
        self.hushed = True

    def veil(self, _name: str, _index: int, _flag: bool) -> None:
        self.veiled = True

    def look(self) -> ScopeState | None:
        self.host.meanwhile = self.before
        try:
            return self.jobs.scope_state(self.process.cgroup_path)
        except ProbeError:
            return None
        finally:
            self.host.meanwhile = lambda _: None
            self.host.fail.clear()


STEP = st.tuples(
    st.sampled_from([0, 0, 0, 1, 2, 5, 9]),
    st.sampled_from(
        [
            "fork",
            "fork",
            "escape",
            "end",
            "end",
            "end",
            "stranger",
            "fault",
            "tie",
            "veil",
            "mute",
            "hush",
            "swap",
            "swap",
            "intrude",
            "enlist",
            "setback",
            "twin",
            "twin",
            "linger",
        ]
    ),
    st.integers(0, 5),
    st.booleans(),
)


@settings(max_examples=400, deadline=None)
@given(steps=st.lists(STEP, min_size=5, max_size=30), kill=st.booleans(), settling=SETTLING)
def test_no_interleaving_releases_a_running_scope_or_touches_a_stranger(
    steps: list[tuple[int, str, int, bool]], kill: bool, settling: int
) -> None:
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._SETTLING", settling)
        race = Race(steps)
        for _ in range(6):
            state = race.look()
            if state is ScopeState.RELEASED and not race.lost:
                assert race.pick(race.ours, 0) is None
            if kill:
                with suppress(DriverError):
                    race.driver.kill(race.process)
            if not (race.nudged and race.reused):
                assert not any(race.inside(p) for p in race.untouchable())
                assert all(p.exit_code in (None, 0) for p in race.untouchable())
        breach = race.jobs._scopes[race.process.cgroup_path].breach
        if not race.escaped and not race.reused and not race.unreported:
            assert breach is None
            for process in list(race.ours):
                if process.exit_code is None:
                    race.host.exit(process.pid)
            assert race.driver.is_drained(race.process)
            race.driver.finalize(race.process)
            assert not race.host.open_handles()


FORGETFUL_STEP = st.tuples(
    st.sampled_from([0, 0, 0, 1, 2, 5, 9, 20]),
    st.sampled_from(
        [
            "fork",
            "fork",
            "escape",
            "escape",
            "end",
            "end",
            "end",
            "stranger",
            "fault",
            "blind",
            "blind",
            "linger",
            "enlist",
            "swap",
            "intrude",
            "twin",
        ]
    ),
    st.integers(0, 5),
    st.sampled_from([True, True, False]),
)


@settings(max_examples=400, deadline=None)
@given(
    steps=st.lists(FORGETFUL_STEP, min_size=5, max_size=30), kill=st.booleans(), settling=SETTLING
)
def test_no_interleaving_releases_a_running_scope_that_let_go_of_processes(
    steps: list[tuple[int, str, int, bool]], kill: bool, settling: int
) -> None:
    """Every look that fails lets go of all that have ended (see ``JobScope._shed``)."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._SPARE", -1)
        patched.setattr("ballastd.probes.windows_scope._SETTLING", settling)
        race = Race(steps)
        for _ in range(6):
            if race.look() is ScopeState.RELEASED and not race.lost:
                assert race.pick(race.ours, 0) is None
            if kill:
                with suppress(DriverError):
                    race.driver.kill(race.process)
            assert not any(race.inside(p) for p in race.untouchable())
            assert all(p.exit_code in (None, 0) for p in race.untouchable())


class FairRace(Race):
    """The same, but whatever escapes, and its parent, runs until it is found.

    PIDs are reused at any time, but none passes between the workload and the strangers, and the
    clock is read without delay.
    """

    def __init__(self, steps: list[tuple[int, str, int, bool]]) -> None:
        super().__init__(steps)
        self.frees: dict[bool, list[int]] = {False: [], True: []}

    def before(self, name: str) -> None:
        if name not in CLOCKS:
            super().before(name)

    def start(self, group: list[Any], index: int, *, escapes: bool, reuse: bool) -> None:
        self.free = self.frees[group is self.strangers]
        super().start(group, index, escapes=escapes, reuse=reuse)

    def end(self, _name: str, index: int, foreign: bool) -> None:
        outside = [p for p in self.ours if p.exit_code is None and not self.inside(p)]
        needed = [self.root, *outside, *(self.starters[p] for p in outside)]
        group = self.strangers if foreign else [p for p in self.ours if p not in needed]
        process = self.pick(group, index)
        if process is not None:
            self.stop(process, foreign=foreign)

    def freed(self, process: FakeProcess) -> list[int]:
        """Its own group's, however much later the last handle to it is closed."""
        return self.frees[process in self.strangers]


@settings(max_examples=300, deadline=None)
@example(
    steps=[
        (9, "stranger", 0, False),
        (0, "escape", 0, False),
        (9, "end", 0, True),
        (0, "fork", 1, False),
        (5, "fork", 0, True),
        (0, "end", 0, False),
    ],
    settling=0,
)
@given(
    steps=st.lists(
        st.tuples(
            st.sampled_from([0, 0, 0, 0, 1, 1, 2, 3, 5, 9]),
            st.sampled_from(["fork", "fork", "escape", "end", "end", "stranger", "fault"]),
            st.integers(0, 5),
            st.booleans(),
        ),
        min_size=5,
        max_size=40,
    ),
    settling=SETTLING,
)
def test_no_interleaving_breaches_a_scope_whose_processes_can_all_be_followed(
    steps: list[tuple[int, str, int, bool]], settling: int
) -> None:
    """After the last failure it takes three looks: one for the list of the look that failed, one
    that finds who is outside, and one that contains them once Windows has finished with them."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("ballastd.probes.windows_scope._SETTLING", settling)
        race = FairRace(steps)
        for _ in range(6):
            if race.look() is None:
                race.host.meanwhile = race.before
                with suppress(ProbeError):
                    race.jobs.read_scope_memory(race.process.cgroup_path)
                race.host.fail.clear()
        race.steps.clear()
        for _ in range(3):
            race.host.go_on(settling)
            assert race.look() is ScopeState.POPULATED
        assert race.jobs._scopes[race.process.cgroup_path].breach is None
        assert all(race.inside(p) for p in race.ours if p.exit_code is None)
        assert not any(race.inside(p) for p in race.strangers)
        race.driver.kill(race.process)
        assert race.driver.is_drained(race.process)
        assert all(p.exit_code in (None, 0) for p in race.strangers)


@pytest.mark.parametrize("step", ["GetProcessTimes", "IsProcessInJob", "NtQueryInformationProcess"])
@pytest.mark.parametrize("escapes", [False, True])
def test_failed_looks_leak_no_handles(
    host: FakeWindows, driver: WindowsProcessDriver, step: str, escapes: bool
) -> None:
    process = driver.launch("w1", SPEC)
    host.fork(process.pid, escapes=escapes)
    host.fail[step] = 31
    counts = []
    for _ in range(4):
        with suppress(DriverError):
            assert not driver.is_drained(process)
        counts.append(len(host.open_handles()))
    assert len(set(counts)) == 1
    host.fail.clear()
    host.exit(process.pid)
    assert not driver.is_drained(process)


def test_finalize_reaps_the_child_of_a_job_that_is_already_closed(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    held = driver.jobs._scopes.pop(process.cgroup_path)
    held.close()
    driver.finalize(process)
    assert not driver._children


def test_an_incomplete_process_list_is_an_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fail["NtQuerySystemInformation"] = 0xC0000022
    with pytest.raises(DriverError, match=r"NtQuerySystemInformation failed \(error 5\)"):
        driver.is_drained(process)


def test_the_process_list_grows_with_the_system(host: FakeWindows) -> None:
    host.list_growth = 3 * win32.PROCESS_LIST_BYTES
    child = host.spawn(parent=host.own.pid)
    assert win32.ProcessEntry(child.pid, host.own.pid, child.created) in host.api.processes()
    assert host.calls.count("NtQuerySystemInformation") == 2
    host.list_growth = win32.PROCESS_LIST_LIMIT
    with pytest.raises(Win32Error, match="error 122"):
        host.api.processes()


@pytest.mark.parametrize(("spare", "attempts"), [(1, 2), (0, 2), (-1, 1)])
def test_the_process_list_may_use_all_of_its_limit(
    host: FakeWindows, monkeypatch: pytest.MonkeyPatch, spare: int, attempts: int
) -> None:
    monkeypatch.setattr(win32, "PROCESS_LIST_BYTES", 6000)
    monkeypatch.setattr(win32, "PROCESS_LIST_LIMIT", 10_000)
    monkeypatch.setattr(host, "list_growth", 10_000 - spare - 3 * 256 - 80 * (1 + 2 + 3))
    if spare < 0:
        with pytest.raises(Win32Error, match="error 122"):
            host.api.processes()
    else:
        assert len(host.api.processes()) == 3
    assert host.calls.count("NtQuerySystemInformation") == attempts


@pytest.mark.parametrize("step", ["CreateIoCompletionPort", "SetInformationJobObject"])
def test_a_job_that_cannot_report_is_not_used(
    host: FakeWindows, driver: WindowsProcessDriver, step: str
) -> None:
    driver.jobs.guard()
    during(host, step, lambda: host.fail.update({step: 8}), nth=1 if step[0] == "C" else 2)
    with pytest.raises(LaunchRejected, match="error 8"):
        driver.launch("w1", SPEC)
    assert not host.processes
    assert not host.open_handles()
    assert not host.workload_jobs()


@pytest.mark.parametrize("name", ["run.bat", "C:\\x\\Run.CMD", "run.cmd. .", "run.bat "])
def test_batch_files_are_refused(
    host: FakeWindows, driver: WindowsProcessDriver, name: str
) -> None:
    assert is_batch_file(name)
    with pytest.raises(LaunchRejected, match="shell"):
        driver.launch("w1", LaunchSpec(argv=(name, "&calc")))
    assert not host.processes
    assert not host.workload_jobs()


def test_ordinary_programs_are_not_batch_files() -> None:
    assert not any(is_batch_file(n) for n in ("python.exe", "bat", "C:\\a.bat\\run.exe", "cmd"))


def test_docker_workloads_are_refused(driver: WindowsProcessDriver) -> None:
    with pytest.raises(LaunchRejected, match="Linux"):
        driver.launch("w1", LaunchSpec(argv=("image",), driver="docker"))


def test_failed_create_process_leaves_no_job(host: FakeWindows, jobs: WindowsJobProbe) -> None:
    def popen(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("no such program")

    with pytest.raises(LaunchRejected, match="no such program"):
        WindowsProcessDriver(jobs, popen=popen, packaged=unpackaged).launch("w1", SPEC)
    assert not host.workload_jobs()
    assert not host.open_handles()


def test_an_existing_job_is_never_taken_over(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    foreign = host.api.create_job(job_name("/ballast/w1"))
    with pytest.raises(LaunchRejected, match="already exists"):
        driver.launch("w1", SPEC)
    assert not host.processes
    assert host.open_handles() == [foreign]


@pytest.mark.parametrize(
    "step",
    ["AssignProcessToJobObject", "IsProcessInJob", "GetProcessTimes", "OpenThread", "OpenProcess"],
)
def test_a_launch_that_fails_half_way_leaves_nothing_running(
    host: FakeWindows, driver: WindowsProcessDriver, step: str
) -> None:
    driver.jobs.guard()
    host.fail[step] = 5
    with pytest.raises(DriverError) as info:
        driver.launch("w1", SPEC)
    assert not isinstance(info.value, LaunchRejected)
    assert all(p.exit_code is not None for p in host.processes.values())
    host.fail.clear()
    assert driver.reclaim_scope("w1")
    assert not host.workload_jobs()


def test_stop_asks_with_ctrl_break(host: FakeWindows, driver: WindowsProcessDriver) -> None:
    process = driver.launch("w1", SPEC)
    driver.request_stop(process)
    assert host.breaks == [process.pid]
    assert "TerminateJobObject" not in host.calls
    assert not driver.is_alive(process)
    assert driver.is_drained(process)
    status = driver.exit_status(process)
    assert status is not None
    assert status.returncode == 255
    driver.finalize(process)
    driver.finalize(process)
    assert not host.workload_jobs()
    assert not host.open_handles()


def test_kill_ends_the_whole_tree(host: FakeWindows, driver: WindowsProcessDriver) -> None:
    process = driver.launch("w1", SPEC)
    host.processes[process.pid].survives_break = True
    worker = host.spawn()
    host.jobs[job_name("/ballast/w1")].pids.append(worker.pid)
    driver.request_stop(process)
    assert driver.is_alive(process)
    driver.kill(process)
    assert worker.exit_code == 1
    assert driver.is_drained(process)


def test_orphaned_workers_are_terminated_without_signalling_a_dead_group(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.spawn()
    host.jobs[job_name("/ballast/w1")].pids.append(worker.pid)
    host.exit(process.pid)
    assert not driver.is_alive(process)
    assert not driver.is_drained(process)
    with pytest.raises(ProbeError, match="populated"):
        driver.jobs.remove("/ballast/w1")
    driver.request_stop(process)
    assert host.breaks == []
    assert worker.exit_code == 1


def test_stop_without_a_console_terminates(host: FakeWindows, driver: WindowsProcessDriver) -> None:
    host.console = False
    process = driver.launch("w1", SPEC)
    driver.request_stop(process)
    assert host.processes[process.pid].exit_code == 1


def test_foreign_scopes_are_refused(driver: WindowsProcessDriver) -> None:
    process = driver.launch("w1", SPEC)
    for change in ({"cgroup_path": "/other/w1"}, {"boot_id": WIN_BOOT.replace("1", "2")}):
        foreign = ProcessIdentity.model_validate({**process.model_dump(), **change})
        for act in (driver.request_stop, driver.kill):
            with pytest.raises(DriverError, match="foreign"):
                act(foreign)
    assert driver.is_alive(process)


def test_reclaim_scope(host: FakeWindows, driver: WindowsProcessDriver) -> None:
    assert driver.reclaim_scope("never-launched")
    process = driver.launch("w1", SPEC)
    assert not driver.reclaim_scope("w1")
    assert host.processes[process.pid].exit_code == 1
    assert driver.reclaim_scope("w1")
    assert not host.workload_jobs()


def test_nothing_survives_the_daemon_and_the_next_one_can_tell(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.close_all()
    assert host.processes[process.pid].exit_code == 1
    after = make_driver(host, WindowsJobProbe(host.api, boot_id=WIN_BOOT))
    assert not after.is_alive(process)
    assert after.is_drained(process)
    assert after.jobs.scope_state(process.cgroup_path) is ScopeState.REMOVED
    with pytest.raises(ScopeGone):
        after.jobs.read_workload_usage("w1", process.cgroup_path)
    after.kill(process)
    after.finalize(process)


def test_recycled_pids_are_not_the_workload(
    host: FakeWindows, driver: WindowsProcessDriver, jobs: WindowsJobProbe
) -> None:
    process = driver.launch("w1", SPEC)
    fake = host.processes[process.pid]
    assert jobs.is_alive(process)
    fake.created += 1
    assert not jobs.is_alive(process)
    fake.denied = True
    assert not jobs.is_alive(process)
    host.fail["OpenProcess"] = 1450
    with pytest.raises(ProbeError, match="1450"):
        jobs.is_alive(process)


def test_usage_and_groups(
    host: FakeWindows, driver: WindowsProcessDriver, jobs: WindowsJobProbe
) -> None:
    process = driver.launch("w1", SPEC)
    main = host.processes[process.pid]
    main.working_set, main.private = 10 * GIB, 3 * GIB
    job = host.jobs[job_name("/ballast/w1")]
    for _ in range(40):
        job.pids.append(host.spawn(working_set=GIB, private=GIB // 2).pid)
    usage = jobs.read_workload_usage("w1", process.cgroup_path)
    assert usage.usage == {"host": 3 * GIB + 20 * GIB + 7 * GIB}
    assert usage.populated
    outsider, system = host.spawn(), host.spawn(denied=True)
    assert jobs.group_of_pid(process.pid) == "/ballast/w1"
    assert jobs.group_of_pid(outsider.pid) == UNMANAGED_GROUP
    assert jobs.group_of_pid(system.pid) == UNMANAGED_GROUP
    assert jobs.group_of_pid(999_999) is None
    host.exit(outsider.pid)
    assert jobs.group_of_pid(outsider.pid) is None


def test_unreadable_usage_is_never_zero(
    host: FakeWindows, driver: WindowsProcessDriver, jobs: WindowsJobProbe
) -> None:
    process = driver.launch("w1", SPEC)
    host.fail["K32GetProcessMemoryInfo"] = 5
    with pytest.raises(ProbeError):
        jobs.read_workload_usage("w1", process.cgroup_path)
    host.fail = {"QueryInformationJobObject": 5}
    with pytest.raises(ProbeError):
        jobs.scope_state(process.cgroup_path)
    assert isinstance(Win32Error("x", 5), OSError)


def test_reservation_targets_are_processes(host: FakeWindows, jobs: WindowsJobProbe) -> None:
    attributor = HostAttributor(jobs)
    job = host.spawn(working_set=5 * GIB, private=4 * GIB)
    target = attributor.resolve_pid(job.pid)
    assert attributor.group_of(target) == UNMANAGED_GROUP
    assert jobs.read_process_usage(job.pid, job.created) == 4 * GIB
    with pytest.raises(ScopeGone):
        jobs.read_process_usage(job.pid, job.created + 1)
    with pytest.raises(ReservationInvalid, match="no cgroups"):
        attributor.resolve_cgroup("/some/cgroup")
    host.private_supported = False
    with pytest.raises(ReservationInvalid, match="private working sets"):
        attributor.resolve_pid(job.pid)


def config(tmp_path: Path, argv: list[str], **daemon: Any) -> DaemonConfig:
    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {"driver": "process", "sweep_interval_s": 0.2, **daemon},
            "topology": {
                "pools": [
                    {
                        "id": "ram",
                        "kind": "ram",
                        "capacity_bytes": "64GiB",
                        "floor_bytes": "1GiB",
                    },
                    {
                        "id": "vram",
                        "kind": "vram",
                        "capacity_bytes": 17095983104,
                        "floor_bytes": "1GiB",
                        "device": "amd:0",
                    },
                ],
                "domains": [
                    {"id": "host", "kind": "host", "pool": "ram"},
                    {"id": "gpu0", "kind": "device", "pool": "vram", "device": "amd:0"},
                ],
            },
            "workloads": [
                {
                    "name": "model",
                    "charges": {"host": "8GiB", "gpu0": "10GiB"},
                    "launch": {"argv": argv},
                    "stop_grace_s": 2.0,
                    "startup_timeout_s": 10.0,
                }
            ],
        }
    )


def test_daemon_admits_measures_and_releases_a_workload(
    host: FakeWindows,
    jobs: WindowsJobProbe,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The components ``serve`` builds on Windows, from admission to verified release."""
    luid = "luid_0x00000001_0x390747F7_phys_0"
    counters: dict[str, list[tuple[str, int, int]]] = {
        ADAPTER_DEDICATED: [(luid, 0, 2 * GIB)],
        PROCESS_LOCAL: [(f"pid_4_{luid}", 0, GIB)],
    }
    pdh = FakePdh(counters)
    gpus = WindowsGpuProbe(
        registry=lambda: registry(
            {"0000": driver_entry("AMD Radeon RX 9070 XT", "VEN_1002", 17095983104)}
        ),
        counters=PdhCounters(lambda _: pdh.library()),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt())
    monkeypatch.setattr(runtime_module, "WindowsJobProbe", lambda: jobs)
    monkeypatch.setattr(runtime_module, "WindowsGpuProbe", lambda: gpus)
    monkeypatch.setattr(runtime_module, "WindowsMemoryProbe", lambda: WindowsMemoryProbe(host.api))
    monkeypatch.setattr(runtime_module, "WindowsProcessDriver", lambda _jobs, parent: driver)
    settings = ServerSettings(config=config(tmp_path, ["server.exe"]), driver="process")

    async def scenario() -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        runtime = DaemonRuntime(settings, build_components)
        await runtime.start()
        try:
            orchestrator = runtime.orchestrator
            vram = orchestrator.ledger.headroom()["vram"]
            assert vram.observed_available == 17095983104 - 2 * GIB
            lease = await orchestrator.acquire("model", "tester")
            wid = lease.workload_id
            (process,) = host.processes.values()
            process.working_set = process.private = 3 * GIB
            counters[PROCESS_LOCAL].append((f"pid_{process.pid}_{luid}", 0, 9 * GIB))
            counters[ADAPTER_DEDICATED][0] = (luid, 0, 11 * GIB)
            await orchestrator.sweep()
            assert orchestrator.ledger.entry(wid).usage == {"host": 3 * GIB, "gpu0": 9 * GIB}
            vram = orchestrator.ledger.headroom()["vram"]
            assert (vram.observed_available, vram.debt) == (17095983104 - 11 * GIB, GIB)
            counters[PROCESS_LOCAL].pop()
            counters[ADAPTER_DEDICATED][0] = (luid, 0, 2 * GIB)
            await orchestrator.release(lease.lease.lease_id, owner="tester")
            record = orchestrator.store.get_workload(wid)
            assert record is not None
            assert record.state is WorkloadState.STOPPED
            assert process.exit_code is not None
            assert not host.workload_jobs()
        finally:
            await runtime.stop()
            monkeypatch.undo()

    asyncio.run(scenario())


def test_one_process_is_reserved_for_in_ram_and_vram(
    host: FakeWindows,
    jobs: WindowsJobProbe,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each reservation owes less by what the process holds in its own pool."""
    luid = "luid_0x00000001_0x390747F7_phys_0"
    counters: dict[str, list[tuple[str, int, int]]] = {
        ADAPTER_DEDICATED: [(luid, 0, 2 * GIB)],
        PROCESS_LOCAL: [(f"pid_4_{luid}", 0, GIB)],
    }
    pdh = FakePdh(counters)
    gpus = WindowsGpuProbe(
        registry=lambda: registry(
            {"0000": driver_entry("AMD Radeon RX 9070 XT", "VEN_1002", 17095983104)}
        ),
        counters=PdhCounters(lambda _: pdh.library()),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt())
    monkeypatch.setattr(runtime_module, "WindowsJobProbe", lambda: jobs)
    monkeypatch.setattr(runtime_module, "WindowsGpuProbe", lambda: gpus)
    monkeypatch.setattr(runtime_module, "WindowsMemoryProbe", lambda: WindowsMemoryProbe(host.api))
    monkeypatch.setattr(runtime_module, "WindowsProcessDriver", lambda _jobs, parent: driver)
    settings = ServerSettings(config=config(tmp_path, ["server.exe"]), driver="process")

    async def scenario() -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        runtime = DaemonRuntime(settings, build_components)
        await runtime.start()
        try:
            orchestrator = runtime.orchestrator
            job = host.spawn(working_set=5 * GIB, private=3 * GIB)
            counters[PROCESS_LOCAL].append((f"pid_{job.pid}_{luid}", 0, 6 * GIB))
            counters[ADAPTER_DEDICATED][0] = (luid, 0, 8 * GIB)
            ids = {}
            for pool, gib in (("ram", 4), ("vram", 6)):
                made = await orchestrator.reserve(
                    gib * GIB, "me", ttl_s=60.0, pool_id=pool, pid=job.pid
                )
                ids[pool] = made.reservation.reservation_id
            await orchestrator.sweep()
            assert orchestrator.ledger.reservation(ids["ram"]).usage == 3 * GIB
            assert orchestrator.ledger.reservation(ids["vram"]).usage == 6 * GIB
            with pytest.raises(ReservationInvalid, match="counted twice"):
                await orchestrator.reserve(GIB, "you", ttl_s=60.0, pool_id="vram", pid=job.pid)
        finally:
            await runtime.stop()
            monkeypatch.undo()

    asyncio.run(scenario())


windows_only = pytest.mark.skipif(not ON_WINDOWS, reason="needs Windows")
contained = pytest.mark.skipif(
    hostos.is_packaged_windows_python(),
    reason="the Microsoft Store's Python starts children outside Job Objects; "
    "use a Python from python.org or uv",
)
store_python_only = pytest.mark.skipif(
    not (ON_WINDOWS and hostos.is_packaged_windows_python()),
    reason="needs the Microsoft Store's Python",
)

_TREE = """
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
block = bytearray(64 * 2**20)
pathlib.Path(sys.argv[1]).write_text(f"{child.pid}\\n")
time.sleep(120)
"""

_STARTS = """
import pathlib, subprocess, sys
refused = 0
for _ in range(20):
    try:
        subprocess.run([sys.argv[2], "-c", "import time; time.sleep(0.05)"], check=True)
    except OSError:
        refused += 1
pathlib.Path(sys.argv[1]).write_text(f"{refused}\\n")
"""

_CRASH = """
import os, subprocess, sys
from ballastd.drivers.windows_process import WindowsProcessDriver
from ballastd.probes.windows_jobs import WindowsJobProbe
from ballastd.workload import LaunchSpec

def crash(argv, **kwargs):
    print(subprocess.Popen(argv, **kwargs).pid, flush=True)
    os._exit(3)

driver = WindowsProcessDriver(WindowsJobProbe(), parent=sys.argv[1], popen=crash)
driver.launch("w1", LaunchSpec(argv=(sys.executable, "-c", "import time; time.sleep(120)")))
"""


def _until(
    condition: Callable[[], bool],
    detail: Callable[[], object] = lambda: "",
    timeout_s: float = 20.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, f"timed out: {detail()}"
        time.sleep(0.05)


def _gone(api: Kernel32, pid: int) -> bool:
    with api.process(pid) as process:
        return process is None or not api.running(process)


@pytest.fixture
def real() -> Iterator[WindowsProcessDriver]:
    """A driver with job names of its own, which leaves no job behind if a test fails."""
    driver = WindowsProcessDriver(WindowsJobProbe(), parent=f"/ballast-{uuid.uuid4().hex}")
    yield driver
    for scope in list(driver._children):
        driver.jobs.terminate(scope)
        _until(partial(_released, driver, scope))
        driver._discard(scope)


def _released(driver: WindowsProcessDriver, scope: str) -> bool:
    return driver.jobs.scope_state(scope).released


def _tree(driver: WindowsProcessDriver, tmp_path: Path) -> tuple[ProcessIdentity, tuple[int, ...]]:
    """A workload and its child, once both are in the job."""
    note = tmp_path / "child.pid"
    argv = (sys.executable, "-c", _TREE, str(note))
    process = driver.launch("w1", LaunchSpec(argv=argv))
    job = driver.jobs._scopes[process.cgroup_path].job

    def inside() -> bool:
        assert driver.jobs.is_populated(process.cgroup_path)
        text = note.read_text() if note.exists() else ""
        return text.endswith("\n") and int(text) in driver.jobs.api.job_pids(job)

    def found() -> object:
        text = note.read_text() if note.exists() else None
        listed = driver.jobs.api.processes()
        return {"child": text, "job": driver.jobs.api.job_pids(job), "processes": listed}

    _until(inside, found)
    return process, driver.jobs.api.job_pids(job)


@windows_only
@contained
def test_real_programs_of_the_store_start_while_they_are_looked_at(tmp_path: Path) -> None:
    """Windows creates those outside the job. If they were put into it at once, some would fail."""
    apps = Path(os.environ["LOCALAPPDATA"], "Microsoft", "WindowsApps")
    found = sorted(apps.glob("PythonSoftwareFoundation.Python.3*/python.exe"))
    if not found:
        pytest.skip("needs the Microsoft Store's Python next to this one")
    note = tmp_path / "refused"
    driver = WindowsProcessDriver(WindowsJobProbe(), parent=f"/ballast-{uuid.uuid4().hex}")
    argv = (sys.executable, "-c", _STARTS, str(note), str(found[-1]))
    process = driver.launch("w1", LaunchSpec(argv=argv))
    deadline = time.monotonic() + 60
    while not (note.exists() and note.read_text().endswith("\n")):
        assert time.monotonic() < deadline
        assert not driver.is_drained(process) or note.exists()
    assert note.read_text() == "0\n"
    breached(driver, process)


@windows_only
@contained
def test_real_job_contains_measures_and_ends_the_tree(
    real: WindowsProcessDriver, tmp_path: Path
) -> None:
    process, pids = _tree(real, tmp_path)
    scope = process.cgroup_path
    assert process.pid in pids
    assert len(pids) >= 2
    assert not real.is_drained(process)
    assert set(pids) <= set(real.jobs._scopes[scope].members)
    assert real.jobs._scopes[scope].breach is None
    assert {real.jobs.group_of_pid(pid) for pid in pids} == {scope}
    assert real.jobs.group_of_pid(os.getpid()) == UNMANAGED_GROUP
    _until(lambda: real.jobs.read_workload_usage("w1", scope).usage["host"] >= 64 * 2**20)
    real.kill(process)
    _until(lambda: real.is_drained(process) and not real.is_alive(process))
    assert all(_gone(real.jobs.api, pid) for pid in pids)
    real.finalize(process)
    assert real.jobs.scope_state(scope) is ScopeState.REMOVED


@windows_only
def test_real_process_list_agrees_with_the_handles() -> None:
    api = Kernel32()
    listed = {entry.pid: entry for entry in api.processes()}
    entry = listed[os.getpid()]
    assert entry.created == api.created_at(api.current_process())
    assert entry.parent == api.parent_of(api.current_process()) == os.getppid()


@windows_only
@contained
def test_real_short_lived_children_in_the_job_are_no_breach(real: WindowsProcessDriver) -> None:
    script = (
        "import subprocess, sys\nfor _ in range(20): subprocess.run([sys.executable, '-c', ''])"
    )
    process = real.launch("w1", LaunchSpec(argv=(sys.executable, "-c", script)))
    _until(lambda: real.is_drained(process), timeout_s=60)
    assert real.jobs._scopes[process.cgroup_path].breach is None
    real.finalize(process)


@windows_only
@contained
def test_real_tree_dies_with_the_last_job_handle(
    real: WindowsProcessDriver, tmp_path: Path
) -> None:
    process, pids = _tree(real, tmp_path)
    held = real.jobs._scopes.pop(process.cgroup_path)
    held.close()
    _until(lambda: all(_gone(real.jobs.api, pid) for pid in pids), lambda: pids)
    real.finalize(process)
    assert not real._children


@store_python_only
def test_real_store_python_refuses_the_process_driver(
    real: WindowsProcessDriver, tmp_path: Path
) -> None:
    cfg = config(tmp_path, [sys.executable])
    assert windows_problem(cfg, "process") == hostos.PACKAGED_PYTHON_PROBLEM
    assert windows_problem(cfg, "fake") is None
    checks = {c.name: c.status for c in run_doctor(config=cfg).checks}
    assert checks["python"] is checks["platform_config"] is CheckStatus.FAIL
    with pytest.raises(LaunchRejected, match="Microsoft Store"):
        real.launch("w1", LaunchSpec(argv=(sys.executable, "-c", "pass")))
    assert not real._children


@windows_only
@contained
def test_real_crash_right_after_process_creation_leaves_nothing() -> None:
    argv = [sys.executable, "-c", _CRASH, f"/ballast-{uuid.uuid4().hex}"]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 3, done.stderr
    _until(partial(_gone, Kernel32(), int(done.stdout)))


@windows_only
@pytest.mark.parametrize("argv", [["--version"], ["init", "--detect"], ["doctor", "--json"]])
def test_real_client_commands(argv: list[str]) -> None:
    refused = argv[0] == "doctor" and hostos.is_packaged_windows_python()
    result = CliRunner().invoke(cli.main, argv)
    assert result.exit_code == (cli.EXIT_FAILED if refused else 0), result.output


@windows_only
def test_real_state_directory_has_one_owner(tmp_path: Path) -> None:
    with StateDirLock.acquire(tmp_path):
        with pytest.raises(StateStoreLocked):
            StateDirLock.acquire(tmp_path)
        StateStore.create(tmp_path / "ballastd.db").close()
        with StateStore.open(tmp_path / "ballastd.db") as store:
            store.validate()
    StateDirLock.acquire(tmp_path).release()


@windows_only
def test_real_memory_and_boot_id() -> None:
    info = WindowsMemoryProbe().read_meminfo()
    assert 0 < info.mem_available <= info.mem_total
    assert read_boot_id() == read_boot_id()


@windows_only
@contained
def test_real_daemon_serves_and_takes_its_workloads_along(tmp_path: Path) -> None:
    path = tmp_path / "ballastd.toml"
    argv = [sys.executable, "-c", "import time; time.sleep(120)"]
    path.write_text(
        'state_dir = "state"\n[topology]\n'
        '[[topology.pools]]\nid = "ram"\nkind = "unified"\n'
        'capacity_bytes = "4GiB"\nfloor_bytes = 0\n'
        '[[topology.domains]]\nid = "host"\nkind = "host"\npool = "ram"\n'
        '[[workloads]]\nname = "sleeper"\ncharges = { host = "1MiB" }\n'
        f"[workloads.launch]\nargv = {json.dumps(argv)}\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "ballastd", "serve", "--config", str(path), "--port", "0"]
    daemon = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    watchdog = threading.Timer(60, daemon.kill)
    watchdog.start()
    try:
        assert daemon.stderr is not None
        found = None
        seen = []
        for line in daemon.stderr:
            seen.append(line)
            if found := re.search(r"listening on (http://\S+?),? ", line):
                break
        assert found is not None, "".join(seen)
        client = BallastClient(found[1], timeout=30)
        client.call("POST", "/leases", {"workload": "sleeper", "owner": "test"})
        (lease,) = client.call("GET", "/status")["leases"]
        pid = lease["pid"]
    finally:
        daemon.kill()
        daemon.wait(timeout=30)
        watchdog.cancel()
        if daemon.stderr is not None:
            daemon.stderr.close()
    _until(partial(_gone, Kernel32(), pid))
