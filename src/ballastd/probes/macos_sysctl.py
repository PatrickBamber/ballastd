"""Figures of the macOS kernel, read in this process with ``sysctlbyname``.

Each call asks the kernel again; nothing is remembered. It takes microseconds, while a run of
``/usr/sbin/sysctl`` takes milliseconds, which every admission pays several times.

``host_statistics64``, which has all counters of ``vm_stat`` in one call, must not take the place
of ``vm_stat``: after a few calls in a second, macOS answers a program that is not its own with an
old copy, up to a second old and without an error. ``sysctlbyname`` has no such limit.

A key that this version of macOS does not have is ``None``. Everything else that is not a plain
figure raises :class:`~ballastd.errors.ProbeError`: a failed call, another size, a negative number.
"""

from __future__ import annotations

import ctypes
import errno
import struct
from typing import Any, Final, Protocol

from ballastd import hostos
from ballastd.errors import ProbeError

__all__ = ["MacosSysctl", "SysctlReader"]

_LIBRARY: Final = "/usr/lib/libSystem.B.dylib"
_LONGEST: Final = 256
_INTEGERS: Final = {4: "=i", 8: "=q"}
_SWAP: Final = "vm.swapusage"
_XSW_USAGE: Final = struct.Struct("=QQQIi")


class SysctlReader(Protocol):
    def integer(self, name: str) -> int | None:
        """A number, never negative. One of 4 bytes is refused from ``2**31`` on, also where the
        kernel means it without a sign."""
        ...

    def text(self, name: str) -> str | None: ...

    def swap_usage(self) -> tuple[int, int] | None:
        """``(total, used)`` bytes of ``vm.swapusage``."""
        ...


def _load() -> Any:
    if not hostos.is_macos():
        return None
    try:
        library = ctypes.CDLL(_LIBRARY, use_errno=True)
        library.sysctlbyname.argtypes = (
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        )
        library.sysctlbyname.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return library


class MacosSysctl:
    """:class:`SysctlReader` of this host. Safe to call from worker threads."""

    def __init__(self) -> None:
        self._library = _load()

    def _read(self, name: str) -> bytes | None:
        if self._library is None:
            raise ProbeError(f"{name} cannot be read on this system")
        buffer = ctypes.create_string_buffer(_LONGEST)
        size = ctypes.c_size_t(_LONGEST)
        ctypes.set_errno(0)
        if self._library.sysctlbyname(name.encode("ascii"), buffer, ctypes.byref(size), None, 0):
            if ctypes.get_errno() == errno.ENOENT:
                return None
            raise ProbeError(f"{name} cannot be read")
        if size.value > _LONGEST:
            raise ProbeError(f"{name} is too long")
        return buffer.raw[: size.value]

    def integer(self, name: str) -> int | None:
        raw = self._read(name)
        if raw is None:
            return None
        layout = _INTEGERS.get(len(raw))
        if layout is None:
            raise ProbeError(f"{name} is not a number")
        value = int(struct.unpack(layout, raw)[0])
        if value < 0:
            raise ProbeError(f"{name} is negative")
        return value

    def text(self, name: str) -> str | None:
        raw = self._read(name)
        if raw is None:
            return None
        try:
            return raw.rstrip(b"\0").decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProbeError(f"{name} is not text") from exc

    def swap_usage(self) -> tuple[int, int] | None:
        raw = self._read(_SWAP)
        if raw is None:
            return None
        if len(raw) != _XSW_USAGE.size:
            raise ProbeError(f"{_SWAP} has another layout")
        total, _, used, _, _ = _XSW_USAGE.unpack(raw)
        return total, min(total, used)
