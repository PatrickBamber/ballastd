"""Physical memory of a Windows host, from ``GlobalMemoryStatusEx``, and its commit limit."""

from __future__ import annotations

from ballastd.errors import ProbeError
from ballastd.probes.protocol import MemInfo
from ballastd.win32 import Kernel32, PhysicalMemory

__all__ = ["WindowsMemoryProbe", "parse_physical_memory"]


def parse_physical_memory(memory: PhysicalMemory) -> MemInfo:
    """Map the Windows figures onto :class:`MemInfo`.

    Windows reports a commit limit (RAM plus page files) instead of swap, so the
    swap figures are what the commit limit exceeds RAM by.
    """
    if memory.total <= 0:
        raise ProbeError("host reported no physical memory")
    swap_total = max(0, memory.commit_limit - memory.total)
    available = min(memory.available, memory.total)
    return MemInfo(
        mem_total=memory.total,
        mem_available=available,
        swap_total=swap_total,
        swap_free=min(swap_total, max(0, memory.commit_available - available)),
        commit_limit=max(0, memory.commit_limit),
        commit_available=max(0, min(memory.commit_available, memory.commit_limit)),
    )


class WindowsMemoryProbe:
    def __init__(self, api: Kernel32 | None = None) -> None:
        self._api = api or Kernel32()

    def read_meminfo(self) -> MemInfo:
        try:
            memory = self._api.physical_memory()
        except OSError as exc:
            raise ProbeError(f"cannot read physical memory: {exc}") from exc
        return parse_physical_memory(memory)
