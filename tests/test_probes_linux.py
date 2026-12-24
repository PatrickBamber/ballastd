import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ballastd.errors import ProbeError
from ballastd.probes import (
    CgroupV2Probe,
    HardwareDetector,
    LinuxUMAProbe,
    NvmlProbe,
    RocmSysfsProbe,
)

BOOT = "01234567-0123-0123-0123-0123456789ab"


def put(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    put(root / "sys/kernel/random/boot_id", BOOT)
    put(
        root / "meminfo",
        "MemTotal: 999 kB\nMemAvailable: 432 kB\nSwapTotal: 9 kB\nSwapFree: 2 kB\n",
    )
    put(
        root / "pressure/memory",
        "some avg10=1.25 avg60=2 avg300=3 total=4\nfull avg10=0 avg60=0 avg300=1 total=2\n",
    )
    put(root / "vmstat", "pgmajfault 1\nworkingset_refault_anon 2\nworkingset_refault_file 3\n")
    return root


def test_proc(proc: Path) -> None:
    p = LinuxUMAProbe(proc)
    assert p.read_meminfo().mem_available == 432 * 1024
    assert p.read_meminfo().swap_free == 2048
    assert p.read_memory_pressure().some.avg10 == 1.25
    assert p.read_memory_pressure().full.total_us == 2
    assert p.read_refaults().workingset_refault_file == 3
    assert p.read_boot_id() == BOOT


@pytest.mark.parametrize(
    ("file", "method"),
    [
        ("meminfo", "read_meminfo"),
        ("pressure/memory", "read_memory_pressure"),
        ("vmstat", "read_refaults"),
        ("sys/kernel/random/boot_id", "read_boot_id"),
    ],
)
def test_bad_proc(proc: Path, file: str, method: str) -> None:
    read = getattr(LinuxUMAProbe(proc), method)
    put(proc / file, "bad")
    with pytest.raises(ProbeError):
        read()
    (proc / file).unlink()
    with pytest.raises(ProbeError):
        read()


def test_cgroup(proc: Path, tmp_path: Path) -> None:
    p = CgroupV2Probe(tmp_path, proc)
    put(tmp_path / "cgroup.controllers", "memory dmem")
    assert p.has_dmem
    put(tmp_path / "job/memory.current", "400")
    put(tmp_path / "job/cgroup.procs", "19")
    put(tmp_path / "job/cgroup.events", "populated 0")
    usage = p.read_workload_usage("job", "/job")
    assert usage.populated
    assert usage.usage == {}
    put(tmp_path / "job/memory.stat", "inactive_file 100\nactive_file 50\n")
    assert p.read_workload_usage("job", "/job").usage["host"] == 250
    put(tmp_path / "job/cgroup.procs", "")
    assert p.is_drained("/job")
    put(tmp_path / "job/cgroup.events", "populated 1")
    assert not p.is_drained("/job")
    put(tmp_path / "job/cgroup.events", "populated 2")
    with pytest.raises(ProbeError):
        p.is_drained("/job")
    put(proc / "19/stat", "19 (a ) b) S " + "0 " * 18 + "73 0 3")
    put(proc / "19/cgroup", "0::/job")
    process = p.identity(19)
    assert process.start_time_ticks == 73
    put(proc / "19/stat", "19 (b) S " + "0 " * 18 + "74 0 3")
    assert not p.is_alive(process)
    (proc / "19/stat").unlink()
    assert not p.is_alive(process)


@pytest.mark.parametrize("group", ["/", "/../x", "/x/../a", "/bad\0", "x", "//a", "/escape"])
def test_paths(tmp_path: Path, group: str) -> None:
    (tmp_path / "escape").symlink_to(tmp_path.parent)
    with pytest.raises(ProbeError):
        CgroupV2Probe(tmp_path).path(group)


@pytest.mark.usefixtures("simulated_linux")
def test_detect(proc: Path, tmp_path: Path) -> None:
    missing = NvmlProbe(Mock(side_effect=FileNotFoundError), use_nvml=False)
    detector = HardwareDetector(proc, tmp_path, nvidia=missing)
    assert detector.detect().topology.is_unified
    dev = tmp_path / "class/drm/card2/device"
    for key, val in zip(
        ("vram_total", "vram_used", "gtt_total", "gtt_used"), (100, 12, 80, 90), strict=True
    ):
        put(dev / f"mem_info_{key}", str(val))
    report = detector.detect()
    assert report.gpus[0].index == 2
    assert report.topology.pool_of("gtt0") == "ram"
    assert report.topology.pool_of("gpu0") == "gpu0-vram"
    put(dev / "mem_info_vram_used", "bad")
    with pytest.raises(ProbeError):
        RocmSysfsProbe(tmp_path).read_gpu_memory()
    assert detector.detect().warnings


def test_smi() -> None:
    runner = Mock(
        return_value=subprocess.CompletedProcess(
            [], 0, "0, GPU-a, 100, 70, 20, 10\n1, GPU-b, [N/A], [N/A], [N/A], [N/A]"
        )
    )
    p = NvmlProbe(runner, use_nvml=False)
    card, shared = p.read_gpu_memory()
    assert shared.shared_memory
    assert shared.index == 1
    assert card.vram_available == 20 * 1024**2
    assert runner.call_args.kwargs["timeout"] == 5
    runner.side_effect = [
        runner.return_value,
        subprocess.CompletedProcess([], 0, "GPU-a, 4, 10\nGPU-a, 4, 2"),
    ]
    rows = p.read_gpu_process_memory()
    assert [(r.pid, r.used_bytes) for r in rows] == [(4, 10 * 1024**2), (4, 2 * 1024**2)]
    runner.side_effect = None
    runner.return_value.returncode = 9
    assert p.read_gpu_memory() == ()
    runner.side_effect = subprocess.TimeoutExpired("query", 1)
    with pytest.raises(ProbeError):
        p.read_gpu_memory()


def test_native(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Mock()
    api.nvmlDeviceGetCount.return_value = 1
    api.nvmlDeviceGetUUID.return_value = b"GPU-a"
    api.nvmlDeviceGetMemoryInfo.return_value = Mock(total=100, free=30, reserved=10)
    api.nvmlDeviceGetComputeRunningProcesses.return_value = [Mock(pid=5, usedGpuMemory=60)]
    monkeypatch.setitem(__import__("sys").modules, "pynvml", api)
    p = NvmlProbe()
    assert p.read_gpu_memory()[0].vram_used == 60
    assert [(r.pid, r.used_bytes) for r in p.read_gpu_process_memory()] == [(5, 60)]
    assert api.nvmlShutdown.call_count == 2


def test_recursive_membership_and_removal(tmp_path: Path) -> None:
    p = CgroupV2Probe(tmp_path)
    with pytest.raises(ProbeError):
        p.scope_removed("/job")
    put(tmp_path / "cgroup.controllers", "memory")
    assert p.scope_removed("/job")
    put(tmp_path / "job/cgroup.procs", "20")
    put(tmp_path / "job/worker/cgroup.procs", "21\n22")
    assert not p.scope_removed("/job")
    assert p.scope_pids("/job") == (20, 21, 22)
    # A confirmed-removed scope (ENOENT + listing of a mounted root) is drained.
    assert p.is_drained("/missing")
    (tmp_path / "cgroup.controllers").unlink()
    with pytest.raises(ProbeError):
        p.is_drained("/missing")  # no mounted hierarchy: never "removed"


def test_missing_usage_is_not_a_removed_scope(proc: Path, tmp_path: Path) -> None:
    from ballastd.errors import ScopeGone  # noqa: PLC0415

    groups = CgroupV2Probe(tmp_path, proc)
    put(tmp_path / "cgroup.controllers", "memory")
    put(tmp_path / "job/cgroup.events", "populated 0")
    put(tmp_path / "job/cgroup.procs", "")
    with pytest.raises(ProbeError) as exc:
        groups.read_workload_usage("job", "/job")
    assert not isinstance(exc.value, ScopeGone)
    with pytest.raises(ScopeGone):
        groups.read_workload_usage("gone", "/gone")
