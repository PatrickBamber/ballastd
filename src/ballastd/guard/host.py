"""One look at the host for the guard, on Linux, macOS and Windows.

RAM has to be read; every other figure is left ``None`` with a text in
:attr:`~ballastd.guard.model.HostReading.problems` when it cannot be.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from ballastd import hostos
from ballastd.errors import PlatformUnsupportedError, ProbeError
from ballastd.guard.model import HostReading, HostSampler
from ballastd.guard.windows import GuardKernel32
from ballastd.probes.linux_uma import LinuxUMAProbe
from ballastd.probes.macos_pressure import DiskUsage, MacosPressureProbe
from ballastd.probes.macos_sysctl import MacosSysctl, SysctlReader
from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe, Runner
from ballastd.probes.protocol import HostPressure, HostSignal
from ballastd.probes.windows_memory import parse_physical_memory

__all__ = ["LinuxHost", "MacosHost", "WindowsHost", "for_this_system"]

_PROBLEMS: Final[tuple[tuple[HostSignal, str], ...]] = (
    ("level", "the memory pressure level of the kernel cannot be read"),
    ("swap", "swap use cannot be read"),
    ("disk", "the free space for swap files cannot be read"),
)

Clock = Callable[[], int]


class LinuxHost:
    """``/proc``: meminfo and pressure stall information. Limits of a container are not read."""

    def __init__(self, proc_root: Path = Path("/proc"), *, clock: Clock = time.monotonic_ns):
        self._probe = LinuxUMAProbe(proc_root)
        self._clock = clock

    def read_host(self) -> HostReading:
        memory = self._probe.read_meminfo()
        problems: tuple[str, ...] = ()
        some = full = None
        try:
            stall = self._probe.read_memory_pressure()
        except ProbeError:
            problems = ("pressure stall information cannot be read",)
        else:
            some, full = stall.some.avg10, stall.full.avg10
        return HostReading(
            at_ns=self._clock(),
            total=memory.mem_total,
            available=min(memory.mem_available, memory.mem_total),
            swap_used=max(0, memory.swap_total - memory.swap_free),
            psi_some=some,
            psi_full=full,
            problems=problems,
        )


class MacosHost:
    """The kernel's figures, read in this process, and ``vm_stat`` for the available memory.

    The compressor's use is the share of its segments that is used. Where this macOS has no
    such figure, the share of RAM that the compressor occupies stands in for it.
    """

    def __init__(
        self,
        runner: Runner = subprocess.run,
        *,
        sysctl: SysctlReader | None = None,
        clock: Clock = time.monotonic_ns,
        disk: Callable[[str], DiskUsage] = shutil.disk_usage,
        listdir: Callable[[str], list[str]] = os.listdir,
    ) -> None:
        sysctl = sysctl or MacosSysctl()
        self._memory = MacosUnifiedMemoryProbe(runner, sysctl)
        self._pressure = MacosPressureProbe(runner, sysctl=sysctl, disk=disk, listdir=listdir)
        self._clock = clock

    def read_host(self) -> HostReading:
        memory = self._memory.read_meminfo()
        problems: list[str] = []
        try:
            found = self._pressure.read_host_pressure(details=False)
        except ProbeError:
            found = HostPressure(mem_total=memory.mem_total)
            problems.append("the memory pressure figures of the kernel cannot be read")
        else:
            problems += [text for signal, text in _PROBLEMS if signal in found.errors]
        compressor = None
        if found.segments_used is not None and found.segments_limit:
            compressor = min(100.0, 100 * found.segments_used / found.segments_limit)
        else:
            compressor = self._occupied_percent(memory.mem_total)
            problems.append(
                "the compressor has no readable limit; its share of RAM is used instead"
                if compressor is not None
                else "the use of the compressor cannot be read"
            )
        return HostReading(
            at_ns=self._clock(),
            total=memory.mem_total,
            available=memory.mem_available,
            swap_used=found.swap_used,
            swap_disk_free=found.vm_free,
            compressor_percent=compressor,
            kernel_level=found.level,
            problems=tuple(problems),
        )

    def _occupied_percent(self, total: int) -> float | None:
        try:
            occupied = self._pressure.read_host_pressure().compressor_bytes
        except ProbeError:
            return None
        return None if occupied is None else min(100.0, 100 * occupied / total)


class WindowsHost:
    """Physical memory and the commit limit. Windows says nothing usable about swap."""

    def __init__(self, api: GuardKernel32 | None = None, *, clock: Clock = time.monotonic_ns):
        self._api = api or GuardKernel32()
        self._clock = clock

    def read_host(self) -> HostReading:
        try:
            found = self._api.guard_memory()
        except OSError as exc:
            raise ProbeError(f"cannot read physical memory: {exc}") from exc
        memory = parse_physical_memory(found.physical)
        problems: tuple[str, ...] = ()
        if found.commit_of_process:
            problems = (
                "the commit figures may be those of a job limit on this process, not the system's",
            )
        return HostReading(
            at_ns=self._clock(),
            total=memory.mem_total,
            available=memory.mem_available,
            commit_limit=memory.commit_limit,
            commit_available=memory.commit_available,
            commit_of_process=found.commit_of_process,
            problems=problems,
        )


def for_this_system() -> HostSampler:
    if hostos.is_linux():
        return LinuxHost()
    if hostos.is_macos():
        return MacosHost()
    if hostos.is_windows():
        return WindowsHost()
    raise PlatformUnsupportedError("the memory guard needs Linux, macOS or Windows")
