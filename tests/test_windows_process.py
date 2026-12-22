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
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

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
from ballastd.store import StateStore
from ballastd.store.lock import StateDirLock
from ballastd.win32 import Kernel32, PhysicalMemory, ProcessMemory, Win32Error
from ballastd.workload import LaunchSpec
from tests import conftest
from tests.windows_fakes import (
    GIB,
    WIN_BOOT,
    FakeMsvcrt,
    FakePdh,
    FakePopen,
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
        win32.ProcessEntry32: 568,
    }
    assert {s: ctypes.sizeof(s) for s in sizes} == sizes
    assert win32.JobAccounting.ActiveProcesses.offset == 40
    assert win32.ProcessEntry32.th32ParentProcessID.offset == 32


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
            SimpleNamespace(path=Path(name), add_marker=lambda mark, to=to: to.append(mark.name))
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
    assert len(host.open_handles()) == 2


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


def test_a_child_older_than_the_member_with_its_parents_pid_is_not_ours(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    foreign = host.spawn(parent=process.pid)
    foreign.created = host.processes[process.pid].created - 1
    driver.kill(process)
    assert foreign.exit_code is None
    assert driver.is_drained(process)


def breached(driver: WindowsProcessDriver, process: ProcessIdentity) -> None:
    """However often one asks, the scope is neither drained nor removable."""
    workload = process.cgroup_path.rpartition("/")[2]
    for _ in range(2):
        assert not driver.is_drained(process)
        assert driver.jobs.scope_state(process.cgroup_path) is ScopeState.POPULATED
        with pytest.raises(DriverError, match="escaped the job object"):
            driver.kill(process)
        with pytest.raises(DriverError, match="escaped the job object"):
            driver.finalize(process)
        with pytest.raises(DriverError, match="escaped the job object"):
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


def test_an_endless_chain_of_escapes_is_not_a_release(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    host.exit(process.pid)
    chain = [process.pid]
    parents = host.api.process_parents

    def racing() -> dict[int, int]:
        chain.append(host.fork(chain[-1], escapes=True).pid)
        seen = parents()
        host.exit(chain[-1])
        return seen

    monkeypatch.setattr(host.api, "process_parents", racing)
    with pytest.raises(DriverError, match="keeps starting processes"):
        driver.is_drained(process)


def after_the_process_list(
    host: FakeWindows,
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[], object],
    after: Callable[[], object],
) -> None:
    """Let something happen right before and right after the next process list is taken."""
    parents = host.api.process_parents

    def racing() -> dict[int, int]:
        monkeypatch.setattr(host.api, "process_parents", parents)
        before()
        seen = parents()
        after()
        return seen

    monkeypatch.setattr(host.api, "process_parents", racing)


@pytest.mark.parametrize("assignable", [False, True])
def test_a_stray_that_ends_before_it_is_opened_is_a_breach(
    host: FakeWindows,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    assignable: bool,
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    grandchild = host.fork(child.pid, escapes=True, unassignable=not assignable)
    host.exit(process.pid)
    after_the_process_list(host, monkeypatch, lambda: None, lambda: host.vanish(child.pid))
    assert not driver.is_drained(process)
    breached(driver, process)
    assert grandchild.exit_code == (1 if assignable else None)


def test_a_vanished_stray_is_a_breach_even_if_nothing_else_is_seen(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    child = host.fork(process.pid, escapes=True)
    between = host.fork(child.pid, escapes=True)
    unseen = host.fork(between.pid, escapes=True)
    host.vanish(between.pid)
    host.exit(process.pid)
    after_the_process_list(host, monkeypatch, lambda: None, lambda: host.vanish(child.pid))
    breached(driver, process)
    assert unseen.exit_code is None


def test_short_lived_children_in_the_job_are_no_breach(
    host: FakeWindows,
    driver: WindowsProcessDriver,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    process = driver.launch("w1", SPEC)
    children: list[Any] = []

    def end_two() -> None:
        for child in children[:2]:
            host.vanish(child.pid)

    after_the_process_list(
        host,
        monkeypatch,
        lambda: children.extend(host.fork(process.pid) for _ in range(3)),
        end_two,
    )
    assert not driver.is_drained(process)
    driver.kill(process)
    assert driver.is_drained(process)
    driver.finalize(process)
    assert not host.open_handles()
    assert not caplog.records


def test_a_vanished_stray_is_not_mistaken_for_a_child_in_the_job(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    stray = host.fork(process.pid, escapes=True)
    after_the_process_list(
        host,
        monkeypatch,
        lambda: host.fork(process.pid),
        lambda: host.vanish(stray.pid),
    )
    assert not driver.is_drained(process)
    breached(driver, process)


def test_an_escaped_child_of_a_process_that_just_left_the_job_is_found(
    host: FakeWindows, driver: WindowsProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("w1", SPEC)
    worker = host.fork(process.pid)
    child = host.fork(worker.pid, escapes=True)
    listed = host.api.job_pids

    def racing(job: int) -> tuple[int, ...]:
        monkeypatch.setattr(host.api, "job_pids", listed)
        pids = listed(job)
        host.vanish(worker.pid)
        return pids

    monkeypatch.setattr(host.api, "job_pids", racing)
    assert not driver.is_drained(process)
    assert child.pid in host.jobs[job_name(process.cgroup_path)].pids


@pytest.mark.parametrize("step", ["GetProcessTimes", "IsProcessInJob"])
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
    for handle in (held.job, *held.members.values()):
        host.api.close(handle)
    driver.finalize(process)
    assert not driver._children


def test_an_incomplete_process_list_is_an_error(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    process = driver.launch("w1", SPEC)
    host.fail["Process32NextW"] = 8
    with pytest.raises(DriverError):
        driver.is_drained(process)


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
        parents = driver.jobs.api.process_parents()
        return {"child": text, "job": driver.jobs.api.job_pids(job), "parents": parents}

    _until(inside, found)
    return process, driver.jobs.api.job_pids(job)


@windows_only
@contained
def test_real_job_contains_measures_and_ends_the_tree(
    real: WindowsProcessDriver, tmp_path: Path
) -> None:
    process, pids = _tree(real, tmp_path)
    scope = process.cgroup_path
    assert process.pid in pids
    assert len(pids) >= 2
    job = real.jobs._scopes[scope].job
    assert real.jobs.api.job_total(job) >= len(pids)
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
@contained
def test_real_tree_dies_with_the_last_job_handle(
    real: WindowsProcessDriver, tmp_path: Path
) -> None:
    process, pids = _tree(real, tmp_path)
    held = real.jobs._scopes.pop(process.cgroup_path)
    for handle in (held.job, *held.members.values()):
        real.jobs.api.close(handle)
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
