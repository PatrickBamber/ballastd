"""Host observation probes (memory, pressure, refaults, GPUs, cgroup dmem)."""

from __future__ import annotations

from ballastd.probes.amd_smi import AmdSmi
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.drm_fdinfo import DrmFdinfoProbe
from ballastd.probes.hardware import AllGpus, HardwareDetector, HardwareReport
from ballastd.probes.linux_uma import LinuxUMAProbe
from ballastd.probes.macos_private import MacosPrivateMemory
from ballastd.probes.macos_uma import AppleGpuProbe, MacosUnifiedMemoryProbe
from ballastd.probes.nvml import NvmlProbe
from ballastd.probes.process_group import ProcessGroupProbe
from ballastd.probes.protocol import (
    CgroupProbe,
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
from ballastd.probes.windows_gpu import WindowsGpuProbe
from ballastd.probes.windows_jobs import WindowsJobProbe
from ballastd.probes.windows_memory import WindowsMemoryProbe

__all__ = [
    "AllGpus",
    "AmdGpuUsage",
    "AmdSmi",
    "AppleGpuProbe",
    "CgroupProbe",
    "CgroupV2Probe",
    "DrmFdinfoProbe",
    "GpuMemory",
    "GpuMemoryProbe",
    "GpuProcessMemory",
    "GpuProcessProbe",
    "GpuVendor",
    "HardwareDetector",
    "HardwareReport",
    "LinuxUMAProbe",
    "MacosPrivateMemory",
    "MacosUnifiedMemoryProbe",
    "MemInfo",
    "MemInfoProbe",
    "MemoryPressure",
    "NvmlProbe",
    "PressureProbe",
    "PressureStall",
    "ProcessGroupProbe",
    "RefaultCounters",
    "RefaultProbe",
    "RocmSysfsProbe",
    "ScopeMemory",
    "ScopeState",
    "SharedGpuUsage",
    "WindowsGpuProbe",
    "WindowsJobProbe",
    "WindowsMemoryProbe",
    "WorkloadUsage",
    "WorkloadUsageProbe",
]
