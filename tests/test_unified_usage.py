"""Unified-memory accounting: cgroup working set + NVML, and attributed reservations.

:class:`SparkHost` is a fake DGX Spark made of files and ``nvidia-smi`` output,
so the *real* probes, sweep source, ledger and engine run on top of it. Its
memory behaves as measured on a GB10: ``cudaMalloc`` lowers ``MemAvailable`` and
shows up in NVML per process, but ``memory.current`` of the scope does not move.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Callable, Coroutine, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.drivers.fake import FakeDriver
from ballastd.errors import (
    LedgerError,
    ProbeError,
    ReservationConflict,
    ReservationInvalid,
    ReservationOwnerMismatch,
    ScopeGone,
)
from ballastd.hostsetup import calibrate
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger, PoolHeadroom, ProbeSweep
from ballastd.orchestrator import InsufficientMemory, Orchestrator, ProbeSweepSource, recover
from ballastd.orchestrator.attribution import (
    AttributedHold,
    Claim,
    HostAttributor,
    conflict,
    measurable,
)
from ballastd.probes import CgroupV2Probe, LinuxUMAProbe, NvmlProbe, SharedGpuUsage, cgroup_v2
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import GpuMemory, GpuProcessMemory, GpuVendor, ScopeMemory
from ballastd.probes.usage import SharedGpuProcess, SharedGpuReading
from ballastd.reservation import AttributionTarget, CgroupTarget, PidTarget
from ballastd.store import StateStore
from ballastd.topology import Topology
from tests.test_orchestrator_harness import BOOT, FAST, SPLIT, ManualClock, make_store, spec

MIB = 2**20
GIB = 2**30
TOTAL = 121 * GIB
OTHER = 5 * GIB
SPARK = Topology.unified(capacity_bytes=TOTAL, floor_bytes=8 * GIB, gpu_domains=("gpu0",))
DOCKER = "/system.slice/docker-0123.scope"
GB10 = GpuMemory(vendor=GpuVendor.NVIDIA, index=0, vram_total=0, vram_used=0, shared_memory=True)
JOB = "/user.slice/user-1000.slice/user@1000.service/app.slice/ballast-reserve-1.scope"


def rollup(pss_anon: int) -> str:
    """``/proc/<pid>/smaps_rollup`` as the kernel prints it (the fields that matter)."""
    return (
        "aaaa0000-ffff0000 ---p 00000000 00:00 0                          [rollup]\n"
        f"Rss:            {pss_anon // 1024} kB\n"
        f"Pss_Anon:       {pss_anon // 1024} kB\n"
        "Pss_File:              0 kB\n"
    )


@dataclass
class Scope:
    anon: int = 0
    shmem: int = 0
    inactive: int = 0
    active: int = 0
    mapped: int = 0
    pid: int = 0
    gpu: int | None = 0
    """Device memory of its process (``None``: the driver says ``[N/A]``)."""


@dataclass
class SparkHost:
    root: Path
    scopes: dict[str, Scope] = field(default_factory=dict)
    gpu_fails: bool = False
    has_gpu: bool = True
    smi_calls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.proc = self.root / "proc"
        self.cg = self.root / "cgroup"
        self.put(self.cg / "cgroup.controllers", "memory")
        self.put(self.proc / "sys/kernel/random/boot_id", BOOT)
        self.linux = LinuxUMAProbe(self.proc)
        self.groups = CgroupV2Probe(self.cg, self.proc)
        self.nvml = NvmlProbe(self._smi, use_nvml=False)
        self.refresh()

    @staticmethod
    def put(path: Path, value: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    # -- physical memory ----------------------------------------------------------------

    def set(self, group: str, **changes: Any) -> Scope:
        scope = self.scopes.setdefault(group, Scope(pid=1000 + len(self.scopes)))
        for name, value in changes.items():
            setattr(scope, name, value)
        self.refresh()
        return scope

    def end(self, group: str) -> None:
        scope = self.scopes.pop(group)
        for name in ("memory.current", "memory.stat", "cgroup.events", "cgroup.procs"):
            (self.cg / group[1:] / name).unlink()
        (self.cg / group[1:]).rmdir()
        for name in ("stat", "smaps_rollup", "cgroup"):
            (self.proc / str(scope.pid) / name).unlink()
        self.refresh()

    def free(self) -> int:
        """Truth: what nobody uses (clean page cache can be dropped)."""
        return TOTAL - OTHER - sum(s.anon + s.shmem + (s.gpu or 0) for s in self.scopes.values())

    def refresh(self) -> None:
        self.put(
            self.proc / "meminfo",
            f"MemTotal: {TOTAL // 1024} kB\nMemAvailable: {self.free() // 1024} kB\n"
            "SwapTotal: 0 kB\nSwapFree: 0 kB\n",
        )
        for group, s in self.scopes.items():
            path = self.cg / group[1:]
            current = s.anon + s.shmem + s.inactive + s.active  # never the GPU's
            self.put(path / "memory.current", str(current))
            self.put(
                path / "memory.stat",
                f"anon {s.anon}\nfile {s.shmem + s.inactive + s.active}\nshmem {s.shmem}\n"
                f"inactive_file {s.inactive}\nactive_file {s.active}\n"
                f"file_mapped {s.mapped}\nunevictable 0\n"
                "file_dirty 0\nfile_writeback 0\nswapcached 0\n",
            )
            self.put(path / "cgroup.events", "populated 1")
            self.put(path / "cgroup.procs", str(s.pid))
            proc = self.proc / str(s.pid)
            self.put(proc / "cgroup", f"0::{group}")
            self.put(proc / "stat", f"{s.pid} (job) S " + "0 " * 18 + "77 0 3")
            self.put(proc / "smaps_rollup", rollup(s.anon))

    def _smi(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if not self.has_gpu:
            raise FileNotFoundError("nvidia-smi")
        self.smi_calls.append(argv[1])
        if self.gpu_fails:
            return subprocess.CompletedProcess(argv, 255, "")
        if argv[1].startswith("--query-gpu"):
            return subprocess.CompletedProcess(
                argv, 0, "0, GPU-a, [N/A], [N/A], [N/A], [N/A], NVIDIA GB10\n"
            )
        rows = [
            f"GPU-a, {s.pid}, {'[N/A]' if s.gpu is None else s.gpu // MIB}\n"
            for s in self.scopes.values()
            if s.gpu != 0
        ]
        return subprocess.CompletedProcess(argv, 0, "".join(rows))

    def on(self, group: str) -> AttributedHold:
        """The cgroup that is at ``group`` now, as a daemon would record it."""
        return hold(cgroup(group, self.groups.read_cgroup_inode(group)))

    def replace(self, group: str, **changes: Any) -> None:
        """Another cgroup (and process) takes the place of the one at ``group``."""
        path = self.cg / group[1:]
        path.rename(self.root / f"dead-{len(list(self.root.iterdir()))}")  # keeps its inode
        self.scopes[group] = Scope(pid=self.scopes[group].pid + 500)
        self.set(group, **changes)

    # -- wiring (as ballastd.api.runtime does it) ---------------------------------------

    def shared(self) -> SharedGpuUsage:
        return SharedGpuUsage(self.nvml, self.nvml, self.groups.group_of_pid)

    def sweeper(self) -> ProbeSweepSource:
        return ProbeSweepSource(
            SPARK,
            self.linux,
            self.groups,
            cgroup_of=self.groups.group_of_pid,
            shared_gpus=self.shared(),
            targets=self.groups,
        )


@pytest.fixture
def spark(tmp_path: Path) -> SparkHost:
    return SparkHost(tmp_path)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    state = make_store(tmp_path)
    yield state
    state.close()


def process(group: str, pid: int = 1000) -> ProcessIdentity:
    return ProcessIdentity(pid=pid, start_time_ticks=77, boot_id=BOOT, cgroup_path=group)


def hold(target: AttributionTarget, pool: str = "unified") -> AttributedHold:
    return AttributedHold(pool, target)


def cgroup(path: str, inode: int = 1) -> CgroupTarget:
    return CgroupTarget(cgroup_path=path, cgroup_inode=inode)


def on(group: str) -> AttributedHold:
    """A cgroup of a FakeProbe, or one whose identity does not matter."""
    return hold(cgroup(group))


def run(coro: Coroutine[Any, Any, None]) -> None:
    asyncio.run(coro)


# -- cgroup working set ----------------------------------------------------------------------


class TestWorkingSet:
    def test_page_cache_is_subtracted_but_shared_memory_is_not(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=20 * GIB, shmem=5 * GIB, inactive=30 * GIB, active=GIB)
        memory = spark.groups.read_scope_memory(DOCKER)
        assert memory.current_bytes == 56 * GIB
        # `file` would also have dropped shmem (CUDA IPC, /dev/shm), which stays in use.
        assert memory.working_set == 25 * GIB
        usage = spark.groups.read_workload_usage("w", DOCKER)
        assert dict(usage.usage) == {"host": 25 * GIB}

    @pytest.mark.parametrize("stat", [None, "", "anon 5\n", "garbage\n", "inactive_file x\n"])
    def test_without_the_counters_the_usage_is_not_known(
        self, spark: SparkHost, stat: str | None
    ) -> None:
        spark.set(DOCKER, anon=20 * GIB, inactive=30 * GIB)
        path = spark.cg / DOCKER[1:] / "memory.stat"
        if stat is None:
            path.unlink()
        else:
            path.write_text(stat)
        assert spark.groups.read_scope_memory(DOCKER).working_set == 50 * GIB
        assert dict(spark.groups.read_workload_usage("w", DOCKER).usage) == {}

    def test_never_negative(self) -> None:
        # The two files are read one after the other, so the cache may "exceed" the total.
        assert ScopeMemory(current_bytes=5, page_cache_bytes=9).working_set == 0

    def test_unreadable_memory_current_is_an_error_not_zero(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=GIB)
        (spark.cg / DOCKER[1:] / "memory.current").unlink()
        with pytest.raises(ProbeError):
            spark.groups.read_scope_memory(DOCKER)


class TestProcessUsage:
    def test_anonymous_memory_of_exactly_that_instance(self, spark: SparkHost) -> None:
        pid = spark.set(JOB, anon=3 * GIB, shmem=GIB).pid
        assert spark.groups.read_process_usage(pid, 77) == 3 * GIB
        with pytest.raises(ScopeGone):
            spark.groups.read_process_usage(pid, 78)  # the PID was reused
        with pytest.raises(ScopeGone):
            spark.groups.read_process_usage(999_999, 77)

    def test_unreadable_is_an_error(self, spark: SparkHost) -> None:
        pid = spark.set(JOB, anon=GIB).pid
        (spark.proc / str(pid) / "smaps_rollup").write_text("Rss: 4 kB\n")
        with pytest.raises(ProbeError):
            spark.groups.read_process_usage(pid, 77)


FORK = """
import os, sys, time
block = bytearray(48 << 20)
block[::4096] = b"x" * len(block[::4096])
ready, child_ready = os.pipe()
child = os.fork()
if child == 0:
    os.write(child_ready, b".")
    time.sleep(60)
    os._exit(0)
os.read(ready, 1)
print(child, flush=True)
sys.stdin.read()
os.kill(child, 9)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs a real /proc")
def test_memory_shared_by_a_fork_is_not_credited_twice() -> None:
    """Copy-on-write pages are in the RssAnon of parent *and* child."""
    probe = CgroupV2Probe()
    with subprocess.Popen(  # noqa: S603 - our own marker script
        [sys.executable, "-c", FORK, "ballast-test"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as parent:
        assert parent.stdout is not None
        pids = (parent.pid, int(parent.stdout.readline()))

        def rss_anon(pid: int) -> int:
            status = Path(f"/proc/{pid}/status").read_text()
            return int(status.partition("RssAnon:")[2].split()[0]) * 1024

        used = [probe.read_process_usage(pid, probe.read_start_time(pid)) for pid in pids]
        rss = [rss_anon(pid) for pid in pids]
        assert parent.stdin is not None
        parent.stdin.close()
    assert min(rss) > 48 * MIB  # each maps the whole block ...
    assert min(used) > 0
    assert sum(used) < 1.2 * max(rss)  # ... which exists once


class TestPidReuse:
    """The PID may pass to another process between any two reads."""

    @pytest.mark.parametrize("at", ["stat", "smaps_rollup"])
    def test_replacement_is_never_read(
        self, spark: SparkHost, monkeypatch: pytest.MonkeyPatch, at: str
    ) -> None:
        pid = spark.set(JOB, anon=GIB).pid
        proc = spark.proc / str(pid)
        read = cgroup_v2._read_at
        swapped: list[str] = []

        def reuse_before(directory: int, name: str) -> bytes:
            if name == at and not swapped:
                swapped.append(name)
                proc.rename(spark.root / "dead")
                spark.put(proc / "stat", f"{pid} (new) S " + "0 " * 18 + "99 0 3")
                spark.put(proc / "smaps_rollup", rollup(50 * GIB))
            return read(directory, name)

        monkeypatch.setattr(cgroup_v2, "_read_at", reuse_before)
        assert spark.groups.read_process_usage(pid, 77) == GIB  # still the old one's directory
        assert swapped

    def test_identity_is_checked_after_the_memory(
        self, spark: SparkHost, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = spark.set(JOB, anon=GIB).pid
        read = cgroup_v2._read_at

        def ends_after(directory: int, name: str) -> bytes:
            data = read(directory, name)
            if name == "smaps_rollup":
                spark.put(spark.proc / str(pid) / "stat", f"{pid} (new) S " + "0 " * 18 + "99 0 3")
            return data

        monkeypatch.setattr(cgroup_v2, "_read_at", ends_after)
        with pytest.raises(ScopeGone):
            spark.groups.read_process_usage(pid, 77)

    def test_no_permission_is_not_zero(
        self, spark: SparkHost, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = spark.set(JOB, anon=GIB, gpu=GIB).pid
        read = cgroup_v2._read_at

        def denied(directory: int, name: str) -> bytes:
            if name == "smaps_rollup":
                raise PermissionError(13, "ptrace")
            return read(directory, name)

        monkeypatch.setattr(cgroup_v2, "_read_at", denied)
        target = PidTarget(pid=pid, start_time_ticks=77)
        assert spark.sweeper().read({}, {"r": hold(target)}).held == {}
        with pytest.raises(ReservationInvalid, match="cannot measure"):
            HostAttributor(spark.groups).resolve_pid(pid)


# -- per-process memory of unified-memory GPUs --------------------------------------------------


class TestSharedGpuUsage:
    def test_by_scope_and_by_process(self, spark: SparkHost) -> None:
        a = spark.set(DOCKER, gpu=36 * GIB)
        spark.set(DOCKER + "/worker", gpu=GIB)
        spark.set(DOCKER + "9", gpu=7 * GIB)  # a sibling that merely shares the prefix
        reading = spark.shared().read()
        assert reading.scope_bytes(DOCKER) == 37 * GIB
        assert [p.used_bytes for p in reading.processes if p.pid == a.pid] == [36 * GIB]
        assert reading.problem is None

    def test_vram_of_a_discrete_gpu_is_not_system_ram(self) -> None:
        dgpu = GpuMemory(vendor=GpuVendor.NVIDIA, index=0, vram_total=24 * GIB, vram_used=GIB)
        probe = FakeProbe(
            gpus=(dgpu,),
            gpu_processes=(
                GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=0, pid=7, used_bytes=GIB),
            ),
            pid_groups={7: DOCKER},
        )
        assert SharedGpuUsage(probe, probe, probe.group_of_pid).read().processes == ()

    def test_unknown_figure_is_reported_and_the_rest_kept(
        self, spark: SparkHost, caplog: pytest.LogCaptureFixture
    ) -> None:
        spark.set(DOCKER, gpu=None)
        spark.set(JOB, gpu=GIB)
        usage = spark.shared()
        first, second = usage.read(), usage.read()
        assert first == second
        assert first.problem is not None
        assert (first.scope_bytes(DOCKER), first.scope_bytes(JOB)) == (0, GIB)
        warnings = [r for r in caplog.records if "GPU usage is incomplete" in r.getMessage()]
        assert len(warnings) == 1  # once per problem, not once per sweep

    def test_no_gpu_and_a_failing_driver_never_raise(self, spark: SparkHost) -> None:
        spark.set(DOCKER, gpu=GIB)
        usage = spark.shared()
        spark.has_gpu = False
        assert usage.read().problem is None  # nothing is missing on a host without a GPU
        spark.has_gpu, spark.gpu_fails = True, True
        assert usage.read().problem is not None
        spark.gpu_fails = False  # the driver finished loading
        assert usage.read().scope_bytes(DOCKER) == GIB

    def test_inventory_is_read_once(self) -> None:
        class Counting(FakeProbe):
            calls = 0

            def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
                self.calls += 1
                return super().read_gpu_memory()

        probe = Counting()
        usage = SharedGpuUsage(probe, probe, probe.group_of_pid)
        usage.read()
        usage.read()
        assert probe.calls == 2  # "no GPU" may change: the driver can still be loading
        probe.gpus = (GB10,)
        usage.read()
        usage.read()
        assert probe.calls == 3

    def test_ended_process_is_skipped_and_unreadable_group_reported(self) -> None:
        rows = tuple(
            GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=0, pid=pid, used_bytes=GIB)
            for pid in (1, 2, 3)
        )
        probe = FakeProbe(gpus=(GB10,), gpu_processes=rows)

        def group(pid: int) -> str | None:
            if pid == 2:
                raise ProbeError("no permission")
            return DOCKER if pid == 1 else None

        reading = SharedGpuUsage(probe, probe, group).read()
        assert reading.scope_bytes(DOCKER) == GIB
        assert reading.problem == "no permission"


def test_smi_process_row_without_a_figure_is_unknown_not_zero(spark: SparkHost) -> None:
    pid = spark.set(DOCKER, gpu=None).pid
    (row,) = spark.nvml.read_gpu_process_memory()
    assert (row.pid, row.used_bytes) == (pid, None)


# -- sweeps ----------------------------------------------------------------------------------


def after_first_snapshot(
    spark: SparkHost, monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]
) -> None:
    """Apply ``change`` right after NVML's processes were read for the first time."""
    read = spark.nvml.read_gpu_process_memory
    done: list[object] = []

    def then_change() -> tuple[GpuProcessMemory, ...]:
        rows = read()
        if not done:
            done.append(change())
        return rows

    monkeypatch.setattr(spark.nvml, "read_gpu_process_memory", then_change)


def move_before_host_read(spark: SparkHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every scope turns its GPU memory into host memory after the first NVML snapshot."""

    def move() -> None:
        for group, scope in list(spark.scopes.items()):
            spark.set(group, anon=scope.anon + (scope.gpu or 0), gpu=0)

    after_first_snapshot(spark, monkeypatch, move)


class TestSweep:
    def test_cuda_malloc_is_seen(self, spark: SparkHost) -> None:
        """The defect of 0.2.0: +512 MiB cudaMalloc moved the cgroup by nothing."""
        spark.set(DOCKER, anon=GIB)
        before = spark.sweeper().read({"w": process(DOCKER)})
        cgroup_before = spark.groups.read_memory_current(DOCKER)
        spark.set(DOCKER, gpu=512 * MIB)
        after = spark.sweeper().read({"w": process(DOCKER)})
        assert spark.groups.read_memory_current(DOCKER) == cgroup_before
        assert before.available["unified"] - after.available["unified"] == 512 * MIB
        grown = sum(after.usage["w"].values()) - sum(before.usage["w"].values())
        assert grown == 512 * MIB

    def test_combines_working_set_and_gpu(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=25 * GIB, inactive=2 * GIB, gpu=36 * GIB)
        reading = spark.sweeper().read({"w": process(DOCKER), "unbound": None})
        assert reading.usage == {"w": {"host": 25 * GIB, "gpu0": 36 * GIB}, "unbound": {}}

    def test_every_process_in_the_scope_counts(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=GIB, gpu=GIB)
        spark.set(DOCKER + "/tts", gpu=2 * GIB)
        reading = spark.sweeper().read({"w": process(DOCKER)})
        assert sum(reading.usage["w"].values()) == 4 * GIB

    @pytest.mark.parametrize("trouble", ["none", "fails", "unavailable"])
    def test_hosts_without_usable_nvml_still_sweep(self, spark: SparkHost, trouble: str) -> None:
        spark.set(DOCKER, anon=GIB, gpu=None if trouble == "unavailable" else GIB)
        spark.has_gpu, spark.gpu_fails = trouble != "none", trouble == "fails"
        reading = spark.sweeper().read({"w": process(DOCKER)})
        assert reading.usage == {"w": {"host": GIB}}  # the GPU part stays owed, not lost

    def test_active_page_cache_is_available_and_not_used(self, spark: SparkHost) -> None:
        """A model file that is being read may not pay for the memory still to be loaded."""
        spark.set(DOCKER, anon=10 * GIB, active=60 * GIB)
        reading = spark.sweeper().read({"w": process(DOCKER)})
        assert reading.usage["w"]["host"] == 10 * GIB
        assert reading.available["unified"] == spark.free()

    def test_what_is_used_is_never_available_as_well(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=70 * GIB)
        spark.put(
            spark.proc / "meminfo",
            f"MemTotal: {TOTAL // 1024} kB\n"
            f"MemAvailable: {TOTAL // 1024} kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
        )
        reading = spark.sweeper().read({"w": process(DOCKER)})
        assert reading.usage["w"]["host"] == 70 * GIB
        assert reading.available["unified"] == TOTAL - 70 * GIB

    def test_memory_moving_during_a_sweep_is_not_available(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=GIB)
        sweeper = spark.sweeper()
        read = spark.linux.read_meminfo
        calls: list[object] = []

        def allocate_after_first_read() -> Any:
            info = read()
            if not calls:
                spark.set(JOB, anon=9 * GIB)
            calls.append(info)
            return info

        spark.linux.read_meminfo = allocate_after_first_read  # type: ignore[method-assign]
        assert sweeper.read({"w": process(DOCKER)}).available["unified"] == spark.free()

    def test_memory_moving_from_gpu_to_host_counts_once(
        self, spark: SparkHost, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The job frees 20 GiB of GPU memory and allocates 20 GiB of host memory mid-sweep."""
        spark.set(DOCKER, gpu=20 * GIB)
        spark.set(JOB, gpu=10 * GIB)
        move_before_host_read(spark, monkeypatch)
        reading = spark.sweeper().read({"w": process(DOCKER)}, {"r": spark.on(JOB)})
        assert sum(reading.usage["w"].values()) == 20 * GIB
        assert reading.held == {"r": 10 * GIB}

    def test_restarted_or_moved_gpu_process_is_not_carried_over(self) -> None:
        def reading(*rows: tuple[int, str, int]) -> SharedGpuReading:
            return SharedGpuReading(tuple(SharedGpuProcess(p, g, GB10, n) for p, g, n in rows))

        before = reading((1, "/a", 5), (2, "/a", 5), (3, "/a", 5), (4, "/a", 5))
        after = reading((1, "/a", 9), (2, "/b", 5), (3, "/a", 2), (6, "/a", 5))
        assert before.lower_of(after) == reading((1, "/a", 5), (3, "/a", 2))

    def test_vram_allocated_during_a_sweep_is_not_available(self) -> None:
        def card(index: int, used: int) -> GpuMemory:
            return GpuMemory(
                vendor=GpuVendor.NVIDIA, index=index, vram_total=24 * GIB, vram_used=used
            )

        class Allocating(FakeProbe):
            def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
                self.gpus = (card(0, 20 * GIB), card(1, 0))
                return (
                    GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=0, pid=9, used_bytes=20 * GIB),
                )

        probe = Allocating(
            gpus=(card(0, 0), card(1, 0)), workload_usage={"w": {}}, pid_groups={9: DOCKER}
        )
        sweeper = ProbeSweepSource(
            SPLIT, probe, probe, probe, gpu_processes=probe, cgroup_of=probe.group_of_pid
        )
        reading = sweeper.read({"w": process(DOCKER, 9)})
        assert reading.usage["w"] == {"gpu0": 20 * GIB}
        assert reading.available["gpu0-vram"] == 4 * GIB

    def test_vram_pool_with_unknown_figure_fails_the_sweep(self) -> None:
        gpus = tuple(
            GpuMemory(vendor=GpuVendor.NVIDIA, index=i, vram_total=24 * GIB, vram_used=GIB)
            for i in range(2)
        )
        probe = FakeProbe(
            gpus=gpus,
            workload_usage={"w": {}},
            pid_groups={9: DOCKER},
            gpu_processes=(
                GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=0, pid=9, used_bytes=None),
            ),
        )
        sweeper = ProbeSweepSource(
            SPLIT, probe, probe, probe, gpu_processes=probe, cgroup_of=probe.group_of_pid
        )
        with pytest.raises(ProbeError, match="compute memory unavailable"):
            sweeper.read({"w": process(DOCKER, 9)})


class TestHeld:
    def test_cgroup_target_is_measured_like_a_workload(self, spark: SparkHost) -> None:
        spark.set(JOB, anon=2 * GIB, inactive=GIB, gpu=3 * GIB)
        assert spark.sweeper().read({}, {"r": spark.on(JOB)}).held == {"r": 5 * GIB}

    def test_pid_target_is_that_process_only(self, spark: SparkHost) -> None:
        pid = spark.set(JOB, anon=2 * GIB, shmem=GIB, gpu=3 * GIB).pid
        target = hold(PidTarget(pid=pid, start_time_ticks=77))
        assert spark.sweeper().read({}, {"r": target}).held == {"r": 5 * GIB}
        reused = hold(PidTarget(pid=pid, start_time_ticks=78))
        assert spark.sweeper().read({}, {"r": reused}).held == {}

    def test_gone_target_is_not_credited(self, spark: SparkHost) -> None:
        spark.set(JOB, anon=GIB)
        target = spark.on(JOB)
        spark.end(JOB)
        assert spark.sweeper().read({}, {"r": target}).held == {}

    def test_another_cgroup_at_the_same_path_is_not_credited(self, spark: SparkHost) -> None:
        spark.set(JOB, anon=GIB, gpu=GIB)
        target = spark.on(JOB)
        assert spark.sweeper().read({}, {"r": target}).held == {"r": 2 * GIB}
        spark.replace(JOB, anon=30 * GIB, gpu=8 * GIB)
        assert spark.on(JOB) != target
        assert spark.sweeper().read({}, {"r": target}).held == {}

    @pytest.mark.parametrize("by", ["cgroup", "pid"])
    def test_replaced_during_the_sweep(
        self, spark: SparkHost, monkeypatch: pytest.MonkeyPatch, by: str
    ) -> None:
        pid = spark.set(JOB, gpu=GIB).pid
        target = spark.on(JOB) if by == "cgroup" else hold(PidTarget(pid=pid, start_time_ticks=77))
        after_first_snapshot(
            spark,
            monkeypatch,
            lambda: (
                spark.replace(JOB, anon=30 * GIB)
                if by == "cgroup"
                else spark.put(
                    spark.proc / str(pid) / "stat", f"{pid} (new) S " + "0 " * 18 + "99 0 3"
                )
            ),
        )
        assert spark.sweeper().read({}, {"r": target}).held == {}

    def test_unmeasurable_target_is_left_out(self, spark: SparkHost) -> None:
        spark.set(JOB, anon=GIB)
        (spark.cg / JOB[1:] / "memory.current").write_text("junk")
        assert spark.sweeper().read({}, {"r": spark.on(JOB)}).held == {}

    def test_target_overlapping_a_workload_is_left_out(self, spark: SparkHost) -> None:
        spark.set(DOCKER, anon=GIB)
        workloads = {"w": process(DOCKER)}
        spark.set(DOCKER + "/worker")
        for path in (DOCKER, "/system.slice", DOCKER + "/worker"):
            reading = spark.sweeper().read(workloads, {"r": spark.on(path)})
            assert reading.held == {}
            assert reading.usage["w"] == {"host": GIB}

    def test_vram_reservation(self) -> None:
        def row(pid: int, index: int, gib: int) -> GpuProcessMemory:
            return GpuProcessMemory(
                vendor=GpuVendor.NVIDIA, index=index, pid=pid, used_bytes=gib * GIB
            )

        probe = FakeProbe(
            gpus=tuple(
                GpuMemory(vendor=GpuVendor.NVIDIA, index=i, vram_total=24 * GIB, vram_used=0)
                for i in range(2)
            ),
            workload_usage={"w": {}},
            pid_groups={9: DOCKER, 10: JOB, 11: "/elsewhere"},
            gpu_processes=(row(9, 0, 4), row(10, 0, 2), row(10, 1, 7), row(11, 0, 1)),
        )
        sweeper = ProbeSweepSource(
            SPLIT,
            probe,
            probe,
            probe,
            gpu_processes=probe,
            cgroup_of=probe.group_of_pid,
            targets=probe,
        )
        reading = sweeper.read({"w": process(DOCKER, 9)}, {"r": hold(on(JOB).target, "gpu0-vram")})
        assert reading.held == {"r": 2 * GIB}  # its own pool only
        assert reading.usage["w"] == {"gpu0": 4 * GIB}


# -- keeping targets disjoint ------------------------------------------------------------------


def claim(target: AttributionTarget, group: str | None = None, pool: str = "unified") -> Claim:
    group = target.cgroup_path if isinstance(target, CgroupTarget) else group
    return Claim(target, group, pool)


_PATHS = st.sampled_from(["/a", "/a/b", "/a/b/c", "/ab", "/c"])
_POOLS = st.sampled_from(["ram", "vram"])
CLAIMS = st.one_of(
    st.builds(lambda path, pool: claim(cgroup(path), pool=pool), _PATHS, _POOLS),
    st.builds(
        lambda pid, group, pool: claim(PidTarget(pid=pid, start_time_ticks=1), group, pool),
        st.integers(1, 3),
        st.none() | _PATHS,
        _POOLS,
    ),
)


class TestConflict:
    @pytest.mark.parametrize(
        ("target", "clashes"),
        [
            ("/a/b", True),
            ("/a", True),
            ("/a/b/c", True),
            ("/a/bc", False),
            ("/held", True),
            ("/held/x", True),
            ("/free", False),
        ],
    )
    def test_cgroups(self, target: str, clashes: bool) -> None:
        why = conflict(claim(cgroup(target)), ["/a/b"], [claim(cgroup("/held"))])
        assert (why is not None) is clashes

    def test_pids(self) -> None:
        pid = PidTarget(pid=5, start_time_ticks=1)
        assert conflict(claim(pid, "/free"), ["/a"], []) is None
        assert conflict(claim(pid, None), ["/a"], []) is None
        assert conflict(claim(pid, "/a/b"), ["/a"], []) is not None
        assert conflict(claim(pid, "/x"), [], [claim(pid, "/x")]) is not None

    @pytest.mark.parametrize(
        ("group", "clashes"), [("/held", True), ("/held/x", True), ("/", False), (None, False)]
    )
    def test_pid_and_cgroup_conflict_in_either_order(
        self, group: str | None, clashes: bool
    ) -> None:
        process = claim(PidTarget(pid=5, start_time_ticks=1), group)
        scope = claim(cgroup("/held"))
        assert (conflict(process, [], [scope]) is not None) is clashes
        assert (conflict(scope, [], [process]) is not None) is clashes

    @given(st.lists(CLAIMS, min_size=2, max_size=2))
    def test_symmetric(self, pair: list[Claim]) -> None:
        a, b = pair
        assert (conflict(a, [], [b]) is None) == (conflict(b, [], [a]) is None)

    @pytest.mark.parametrize(
        ("first", "second"),
        [("cgroup", "cgroup"), ("pid", "pid"), ("pid", "cgroup"), ("cgroup", "pid")],
    )
    def test_another_pool_holds_other_memory(self, first: str, second: str) -> None:
        def of(kind: str, pool: str) -> Claim:
            if kind == "cgroup":
                return claim(cgroup("/job"), pool=pool)
            return claim(PidTarget(pid=5, start_time_ticks=1), "/job", pool)

        assert conflict(of(first, "ram"), [], [of(second, "vram")]) is None
        assert conflict(of(first, "ram"), [], [of(second, "ram")]) is not None

    def test_a_workload_scope_clashes_in_every_pool(self) -> None:
        assert conflict(claim(cgroup("/a/b"), pool="vram"), ["/a"], []) is not None

    def test_holds_of_different_pools_are_all_measured(self) -> None:
        holds = {"a": hold(cgroup("/x"), "ram"), "b": hold(cgroup("/x/y"), "vram")}
        assert set(measurable([], holds, lambda t: "/x")) == {"a", "b"}

    def test_neither_of_two_overlapping_holds_is_measured(self) -> None:
        pid = PidTarget(pid=5, start_time_ticks=1)
        holds = {"a": on("/x"), "b": on("/x/y"), "c": on("/z"), "d": on("/p"), "e": hold(pid)}
        groups = {pid: "/p/q"}

        def group(target: AttributionTarget) -> str | None:
            return target.cgroup_path if isinstance(target, CgroupTarget) else groups[target]

        assert set(measurable([], holds, group)) == {"c"}

    def test_unknown_group_of_a_pid_is_not_measured(self) -> None:
        def fails(target: AttributionTarget) -> str | None:
            if isinstance(target, CgroupTarget):
                return target.cgroup_path
            raise ProbeError("denied")

        holds = {"p": hold(PidTarget(pid=5, start_time_ticks=1)), "c": on("/z")}
        assert set(measurable([], holds, fails)) == {"c"}


# -- ledger ----------------------------------------------------------------------------------


def _ledger(available: int, held: Mapping[str, int] | None = None) -> ChargeLedger:
    ledger = ChargeLedger(SPARK)
    ledger.apply_sweep(ProbeSweep(1, 1, {"unified": TOTAL}, {}))
    ledger.reserve_memory("r", "unified", 10 * GIB, attributed=True)
    ledger.reserve_memory("flat", "unified", 5 * GIB)
    ledger.apply_sweep(ProbeSweep(2, 2, {"unified": available}, {}, held or {}))
    return ledger


class TestLedgerHolds:
    @pytest.mark.parametrize(("used", "debt"), [(0, 10), (4, 6), (10, 0), (13, 0)])
    def test_only_the_unused_part_is_owed(self, used: int, debt: int) -> None:
        pool = _ledger(60 * GIB, {"r": used * GIB}).pool_headroom("unified")
        assert pool.reservation_debt == (debt + 5) * GIB
        assert (pool.reserved, pool.attributed, pool.unattributed) == (
            15 * GIB,
            10 * GIB,
            5 * GIB,
        )
        assert pool.headroom == (60 - debt - 5) * GIB

    def test_unmeasured_and_unattributed_are_owed_in_full(self) -> None:
        assert _ledger(60 * GIB).pool_headroom("unified").reservation_debt == 15 * GIB
        # A figure for a reservation without a target, or an unknown one, changes nothing.
        odd = _ledger(60 * GIB, {"flat": 5 * GIB, "ghost": GIB})
        assert odd.pool_headroom("unified").reservation_debt == 15 * GIB

    def test_impossible_figure_is_ignored(self) -> None:
        ledger = _ledger(TOTAL - GIB, {"r": 2 * GIB})
        assert ledger.pool_headroom("unified").reservation_debt == 15 * GIB

    def test_measurement_is_forgotten_when_it_stops(self) -> None:
        ledger = _ledger(60 * GIB, {"r": 4 * GIB})
        ledger.apply_sweep(ProbeSweep(3, 3, {"unified": 60 * GIB}, {}))
        assert ledger.reservation("r").usage is None
        assert ledger.reservation("r").debt == 10 * GIB

    @pytest.mark.parametrize(
        ("reserved", "attributed", "in_use"), [(5, 6, 0), (5, 3, 4), (5, 3, -1)]
    )
    def test_inconsistent_totals_are_unrepresentable(
        self, reserved: int, attributed: int, in_use: int
    ) -> None:
        with pytest.raises(LedgerError):
            PoolHeadroom(
                "p", 1, 9, 0, 0, reserved=reserved, attributed=attributed, reserved_in_use=in_use
            )


# -- engine ----------------------------------------------------------------------------------


@dataclass
class Rig:
    host: SparkHost
    orch: Orchestrator
    driver: FakeDriver
    clock: ManualClock

    @property
    def pool(self) -> PoolHeadroom:
        return self.orch.ledger.pool_headroom("unified")


def rig(spark: SparkHost, store: StateStore) -> Rig:
    driver, clock = FakeDriver(boot_id=BOOT), ManualClock()
    orch = Orchestrator(
        store=store,
        ledger=ChargeLedger(SPARK),
        driver=driver,
        sweeper=spark.sweeper(),
        cgroups=spark.groups,
        specs=[spec("llm", {"gpu0": 65 * GIB}), spec("late", {"gpu0": 30 * GIB})],
        boot_id=BOOT,
        attributor=HostAttributor(spark.groups),
        config=FAST,
        clock=clock,
    )
    return Rig(spark, orch, driver, clock)


class TestEngine:
    def test_workload_debt_counts_gpu_memory_once(
        self, spark: SparkHost, store: StateStore
    ) -> None:
        r = rig(spark, store)

        async def scenario() -> None:
            await r.orch.acquire("llm", "agent", workload_id="llm")
            ((_, proc, _),) = r.driver.launched
            spark.set(proc.cgroup_path, anon=25 * GIB, gpu=36 * GIB, pid=proc.pid)
            await r.orch.sweep()
            # 61 of 65 GiB are in use, so 4 are still owed on top of what is really free.
            assert r.pool.headroom == spark.free() - 4 * GIB
            assert r.orch.ledger.entry("llm").usage == {"gpu0": 61 * GIB}

        run(scenario())

    @pytest.mark.parametrize("by", ["cgroup", "pid"])
    def test_attributed_reservation_is_never_counted_twice(
        self, spark: SparkHost, store: StateStore, by: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO", logger="ballastd.audit")
        r = rig(spark, store)

        async def scenario() -> None:
            res = (await r.orch.reserve(40 * GIB, "me", ttl_s=60.0)).reservation
            pid = spark.set(JOB).pid
            target: dict[str, Any] = {"cgroup": JOB} if by == "cgroup" else {"pid": pid}
            updated = await r.orch.attribute_reservation(
                res.reservation_id, "me", boot_id=BOOT, **target
            )
            assert updated.attribution == by
            whole = spark.free()
            for anon, gpu in ((0, 0), (5, 10), (10, 30)):
                spark.set(JOB, anon=anon * GIB, gpu=gpu * GIB)
                await r.orch.sweep()
                # What the job took is no longer owed: headroom does not move at all.
                assert r.pool.headroom == whole - 40 * GIB
                assert r.pool.reserved_in_use == (anon + gpu) * GIB
            assert r.pool.unattributed == 0
            assert r.pool.reservation_debt == 0
            spark.set(JOB, gpu=40 * GIB)  # 10 GiB beyond the reservation: gone, never credited
            await r.orch.sweep()
            assert r.pool.headroom == spark.free()
            await r.orch.acquire("late", "agent")  # 0.2.0 refused this one
            spark.end(JOB)
            await r.orch.sweep()
            assert r.pool.reservation_debt == 40 * GIB  # still promised until released

        run(scenario())
        (line,) = [m for m in caplog.messages if "event=reservation.attribute" in m]
        assert f"attribution={by}" in line
        assert "reservation_debt=" in line

    def test_unattributed_reservation_stays_held_in_full(
        self, spark: SparkHost, store: StateStore
    ) -> None:
        r = rig(spark, store)

        async def scenario() -> None:
            await r.orch.reserve(40 * GIB, "me", ttl_s=60.0)
            spark.set(JOB, gpu=40 * GIB)
            await r.orch.sweep()
            assert r.pool.headroom == spark.free() - 40 * GIB
            assert r.pool.unattributed == r.pool.reservation_debt == 40 * GIB
            with pytest.raises(InsufficientMemory):
                await r.orch.acquire("late", "agent")

        run(scenario())

    def test_target_named_at_creation(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)
        spark.set(JOB, gpu=30 * GIB)

        async def scenario() -> None:
            res = (await r.orch.reserve(40 * GIB, "me", ttl_s=60.0, cgroup=JOB)).reservation
            assert res.target == spark.on(JOB).target
            await r.orch.sweep()
            assert r.pool.reservation_debt == 10 * GIB

        run(scenario())

    def test_refused_targets(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)

        async def scenario() -> None:
            await r.orch.acquire("late", "agent", workload_id="late")
            ((_, proc, _),) = r.driver.launched
            spark.set(proc.cgroup_path, anon=GIB)
            pid = spark.set(JOB, anon=GIB).pid
            a = (await r.orch.reserve(GIB, "me", ttl_s=60.0)).reservation.reservation_id
            b = (await r.orch.reserve(GIB, "me", ttl_s=60.0)).reservation.reservation_id
            attribute = r.orch.attribute_reservation
            with pytest.raises(ReservationInvalid, match="counted twice"):
                await attribute(a, "me", cgroup=proc.cgroup_path)
            with pytest.raises(ReservationInvalid, match="another host"):
                await attribute(a, "me", cgroup=JOB, boot_id=BOOT.replace("0", "9", 1))
            with pytest.raises(ReservationInvalid, match="cannot measure"):
                await attribute(a, "me", cgroup="/no/such")
            with pytest.raises(ReservationInvalid, match="cannot measure"):
                await attribute(a, "me", pid=999_999)
            with pytest.raises(ReservationInvalid, match="either"):
                await attribute(a, "me", cgroup=JOB, pid=pid)
            with pytest.raises(ReservationOwnerMismatch):
                await attribute(a, "you", cgroup=JOB)
            assert r.pool.attributed == 0  # nothing above changed anything
            first = await attribute(a, "me", cgroup=JOB)
            assert await attribute(a, "me", cgroup=JOB) == first  # a retry is harmless
            with pytest.raises(ReservationConflict):
                await attribute(a, "me", cgroup="/user.slice")
            with pytest.raises(ReservationInvalid, match="counted twice"):
                await attribute(b, "me", pid=pid)  # runs inside a's cgroup

        spark.put(spark.cg / "user.slice/memory.current", "1")
        run(scenario())

    def test_pid_first_then_its_cgroup(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)
        pid = spark.set(JOB, anon=GIB).pid

        async def scenario() -> None:
            await r.orch.reserve(GIB, "me", ttl_s=60.0, pid=pid)
            with pytest.raises(ReservationInvalid, match=f"overlaps process {pid}"):
                await r.orch.reserve(GIB, "you", ttl_s=60.0, cgroup=JOB)
            other = (await r.orch.reserve(GIB, "you", ttl_s=60.0)).reservation.reservation_id
            with pytest.raises(ReservationInvalid, match="counted twice"):
                await r.orch.attribute_reservation(other, "you", cgroup=JOB)
            spark.end(JOB)  # a process that ended blocks nobody
            spark.set(JOB, anon=GIB, pid=pid + 1)
            await r.orch.attribute_reservation(other, "you", cgroup=JOB)

        run(scenario())

    @pytest.mark.parametrize(
        ("first", "second"),
        [("cgroup", "cgroup"), ("pid", "pid"), ("pid", "cgroup"), ("cgroup", "pid")],
    )
    @pytest.mark.parametrize("attribute", [False, True])
    def test_concurrent_claims_on_one_job(
        self,
        spark: SparkHost,
        store: StateStore,
        monkeypatch: pytest.MonkeyPatch,
        *,
        first: str,
        second: str,
        attribute: bool,
    ) -> None:
        r = rig(spark, store)
        targets: dict[str, dict[str, Any]] = {
            "cgroup": {"cgroup": JOB},
            "pid": {"pid": spark.set(JOB, anon=GIB).pid},
        }

        sweep, sweeping, both = r.orch.sweep, [], asyncio.Event()

        async def together() -> ProbeSweep:
            """Neither request goes on before the other one resolved its target, too."""
            sweeping.append(1)
            if len(sweeping) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 10)
            return await sweep()

        monkeypatch.setattr(r.orch, "sweep", together)

        async def claim_by(owner: str, kind: str) -> object:
            if not attribute:
                return await r.orch.reserve(GIB, owner, ttl_s=60.0, **targets[kind])
            rid = (await r.orch.reserve(GIB, owner, ttl_s=60.0)).reservation.reservation_id
            return await r.orch.attribute_reservation(rid, owner, **targets[kind])

        async def scenario() -> None:
            results = await asyncio.gather(
                claim_by("a", first), claim_by("b", second), return_exceptions=True
            )
            refused = [x for x in results if isinstance(x, BaseException)]
            assert len(refused) == 1, results
            assert isinstance(refused[0], ReservationInvalid)
            assert "counted twice" in str(refused[0])
            assert r.pool.attributed == GIB
            assert not r.orch.critical_held

        run(scenario())

    def test_workload_that_starts_in_the_target_meanwhile(
        self, spark: SparkHost, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The claim is checked again when the reservation is made, not only at first."""
        r = rig(spark, store)

        async def scenario() -> None:
            await r.orch.acquire("late", "agent", workload_id="late")
            ((_, proc, _),) = r.driver.launched
            scope = proc.cgroup_path
            spark.set(scope, anon=GIB)
            leases = store.list_leases
            monkeypatch.setattr(store, "list_leases", tuple)  # not started yet
            sweep = r.orch.sweep

            async def started_during_sweep() -> ProbeSweep:
                monkeypatch.setattr(store, "list_leases", leases)
                return await sweep()

            monkeypatch.setattr(r.orch, "sweep", started_during_sweep)
            with pytest.raises(ReservationInvalid, match="overlaps workload scope"):
                await r.orch.reserve(GIB, "me", ttl_s=60.0, cgroup=scope)
            assert store.list_reservations() == ()

        run(scenario())

    def test_job_replaced_at_the_same_path(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)
        spark.set(JOB, gpu=30 * GIB)

        async def scenario() -> None:
            await r.orch.reserve(40 * GIB, "me", ttl_s=60.0, cgroup=JOB)
            await r.orch.sweep()
            assert r.pool.reservation_debt == 10 * GIB
            spark.replace(JOB, gpu=30 * GIB)
            await r.orch.sweep()
            assert r.pool.reservation_debt == 40 * GIB

        run(scenario())

    def test_last_sweep_error_follows_every_sweep(
        self, spark: SparkHost, store: StateStore
    ) -> None:
        r = rig(spark, store)

        async def scenario() -> None:
            await r.orch.sweep()
            assert not r.orch.last_sweep_error
            meminfo = (spark.proc / "meminfo").read_text()
            (spark.proc / "meminfo").write_text("junk")
            with pytest.raises(ProbeError):
                await r.orch.reserve(GIB, "me", ttl_s=60.0)  # its own sweep fails
            assert (r.orch.last_sweep_error or "").startswith("ProbeError: ")
            (spark.proc / "meminfo").write_text(meminfo)
            await r.orch.reserve(GIB, "me", ttl_s=60.0)
            assert r.orch.last_sweep_error is None

        run(scenario())

    def test_container_started_inside_a_reserved_cgroup(
        self, spark: SparkHost, store: StateStore
    ) -> None:
        """An overlap that appears later costs headroom; it never creates any."""
        r = rig(spark, store)

        async def scenario() -> None:
            await r.orch.acquire("late", "agent", workload_id="late")
            ((_, proc, _),) = r.driver.launched
            parent = proc.cgroup_path.rpartition("/")[0]
            spark.set(proc.cgroup_path, anon=30 * GIB)
            reading = spark.sweeper().read({"late": proc}, {"r": spark.on(parent)})
            assert reading.held == {}

        run(scenario())

    def test_target_survives_a_restart(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)
        spark.set(JOB, gpu=30 * GIB)

        async def scenario() -> None:
            await r.orch.reserve(40 * GIB, "me", ttl_s=600.0, cgroup=JOB)
            recovered, _ = await recover(
                store=store,
                topology=SPARK,
                driver=r.driver,
                sweeper=spark.sweeper(),
                cgroups=spark.groups,
                specs=[],
                boot_id=BOOT,
                attributor=HostAttributor(spark.groups),
                config=FAST,
                clock=r.clock,
            )
            pool = recovered.ledger.pool_headroom("unified")
            assert pool.reservation_debt == 10 * GIB
            assert pool.headroom == spark.free() - 10 * GIB

        run(scenario())

    def test_sweep_age(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)
        assert r.orch.sweep_age_s() is None
        assert r.orch.last_sweep_at is None

        async def scenario() -> None:
            await r.orch.sweep()
            r.clock.advance(30)
            age = r.orch.sweep_age_s()
            assert age is not None
            assert 30 <= age < 31
            assert r.orch.last_sweep_at is not None

        run(scenario())


# -- calibrate ---------------------------------------------------------------------------------


# -- one job, several pools --------------------------------------------------------------------


class SplitProbe(FakeProbe):
    """A :class:`FakeProbe` whose cgroups can be named as targets."""

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        return ScopeMemory(current_bytes=0)


def split_probe() -> SplitProbe:
    cards = tuple(
        GpuMemory(vendor=GpuVendor.NVIDIA, index=i, vram_total=24 * GIB, vram_used=n * GIB)
        for i, n in ((0, 4), (1, 5))
    )
    rows = tuple(
        GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=i, pid=9, used_bytes=n * GIB)
        for i, n in ((0, 4), (1, 5))
    )
    return SplitProbe(
        gpus=cards, pid_groups={9: JOB}, process_usage={9: 3 * GIB}, gpu_processes=rows
    )


def split_parts(probe: SplitProbe) -> tuple[ProbeSweepSource, HostAttributor]:
    sweeper = ProbeSweepSource(
        SPLIT,
        probe,
        probe,
        probe,
        gpu_processes=probe,
        cgroup_of=probe.group_of_pid,
        targets=probe,
    )
    return sweeper, HostAttributor(probe)


def split_orch(
    probe: SplitProbe, store: StateStore, clock: ManualClock | None = None
) -> Orchestrator:
    sweeper, attributor = split_parts(probe)
    return Orchestrator(
        store=store,
        ledger=ChargeLedger(SPLIT),
        driver=FakeDriver(boot_id=BOOT),
        sweeper=sweeper,
        cgroups=probe,
        specs=[],
        boot_id=BOOT,
        attributor=attributor,
        config=FAST,
        clock=clock or ManualClock(),
    )


SIZES = {"ram": 8, "gpu0-vram": 10, "gpu1-vram": 11}
USED = {"ram": 3, "gpu0-vram": 4, "gpu1-vram": 5}


def assert_each_pool_credited(orch: Orchestrator, ids: Mapping[str, str]) -> None:
    for pool, rid in ids.items():
        entry = orch.ledger.reservation(rid)
        assert entry.usage == USED[pool] * GIB
        assert entry.debt == (SIZES[pool] - USED[pool]) * GIB
        head = orch.ledger.pool_headroom(pool)
        assert head.reservation_debt == entry.debt
        assert head.reserved_in_use == USED[pool] * GIB


class TestOneProcessInSeveralPools:
    @pytest.mark.parametrize("later", [False, True])
    def test_each_pool_is_credited_with_its_own_memory(
        self, store: StateStore, later: bool
    ) -> None:
        orch = split_orch(split_probe(), store)

        async def scenario() -> None:
            ids: dict[str, str] = {}
            for pool, gib in SIZES.items():
                pid = None if later else 9
                res = await orch.reserve(gib * GIB, "me", ttl_s=60.0, pool_id=pool, pid=pid)
                ids[pool] = res.reservation.reservation_id
                if later:
                    await orch.attribute_reservation(ids[pool], "me", pid=9)
            await orch.sweep()
            assert_each_pool_credited(orch, ids)
            for pool in SIZES:
                with pytest.raises(ReservationInvalid, match="counted twice"):
                    await orch.reserve(GIB, "you", ttl_s=60.0, pool_id=pool, pid=9)
                with pytest.raises(ReservationInvalid, match="counted twice"):
                    await orch.reserve(GIB, "you", ttl_s=60.0, pool_id=pool, cgroup=JOB)
                other = await orch.reserve(GIB, "you", ttl_s=60.0, pool_id=pool)
                with pytest.raises(ReservationInvalid, match="counted twice"):
                    await orch.attribute_reservation(other.reservation.reservation_id, "you", pid=9)

        run(scenario())

    def test_cgroup_and_process_targets_in_different_pools(self, store: StateStore) -> None:
        orch = split_orch(split_probe(), store)

        async def scenario() -> None:
            await orch.reserve(GIB, "me", ttl_s=60.0, pool_id="ram", cgroup=JOB)
            await orch.reserve(GIB, "me", ttl_s=60.0, pool_id="gpu0-vram", cgroup=JOB)
            await orch.reserve(GIB, "me", ttl_s=60.0, pool_id="gpu1-vram", pid=9)

        run(scenario())

    def test_the_holds_survive_a_restart(self, store: StateStore) -> None:
        probe, clock = split_probe(), ManualClock()
        orch = split_orch(probe, store, clock)

        async def scenario() -> None:
            ids = {}
            for pool, gib in SIZES.items():
                res = await orch.reserve(gib * GIB, "me", ttl_s=60.0, pool_id=pool, pid=9)
                ids[pool] = res.reservation.reservation_id
            sweeper, attributor = split_parts(probe)
            again, report = await recover(
                store=store,
                topology=SPLIT,
                driver=FakeDriver(boot_id=BOOT),
                sweeper=sweeper,
                cgroups=probe,
                specs=[],
                boot_id=BOOT,
                attributor=attributor,
                clock=clock,
            )
            assert set(report.restored_reservations) == set(ids.values())
            await again.sweep()
            assert_each_pool_credited(again, ids)
            with pytest.raises(ReservationInvalid, match="counted twice"):
                await again.reserve(GIB, "you", ttl_s=60.0, pool_id="ram", pid=9)

        run(scenario())

    def test_a_unified_pool_takes_one_claim_only(self, spark: SparkHost, store: StateStore) -> None:
        r = rig(spark, store)
        pid = spark.set(JOB, anon=GIB, gpu=GIB).pid

        async def scenario() -> None:
            await r.orch.reserve(GIB, "me", ttl_s=60.0, pid=pid)
            with pytest.raises(ReservationInvalid, match="counted twice"):
                await r.orch.reserve(GIB, "you", ttl_s=60.0, pid=pid)

        run(scenario())


def test_calibrate_takes_the_combined_peak(spark: SparkHost) -> None:
    phases = [
        {"anon": 30 * GIB, "gpu": GIB},  # loading: most host memory
        {"anon": 20 * GIB, "gpu": 36 * GIB},  # serving: most memory altogether
        {"anon": 5 * GIB, "gpu": 40 * GIB},  # most GPU memory
    ]
    spark.set(DOCKER, inactive=9 * GIB, **phases[0])
    spark.put(spark.cg / DOCKER[1:] / "memory.peak", str(100 * GIB))  # page cache: not evidence
    todo = iter(phases[1:])

    def next_phase(_seconds: float) -> None:
        spark.set(DOCKER, **next(todo))

    result = calibrate(
        SPARK,
        samples=3,
        cgroup=DOCKER,
        meminfo=spark.linux,
        cgroups=spark.groups,
        shared_gpus=spark.shared(),
        sleep=next_phase,
    )
    assert result.cgroup_peak_bytes == 56 * GIB
    assert (result.cgroup_working_set_bytes, result.cgroup_gpu_bytes) == (20 * GIB, 36 * GIB)
    assert result.gpu_problem is None


def test_calibrate_does_not_add_up_memory_that_moved(
    spark: SparkHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    spark.set(DOCKER, gpu=20 * GIB)
    move_before_host_read(spark, monkeypatch)
    result = calibrate(
        SPARK,
        samples=1,
        cgroup=DOCKER,
        meminfo=spark.linux,
        cgroups=spark.groups,
        shared_gpus=spark.shared(),
    )
    assert result.cgroup_peak_bytes == 20 * GIB
