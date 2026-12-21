"""Total physical memory on hosts without Linux procfs (Windows, macOS).

Used only for read-only inventory (``init --detect``, ``doctor``). The daemon's
admission path keeps reading ``/proc`` on Linux.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from ballastd.errors import ProbeError

__all__ = ["native_total_memory"]

#: macOS ships ``sysctl`` outside the default ``PATH`` of many shells.
_SYSCTL = "/usr/sbin/sysctl"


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

        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            query = kernel32.GlobalMemoryStatusEx
        except (OSError, AttributeError) as exc:
            raise ProbeError("cannot load GlobalMemoryStatusEx") from exc
        query.argtypes = [ctypes.POINTER(MemoryStatusEx)]
        query.restype = ctypes.c_int  # BOOL
        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        if not query(ctypes.byref(status)):
            raise ProbeError(f"GlobalMemoryStatusEx failed (error {ctypes.get_last_error()})")
        return int(status.ullTotalPhys)
    raise ProbeError("GlobalMemoryStatusEx is only available on Windows")


def _load_libc() -> Any:
    return ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)


def _darwin_total_memory(
    load_libc: Callable[[], Any] = _load_libc,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int:
    """``hw.memsize`` via ``sysctlbyname(3)``, falling back to ``sysctl -n hw.memsize``."""
    try:
        sysctlbyname = load_libc().sysctlbyname
        sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        sysctlbyname.restype = ctypes.c_int
        value = ctypes.c_uint64(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        rc = sysctlbyname(b"hw.memsize", ctypes.byref(value), ctypes.byref(size), None, 0)
        if rc == 0 and value.value > 0:
            return int(value.value)
    except (OSError, AttributeError, TypeError, ctypes.ArgumentError):
        pass  # no usable libc: ask the sysctl tool
    try:
        done = runner(
            [_SYSCTL, "-n", "hw.memsize"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeError("cannot read hw.memsize") from exc
    text = done.stdout.strip()
    if done.returncode != 0 or not text.isascii() or not text.isdecimal():
        raise ProbeError("cannot read hw.memsize")
    return int(text)


def _sysconf_total_memory() -> int:
    sysconf = getattr(os, "sysconf", None)
    if sysconf is None:
        raise ProbeError("os.sysconf is unavailable")
    try:
        pages = int(sysconf("SC_PHYS_PAGES"))
        page_size = int(sysconf("SC_PAGE_SIZE"))
    except (ValueError, OSError) as exc:
        raise ProbeError("cannot read physical memory size") from exc
    if pages <= 0 or page_size <= 0:
        raise ProbeError("cannot read physical memory size")
    return pages * page_size


def native_total_memory() -> int:
    """Installed physical memory in bytes; :class:`ProbeError` if it cannot be read."""
    if sys.platform == "win32":
        total = _windows_total_memory()
    elif sys.platform == "darwin":
        total = _darwin_total_memory()
    else:
        total = _sysconf_total_memory()
    if total <= 0:
        raise ProbeError("host reported no physical memory")
    return total
