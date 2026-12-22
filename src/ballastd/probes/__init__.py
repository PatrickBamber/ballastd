"""Host observation probes (memory, pressure, refaults, GPUs, cgroup dmem)."""

from __future__ import annotations

from ballastd.probes.amd_smi import AmdSmi
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.drm_fdinfo import DrmFdinfoProbe
from ballastd.probes.hardware import AllGpus, HardwareDetector, HardwareReport
from ballastd.probes.linux_uma import LinuxUMAProbe
from ballastd.probes.nvml import NvmlProbe
from ballastd.probes.protocol import (
    CgroupProbe,
    DmemProbe,
    DmemRegion,
    GpuMemory,
    GpuMemoryProbe,
    GpuProcessMemory,
    GpuProcessProbe,
    GpuVendor,
    MemInfo,
    MemInfoProbe,
    MemoryPressure,
    PressureProbe,
    PressureStall,
    RefaultCounters,
    RefaultProbe,
    ScopeMemory,
    ScopeState,
    WorkloadUsage,
    WorkloadUsageProbe,
)
from ballastd.probes.rocm_sysfs import RocmSysfsProbe
from ballastd.probes.usage import AmdGpuUsage, SharedGpuUsage

__all__ = [
    "AllGpus",
    "AmdGpuUsage",
    "AmdSmi",
    "CgroupProbe",
    "CgroupV2Probe",
    "DmemProbe",
    "DmemRegion",
    "DrmFdinfoProbe",
    "GpuMemory",
    "GpuMemoryProbe",
    "GpuProcessMemory",
    "GpuProcessProbe",
    "GpuVendor",
    "HardwareDetector",
    "HardwareReport",
    "LinuxUMAProbe",
    "MemInfo",
    "MemInfoProbe",
    "MemoryPressure",
    "NvmlProbe",
    "PressureProbe",
    "PressureStall",
    "RefaultCounters",
    "RefaultProbe",
    "RocmSysfsProbe",
    "ScopeMemory",
    "ScopeState",
    "SharedGpuUsage",
    "WorkloadUsage",
    "WorkloadUsageProbe",
]
