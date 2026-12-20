"""Probe protocols and the data they return.

Each source of truth gets its own narrow protocol so implementations stay
independent and individually fakeable:

======================  ==============================================  =========
Protocol                Source                                          Impl.
======================  ==============================================  =========
``MemInfoProbe``        ``/proc/meminfo``                               M2
``PressureProbe``       ``/proc/pressure/memory`` (PSI)                 M2
``RefaultProbe``        ``/proc/vmstat`` workingset/major faults        M2
``GpuMemoryProbe``      NVML (NVIDIA) or AMD sysfs (``mem_info_*``)     M2
``DmemProbe``           cgroup v2 ``dmem.capacity`` discovery           M2
``WorkloadUsageProbe``  per-workload cgroup ``memory.current``,         M2
                        ``dmem.current``, NVML per-process VRAM,
                        AMD ``fdinfo`` VRAM/GTT
``CgroupProbe``         cgroup v2 ``cgroup.events`` ``populated``       M2
======================  ==============================================  =========

A daemon sweep reads pool availability (meminfo/GPU) and every launched
workload's usage at one instant and hands the result to the ledger as one
:class:`ballastd.ledger.ProbeSweep`.

Release verification is **cgroup-scoped**: a workload's memory is released
only when its cgroup is no longer populated (no process left, including
orphaned worker children), not when its main PID exits.

All byte quantities are integer bytes; pressure averages are percentages.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Protocol, Self, runtime_checkable

from pydantic import BeforeValidator, Field, model_validator
from pydantic.types import Strict

from ballastd.lease import CgroupPath
from ballastd.strict import ByteCount, FrozenMap, Identifier, SafeText, StrictModel, enum_input

__all__ = [
    "CgroupProbe",
    "DmemProbe",
    "DmemRegion",
    "GpuMemory",
    "GpuMemoryProbe",
    "GpuVendor",
    "MemInfo",
    "MemInfoProbe",
    "MemoryPressure",
    "PressureProbe",
    "PressureStall",
    "RefaultCounters",
    "RefaultProbe",
    "WorkloadUsage",
    "WorkloadUsageProbe",
]

_Count = Annotated[int, Strict(), Field(ge=0)]
_Percent = Annotated[float, Strict(), Field(ge=0, le=100)]


class MemInfo(StrictModel):
    mem_total: ByteCount
    mem_available: ByteCount
    swap_total: ByteCount
    swap_free: ByteCount

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        if self.mem_available > self.mem_total:
            raise ValueError("mem_available exceeds mem_total")
        if self.swap_free > self.swap_total:
            raise ValueError("swap_free exceeds swap_total")
        return self


class PressureStall(StrictModel):
    """One PSI line (``some`` or ``full``)."""

    avg10: _Percent
    avg60: _Percent
    avg300: _Percent
    total_us: _Count


class MemoryPressure(StrictModel):
    some: PressureStall
    full: PressureStall


class RefaultCounters(StrictModel):
    """Monotonic counters from ``/proc/vmstat``; callers diff successive samples."""

    workingset_refault_anon: _Count
    workingset_refault_file: _Count
    pgmajfault: _Count


class GpuVendor(StrEnum):
    NVIDIA = "nvidia"
    AMD = "amd"


class GpuMemory(StrictModel):
    vendor: Annotated[GpuVendor, Field(strict=False), BeforeValidator(enum_input)]
    index: _Count
    uuid: SafeText | None = None
    pci_bus_id: SafeText | None = None
    vram_total: ByteCount
    vram_used: ByteCount
    vram_reserved: ByteCount = 0
    """Driver-reserved VRAM (NVML ``reserved``); never available to workloads."""
    gtt_total: ByteCount | None = None
    """AMD only (``mem_info_gtt_total``)."""
    gtt_used: ByteCount | None = None
    """AMD only. May transiently exceed ``gtt_total`` under TTM overcommit; not an error."""

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        if self.vram_used + self.vram_reserved > self.vram_total:
            raise ValueError("vram_used + vram_reserved exceeds vram_total")
        if (self.gtt_total is None) != (self.gtt_used is None):
            raise ValueError("gtt_total and gtt_used must be given together")
        if self.gtt_total is not None and self.vendor is not GpuVendor.AMD:
            raise ValueError("gtt counters are AMD-only")
        return self

    @property
    def vram_available(self) -> int:
        """VRAM a new allocation could still obtain (excludes driver reservation)."""
        return self.vram_total - self.vram_reserved - self.vram_used


class DmemRegion(StrictModel):
    """A cgroup v2 device-memory region, e.g. ``drm/0000:03:00.0/vram0``."""

    name: SafeText
    capacity_bytes: ByteCount


class WorkloadUsage(StrictModel):
    """Memory attributed to one workload's cgroup, per memory domain, at one instant."""

    workload_id: Identifier
    cgroup_path: CgroupPath
    usage: FrozenMap[Identifier, ByteCount]
    populated: bool
    """``cgroup.events`` ``populated``: any process (incl. orphaned children) remains."""


@runtime_checkable
class MemInfoProbe(Protocol):
    def read_meminfo(self) -> MemInfo: ...


@runtime_checkable
class PressureProbe(Protocol):
    def read_memory_pressure(self) -> MemoryPressure: ...


@runtime_checkable
class RefaultProbe(Protocol):
    def read_refaults(self) -> RefaultCounters: ...


@runtime_checkable
class GpuMemoryProbe(Protocol):
    def read_gpu_memory(self) -> tuple[GpuMemory, ...]: ...


@runtime_checkable
class DmemProbe(Protocol):
    def discover_dmem_regions(self) -> tuple[DmemRegion, ...]:
        """Regions from ``dmem.capacity``; empty if the kernel lacks the dmem controller."""
        ...


@runtime_checkable
class WorkloadUsageProbe(Protocol):
    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        """Usage of every process in the workload's cgroup, attributed to memory domains."""
        ...


@runtime_checkable
class CgroupProbe(Protocol):
    def is_populated(self, cgroup_path: str) -> bool:
        """True while any process remains in the cgroup (or its descendants)."""
        ...
