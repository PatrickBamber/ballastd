"""The NVIDIA management library, called directly.

``nvidia-smi`` starts a process for every reading, and loading the library anew takes about
20 ms. Loaded once and kept, a reading takes about 0.1 ms. Linux and Windows; every failure
means "not available", and :class:`~ballastd.probes.nvml.NvmlProbe` then asks ``nvidia-smi``.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, TypeVar

__all__ = ["Card", "CardProcess", "LibNvml", "NvmlUnavailable"]

_T = TypeVar("_T")

_OK: Final = 0
_NOT_SUPPORTED: Final = 3
_FUNCTION_NOT_FOUND: Final = 13
_ARGUMENT_VERSION_MISMATCH: Final = 25
_SYSTEM32_ONLY: Final = 0x800
_INSUFFICIENT_SIZE: Final = 7
_NOT_AVAILABLE: Final = 2**64 - 1
_TEXT: Final = 96
_MOST_PROCESSES: Final = 65536


class NvmlUnavailable(Exception):
    """There is no library or driver, or it did not answer."""


class _Memory(ctypes.Structure):
    _fields_ = (
        ("version", ctypes.c_uint),
        ("total", ctypes.c_ulonglong),
        ("reserved", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    )


class _MemoryV1(ctypes.Structure):
    _fields_ = (
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    )


class _Process(ctypes.Structure):
    _fields_ = (
        ("pid", ctypes.c_uint),
        ("used", ctypes.c_ulonglong),
        ("gpu_instance", ctypes.c_uint),
        ("compute_instance", ctypes.c_uint),
    )


class _Utilization(ctypes.Structure):
    _fields_ = (("gpu", ctypes.c_uint), ("memory", ctypes.c_uint))


@dataclass(frozen=True, slots=True)
class Card:
    index: int
    uuid: str | None
    name: str | None
    memory: tuple[int, int, int] | None
    """Total, reserved and free bytes; ``None`` without memory of its own (GB10). A driver
    without ``nvmlDeviceGetMemoryInfo_v2`` names no reserved bytes: they are 0 and in use."""


@dataclass(frozen=True, slots=True)
class CardProcess:
    index: int
    pid: int
    used_bytes: int | None


def _load() -> Any:
    if sys.platform == "win32":
        return ctypes.CDLL("nvml.dll", winmode=_SYSTEM32_ONLY)
    if not sys.platform.startswith("linux"):
        raise OSError("only used on Linux and Windows")
    return ctypes.CDLL("libnvidia-ml.so.1")


class LibNvml:
    """Safe to call from several threads. After an error the library is loaded again."""

    def __init__(self, load: Callable[[], Any] = _load) -> None:
        self._load = load
        self._api: Any = None
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._api is not None

    def cards(self) -> tuple[Card, ...]:
        return self._each(self._card)

    def processes(self) -> tuple[CardProcess, ...]:
        """Every compute process on every card."""
        return tuple(row for rows in self._each(self._processes) for row in rows)

    def busy(self) -> bool | None:
        """Whether any card computed lately; ``None`` if none of them says."""
        known = [used for used in self._each(self._utilization) if used is not None]
        return any(known) if known else None

    def _each(self, read: Callable[[int, ctypes.c_void_p], _T]) -> tuple[_T, ...]:
        with self._lock:
            try:
                if self._api is None:
                    api = self._load()
                    self._check(api.nvmlInit_v2())
                    self._api = api
                count = ctypes.c_uint()
                self._check(self._api.nvmlDeviceGetCount_v2(ctypes.byref(count)))
                found = []
                for index in range(count.value):
                    handle = ctypes.c_void_p()
                    self._check(
                        self._api.nvmlDeviceGetHandleByIndex_v2(
                            ctypes.c_uint(index), ctypes.byref(handle)
                        )
                    )
                    found.append(read(index, handle))
                return tuple(found)
            except (OSError, AttributeError, UnicodeError, NvmlUnavailable) as exc:
                self._close()
                raise NvmlUnavailable(str(exc)) from exc

    def _close(self) -> None:
        api, self._api = self._api, None
        if api is not None:
            api.nvmlShutdown()

    @staticmethod
    def _check(code: int) -> None:
        if code != _OK:
            raise NvmlUnavailable(f"NVML error {code}")

    def _text(self, read: Any, handle: ctypes.c_void_p) -> str | None:
        text = ctypes.create_string_buffer(_TEXT)
        if read(handle, text, ctypes.c_uint(_TEXT)) != _OK:
            return None
        return text.value.decode().strip() or None

    def _card(self, index: int, handle: ctypes.c_void_p) -> Card:
        return Card(
            index,
            self._text(self._api.nvmlDeviceGetUUID, handle),
            self._text(self._api.nvmlDeviceGetName, handle),
            self._memory(handle),
        )

    def _memory(self, handle: ctypes.c_void_p) -> tuple[int, int, int] | None:
        newer = getattr(self._api, "nvmlDeviceGetMemoryInfo_v2", None)
        if newer is not None:
            memory = _Memory(version=ctypes.sizeof(_Memory) | (2 << 24))
            code = newer(handle, ctypes.byref(memory))
            if code not in (_FUNCTION_NOT_FOUND, _ARGUMENT_VERSION_MISMATCH):
                if code == _NOT_SUPPORTED:
                    return None
                self._check(code)
                return memory.total, memory.reserved, memory.free
        older = _MemoryV1()
        code = self._api.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(older))
        if code == _NOT_SUPPORTED:
            return None
        self._check(code)
        return older.total, 0, older.free

    def _processes(self, index: int, handle: ctypes.c_void_p) -> list[CardProcess]:
        size = 64
        while True:
            count, rows = ctypes.c_uint(size), (_Process * size)()
            code = self._api.nvmlDeviceGetComputeRunningProcesses_v3(
                handle, ctypes.byref(count), rows
            )
            if code != _INSUFFICIENT_SIZE or size >= _MOST_PROCESSES:
                break
            size *= 4
        self._check(code)
        return [
            CardProcess(index, row.pid, None if row.used == _NOT_AVAILABLE else row.used)
            for row in rows[: count.value]
        ]

    def _utilization(self, _: int, handle: ctypes.c_void_p) -> bool | None:
        used = _Utilization()
        code = self._api.nvmlDeviceGetUtilizationRates(handle, ctypes.byref(used))
        if code == _NOT_SUPPORTED:
            return None
        self._check(code)
        return bool(used.gpu)
