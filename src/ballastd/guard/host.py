"""One look at the host for the guard, on Linux, macOS and Windows.

RAM has to be read; every other figure is left ``None`` with a text in
:attr:`~ballastd.guard.model.HostReading.problems` when it cannot be.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Final

from ballastd import hostos
from ballastd.errors import PlatformUnsupportedError, ProbeError
from ballastd.guard.model import HostReading, HostSampler
from ballastd.probes.linux_uma import LinuxUMAProbe, count, reading
from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe, Runner, run_tool
from ballastd.probes.windows_memory import parse_physical_memory
from ballastd.win32 import Kernel32

__all__ = ["LinuxHost", "MacosHost", "WindowsHost", "for_this_system"]

_SYSCTL: Final = "/usr/sbin/sysctl"
_VM_STAT: Final = "/usr/bin/vm_stat"
_PAGES: Final = "vm.compressor_segment_pages_compressed"
_PAGES_LIMIT: Final = "vm.compressor_segment_pages_compressed_limit"
_BYTES: Final = "vm.compressor_bytes_used"
_SEGMENTS_LIMIT: Final = "vm.compressor_segment_limit"
_SEGMENT_BYTES: Final = "vm.compressor_segment_alloc_size"
_SWAP_PREFIX: Final = "vm.swapfileprefix"
_COMPRESSOR: Final = (_PAGES, _PAGES_LIMIT, _BYTES, _SEGMENTS_LIMIT, _SEGMENT_BYTES)
_SWAP_DIRECTORIES: Final = ("/System/Volumes/VM", "/private/var/vm")
_OCCUPIED: Final = "Pages occupied by compressor"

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


class _KeepVmStat:
    """Runs the tools, and remembers what ``vm_stat`` said last."""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner
        self.text = ""

    def __call__(self, argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        done = self._runner(argv, **options)
        if argv[0] == _VM_STAT:
            self.text = done.stdout
        return done


def _named_values(text: str) -> dict[str, str]:
    """``name: value`` lines of ``sysctl``; a name it does not have gets no line."""
    found = (line.partition(": ") for line in text.splitlines())
    return {name: value.strip() for name, separator, value in found if separator}


def _compressor_percent(values: dict[str, str]) -> float | None:
    """The higher of the two limits XNU has, as a percentage.

    The kernel publishes no count of segments in use. The bytes it holds against what all
    segments can hold is a lower bound of that share.
    """
    shares: list[float] = []

    def number(name: str) -> int | None:
        try:
            return count(values[name])
        except (KeyError, ValueError):
            return None

    pages, pages_limit = number(_PAGES), number(_PAGES_LIMIT)
    if pages is not None and pages_limit:
        shares.append(100 * pages / pages_limit)
    used, segments, size = number(_BYTES), number(_SEGMENTS_LIMIT), number(_SEGMENT_BYTES)
    if used is not None and segments and size:
        shares.append(100 * used / (segments * size))
    return min(100.0, max(shares)) if shares else None


class MacosHost:
    """``vm_stat`` and ``sysctl``: at most four tools per reading."""

    def __init__(
        self,
        runner: Runner = subprocess.run,
        *,
        clock: Clock = time.monotonic_ns,
        disk_usage: Callable[[str], Any] = shutil.disk_usage,
    ) -> None:
        self._vm_stat = _KeepVmStat(runner)
        self._probe = MacosUnifiedMemoryProbe(self._vm_stat)
        self._runner = runner
        self._clock = clock
        self._disk_usage = disk_usage

    def read_host(self) -> HostReading:
        memory = self._probe.read_meminfo()
        problems: list[str] = []
        swap_used = None
        if memory.swap_on_demand:
            swap_used = max(0, memory.swap_total - memory.swap_free)
        else:
            problems.append("swap use cannot be read")
        level = None
        try:
            level = self._probe.read_system_pressure().level
        except ProbeError:
            problems.append("the memory pressure level of the kernel cannot be read")
        values: dict[str, str] = {}
        try:
            done = run_tool([_SYSCTL, *_COMPRESSOR, _SWAP_PREFIX], self._runner)
            values = _named_values(done.stdout)
        except ProbeError:
            problems.append("the compressor counters cannot be read")
        compressor = _compressor_percent(values)
        if compressor is None:
            compressor = self._occupied_percent(memory.mem_total)
            problems.append(
                "the compressor has no readable limit; its share of RAM is used instead"
                if compressor is not None
                else "the use of the compressor cannot be read"
            )
        disk = self._swap_disk_free(values.get(_SWAP_PREFIX))
        if disk is None:
            problems.append("the free space for swap files cannot be read")
        return HostReading(
            at_ns=self._clock(),
            total=memory.mem_total,
            available=memory.mem_available,
            swap_used=swap_used,
            swap_disk_free=disk,
            compressor_percent=compressor,
            kernel_level=level,
            problems=tuple(problems),
        )

    def _occupied_percent(self, total: int) -> float | None:
        try:
            with reading("vm_stat"):
                page = count(self._vm_stat.text.partition("page size of ")[2].split()[0])
                for line in self._vm_stat.text.splitlines():
                    name, _, value = line.partition(":")
                    if name.strip() == _OCCUPIED:
                        pages = count(value.strip().removesuffix("."))
                        return min(100.0, 100 * pages * page / total)
        except ProbeError:
            return None
        return None

    def _swap_disk_free(self, prefix: str | None) -> int | None:
        directories = list(_SWAP_DIRECTORIES)
        if prefix and prefix.startswith("/"):
            directories.insert(0, str(PurePosixPath(prefix).parent))
        for directory in directories:
            try:
                return int(self._disk_usage(directory).free)
            except OSError:
                continue
        return None


class WindowsHost:
    """Physical memory and the commit limit. Windows says nothing usable about swap."""

    def __init__(self, api: Kernel32 | None = None, *, clock: Clock = time.monotonic_ns):
        self._api = api or Kernel32()
        self._clock = clock

    def read_host(self) -> HostReading:
        try:
            raw = self._api.physical_memory()
        except OSError as exc:
            raise ProbeError(f"cannot read physical memory: {exc}") from exc
        memory = parse_physical_memory(raw)
        problems: tuple[str, ...] = ()
        if raw.commit_of_process:
            problems = (
                "the commit figures may be those of a job limit on this process, not the system's",
            )
        return HostReading(
            at_ns=self._clock(),
            total=memory.mem_total,
            available=memory.mem_available,
            commit_limit=memory.commit_limit,
            commit_available=memory.commit_available,
            commit_of_process=raw.commit_of_process,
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
