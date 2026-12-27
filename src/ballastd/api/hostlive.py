"""``GET /host/live``: what this computer's memory looks like now, for people only.

Measured when somebody looks, never in the background. No figure here enters a decision.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import cache, partial
from typing import Final, Generic, Literal, Protocol, TypeVar

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ballastd import hostos
from ballastd.api.hostviews import (
    MAX_PROGRAMS,
    CommitFigures,
    CompressorFigures,
    DiskFigures,
    HostFigure,
    HostLiveResponse,
    MemoryFigures,
    MissingReason,
    PressureFigures,
    ProgramView,
    PsiFigures,
    SwapFigures,
)
from ballastd.config import DriverKind
from ballastd.orchestrator.swapwatch import SwapWatch
from ballastd.orchestrator.sweep import SwapReading
from ballastd.probes.linux_uma import LinuxUMAProbe
from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe
from ballastd.probes.protocol import (
    MemInfo,
    MemoryPressure,
    PressureLevel,
    SwapCounters,
    SystemPressure,
)
from ballastd.probes.windows_memory import WindowsMemoryProbe

__all__ = [
    "MADE_UP",
    "HostLiveMonitor",
    "HostSource",
    "Recorded",
    "host_source",
    "register_host_live",
]

Platform = Literal["linux", "darwin", "win32", "other"]
_T = TypeVar("_T")

MADE_UP: Final[frozenset[DriverKind]] = frozenset({"fake", "demo"})
"""Drivers whose host is made up."""

_FRESH_S: Final = 2.0
_STALE_S: Final = 20.0
_SAMPLE_AGE_S: Final = 60.0
_PROGRAMS_AGE_S: Final = 120.0
_AHEAD_S: Final = 5.0
_MACOS_SWAP_VOLUME: Final = "/System/Volumes/VM"

_STALL_WARNING_SOME: Final = 10.0
_STALL_CRITICAL_SOME: Final = 40.0
_STALL_CRITICAL_FULL: Final = 5.0
"""Marks on the ``avg10`` of PSI, for the display. The guard has settings of its own; these
enter no decision."""
_ROOM_WARNING_PERCENT: Final = 10
_ROOM_CRITICAL_PERCENT: Final = 4
"""Shares of memory (or of the commit limit) left, below which the display warns. The guard has
settings of its own; these enter no decision."""


class _Usage(Protocol):
    @property
    def total(self) -> int: ...

    @property
    def free(self) -> int: ...


@dataclass(frozen=True, slots=True)
class HostSource:
    """The reads of one host. ``None``: nothing reads this here."""

    platform: Platform
    meminfo: Callable[[], MemInfo] | None = None
    disk: Callable[[], tuple[int, int]] | None = None
    """``(total, free)`` bytes of the volume that swap or the page file grows on."""
    swap_counters: Callable[[], SwapCounters] | None = None
    system_pressure: Callable[[], SystemPressure] | None = None
    psi: Callable[[], MemoryPressure] | None = None


@dataclass(frozen=True, slots=True)
class Recorded:
    """The newest of what only the recorder log knows. Times are unix seconds."""

    sample_at: float | None = None
    compressor: CompressorFigures | None = None
    swapfiles: int | None = None
    programs_at: float | None = None
    programs: tuple[ProgramView, ...] | None = None


def _volume(usage: Callable[[str], _Usage], path: str) -> tuple[int, int]:
    found = usage(path)
    return found.total, found.free


def _macos_disk(usage: Callable[[str], _Usage]) -> tuple[int, int]:
    with suppress(OSError):
        return _volume(usage, _MACOS_SWAP_VOLUME)
    return _volume(usage, "/")


def _windows_disk(usage: Callable[[str], _Usage], environ: Mapping[str, str]) -> tuple[int, int]:
    drive = environ.get("SystemDrive", "")
    if re.fullmatch(r"[A-Za-z]:", drive) is None:
        raise ValueError("no system drive")
    return _volume(usage, drive + "\\")


def host_source(
    driver: DriverKind,
    *,
    usage: Callable[[str], _Usage] = shutil.disk_usage,
    environ: Mapping[str, str] = os.environ,
) -> HostSource | None:
    """The reads of this computer; ``None`` for a driver whose host is made up."""
    if driver in MADE_UP:
        return None
    if hostos.is_macos():
        mac = MacosUnifiedMemoryProbe()
        return HostSource(
            "darwin",
            meminfo=mac.read_meminfo,
            disk=partial(_macos_disk, usage),
            swap_counters=mac.read_swap_counters,
            system_pressure=mac.read_system_pressure,
        )
    if hostos.is_windows():
        windows = cache(WindowsMemoryProbe)
        return HostSource(
            "win32",
            meminfo=lambda: windows().read_meminfo(),
            disk=partial(_windows_disk, usage, environ),
        )
    if hostos.is_linux():
        linux = LinuxUMAProbe()
        return HostSource(
            "linux",
            meminfo=linux.read_meminfo,
            disk=partial(_volume, usage, "/"),
            swap_counters=linux.read_swap_counters,
            psi=linux.read_memory_pressure,
        )
    return HostSource("other")


@dataclass(frozen=True, slots=True)
class _Read(Generic[_T]):
    value: _T | None = None
    failed: bool = False

    @property
    def why(self) -> MissingReason:
        return "failed" if self.failed else "not_measured"


def _read(read: Callable[[], _T] | None) -> _Read[_T]:
    if read is None:
        return _Read()
    with suppress(Exception):
        return _Read(read())
    return _Read(failed=True)


@dataclass(frozen=True, slots=True)
class _Raw:
    meminfo: _Read[MemInfo]
    disk: _Read[tuple[int, int]]
    swap_counters: _Read[SwapCounters]
    system_pressure: _Read[SystemPressure]
    psi: _Read[MemoryPressure]
    recorded: _Read[Recorded | None]


def _read_all(source: HostSource, recorded: Callable[[], Recorded | None] | None) -> _Raw:
    return _Raw(
        _read(source.meminfo),
        _read(source.disk),
        _read(source.swap_counters),
        _read(source.system_pressure),
        _read(source.psi),
        _read(recorded),
    )


def _recent(at: float | None, now: float, age: float) -> bool:
    return at is not None and -_AHEAD_S <= now - at <= age


def _left_below(left: int, of: int, percent: int) -> bool:
    return left * 100 < of * percent


def _room(memory: MemInfo) -> PressureLevel:
    shares = [(memory.mem_available, memory.mem_total)]
    if memory.commit_limit and memory.commit_available is not None:
        shares.append((memory.commit_available, memory.commit_limit))
    if any(_left_below(left, of, _ROOM_CRITICAL_PERCENT) for left, of in shares):
        return "critical"
    if any(_left_below(left, of, _ROOM_WARNING_PERCENT) for left, of in shares):
        return "warning"
    return "normal"


def _stall(psi: MemoryPressure) -> PressureLevel:
    if psi.full.avg10 >= _STALL_CRITICAL_FULL or psi.some.avg10 >= _STALL_CRITICAL_SOME:
        return "critical"
    return "warning" if psi.some.avg10 >= _STALL_WARNING_SOME else "normal"


def _pressure(raw: _Raw, memory: MemInfo | None) -> PressureFigures | None:
    if raw.system_pressure.value is not None:
        return PressureFigures(level=raw.system_pressure.value.level, basis="system")
    if raw.psi.value is not None:
        return PressureFigures(level=_stall(raw.psi.value), basis="stall")
    return None if memory is None else PressureFigures(level=_room(memory), basis="room")


def _made_up(at: float) -> HostLiveResponse:
    figures: tuple[HostFigure, ...] = (
        "memory",
        "compressor",
        "psi",
        "commit",
        "swap",
        "swapfiles",
        "disk",
        "pressure",
        "programs",
    )
    return HostLiveResponse(at=at, platform="other", missing=dict.fromkeys(figures, "made_up"))


_Missing = dict[HostFigure, MissingReason]


def _commit(
    platform: Platform, memory: MemInfo | None, why: MissingReason, missing: _Missing
) -> CommitFigures | None:
    if platform != "win32":
        missing["commit"] = "platform"
    elif memory is None:
        missing["commit"] = why
    elif not memory.commit_limit or memory.commit_available is None:
        missing["commit"] = "failed"
    else:
        return CommitFigures(
            limit_bytes=memory.commit_limit,
            available_bytes=memory.commit_available,
            used_bytes=memory.commit_limit - memory.commit_available,
        )
    return None


def _swap(
    platform: Platform,
    memory: MemInfo | None,
    why: MissingReason,
    missing: _Missing,
    *,
    counters: SwapCounters | None,
    watch: SwapWatch,
    now_ns: int,
) -> SwapFigures | None:
    if platform == "win32":
        missing["swap"] = "platform"
    elif memory is None:
        missing["swap"] = why
    elif platform == "darwin" and memory.swap_total == 0 and not memory.swap_on_demand:
        missing["swap"] = "failed"
    else:
        used = memory.swap_total - memory.swap_free
        watch.note(SwapReading(memory.swap_total, used, counters), now_ns)
        return SwapFigures(
            total_bytes=memory.swap_total,
            used_bytes=used,
            out_bytes_per_s=None if watch.state is None else watch.state.out_bytes_per_s,
        )
    watch.note(None, now_ns)
    return None


def _psi(platform: Platform, read: _Read[MemoryPressure], missing: _Missing) -> PsiFigures | None:
    if platform != "linux":
        missing["psi"] = "platform"
    elif read.value is None:
        missing["psi"] = read.why
    else:
        return PsiFigures(some_avg10=read.value.some.avg10, full_avg10=read.value.full.avg10)
    return None


@dataclass(frozen=True, slots=True)
class _FromLog:
    compressor: CompressorFigures | None
    swapfiles: int | None
    programs: tuple[ProgramView, ...] | None
    programs_at: float | None
    """Only if the programs were read before ``at``."""


def _from_log(
    platform: Platform, read: _Read[Recorded | None], at: float, missing: _Missing
) -> _FromLog:
    recorded = read.value or Recorded()
    sampled = _recent(recorded.sample_at, at, _SAMPLE_AGE_S)
    compressor = recorded.compressor if sampled and platform == "darwin" else None
    swapfiles = recorded.swapfiles if sampled and platform == "darwin" else None
    absent: MissingReason = read.why if platform == "darwin" else "platform"
    if compressor is None:
        missing["compressor"] = absent
    if swapfiles is not None and swapfiles < 0:
        swapfiles = None
        absent = "failed"
    if swapfiles is None:
        missing["swapfiles"] = absent
    taken = recorded.programs_at
    if recorded.programs is None or not _recent(taken, at, _PROGRAMS_AGE_S):
        missing["programs"] = read.why
        return _FromLog(compressor, swapfiles, None, None)
    largest = sorted(recorded.programs, key=lambda p: p.rss_bytes, reverse=True)
    before = taken if taken is not None and taken < at else None
    return _FromLog(compressor, swapfiles, tuple(largest[:MAX_PROGRAMS]), before)


def _view(
    platform: Platform, raw: _Raw, watch: SwapWatch, at: float, now_ns: int
) -> HostLiveResponse:
    missing: _Missing = {}
    memory = raw.meminfo.value
    why = raw.meminfo.why
    if memory is not None and memory.mem_total <= 0:
        memory, why = None, "failed"

    figures = None
    if memory is None:
        missing["memory"] = why
    else:
        figures = MemoryFigures(
            total_bytes=memory.mem_total,
            available_bytes=memory.mem_available,
            used_bytes=memory.mem_total - memory.mem_available,
        )

    disk = None
    if raw.disk.value is None:
        missing["disk"] = raw.disk.why
    else:
        disk = DiskFigures(total_bytes=raw.disk.value[0], free_bytes=raw.disk.value[1])

    pressure = _pressure(raw, memory)
    if pressure is None:
        tried = raw.system_pressure.failed or raw.psi.failed or why == "failed"
        missing["pressure"] = "failed" if tried else "not_measured"

    logged = _from_log(platform, raw.recorded, at, missing)
    return HostLiveResponse(
        at=at,
        platform=platform,
        memory=figures,
        compressor=logged.compressor,
        psi=_psi(platform, raw.psi, missing),
        commit=_commit(platform, memory, why, missing),
        swap=_swap(
            platform,
            memory,
            why,
            missing,
            counters=raw.swap_counters.value,
            watch=watch,
            now_ns=now_ns,
        ),
        swapfiles=logged.swapfiles,
        disk=disk,
        pressure=pressure,
        programs=logged.programs,
        programs_at=logged.programs_at,
        missing=missing,
    )


class HostLiveMonitor:
    """Several viewers share one sample, so more of them do not mean more readings.

    ``source`` ``None``: the host is made up, so nothing is read and ``recorded`` is not asked.
    """

    def __init__(
        self,
        source: HostSource | None,
        recorded: Callable[[], Recorded | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._source = source
        self._recorded = recorded
        self._clock = clock
        self._wall = wall
        self._lock = asyncio.Lock()
        self._watch = SwapWatch()
        self._last: tuple[float, HostLiveResponse] | None = None

    async def view(self) -> HostLiveResponse:
        async with self._lock:
            if self._last is not None and self._clock() - self._last[0] < _FRESH_S:
                return self._last[1]
            if self._source is None:
                view = _made_up(self._wall())
                now = self._clock()
            else:
                raw = await asyncio.to_thread(_read_all, self._source, self._recorded)
                now = self._clock()
                if self._last is not None and now - self._last[0] >= _STALE_S:
                    self._watch = SwapWatch()
                view = _view(
                    self._source.platform, raw, self._watch, self._wall(), int(now * 1_000_000_000)
                )
            self._last = (now, view)
            return view


def register_host_live(
    app: FastAPI, monitor: HostLiveMonitor, reader: Callable[[Request], Awaitable[None]]
) -> None:
    """``reader`` refuses a request that may not read."""

    @app.get("/host/live", dependencies=[Depends(reader)])
    async def live(request: Request) -> JSONResponse:
        if request.query_params:
            raise RequestValidationError(
                [
                    {
                        "type": "extra_forbidden",
                        "loc": ("query", name),
                        "msg": "Extra inputs are not permitted",
                    }
                    for name in request.query_params
                ]
            )
        return JSONResponse((await monitor.view()).model_dump(mode="json"))
