"""Total physical memory on hosts without Linux procfs (Windows, macOS).

Used only for read-only inventory (``init --detect``, ``doctor``). The daemon's
admission path keeps reading ``/proc`` on Linux.
"""

from __future__ import annotations

import ctypes
import os
import sys

from ballastd.errors import ProbeError

__all__ = ["native_total_memory"]


def _windows_total_memory() -> int:
    if sys.platform == "win32":

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [  # MEMORYSTATUSEX
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ProbeError("GlobalMemoryStatusEx failed")
        return int(status.ullTotalPhys)
    raise ProbeError("GlobalMemoryStatusEx is only available on Windows")


def _sysconf_total_memory() -> int:
    sysconf = getattr(os, "sysconf", None)
    if sysconf is None:
        raise ProbeError("os.sysconf is unavailable")
    try:
        return int(sysconf("SC_PHYS_PAGES")) * int(sysconf("SC_PAGE_SIZE"))
    except (ValueError, OSError) as exc:
        raise ProbeError("cannot read physical memory size") from exc


def native_total_memory() -> int:
    """Installed physical memory in bytes; :class:`ProbeError` if it cannot be read."""
    total = _windows_total_memory() if sys.platform == "win32" else _sysconf_total_memory()
    if total <= 0:
        raise ProbeError("host reported no physical memory")
    return total
