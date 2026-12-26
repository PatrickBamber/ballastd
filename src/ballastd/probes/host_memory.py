"""Memory of this host, whatever its system.

``native_total_memory`` serves hosts without Linux procfs (Windows, macOS). It is used only for
read-only inventory (``init --detect``, ``doctor``). The daemon's
admission path reads ``/proc`` on Linux and
:class:`~ballastd.probes.windows_memory.WindowsMemoryProbe` on Windows.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from ballastd import hostos
from ballastd.errors import ProbeError
from ballastd.probes.protocol import MemInfoProbe
from ballastd.probes.windows_memory import WindowsMemoryProbe

__all__ = ["native_memory_probe", "native_total_memory"]

#: macOS ships ``sysctl`` outside the default ``PATH`` of many shells.
_SYSCTL = "/usr/sbin/sysctl"


def _windows_total_memory() -> int:
    return WindowsMemoryProbe().read_meminfo().mem_total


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


def native_memory_probe() -> MemInfoProbe:
    """What a daemon on this system reads the memory with."""
    if hostos.is_windows():
        return WindowsMemoryProbe()
    if hostos.is_macos():
        from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe  # noqa: PLC0415

        return MacosUnifiedMemoryProbe()
    from ballastd.probes.linux_uma import LinuxUMAProbe  # noqa: PLC0415

    return LinuxUMAProbe()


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
