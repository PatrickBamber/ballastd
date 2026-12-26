"""Windows: the priority class of the process, and what may still be allocated.

A process that lowers its own class to below normal passes it on to all that it starts.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable, Sequence
from typing import Any, Final

from ballastd_coord.config import Config
from ballastd_coord.platforms.base import AS_IT_IS, Limiter, Memory

__all__ = ["WindowsPriority"]

_BELOW_NORMAL: Final = 0x4000


class _MemoryStatus(ctypes.Structure):
    """``MEMORYSTATUSEX``."""

    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def _kernel32() -> Any:
    load: Any = getattr(ctypes, "WinDLL", None)
    if load is None:
        raise OSError("kernel32 is only on Windows")
    library = load("kernel32", use_last_error=True)
    library.GetCurrentProcess.argtypes = []
    library.GetCurrentProcess.restype = ctypes.c_void_p
    library.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    library.SetPriorityClass.restype = ctypes.c_int
    library.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatus)]
    library.GlobalMemoryStatusEx.restype = ctypes.c_int
    return library


class WindowsPriority:
    name = "windows-priority"
    limits = ""

    def __init__(self, kernel32: Callable[[], Any] = _kernel32) -> None:
        self._kernel32 = kernel32

    def gives(self, kind: str, config: Config) -> str:
        del config
        return "below normal priority" if kind == "batch" else "normal priority"

    def prefix(self, weight: int, cpus: float | None) -> list[str]:
        del weight
        if cpus is not None:
            raise OSError("--cpus is not possible on Windows")
        return []

    def adopt(self, weight: int, cpus: float | None) -> bool:
        del weight
        return cpus is None

    def treatment(self, kind: str, config: Config) -> str:
        del config
        return "below-normal" if kind == "batch" else AS_IT_IS

    def become(self, treatment: str, command: Sequence[str]) -> list[str]:
        if treatment != AS_IT_IS:
            library = self._kernel32()
            library.SetPriorityClass(library.GetCurrentProcess(), _BELOW_NORMAL)
        return list(command)

    def limiter(self, cpus: float) -> Limiter | None:
        del cpus
        return None

    def memory(self) -> Memory:
        """The lower of free physical memory and what may still be committed: Windows charges
        every allocation against the commit limit."""
        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not self._kernel32().GlobalMemoryStatusEx(ctypes.byref(status)):
            return Memory()
        return Memory(min(status.ullAvailPhys, status.ullAvailPageFile))
