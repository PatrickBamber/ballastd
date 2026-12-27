"""What the admission guard of a macOS host reads: one ``sysctl``, one ``vm_stat``, ``statvfs``.

A Mac can stop with a kernel panic when the segments of its memory compressor run out, or
when it cannot swap, while many pages still look free. :class:`MacosPressureProbe` reads
those figures. Every signal of :data:`~ballastd.probes.protocol.HostSignal` it feeds ends
up in exactly one of three states: it has its figures, it is named in ``errors``, or (a
compressor key that this version of macOS does not have) it is in ``unsupported``. A
figure is never replaced by zero. ``mem_available`` and ``compressor_bytes`` belong to no
signal and are just ``None`` when they cannot be read.

``hw.memsize`` and ``vm.pagesize`` are remembered from the last good reading. Without one
there is no :class:`~ballastd.probes.protocol.HostPressure` at all, only a
:class:`~ballastd.errors.ProbeError`, which the guard treats as a refusal. Error texts are
fixed, so they never carry a path of a user or the output of a tool.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Protocol, TypeVar

from ballastd.errors import ProbeError
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.macos_uma import (
    Runner,
    available_bytes,
    counter,
    parse_swap_usage,
    parse_vm_stat,
    run_tool,
)
from ballastd.probes.protocol import HostPressure, HostSignal, PressureLevel

__all__ = ["SYSCTL_KEYS", "DiskUsage", "MacosPressureProbe", "SysctlRows", "parse_sysctl"]

_SYSCTL: Final = "/usr/sbin/sysctl"
_VM_STAT: Final = "/usr/bin/vm_stat"
_VM_VOLUME: Final = "/System/Volumes/VM"
_SWAPFILE_RE: Final = re.compile(r"swapfile[0-9]+")
_LEVELS: Final[dict[str, PressureLevel]] = {"1": "normal", "2": "warning", "4": "critical"}

_MEMSIZE: Final = "hw.memsize"
_PAGESIZE: Final = "vm.pagesize"
_LEVEL: Final = "kern.memorystatus_vm_pressure_level"
_PERCENT: Final = "kern.memorystatus_level"
_SEGMENTS: Final = "vm.compressor.segment.total"
_SEGMENT_LIMIT: Final = "vm.compressor.segment.limit"
_SWAPFILES: Final = "vm.compressor.swapper.swapfile_cnt"
_SWAP: Final = "vm.swapusage"

SYSCTL_KEYS: Final = (
    _MEMSIZE,
    _PAGESIZE,
    _LEVEL,
    _PERCENT,
    _SEGMENTS,
    _SEGMENT_LIMIT,
    _SWAPFILES,
    _SWAP,
)
_SYSCTL_SIGNALS: Final[tuple[HostSignal, ...]] = ("level", "segments", "swap", "swapfiles")

_T = TypeVar("_T")


class DiskUsage(Protocol):
    """The two figures of :func:`shutil.disk_usage` that are used: bytes of the volume, and
    bytes free for this user."""

    @property
    def total(self) -> int: ...
    @property
    def free(self) -> int: ...


@dataclass(frozen=True, slots=True)
class SysctlRows:
    values: dict[str, str]
    repeated: frozenset[str]
    """Keys that were printed more than once; they have no value."""

    def get(self, key: str) -> str | None:
        """``None``: not printed. A repeated key raises :class:`ValueError`."""
        if key in self.repeated:
            raise ValueError(key)
        return self.values.get(key)

    def number(self, key: str) -> int:
        value = self.get(key)
        if value is None:
            raise ValueError(key)
        return count(value)


def parse_sysctl(text: str) -> SysctlRows:
    """``name: value`` rows of :data:`SYSCTL_KEYS`. Any other line makes the whole output
    untrustworthy, and so does output without a row."""
    values: dict[str, str] = {}
    repeated: set[str] = set()
    with reading("sysctl"):
        for line in text.splitlines():
            if not line.strip():
                continue
            name, colon, value = line.partition(":")
            if not colon or name not in SYSCTL_KEYS:
                raise ValueError("unexpected line")
            if name in values:
                repeated.add(name)
            values[name] = value.strip()
        if not values:
            raise ValueError("no rows")
    return SysctlRows(values, frozenset(repeated))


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
        disk: Callable[[str], DiskUsage] = shutil.disk_usage,
        listdir: Callable[[str], list[str]] = os.listdir,
    ) -> None:
        self._runner = runner
        self._disk = disk
        self._listdir = listdir
        self._geometry: tuple[int, int] | None = None

    def _sysctl(self) -> SysctlRows | None:
        """``None``: the call as a whole failed. The exit status is the number of keys that
        this macOS does not know; it prints the others all the same."""
        try:
            done = run_tool([_SYSCTL, *SYSCTL_KEYS], self._runner)
            rows = parse_sysctl(done.stdout)
            missing = sum(1 for key in SYSCTL_KEYS if key not in rows.values)
            return rows if done.returncode == missing else None
        except ProbeError:
            return None

    def _vm_stat(self) -> str | None:
        try:
            done = run_tool([_VM_STAT], self._runner)
        except ProbeError:
            return None
        return done.stdout if done.returncode == 0 else None

    def _sizes(self, rows: SysctlRows | None) -> tuple[int, int]:
        if rows is not None:
            try:
                total, page = rows.number(_MEMSIZE), rows.number(_PAGESIZE)
            except ValueError:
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

    def read_host_pressure(self) -> HostPressure:
        rows = self._sysctl()
        text = self._vm_stat()
        total, page_size = self._sizes(rows)
        out = _Reading()
        figures: dict[str, int | str | None] = {}

        if rows is None:
            for signal in _SYSCTL_SIGNALS:
                out.errors[signal] = "sysctl cannot be read"
        else:
            figures["level"] = out.attempt(
                "level",
                "kern.memorystatus_vm_pressure_level cannot be read",
                lambda: _LEVELS[str(rows.get(_LEVEL))],
            )

            def percent() -> int:
                value = rows.number(_PERCENT)
                if value > 100:
                    raise ValueError(_PERCENT)
                return value

            figures["available_percent"] = out.attempt(
                "level", "kern.memorystatus_level cannot be read", percent
            )
            self._segments(rows, out, figures)
            swap = out.attempt(
                "swap",
                "vm.swapusage cannot be read",
                lambda: parse_swap_usage(str(rows.get(_SWAP))),
            )
            if swap is not None:
                figures["swap_total"], figures["swap_used"] = swap

            def swapfiles() -> int:
                if rows.get(_SWAPFILES) is None:
                    return self._count_swapfiles()
                return rows.number(_SWAPFILES)

            figures["swapfiles"] = out.attempt(
                "swapfiles", "the number of swap files cannot be read", swapfiles
            )

        self._pages(text, page_size, total, out, figures)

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

    def _segments(
        self, rows: SysctlRows, out: _Reading, figures: dict[str, int | str | None]
    ) -> None:
        why = "the segments of the memory compressor cannot be read"

        def read() -> tuple[int, int] | None:
            used, limit = (
                None if rows.get(key) is None else rows.number(key)
                for key in (_SEGMENTS, _SEGMENT_LIMIT)
            )
            if limit == 0:
                raise ValueError(_SEGMENT_LIMIT)
            if used is None or limit is None:
                out.unsupported.append("segments")
                return None
            return used, limit

        found = out.attempt("segments", why, read)
        if found is not None:
            figures["segments_used"], figures["segments_limit"] = found

    def _pages(
        self,
        text: str | None,
        page_size: int,
        total: int,
        out: _Reading,
        figures: dict[str, int | str | None],
    ) -> None:
        swapped = out.attempt(
            "swapouts",
            "vm_stat cannot be read",
            lambda: counter(_readable(text), "Swapouts") * page_size,
        )
        figures["swapped_out_bytes"] = swapped
        if text is None:
            return
        try:
            figures["compressor_bytes"] = counter(text, "Pages occupied by compressor") * page_size
        except ValueError:
            figures["compressor_bytes"] = None
        percent = figures.get("available_percent")
        if not isinstance(percent, int):
            return
        try:
            figures["mem_available"] = available_bytes(
                parse_vm_stat(text), page_size=page_size, total=total, percent=percent
            )
        except ProbeError:
            figures["mem_available"] = None


def _readable(text: str | None) -> str:
    if text is None:
        raise ValueError("vm_stat")
    return text
