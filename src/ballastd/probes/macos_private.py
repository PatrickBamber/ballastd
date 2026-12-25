"""Memory that one macOS process holds alone, read with ``libproc``.

``ps`` reports resident memory, which counts a page in every process that maps it: a
fork, a shared memory segment, a system library. Such figures cannot be added up.
The kernel also says, for each mapped region, how many resident pages belong to this
process only (``PROC_PIDREGIONPATHINFO``). A page is private to one process at most, so
these figures add up without counting anything twice.

Regions of a mapped file are left out, as their pages may be available as well. The
figure is also capped at the process's physical footprint. What is left out stays owed.

Only processes of the same user can be read. Anything else is ``None``: not known.
"""

from __future__ import annotations

import ctypes
import os
from typing import Any, Final, Protocol

from ballastd import hostos

__all__ = ["MacosPrivateMemory", "PrivateMemoryReader"]

_LIBPROC: Final = "/usr/lib/libproc.dylib"
_BSD_INFO: Final = 3
_REGION_INFO: Final = 8
_RUSAGE_V0: Final = 0


class PrivateMemoryReader(Protocol):
    def private_bytes(self, pid: int, started: int) -> int | None:
        """Resident bytes that only the process ``pid`` holds, or ``None`` if not known.

        ``started`` is its start time in epoch seconds; a later process is not read."""
        ...


class _BsdInfo(ctypes.Structure):
    """``struct proc_bsdinfo``."""

    _fields_ = (
        ("numbers", ctypes.c_uint32 * 12),
        ("names", ctypes.c_char * 48),
        ("more", ctypes.c_uint32 * 6),
        ("start_s", ctypes.c_uint64),
        ("start_us", ctypes.c_uint64),
    )


class _RegionInfo(ctypes.Structure):
    """``struct proc_regionwithpathinfo``."""

    _fields_ = (
        ("access", ctypes.c_uint32 * 4),
        ("offset", ctypes.c_uint64),
        ("figures", ctypes.c_uint32 * 10),
        ("private_pages", ctypes.c_uint32),
        ("shared_pages", ctypes.c_uint32),
        ("object", ctypes.c_uint32 * 2),
        ("address", ctypes.c_uint64),
        ("size", ctypes.c_uint64),
        ("file_ids", ctypes.c_uint32 * 2),
        ("file_number", ctypes.c_uint64),
        ("file_more", ctypes.c_uint8 * 136),
        ("file_path", ctypes.c_char * 1024),
    )


class _Usage(ctypes.Structure):
    """``struct rusage_info_v0``."""

    _fields_ = (
        ("uuid", ctypes.c_uint8 * 16),
        ("times", ctypes.c_uint64 * 7),
        ("footprint", ctypes.c_uint64),
        ("start_abs", ctypes.c_uint64),
        ("exit_abs", ctypes.c_uint64),
    )


def _load() -> Any:
    if not hostos.is_macos():
        return None
    try:
        library = ctypes.CDLL(_LIBPROC, use_errno=True)
        library.proc_pidinfo.argtypes = (
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        )
        library.proc_pidinfo.restype = ctypes.c_int
        library.proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        library.proc_pid_rusage.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return library


class MacosPrivateMemory:
    """:class:`PrivateMemoryReader` over ``proc_pidinfo`` and ``proc_pid_rusage``."""

    def __init__(self, library: Any = None) -> None:
        self._library = _load() if library is None else library

    def private_bytes(self, pid: int, started: int) -> int | None:
        if self._library is None:
            return None
        private = self._private_pages(pid)
        usage = _Usage()
        if private is None or self._library.proc_pid_rusage(pid, _RUSAGE_V0, ctypes.byref(usage)):
            return None
        info = _BsdInfo()
        if not self._read(pid, _BSD_INFO, 0, info) or info.start_s != started:
            return None
        return min(private, int(usage.footprint))

    def _read(self, pid: int, flavor: int, argument: int, into: ctypes.Structure) -> bool:
        size = ctypes.sizeof(into)
        found = self._library.proc_pidinfo(pid, flavor, argument, ctypes.byref(into), size)
        return bool(found == size)

    def _private_pages(self, pid: int) -> int | None:
        """Bytes in private resident pages without a file. The kernel gives the region at or
        after an address. A process that ends midway fails the reads that follow."""
        page = os.sysconf("SC_PAGE_SIZE")
        region = _RegionInfo()
        address, total = 0, 0
        while self._read(pid, _REGION_INFO, address, region):
            following = region.address + region.size
            if following <= address:
                return None
            if not region.file_number and not region.file_path:
                total += min(region.private_pages * page, region.size)
            address = following
        return total if address else None
