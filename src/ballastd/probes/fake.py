"""Deterministic probe that serves values set by the test. Satisfies every probe protocol."""

from __future__ import annotations

from dataclasses import dataclass, field

from ballastd.probes.protocol import (
    DmemRegion,
    GpuMemory,
    MemInfo,
    MemoryPressure,
    PressureStall,
    RefaultCounters,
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

    def read_meminfo(self) -> MemInfo:
        return self.meminfo

    def read_memory_pressure(self) -> MemoryPressure:
        return self.pressure

    def read_refaults(self) -> RefaultCounters:
        return self.refaults

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        return self.gpus

    def discover_dmem_regions(self) -> tuple[DmemRegion, ...]:
        return self.dmem
