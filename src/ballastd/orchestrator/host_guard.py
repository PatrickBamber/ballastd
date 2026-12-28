"""The admission guard of a host without PSI (macOS), driven by what the system says.

``vm_stat`` alone does not show that a Mac is about to stop: the kernel panics when the
segments of its memory compressor run out, or when it cannot swap, while pages may still look
free. So before any admission the guard looks at the kernel's own pressure level, the segments
of the compressor, swap (how much, how many files, how fast) and the free space of the volume
that holds the swap files. With ``heavy_watch`` it also adds up programs that ballastd did not
start.

Every limit is a setting of ``[advanced]``; 0 or ``false`` turns a check off. A figure that a
check needs and that could not be read refuses the admission; one that this version of macOS
does not offer is reported as ``unsupported`` and refuses nothing. As with
:class:`~ballastd.orchestrator.psi_guard.ThrashGuard`, only admissions are gated: releases,
stops and status never are. :func:`evaluate` is pure.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from ballastd.advancedsettings import AdvancedSettings
from ballastd.errors import BallastError
from ballastd.orchestrator.errors import ThrashDetected
from ballastd.orchestrator.psi_guard import Peeks
from ballastd.probes.protocol import (
    HostPressure,
    HostPressureProbe,
    HostSignal,
    ProgramProbe,
    ProgramUsage,
)

__all__ = [
    "AdmissionGuard",
    "HostGuard",
    "HostVerdict",
    "Signal",
    "SignalState",
    "evaluate",
    "heavy",
]

_NS: Final = 1_000_000_000
_RATE_INTERVAL_NS: Final = _NS

SignalState = Literal["ok", "refusing", "off", "unsupported", "error", "unknown"]
"""``error``: needed for a decision and unreadable or not reported, so it refuses. ``unknown``:
a rate before its second reading, or something unreadable that nothing depends on."""
SignalUnit = Literal["level", "percent", "count", "bytes", "bytes_per_s"]


class AdmissionGuard(Protocol):
    """What the engine asks before each admission."""

    def require_admission_safe(self) -> object:
        """Raises :class:`~ballastd.orchestrator.errors.ThrashDetected`."""
        ...


@dataclass(frozen=True, slots=True)
class Signal:
    name: HostSignal
    label: str
    unit: SignalUnit
    state: SignalState
    value: float | None = None
    limit: float | None = None
    detail: str | None = None

    @property
    def refuses(self) -> bool:
        return self.state in ("refusing", "error")


@dataclass(frozen=True, slots=True)
class HostVerdict:
    enforced: bool
    signals: tuple[Signal, ...]
    pressure: HostPressure | None
    programs: tuple[ProgramUsage, ...] = ()
    """The heavy ones; empty unless they are watched."""

    @property
    def refusing(self) -> bool:
        return self.enforced and any(s.refuses for s in self.signals)

    @property
    def reason(self) -> str:
        parts = [s.detail or s.label for s in self.signals if s.refuses]
        return "; ".join(parts) if parts else "no memory pressure detected"


def _size(value: float) -> str:
    return f"{value / 2**30:.1f} GiB" if value >= 2**30 else f"{value / 2**20:.0f} MiB"


def _said(value: float, unit: SignalUnit) -> str:
    match unit:
        case "bytes":
            return _size(value)
        case "bytes_per_s":
            return f"{_size(value)}/s"
        case "percent":
            return f"{value:.0f}%"
        case _:
            return f"{value:g}"


def _limited(
    pressure: HostPressure,
    name: HostSignal,
    label: str,
    unit: SignalUnit,
    value: float | None,
    *,
    limit: float,
    below: bool = False,
) -> Signal:
    if limit <= 0:
        return Signal(name, label, unit, "off", value)
    if name in pressure.unsupported and name not in pressure.errors:
        return Signal(name, label, unit, "unsupported", None, limit)
    if value is None or name in pressure.errors:
        if name == "swapouts" and pressure.swapped_out_bytes is not None:
            return Signal(name, label, unit, "unknown", None, limit)
        why = pressure.errors.get(name, "not reported")
        return Signal(name, label, unit, "error", None, limit, f"{label}: {why}")
    if not (value < limit if below else value >= limit):
        return Signal(name, label, unit, "ok", value, limit)
    side = "below" if below else "at or above"
    detail = f"{label} {_said(value, unit)}, {side} the limit of {_said(limit, unit)}"
    return Signal(name, label, unit, "refusing", value, limit, detail)


def _level(pressure: HostPressure, limits: AdvancedSettings) -> Signal:
    label = "memory pressure"
    refused = {
        level
        for level, wanted in (
            ("warning", limits.macos_refuse_at_warning),
            ("critical", limits.macos_refuse_at_critical),
        )
        if wanted
    }
    if not refused:
        return Signal("level", label, "level", "off", detail=pressure.level)
    if pressure.level is None:
        why = pressure.errors.get("level", "not reported")
        return Signal("level", label, "level", "error", detail=f"{label}: {why}")
    if pressure.level in refused:
        said = f"macOS reports memory pressure ({pressure.level})"
        return Signal("level", label, "level", "refusing", detail=said)
    return Signal("level", label, "level", "ok", detail=pressure.level)


def _share(part: int | None, whole: int | None) -> float | None:
    return None if part is None or not whole else 100 * part / whole


def heavy(programs: Collection[ProgramUsage], limits: AdvancedSettings) -> tuple[ProgramUsage, ...]:
    """The programs that count against the caps."""
    return tuple(p for p in programs if p.rss_bytes >= limits.heavy_min_bytes)


def _program_signals(
    programs: Collection[ProgramUsage] | None, mem_total: int | None, limits: AdvancedSettings
) -> list[Signal]:
    label = "other heavy programs"
    if not limits.heavy_watch:
        return [Signal("processes", label, "percent", "off")]
    enforce = limits.heavy_enforce
    if programs is None or not mem_total:
        state: SignalState = "error" if enforce else "unknown"
        return [Signal("processes", label, "percent", state, detail=f"{label}: cannot be read")]
    counted = heavy(programs, limits)
    share = 100 * sum(p.rss_bytes for p in counted) / mem_total
    most = max(counted, key=lambda p: p.processes, default=None)
    found = []
    for value, limit, unit, detail in (
        (share, limits.heavy_budget_percent, "percent", f"{label} hold {share:.0f}% of the memory"),
        (
            float(most.processes if most else 0),
            float(limits.heavy_max_processes),
            "count",
            f"{most.name if most else label} runs {most.processes if most else 0} processes",
        ),
    ):
        named: SignalUnit = "percent" if unit == "percent" else "count"
        if limit <= 0:
            found.append(Signal("processes", label, named, "off", value))
        elif value >= limit and enforce:
            said = f"{detail}, at or above the cap of {_said(limit, named)}"
            found.append(Signal("processes", label, named, "refusing", value, limit, said))
        else:
            found.append(Signal("processes", label, named, "ok", value, limit))
    return found


def evaluate(
    pressure: HostPressure,
    swapout_bytes_per_s: float | None,
    programs: Collection[ProgramUsage] | None,
    limits: AdvancedSettings,
) -> HostVerdict:
    """The verdict on one reading. ``programs`` is ``None`` if they were not or cannot be read."""
    signals = [
        _level(pressure, limits),
        _limited(
            pressure,
            "segments",
            "compressor segments in use",
            "percent",
            _share(pressure.segments_used, pressure.segments_limit),
            limit=limits.macos_segments_percent,
        ),
        _limited(
            pressure,
            "swap",
            "swap in use, as a share of the memory,",
            "percent",
            _share(pressure.swap_used, pressure.mem_total),
            limit=limits.macos_swap_used_percent,
        ),
        _limited(
            pressure,
            "swapfiles",
            "swap files",
            "count",
            pressure.swapfiles,
            limit=limits.macos_swapfiles,
        ),
        _limited(
            pressure,
            "swapouts",
            "writing to swap",
            "bytes_per_s",
            swapout_bytes_per_s,
            limit=limits.macos_swapout_bytes_per_s,
        ),
        _limited(
            pressure,
            "disk",
            "free disk space for swap",
            "bytes",
            pressure.vm_free,
            limit=limits.macos_vm_free_bytes,
            below=True,
        ),
        *_program_signals(programs, pressure.mem_total, limits),
    ]
    counted = () if programs is None else heavy(programs, limits)
    return HostVerdict(limits.macos_guard, tuple(signals), pressure, counted)


class HostGuard:
    """Reads, compares and remembers what a rate needs. Safe to call from worker threads."""

    def __init__(
        self,
        pressure: HostPressureProbe,
        programs: ProgramProbe | None = None,
        settings: AdvancedSettings | None = None,
        *,
        clock: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._pressure = pressure
        self._programs = programs
        self._settings = settings or AdvancedSettings()
        self._clock = clock
        self._lock = threading.Lock()
        self._base: tuple[int, int] | None = None
        self._rate: float | None = None
        self._peeks = Peeks(
            lambda: self.check(details=False, peek=True),
            lambda: self._unread(self._settings, "could not be read in time"),
        )
        self.managed: frozenset[int] = frozenset()
        """Process groups and processes that the ledger already counts."""
        self.on_admission: Callable[[HostVerdict], None] | None = None
        """Told every verdict on an admission, from the thread that asked."""

    @property
    def settings(self) -> AdvancedSettings:
        return self._settings

    def configure(self, settings: AdvancedSettings) -> None:
        """In force from the next check on."""
        self._settings = settings

    def _swapout_rate(self, written: int | None, now: int, *, peek: bool) -> float | None:
        """``now`` is from before ``written`` was read. Readings overlap, and one that began
        before the base was read changes nothing: a rate must not be forgotten for it."""
        with self._lock:
            base, rate = self._base, self._rate
            if base is not None and now < base[0]:
                return rate
            if written is None:
                base, rate = None, None
            elif base is None:
                base, rate = (now, written), None
            elif now - base[0] >= _RATE_INTERVAL_NS:
                grown = written - base[1]
                rate = None if grown < 0 else grown * _NS / (now - base[0])
                base = (now, written)
            if not peek:
                self._base, self._rate = base, rate
            return rate

    def read_programs(self) -> tuple[ProgramUsage, ...] | None:
        """All programs that ballastd did not start, or ``None`` if they cannot be read."""
        if self._programs is None:
            return None
        try:
            return self._programs.read_programs(self.managed)
        except (BallastError, OSError, ValueError):
            return None

    async def peek(self) -> HostVerdict:
        """:meth:`check` with ``peek``, for status reads: a guard that hangs holds up nobody,
        and is told as one that cannot be read."""
        return await self._peeks.ask()

    @staticmethod
    def _unread(limits: AdvancedSettings, why: str) -> HostVerdict:
        detail = f"the memory of this host {why}"
        broken = Signal("level", "memory pressure", "level", "error", detail=detail)
        return HostVerdict(limits.macos_guard, (broken,), None)

    def check(
        self, *, programs: bool = True, details: bool = True, peek: bool = False
    ) -> HostVerdict:
        """``programs=False`` leaves out the other programs, which take a run of ``ps``, and
        ``details=False`` the figures that decide nothing. Every signal is read again.
        ``peek`` remembers nothing, so it does not change the rate that the next admission sees."""
        limits = self._settings
        if not programs:
            limits = limits.model_copy(update={"heavy_watch": False})
        began = self._clock()
        try:
            pressure = self._pressure.read_host_pressure(details=details)
        except (BallastError, OSError, ValueError) as exc:
            return self._unread(limits, f"cannot be read ({type(exc).__name__})")
        rate = self._swapout_rate(pressure.swapped_out_bytes, began, peek=peek)
        found = self.read_programs() if limits.heavy_watch else None
        return evaluate(pressure, rate, found, limits)

    def require_admission_safe(self) -> HostVerdict:
        """Raise :class:`ThrashDetected` while the host has no room for more memory pressure."""
        if not self._settings.macos_guard:
            return HostVerdict(False, (), None)
        verdict = self.check(details=False)
        if self.on_admission is not None:
            self.on_admission(verdict)
        if verdict.refusing:
            raise ThrashDetected(verdict)
        return verdict
