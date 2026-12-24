"""What ``/status`` and ``optimise`` tell people about memory: levels, advice and figures.

None of it enters a decision of the daemon.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ballastd.cli import _human_optimise_plan, _human_status
from ballastd.errors import ProbeError
from ballastd.ledger import PoolHeadroom
from ballastd.metrics import kv_cache_reservation
from ballastd.orchestrator.advice import (
    AdvisedPool,
    AdvisedWorkload,
    Level,
    advise,
    pool_level,
    suggested_charge,
    worst_level,
)
from ballastd.orchestrator.sweep import MemorySplit
from ballastd.probes import LinuxUMAProbe, SharedGpuUsage
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import GpuMemory, GpuProcessMemory, GpuVendor
from tests.test_amd_usage import CARD_A, JOB, AmdHost, fdinfo, identity

GIB = 2**30
GB10 = GpuMemory(vendor=GpuVendor.NVIDIA, index=0, vram_total=0, vram_used=0, shared_memory=True)


def pool(free: int | None, *, capacity: int = 100, floor: int = 5, debt: int = 0) -> PoolHeadroom:
    """Figures in GiB."""
    available = None if free is None else (free + debt) * GIB
    return PoolHeadroom("unified", floor * GIB, available, 0, debt * GIB, capacity=capacity * GIB)


@pytest.mark.parametrize(
    ("free", "starting", "complete", "level"),
    [
        (None, False, True, "unknown"),
        (50, False, True, "roomy"),
        (10, False, True, "roomy"),
        (9, False, True, "low"),
        (9, True, True, "low"),
        (4, False, True, "low"),
        (4, True, True, "settling"),
        (4, False, False, "settling"),
        (0, False, True, "low"),
        (-1, False, True, "over"),
        (-1, True, True, "settling"),
        (-1, False, False, "settling"),
    ],
)
def test_the_level_of_a_pool(
    free: int | None, level: Level, *, starting: bool, complete: bool
) -> None:
    assert pool_level(pool(free), starting=starting, complete=complete) == level


def test_the_worst_level_of_the_pools() -> None:
    assert worst_level(()) == "unknown"
    assert worst_level(("roomy", "unknown")) == "unknown"
    assert worst_level(("low", "settling", "roomy")) == "low"
    assert worst_level(("low", "over", "settling")) == "over"


@pytest.mark.parametrize(
    ("peak", "charge"),
    [(0, 0), (1, 1), (10 * GIB, 11), (10 * GIB + 1, 12), (61 * GIB, 68)],
)
def test_the_suggested_charge_is_a_tenth_above_the_peak(peak: int, charge: int) -> None:
    assert suggested_charge(peak) == charge * GIB


def workload(charge: int, peak: float, **fields: Any) -> AdvisedWorkload:
    values: dict[str, Any] = {
        "workload_id": "llm-1",
        "spec_name": "llm",
        "charges": {"unified": charge * GIB},
        "peak": {"unified": round(peak * GIB)},
        "running": True,
        "observed_s": 600.0,
        "fully_measured": True,
        **fields,
    }
    return AdvisedWorkload(**values)


def test_a_workload_far_below_its_size_is_oversized() -> None:
    (found,) = advise((), [workload(40, 20)])
    assert (found.kind, found.spec_name, found.pool) == ("oversized", "llm", "unified")
    assert (found.bytes, found.suggested_bytes) == (40 * GIB, 22 * GIB)
    assert found.reason == (
        "llm used at most 20 of its 40 GiB in 10 min, so 22 GiB would be enough"
    )


@pytest.mark.parametrize(
    "quiet",
    [
        workload(40, 20, observed_s=599.0),
        workload(40, 20, fully_measured=False),
        workload(40, 20, running=False),
        workload(40, 0),
        workload(68, 61.66),
        workload(20, 16.4),  # 1 GiB spare, 2 are needed
        workload(100, 83),  # 8 GiB spare are less than a tenth
    ],
)
def test_advice_is_not_eager(quiet: AdvisedWorkload) -> None:
    assert advise((), [quiet]) == ()


def test_a_workload_above_its_size_is_undersized_at_once() -> None:
    (found,) = advise((), [workload(11, 11.43, observed_s=0, fully_measured=False)])
    assert (found.kind, found.bytes, found.suggested_bytes) == ("undersized", 11 * GIB, 13 * GIB)
    assert found.reason == "llm used 11.4 GiB, more than its 11 GiB. Set its size to 13 GiB"
    assert advise((), [workload(11, 11.05)]) == ()


@pytest.mark.parametrize(
    ("debt", "typical", "reason"),
    [
        (30, 95.0, "30 of its 40 GiB is not loaded yet. A start usually takes 95 s"),
        (30, 300.0, "30 of its 40 GiB is not loaded yet. A start usually takes 5 min"),
        (0, None, "its memory is loaded"),
    ],
)
def test_a_start_is_explained(debt: int, typical: float | None, reason: str) -> None:
    starting = workload(
        40,
        0,
        running=False,
        starting=True,
        debt={"unified": debt * GIB},
        typical_start_s=typical,
    )
    (found,) = advise((), [starting])
    assert (found.kind, found.bytes) == ("settling", debt * GIB)
    assert found.reason == f"llm is still starting: {reason}"


def test_what_is_said_about_a_pool() -> None:
    over = AdvisedPool(pool(-3, floor=6, debt=10), "over", cache=2 * GIB)
    kinds = advise([over], [])
    assert [a.kind for a in kinds] == ["over", "floor", "cache"]
    assert kinds[0].reason == (
        "3 GiB too little memory: 10 GiB is still promised to workloads, but only 7 GiB is "
        "free. 93 GiB is unattributed"
    )
    assert [a.bytes for a in kinds] == [3 * GIB, 6 * GIB, 2 * GIB]
    assert advise([AdvisedPool(pool(50), "roomy", cache=GIB - 1)], []) == ()
    graphics = AdvisedPool(pool(2), "low", graphics=True)
    (floor,) = advise([graphics], [])
    assert floor.reason == (
        "5 GiB of graphics memory (unified) is always kept back so this computer stays usable"
    )
    assert advise([AdvisedPool(pool(2, floor=0), "low")], []) == ()


@pytest.mark.parametrize(
    ("argv", "amount"),
    [
        (["--kv-cache-memory-bytes", "21474836480"], 20 * GIB),
        (["--kv-cache-memory-bytes=20G"], 20 * GIB),
        (["--kv_cache_memory_bytes", "20GiB"], 20 * GIB),
        (["--kv-cache-memory-bytes", "20g"], 20 * 1000**3),
        (["--kv-cache-memory-bytes", "1.5g"], 1_500_000_000),
        (["--kv-cache-memory-bytes", "512M"], 512 * 2**20),
        (["--kv-cache-memory-bytes", "2k"], 2000),
        (["--kv-cache-memory-bytes", "1T"], 2**40),
        (["--kv-cache-memory-bytes", "1G", "--kv-cache-memory-bytes=2G"], 2 * GIB),
        (["--kv-cache-memory-bytes", "1.5G"], None),
        (["--kv-cache-memory-bytes", "much"], None),
        (["--kv-cache-memory-bytes"], None),
        (["--kv-cache-memory-bytes", "9" * 30], None),
        (["--kv-cache-memory-bytes", "90000000T"], None),
        (["--kv-cache-memory", "1G"], None),
        (["vllm", "serve"], None),
        ([], None),
    ],
)
def test_the_kv_cache_reservation_in_a_command(argv: list[str], amount: int | None) -> None:
    assert kv_cache_reservation(["vllm", "serve", *argv] if argv else argv) == amount


@dataclass
class Slow(FakeProbe):
    """A driver whose next reads fail, each after ``takes`` seconds."""

    failures: int = 0
    takes: float = 0.0
    now: float = 0.0
    reads: list[float] = field(default_factory=list)

    def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
        self.reads.append(self.now)
        if self.failures:
            self.failures -= 1
            self.now += self.takes
            raise ProbeError("NVIDIA inspection failed")
        return super().read_gpu_process_memory()


@pytest.mark.parametrize(
    ("failures", "takes", "reads", "complete"),
    [(1, 0.1, 2, True), (2, 0.1, 2, False), (1, 5.0, 1, False), (0, 0.0, 1, True)],
)
def test_a_gpu_driver_that_fails_is_asked_once_more_if_there_is_time(
    failures: int, takes: float, reads: int, *, complete: bool
) -> None:
    row = GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=0, pid=1, used_bytes=GIB)
    probe = Slow(gpus=(GB10,), gpu_processes=(row,), failures=failures, takes=takes)
    usage = SharedGpuUsage(probe, probe, lambda _: "/job", clock=lambda: probe.now)
    reading = usage.read()
    assert (len(probe.reads), reading.problem is None) == (reads, complete)
    assert reading.scope_bytes("/job") == (GIB if complete else 0)
    assert reading.present is complete


def test_the_file_cache_is_read_with_the_available_memory(tmp_path: Path) -> None:
    lines = "MemTotal: 100 kB\nMemAvailable: 50 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n"
    (tmp_path / "meminfo").write_text(lines)
    assert LinuxUMAProbe(tmp_path).read_meminfo().file_cache is None
    (tmp_path / "meminfo").write_text(f"{lines}Inactive(file): 7 kB\n")
    assert LinuxUMAProbe(tmp_path).read_meminfo().file_cache == 7 * 1024


@pytest.mark.linux
def test_the_memory_of_a_workload_on_a_graphics_card_is_told_apart(tmp_path: Path) -> None:
    host = AmdHost(tmp_path)
    host.card(1, CARD_A, used=8 * GIB)
    host.scope(JOB, GIB)
    sweeper = host.sweeper()
    reading = sweeper.read({"w": identity(JOB)})
    assert reading.split["w"] == MemorySplit(gpu_bytes=0, host_bytes=GIB)
    host.process(10, JOB, fdinfo(1, "8 GiB"))
    reading = sweeper.read({"w": identity(JOB), "unbound": None})
    assert reading.split["w"] == MemorySplit(gpu_bytes=8 * GIB, host_bytes=GIB)
    assert reading.split["unbound"] == MemorySplit()
    assert reading.cache == {}


STATUS: dict[str, Any] = {
    "version": "0.5.3",
    "driver": "fake",
    "generation": 3,
    "pools": [
        {
            "pool": "unified",
            "kind": "unified",
            "observed_available_bytes": 40 * GIB,
            "floor_bytes": 6 * GIB,
            "debt_bytes": 30 * GIB,
            "headroom_bytes": 10 * GIB,
            "level": "settling",
            "settling_bytes": 30 * GIB,
        }
    ],
    "measurement_problem": "NVIDIA inspection failed",
    "workloads": [
        {
            "workload_id": "llm-1",
            "state": "starting",
            "owner": "me",
            "charges": {"gpu0": 40 * GIB},
            "starting_for_s": 30.0,
            "typical_start_s": 300.0,
            "memory": {"gpu_bytes": 10 * GIB, "host_bytes": None, "kv_cache_bytes": 20 * GIB},
        }
    ],
    "leases": [],
    "psi": {"enabled": False},
}


def test_status_shows_the_new_figures_briefly() -> None:
    shown = _human_status(STATUS)
    assert "level=settling settling=30.00GiB" in shown
    assert "GPU memory not fully measured: NVIDIA inspection failed" in shown
    assert "starting for 30 s, usually 5 min" in shown
    assert "memory: gpu=10.00GiB kv_cache_reserved=20.00GiB" in shown


def test_status_of_an_older_daemon_is_shown_as_before() -> None:
    older_pool = {
        k: v for k, v in STATUS["pools"][0].items() if k not in ("level", "settling_bytes")
    }
    older_workload = {
        k: v
        for k, v in STATUS["workloads"][0].items()
        if k in ("workload_id", "state", "owner", "charges")
    }
    older = {**STATUS, "pools": [older_pool], "workloads": [older_workload]}
    del older["measurement_problem"]
    shown = _human_status(older)
    assert not any(word in shown for word in ("level=", "settling=", "memory:", "starting for"))


def test_optimise_shows_the_level_and_the_advice() -> None:
    plan = {"reclaim": [], "kept": [], "level": "low", "advice": [{"reason": "Short and clear"}]}
    assert _human_optimise_plan(plan).splitlines() == [
        "nothing to optimise",
        "memory: low",
        "note  Short and clear",
    ]
    assert _human_optimise_plan({"reclaim": [], "kept": []}) == "nothing to optimise"


def test_overcommit_advice_separates_outstanding_reservations() -> None:
    ph = PoolHeadroom(
        "unified",
        6 * GIB,
        19 * GIB,
        0,
        10 * GIB,
        reserved=24 * GIB,
        capacity=122 * GIB,
        attributed=24 * GIB,
        reserved_in_use=GIB,
    )
    reason = advise([AdvisedPool(ph, "over")], [])[0].reason
    assert "10 GiB is still promised to workloads" in reason
    assert "23 GiB is held by reservations" in reason
