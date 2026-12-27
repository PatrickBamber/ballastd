"""macOS unified memory, read with the system's own ``sysctl`` and ``vm_stat``.

On Apple Silicon the CPU and the GPU allocate from one physical pool, so a host
is one ``unified`` pool of ``hw.memsize`` bytes. What a new allocation could
still obtain is the **lowest** of three estimates, clamped to ``[0, hw.memsize]``:

1. ``(free + speculative + max(inactive, purgeable)) pages``. Purgeable pages sit
   on the active or the inactive list, and ``vm_stat`` does not say on which.
   Counting only the larger of the two never counts a page twice. ``free`` does
   not include the speculative pages.
2. ``(free + purgeable + file-backed) pages``, as ``bcoord`` counts it.
3. ``kern.memorystatus_level`` percent of ``hw.memsize``.

The kernel has no ``MemAvailable``, so each of these can be too high in its own
way. The inactive list also holds anonymous pages, which have to be compressed
before their memory can be used again; the second estimate leaves them out. The
percentage of the kernel also counts memory that programs use now, so it is only
ever a bound. The minimum is what all three allow. The pool's safety floor covers
the rest.

The parsers are pure functions, tested on every OS. A missing, repeated or
malformed counter raises :class:`~ballastd.errors.ProbeError`; it is never read
as zero. The exception is the swap figure of :class:`~ballastd.probes.protocol.MemInfo`,
which is for people only: if it cannot be read, it is reported as absent and a
warning is logged once. No admission rests on it, because the guard of this host
reads swap itself (:mod:`ballastd.probes.macos_pressure`) and refuses if it cannot.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from pydantic import TypeAdapter

from ballastd.errors import ProbeError
from ballastd.lease import BootId
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.protocol import (
    GpuMemory,
    GpuVendor,
    MemInfo,
    PressureLevel,
    SwapCounters,
    SystemPressure,
)

__all__ = [
    "AVAILABLE_COUNTERS",
    "TOOL_ENV",
    "AppleGpuProbe",
    "MacosUnifiedMemoryProbe",
    "Runner",
    "VmStat",
    "available_bytes",
    "counter",
    "parse_swap_counters",
    "parse_swap_usage",
    "parse_vm_stat",
    "read_sysctl",
    "run_tool",
]

Runner = Callable[..., subprocess.CompletedProcess[str]]

_log = logging.getLogger(__name__)

_SYSCTL = "/usr/sbin/sysctl"
_VM_STAT = "/usr/bin/vm_stat"
_TOOL_TIMEOUT_S = 5.0

TOOL_ENV = {"LC_ALL": "C", "TZ": "UTC0"}
"""Fixed locale and time zone, so tool output never depends on the daemon's environment."""

AVAILABLE_COUNTERS = (
    "Pages free",
    "Pages inactive",
    "Pages speculative",
    "Pages purgeable",
    "File-backed pages",
)
"""``vm_stat`` rows that describe pages a new allocation could still obtain."""

_PAGE_SIZE_RE = re.compile(r"\(page size of ([0-9]+) bytes\)")
_SWAP_RE = re.compile(r"total = ([0-9]+)\.([0-9]{2})M +used = ([0-9]+)\.([0-9]{2})M +free = .*")
_LEVELS: Final[Mapping[str, PressureLevel]] = {"1": "normal", "2": "warning", "4": "critical"}
"""``kern.memorystatus_vm_pressure_level``, as in ``DISPATCH_MEMORYPRESSURE_*``."""
_PRESSURE = ("kern.memorystatus_vm_pressure_level", "kern.memorystatus_level")
"""Read together: ``sysctl -n`` prints one line for each, in this order."""


@dataclass(frozen=True, slots=True)
class VmStat:
    page_size: int | None
    """Page size named in the header (``None``: the header names none)."""
    available_pages: int
    """The lower of the two page estimates of the module docstring."""
    compressor_pages: int = 0
    """Physical pages that the compressor occupies."""


def counter(text: str, name: str) -> int:
    """The value of one ``vm_stat`` row, which has to be there exactly once."""
    values = [
        value.strip().removesuffix(".")
        for label, _, value in (line.partition(":") for line in text.splitlines())
        if label.strip() == name
    ]
    if len(values) != 1:
        raise ValueError(f"{'duplicate' if values else 'missing'} {name}")
    return count(values[0])


def parse_vm_stat(text: str) -> VmStat:
    """Parse ``vm_stat`` output; every one of :data:`AVAILABLE_COUNTERS` and
    ``Pages occupied by compressor`` is required once."""
    with reading("vm_stat"):
        header = _PAGE_SIZE_RE.search(text)
        free, inactive, speculative, purgeable, file_backed = (
            counter(text, name) for name in AVAILABLE_COUNTERS
        )
        return VmStat(
            page_size=None if header is None else count(header[1]),
            available_pages=min(
                free + speculative + max(inactive, purgeable), free + purgeable + file_backed
            ),
            compressor_pages=counter(text, "Pages occupied by compressor"),
        )


def parse_swap_usage(text: str) -> tuple[int, int]:
    """``(total, used)`` bytes of ``vm.swapusage``, which counts in hundredths of a MiB."""
    with reading("vm.swapusage"):
        match = _SWAP_RE.fullmatch(text.strip())
        if match is None:
            raise ValueError(text)
        whole, part, used, used_part = map(count, match.groups())
        total_bytes = (100 * whole + part) * 2**20 // 100
        return total_bytes, min(total_bytes, (100 * used + used_part) * 2**20 // 100)


def parse_swap_counters(text: str, page_size: int) -> SwapCounters:
    """Pages moved from and to swap files since the start, of ``vm_stat``."""
    with reading("vm_stat"):
        pages: dict[str, int] = {}
        for line in text.splitlines():
            name, _, value = line.partition(":")
            if name in ("Swapins", "Swapouts"):
                pages[name] = count(value.strip().removesuffix("."))
        return SwapCounters(
            in_bytes=pages["Swapins"] * page_size, out_bytes=pages["Swapouts"] * page_size
        )


def available_bytes(stat: VmStat, *, page_size: int, total: int, percent: int) -> int:
    """Obtainable bytes, clamped to ``[0, total]`` and to ``percent`` of ``total``, which is
    ``kern.memorystatus_level``.

    The counters are in units of the header's page size. If that differs from
    ``page_size`` one of the two is wrong, and neither is trusted.
    """
    if page_size <= 0 or total <= 0:
        raise ProbeError("macOS reported no physical memory or page size")
    if stat.page_size is not None and stat.page_size != page_size:
        raise ProbeError(
            f"vm_stat counts {stat.page_size}-byte pages but vm.pagesize is {page_size}"
        )
    if not 0 <= percent <= 100:
        raise ProbeError("kern.memorystatus_level is not a percentage")
    return max(0, min(total, stat.available_pages * page_size, total * percent // 100))


def run_tool(argv: list[str], runner: Runner) -> subprocess.CompletedProcess[str]:
    """Run a read-only system tool (absolute path, argv only, fixed environment)."""
    try:
        return runner(
            argv,
            capture_output=True,
            text=True,
            timeout=_TOOL_TIMEOUT_S,
            check=False,
            env=TOOL_ENV,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ProbeError(f"cannot run {argv[0]}") from exc


def _output(argv: list[str], runner: Runner) -> str:
    done = run_tool(argv, runner)
    if done.returncode != 0:
        raise ProbeError(f"{' '.join(argv)} exited with {done.returncode}")
    return done.stdout


def read_sysctl(name: str, runner: Runner) -> str:
    return _output([_SYSCTL, "-n", name], runner).strip()


def _positive_sysctl(name: str, runner: Runner) -> int:
    with reading(name):
        value = count(read_sysctl(name, runner))
        if value <= 0:
            raise ValueError(name)
        return value


class MacosUnifiedMemoryProbe:
    """``MemInfoProbe`` over ``sysctl`` and ``vm_stat``, plus the boot session id."""

    def __init__(self, runner: Runner = subprocess.run) -> None:
        self._runner = runner
        self._geometry: tuple[int, int] | None = None
        self._boot_id: str | None = None
        self._swap_unreadable = False

    def read_boot_id(self) -> str:
        """``kern.bootsessionuuid``: a new UUID on every boot, constant until the next."""
        if self._boot_id is None:
            with reading("kern.bootsessionuuid"):
                raw = read_sysctl("kern.bootsessionuuid", self._runner).lower()
                self._boot_id = TypeAdapter(BootId).validate_python(raw)
        return self._boot_id

    def _sizes(self) -> tuple[int, int]:
        """``(physical memory, page size)`` in bytes."""
        if self._geometry is None:
            self._geometry = (
                _positive_sysctl("hw.memsize", self._runner),
                _positive_sysctl("vm.pagesize", self._runner),
            )
        return self._geometry

    def read_swap_counters(self) -> SwapCounters:
        return parse_swap_counters(_output([_VM_STAT], self._runner), self._sizes()[1])

    def read_system_pressure(self) -> SystemPressure:
        """The kernel's own level, and the share of memory it counts as available."""
        text = _output([_SYSCTL, "-n", *_PRESSURE], self._runner)
        with reading("macOS memory pressure"):
            level, percent = (line.strip() for line in text.splitlines())
            return SystemPressure(level=_LEVELS[level], available_percent=count(percent))

    def _swap(self) -> tuple[int, int] | None:
        try:
            found = parse_swap_usage(read_sysctl("vm.swapusage", self._runner))
        except ProbeError:
            if not self._swap_unreadable:
                self._swap_unreadable = True
                _log.warning("swap cannot be read; it is left out of the memory figures")
            return None
        if self._swap_unreadable:
            self._swap_unreadable = False
            _log.warning("swap can be read again")
        return found

    def read_meminfo(self) -> MemInfo:
        """Total and available bytes, and swap as far as it can be read."""
        total, page_size = self._sizes()
        stat = parse_vm_stat(_output([_VM_STAT], self._runner))
        with reading("kern.memorystatus_level"):
            percent = count(read_sysctl("kern.memorystatus_level", self._runner))
        swap = self._swap()
        swap_total, swap_used = swap or (0, 0)
        with reading("macOS memory"):
            return MemInfo(
                mem_total=total,
                mem_available=available_bytes(
                    stat, page_size=page_size, total=total, percent=percent
                ),
                swap_total=swap_total,
                swap_free=swap_total - swap_used,
                swap_on_demand=swap is not None,
            )


class AppleGpuProbe:
    """The integrated GPU of an Apple Silicon host: it has no memory of its own."""

    def __init__(self, runner: Runner = subprocess.run) -> None:
        self._runner = runner

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        """One shared-memory GPU on Apple Silicon, none on an Intel Mac.

        ``hw.optional.arm64`` is 1 on Apple Silicon and does not exist on Intel.
        """
        arm = run_tool([_SYSCTL, "-n", "hw.optional.arm64"], self._runner)
        if arm.returncode != 0 or arm.stdout.strip() != "1":
            return ()
        name = read_sysctl("machdep.cpu.brand_string", self._runner)
        with reading("Apple GPU"):
            return (
                GpuMemory(
                    vendor=GpuVendor.APPLE,
                    index=0,
                    name=name or None,
                    shared_memory=True,
                    vram_total=0,
                    vram_used=0,
                ),
            )
