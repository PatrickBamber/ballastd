"""Deterministic probe that serves values set by the test. Satisfies every probe protocol."""

from __future__ import annotations

from dataclasses import dataclass, field

from ballastd.errors import ScopeGone
from ballastd.probes.protocol import (
    DmemRegion,
    GpuMemory,
    GpuProcessMemory,
    MemInfo,
    MemoryPressure,
    PressureStall,
    RefaultCounters,
    ScopeState,
    WorkloadUsage,
)

__all__ = ["FakeProbe"]

_GIB = 2**30
_CALM = PressureStall(avg10=0.0, avg60=0.0, avg300=0.0, total_us=0)


@dataclass
class FakeProbe:
    meminfo: MemInfo = field(
        default_factory=lambda: MemInfo(
            mem_total=64 * _GIB, mem_available=48 * _GIB, swap_total=0, swap_free=0
        )
    )
    pressure: MemoryPressure = field(default_factory=lambda: MemoryPressure(some=_CALM, full=_CALM))
    refaults: RefaultCounters = field(
        default_factory=lambda: RefaultCounters(
            workingset_refault_anon=0, workingset_refault_file=0, pgmajfault=0
        )
    )
    gpus: tuple[GpuMemory, ...] = ()
    dmem: tuple[DmemRegion, ...] = ()
    workload_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    """Per-workload per-domain usage; a workload absent here has no cgroup."""
    populated: dict[str, bool] = field(default_factory=dict)
    """cgroup path -> populated flag."""
    scope_states: dict[str, ScopeState] = field(default_factory=dict)
    """cgroup path -> forced :class:`ScopeState` (default: from ``populated``)."""
    gpu_processes: tuple[GpuProcessMemory, ...] = ()
    pid_groups: dict[int, str] = field(default_factory=dict)
    """pid -> cgroup path; a pid absent here no longer exists."""

    def read_meminfo(self) -> MemInfo:
        return self.meminfo

    def read_memory_pressure(self) -> MemoryPressure:
        return self.pressure

    def read_refaults(self) -> RefaultCounters:
        return self.refaults

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        return self.gpus

    def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
        return self.gpu_processes

    def group_of_pid(self, pid: int) -> str | None:
        return self.pid_groups.get(pid)

    def discover_dmem_regions(self) -> tuple[DmemRegion, ...]:
        return self.dmem

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        if workload_id not in self.workload_usage:
            raise ScopeGone(f"no cgroup for workload {workload_id}")
        return WorkloadUsage(
            workload_id=workload_id,
            cgroup_path=cgroup_path,
            usage=self.workload_usage[workload_id],
            populated=self.is_populated(cgroup_path),
        )

    def is_populated(self, cgroup_path: str) -> bool:
        return self.populated.get(cgroup_path, False)

    def scope_state(self, cgroup_path: str) -> ScopeState:
        if cgroup_path in self.scope_states:
            return self.scope_states[cgroup_path]
        return ScopeState.POPULATED if self.is_populated(cgroup_path) else ScopeState.RELEASED
