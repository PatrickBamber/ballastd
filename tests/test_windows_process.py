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
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ballastd import win32
from ballastd.api import runtime as runtime_module
from ballastd.api.runtime import DaemonRuntime, ServerSettings, build_components
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig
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


def make_driver(host: FakeWindows, jobs: WindowsJobProbe) -> WindowsProcessDriver:
    environ = {"SystemRoot": "C:\\Windows", "PATH": "C:\\bin", "BALLASTD_MUTATE_TOKEN": "secret"}
    popen: Any = partial(FakePopen, host)
    return WindowsProcessDriver(jobs, popen=popen, environ=environ, timeout=0.1)


def test_structure_sizes_match_the_64_bit_sdk() -> None:
    sizes = {
        win32.MemoryStatusEx: 64,
        win32.ProcessMemoryCountersEx: 80,
        win32.ProcessMemoryCountersEx2: 96,
        win32.JobAccounting: 48,
        win32.ExtendedLimitInformation: 144,
        win32.ThreadEntry32: 28,
    }
    assert {s: ctypes.sizeof(s) for s in sizes} == sizes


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
    first = read_boot_id(host.api, counter=lambda: 41)
    assert first == read_boot_id(host.api, counter=lambda: 41)
    assert first != read_boot_id(host.api, counter=lambda: 42)
    by_time = read_boot_id(host.api, counter=lambda: None, now=lambda: 1_000_000.0)
    assert by_time == read_boot_id(host.api, counter=lambda: None, now=lambda: 1_000_010.0)
    assert by_time != read_boot_id(host.api, counter=lambda: None, now=lambda: 1_001_000.0)
    host.fail["GetTickCount64"] = 1
    assert WindowsJobProbe(host.api, boot_id=WIN_BOOT).boot_id == WIN_BOOT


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
    assert len(host.handles) == 1


def test_popen_gets_argv_and_a_minimal_environment(
    host: FakeWindows, jobs: WindowsJobProbe
) -> None:
    seen: list[FakePopen] = []

    def popen(argv: list[str], **kwargs: Any) -> Any:
        seen.append(FakePopen(host, argv, **kwargs))
        return seen[-1]

    WindowsProcessDriver(
        jobs, popen=popen, environ={"systemroot": "C:\\Windows", "PATH": "x", "HF_TOKEN": "t"}
    ).launch("w1", SPEC)
    assert seen[0].argv == ["server.exe", "--port", "8080"]
    assert seen[0].kwargs["env"] == {"SYSTEMROOT": "C:\\Windows", "Path": "C:\\tools"}
    assert seen[0].kwargs["creationflags"] == 0x204
    assert "shell" not in seen[0].kwargs


def test_environment_names_ignore_case() -> None:
    merged = launch_environment({"Path": "a", "Temp": "t", "SECRET": "s"}, {"path": "b", "X": "1"})
    assert merged == {"TEMP": "t", "path": "b", "X": "1"}


@pytest.mark.parametrize("name", ["run.bat", "C:\\x\\Run.CMD", "run.cmd. .", "run.bat "])
def test_batch_files_are_refused(
    host: FakeWindows, driver: WindowsProcessDriver, name: str
) -> None:
    assert is_batch_file(name)
    with pytest.raises(LaunchRejected, match="shell"):
        driver.launch("w1", LaunchSpec(argv=(name, "&calc")))
    assert not host.processes
    assert not host.jobs


def test_ordinary_programs_are_not_batch_files() -> None:
    assert not any(is_batch_file(n) for n in ("python.exe", "bat", "C:\\a.bat\\run.exe", "cmd"))


def test_docker_workloads_are_refused(driver: WindowsProcessDriver) -> None:
    with pytest.raises(LaunchRejected, match="Linux"):
        driver.launch("w1", LaunchSpec(argv=("image",), driver="docker"))


def test_failed_create_process_leaves_no_job(host: FakeWindows, jobs: WindowsJobProbe) -> None:
    def popen(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("no such program")

    with pytest.raises(LaunchRejected, match="no such program"):
        WindowsProcessDriver(jobs, popen=popen).launch("w1", SPEC)
    assert not host.jobs
    assert not host.handles


def test_an_existing_job_is_never_taken_over(
    host: FakeWindows, driver: WindowsProcessDriver
) -> None:
    foreign = host.api.create_job(job_name("/ballast/w1"))
    with pytest.raises(LaunchRejected, match="already exists"):
        driver.launch("w1", SPEC)
    assert not host.processes
    assert list(host.handles) == [foreign]


@pytest.mark.parametrize(
    "step",
    ["AssignProcessToJobObject", "IsProcessInJob", "GetProcessTimes", "OpenThread", "OpenProcess"],
)
def test_a_launch_that_fails_half_way_leaves_nothing_running(
    host: FakeWindows, driver: WindowsProcessDriver, step: str
) -> None:
    host.fail[step] = 5
    with pytest.raises(DriverError) as info:
        driver.launch("w1", SPEC)
    assert not isinstance(info.value, LaunchRejected)
    assert all(p.exit_code is not None for p in host.processes.values())
    host.fail.clear()
    assert driver.reclaim_scope("w1")
    assert not host.jobs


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
    assert not host.jobs
    assert not host.handles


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
    assert not host.jobs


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
            assert not host.jobs
        finally:
            await runtime.stop()
            monkeypatch.undo()

    asyncio.run(scenario())


windows_only = pytest.mark.skipif(not ON_WINDOWS, reason="needs Windows")

_TREE = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
block = bytearray(64 * 2**20)
print(child.pid, flush=True)
time.sleep(120)
"""


def _until(condition: Callable[[], bool], timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


@pytest.fixture
def real() -> Iterator[WindowsProcessDriver]:
    driver = WindowsProcessDriver(WindowsJobProbe())
    yield driver
    for scope in list(driver.jobs._jobs):
        driver.jobs.terminate(scope)


def _tree(driver: WindowsProcessDriver) -> tuple[ProcessIdentity, tuple[int, ...]]:
    process = driver.launch("w1", LaunchSpec(argv=(sys.executable, "-c", _TREE)))
    job = driver.jobs._jobs[process.cgroup_path]
    _until(lambda: driver.jobs.api.job_active(job) >= 2)
    return process, driver.jobs.api.job_pids(job)


@windows_only
def test_real_job_contains_measures_and_ends_the_tree(real: WindowsProcessDriver) -> None:
    process, pids = _tree(real)
    assert process.pid in pids
    assert {real.jobs.group_of_pid(pid) for pid in pids} == {process.cgroup_path}
    assert real.jobs.group_of_pid(os.getpid()) == UNMANAGED_GROUP
    _until(lambda: real.jobs.read_scope_memory(process.cgroup_path).working_set >= 64 * 2**20)
    real.kill(process)
    _until(lambda: real.is_drained(process) and not real.is_alive(process))
    assert all(real.jobs.group_of_pid(pid) is None for pid in pids)
    real.finalize(process)
    assert real.jobs.scope_state(process.cgroup_path) is ScopeState.REMOVED


@windows_only
def test_real_tree_dies_with_the_last_job_handle(real: WindowsProcessDriver) -> None:
    process, pids = _tree(real)
    real.jobs.api.close(real.jobs._jobs.pop(process.cgroup_path))
    _until(lambda: all(real.jobs.group_of_pid(pid) is None for pid in pids))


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
    daemon = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)  # noqa: S603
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
    api = Kernel32()

    def gone() -> bool:
        with api.process(pid) as process:
            return process is None or not api.running(process)

    _until(gone)
