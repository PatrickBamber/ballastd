"""What the admission guard of a macOS host reads: ``sysctlbyname`` and ``statvfs``.

A Mac can stop with a kernel panic when the segments of its memory compressor run out, or
when it cannot swap, while many pages still look free. :class:`MacosPressureProbe` reads
those figures. Every signal of :data:`~ballastd.probes.protocol.HostSignal` it feeds ends
up in exactly one of three states: it has its figures, it is named in ``errors``, or (a
compressor key that this version of macOS does not have) it is in ``unsupported``. A
figure is never replaced by zero. ``mem_available`` and ``compressor_bytes`` belong to no
signal, take a run of ``vm_stat``, and are ``None`` when they cannot be read or were not asked
for. Nothing is remembered from one reading to the next but the two sizes below: an admission is
judged by what the kernel says at that moment.

``hw.memsize`` and ``vm.pagesize`` are remembered from the last good reading. Without one
there is no :class:`~ballastd.probes.protocol.HostPressure` at all, only a
:class:`~ballastd.errors.ProbeError`, which the guard treats as a refusal. Error texts are
fixed, so they never carry a path of a user or the output of a tool.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Final, Protocol, TypeVar

from ballastd.errors import ProbeError
from ballastd.probes.linux_uma import reading
from ballastd.probes.macos_sysctl import MacosSysctl, SysctlReader
from ballastd.probes.macos_uma import (
    PRESSURE_LEVELS,
    SWAPOUTS,
    Runner,
    available_bytes,
    counter,
    parse_vm_stat,
    required,
    run_tool,
)
from ballastd.probes.protocol import HostPressure, HostSignal

__all__ = ["DiskUsage", "MacosPressureProbe"]

_VM_STAT: Final = "/usr/bin/vm_stat"
_VM_VOLUME: Final = "/System/Volumes/VM"
_SWAPFILE_RE: Final = re.compile(r"swapfile[0-9]+")

_MEMSIZE: Final = "hw.memsize"
_PAGESIZE: Final = "vm.pagesize"
_LEVEL: Final = "kern.memorystatus_vm_pressure_level"
_PERCENT: Final = "kern.memorystatus_level"
_SEGMENTS: Final = "vm.compressor.segment.total"
_SEGMENT_LIMIT: Final = "vm.compressor.segment.limit"
_SWAPFILES: Final = "vm.compressor.swapper.swapfile_cnt"

_T = TypeVar("_T")


class DiskUsage(Protocol):
    """The two figures of :func:`shutil.disk_usage` that are used: bytes of the volume, and
    bytes free for this user."""

    @property
    def total(self) -> int: ...
    @property
    def free(self) -> int: ...


class _Reading:
    def __init__(self) -> None:
        self.errors: dict[HostSignal, str] = {}
        self.unsupported: list[HostSignal] = []

    def attempt(self, signal: HostSignal, why: str, read: Callable[[], _T]) -> _T | None:
        try:
            return read()
        except (ProbeError, OSError, ValueError, KeyError):
            self.errors.setdefault(signal, why)
            return None


class MacosPressureProbe:
    """``HostPressureProbe`` of macOS. Read-only and without root."""

    def __init__(
        self,
        runner: Runner = subprocess.run,
        *,
        sysctl: SysctlReader | None = None,
        disk: Callable[[str], DiskUsage] = shutil.disk_usage,
        listdir: Callable[[str], list[str]] = os.listdir,
    ) -> None:
        self._runner = runner
        self._sysctl = sysctl or MacosSysctl()
        self._disk = disk
        self._listdir = listdir
        self._geometry: tuple[int, int] | None = None

    def _vm_stat(self) -> str | None:
        try:
            done = run_tool([_VM_STAT], self._runner)
        except ProbeError:
            return None
        return done.stdout if done.returncode == 0 else None

    def _sizes(self) -> tuple[int, int]:
        try:
            total, page = required(_MEMSIZE, self._sysctl), required(_PAGESIZE, self._sysctl)
        except ProbeError:
            pass
        else:
            if total > 0 and page > 0:
                self._geometry = (total, page)
        if self._geometry is None:
            raise ProbeError("the size of the memory of this Mac cannot be read")
        return self._geometry

    def _volume(self) -> tuple[int, int]:
        try:
            found = self._disk(_VM_VOLUME)
        except FileNotFoundError:
            found = self._disk("/")
        return found.total, found.free

    def _count_swapfiles(self) -> int:
        return sum(1 for name in self._listdir(_VM_VOLUME) if _SWAPFILE_RE.fullmatch(name))

    def read_host_pressure(self, *, details: bool = True) -> HostPressure:
        total, page_size = self._sizes()
        out = _Reading()
        figures: dict[str, int | str | None] = {}

        figures["level"] = out.attempt(
            "level",
            f"{_LEVEL} cannot be read",
            lambda: PRESSURE_LEVELS[required(_LEVEL, self._sysctl)],
        )
        figures["available_percent"] = out.attempt(
            "level", f"{_PERCENT} cannot be read", self._percent
        )
        segments = out.attempt(
            "segments",
            "the segments of the memory compressor cannot be read",
            lambda: self._segments(out),
        )
        if segments is not None:
            figures["segments_used"], figures["segments_limit"] = segments
        swap = out.attempt("swap", "vm.swapusage cannot be read", self._swap)
        if swap is not None:
            figures["swap_total"], figures["swap_used"] = swap
        figures["swapfiles"] = out.attempt(
            "swapfiles", "the number of swap files cannot be read", self._swapfiles
        )

        why = "the pages written to swap cannot be read"
        written = out.attempt("swapouts", why, lambda: self._sysctl.integer(SWAPOUTS))
        no_key = written is None and "swapouts" not in out.errors
        text = self._vm_stat() if details or no_key else None
        if no_key:
            written = out.attempt("swapouts", why, lambda: _swapouts(text))
        figures["swapped_out_bytes"] = None if written is None else written * page_size
        if text is not None:
            figures |= self._details(text, page_size, total, figures["available_percent"])

        volume = out.attempt("disk", "the volume of the swap files cannot be read", self._volume)
        if volume is not None:
            figures["vm_total"], figures["vm_free"] = volume

        with reading("macOS memory pressure"):
            return HostPressure.model_validate(
                {
                    **figures,
                    "mem_total": total,
                    "errors": out.errors,
                    "unsupported": tuple(out.unsupported),
                }
            )

    def _percent(self) -> int:
        value = required(_PERCENT, self._sysctl)
        if value > 100:
            raise ValueError(_PERCENT)
        return value

    def _segments(self, out: _Reading) -> tuple[int, int] | None:
        used, limit = self._sysctl.integer(_SEGMENTS), self._sysctl.integer(_SEGMENT_LIMIT)
        if limit == 0:
            raise ValueError(_SEGMENT_LIMIT)
        if used is None or limit is None:
            out.unsupported.append("segments")
            return None
        return used, limit

    def _swap(self) -> tuple[int, int]:
        found = self._sysctl.swap_usage()
        if found is None:
            raise ValueError("vm.swapusage")
        return found

    def _swapfiles(self) -> int:
        found = self._sysctl.integer(_SWAPFILES)
        return self._count_swapfiles() if found is None else found

    @staticmethod
    def _details(
        text: str, page_size: int, total: int, percent: int | str | None
    ) -> dict[str, int | str | None]:
        """What no signal rests on."""
        found: dict[str, int | str | None] = {}
        with contextlib.suppress(ValueError):
            found["compressor_bytes"] = counter(text, "Pages occupied by compressor") * page_size
        if isinstance(percent, int):
            with contextlib.suppress(ProbeError):
                found["mem_available"] = available_bytes(
                    parse_vm_stat(text), page_size=page_size, total=total, percent=percent
                )
        return found


def _swapouts(text: str | None) -> int:
    """Pages, on a macOS that has no key for them."""
    if text is None:
        raise ValueError("vm_stat")
    return counter(text, "Swapouts")
