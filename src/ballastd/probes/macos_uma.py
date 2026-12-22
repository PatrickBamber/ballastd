"""macOS unified memory, read with the system's own ``sysctl`` and ``vm_stat``.

On Apple Silicon the CPU and the GPU allocate from one physical pool, so a host
is one ``unified`` pool of ``hw.memsize`` bytes. What a new allocation could
still obtain is::

    (free + speculative + max(inactive, purgeable) pages) * page size

clamped to ``[0, hw.memsize]``. Purgeable pages sit on the active or the inactive
list, and ``vm_stat`` does not say on which. Counting only the larger of the two
never counts a page twice. ``free`` does not include the speculative pages.

The kernel has no ``MemAvailable``: this is an estimate. Inactive pages may have
to be compressed or written back first. The pool's safety floor covers that.

The parsers are pure functions, tested on every OS. A missing, repeated or
malformed counter raises :class:`~ballastd.errors.ProbeError`; it is never read
as zero.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import TypeAdapter

from ballastd.errors import ProbeError
from ballastd.lease import BootId
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.protocol import GpuMemory, GpuVendor, MemInfo

__all__ = [
    "AVAILABLE_COUNTERS",
    "TOOL_ENV",
    "AppleGpuProbe",
    "MacosUnifiedMemoryProbe",
    "Runner",
    "VmStat",
    "available_bytes",
    "parse_vm_stat",
    "read_sysctl",
    "read_unix_sockets",
    "run_tool",
]

Runner = Callable[..., subprocess.CompletedProcess[str]]

_SYSCTL = "/usr/sbin/sysctl"
_VM_STAT = "/usr/bin/vm_stat"
_NETSTAT = "/usr/sbin/netstat"
_TOOL_TIMEOUT_S = 5.0

TOOL_ENV = {"LC_ALL": "C", "TZ": "UTC0"}
"""Fixed locale and time zone, so tool output never depends on the daemon's environment."""

AVAILABLE_COUNTERS = ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable")
"""``vm_stat`` rows that describe pages a new allocation could still obtain."""

_PAGE_SIZE_RE = re.compile(r"\(page size of ([0-9]+) bytes\)")


@dataclass(frozen=True, slots=True)
class VmStat:
    page_size: int | None
    """Page size named in the header (``None``: the header names none)."""
    available_pages: int
    """Obtainable pages, each counted once."""


def parse_vm_stat(text: str) -> VmStat:
    """Parse ``vm_stat`` output; every one of :data:`AVAILABLE_COUNTERS` is required once."""
    with reading("vm_stat"):
        header = _PAGE_SIZE_RE.search(text)
        pages: dict[str, int] = {}
        for line in text.splitlines():
            name, _, value = line.partition(":")
            name = name.strip()
            if name not in AVAILABLE_COUNTERS:
                continue
            if name in pages:
                raise ValueError(f"duplicate {name}")
            pages[name] = count(value.strip().removesuffix("."))
        return VmStat(
            page_size=None if header is None else count(header[1]),
            available_pages=pages["Pages free"]
            + pages["Pages speculative"]
            + max(pages["Pages inactive"], pages["Pages purgeable"]),
        )


def available_bytes(stat: VmStat, *, page_size: int, total: int) -> int:
    """Obtainable bytes, clamped to ``[0, total]``.

    The counters are in units of the header's page size. If that differs from
    ``page_size`` one of the two is wrong, and neither is trusted.
    """
    if page_size <= 0 or total <= 0:
        raise ProbeError("macOS reported no physical memory or page size")
    if stat.page_size is not None and stat.page_size != page_size:
        raise ProbeError(
            f"vm_stat counts {stat.page_size}-byte pages but vm.pagesize is {page_size}"
        )
    return max(0, min(total, stat.available_pages * page_size))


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


def read_unix_sockets(runner: Runner = subprocess.run) -> frozenset[str]:
    """The paths of all bound Unix sockets, also of those that nobody listens on."""
    rows = _output([_NETSTAT, "-an", "-f", "unix"], runner).splitlines()
    if not any(row.split()[-1:] == ["Addr"] for row in rows):
        raise ProbeError("netstat lists no Unix sockets")
    return frozenset(row.split(maxsplit=8)[8] for row in rows if len(row.split()) > 8)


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

    def read_boot_id(self) -> str:
        """``kern.bootsessionuuid``: a new UUID on every boot, constant until the next."""
        if self._boot_id is None:
            with reading("kern.bootsessionuuid"):
                raw = read_sysctl("kern.bootsessionuuid", self._runner).lower()
                self._boot_id = TypeAdapter(BootId).validate_python(raw)
        return self._boot_id

    def read_meminfo(self) -> MemInfo:
        """Total and available bytes. macOS sizes swap on demand, so it is reported as 0."""
        if self._geometry is None:
            self._geometry = (
                _positive_sysctl("hw.memsize", self._runner),
                _positive_sysctl("vm.pagesize", self._runner),
            )
        total, page_size = self._geometry
        stat = parse_vm_stat(_output([_VM_STAT], self._runner))
        with reading("macOS memory"):
            return MemInfo(
                mem_total=total,
                mem_available=available_bytes(stat, page_size=page_size, total=total),
                swap_total=0,
                swap_free=0,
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
