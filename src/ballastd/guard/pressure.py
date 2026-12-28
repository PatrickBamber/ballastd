"""How short of memory the host is: thresholds, and levels that do not flap. Pure.

A level rises with the first reading that asks for it. It falls only after every reading for
``clear_s`` was better than the threshold by ``clear_margin_percent``. Without a reading it
neither rises nor falls; after :data:`STALE_S` it is not known (:attr:`PressureState.known`),
and then nothing new is paused and all that is paused resumes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final

from ballastd.guard.model import HostReading, Level, Signal
from ballastd.guard.settings import GuardSettings

__all__ = ["STALE_S", "PressureState", "advance", "signals"]

STALE_S: Final = 15.0
_NS: Final = 1_000_000_000


@dataclass(frozen=True, slots=True)
class PressureState:
    level: Level = Level.NORMAL
    since_ns: int = 0
    better_since_ns: int | None = None
    """Since when every reading would allow a lower level."""
    read_at_ns: int | None = None
    known: bool = False
    signals: tuple[Signal, ...] = ()


def signals(
    reading: HostReading, settings: GuardSettings, *, margin: float = 0.0
) -> tuple[Signal, ...]:
    """What is beyond a threshold. ``margin`` moves each one to the strict side by that share."""
    found: list[Signal] = []

    def low(metric: str, value: float, warning: float, critical: float) -> None:
        for level, limit in ((Level.CRITICAL, critical), (Level.WARNING, warning)):
            strict = limit * (1 + margin)
            if value < strict:
                found.append(Signal(metric, value, strict, level))
                return

    def high(metric: str, value: float, warning: float, critical: float) -> None:
        for level, limit in ((Level.CRITICAL, critical), (Level.WARNING, warning)):
            strict = limit * (1 - margin)
            if value > strict:
                found.append(Signal(metric, value, strict, level))
                return

    available = 100 * reading.available / reading.total
    low(
        "available_percent",
        available,
        settings.warning_available_percent,
        settings.critical_available_percent,
    )
    if available < 2 * settings.warning_available_percent:
        if reading.swap_used is not None:
            high(
                "swap_percent",
                100 * reading.swap_used / reading.total,
                settings.warning_swap_percent,
                settings.critical_swap_percent,
            )
        if reading.swap_disk_free is not None:
            low(
                "swap_disk_bytes",
                reading.swap_disk_free,
                settings.warning_swap_disk_bytes,
                settings.critical_swap_disk_bytes,
            )
    if reading.compressor_percent is not None:
        high(
            "compressor_percent",
            reading.compressor_percent,
            settings.warning_compressor_percent,
            settings.critical_compressor_percent,
        )
    if reading.commit_limit and reading.commit_available is not None:
        low(
            "commit_percent",
            100 * reading.commit_available / reading.commit_limit,
            settings.warning_commit_percent,
            settings.critical_commit_percent,
        )
    if reading.psi_full is not None:
        limit = settings.critical_psi_percent * (1 - margin)
        if reading.psi_full > limit:
            found.append(Signal("psi_full_percent", reading.psi_full, limit, Level.CRITICAL))
    if reading.psi_some is not None:
        limit = settings.warning_psi_percent * (1 - margin)
        if reading.psi_some > limit:
            found.append(Signal("psi_some_percent", reading.psi_some, limit, Level.WARNING))
    if settings.kernel_level and reading.kernel_level in ("warning", "critical"):
        level = Level.CRITICAL if reading.kernel_level == "critical" else Level.WARNING
        found.append(Signal("kernel_level", level, level, level))
    return tuple(found)


def _highest(found: tuple[Signal, ...]) -> Level:
    return max((each.level for each in found), default=Level.NORMAL)


def _begins_anew(state: PressureState, settings: GuardSettings, now_ns: int) -> bool:
    """Whether too much time without a reading lies before the one at ``now_ns``.

    With a long ``interval_s`` the usual time between two readings is no gap, but one failed
    reading between them always makes one."""
    if not state.known or state.read_at_ns is None:
        return True
    return now_ns - state.read_at_ns > max(STALE_S, 1.5 * settings.interval_s) * _NS


def advance(
    state: PressureState, reading: HostReading | None, settings: GuardSettings, now_ns: int
) -> PressureState:
    """The state after one look at the host; ``reading`` is ``None`` if that failed.

    After too long without a reading a level begins anew: nobody can tell that it lasted."""
    if reading is None:
        last = state.read_at_ns
        known = state.known and last is not None and now_ns - last <= STALE_S * _NS
        return replace(state, better_since_ns=None, known=known)
    if _begins_anew(state, settings, now_ns):
        state = PressureState()
    found = signals(reading, settings)
    asked = _highest(found)
    seen = replace(state, read_at_ns=now_ns, known=True, signals=found)
    if asked > state.level:
        return replace(seen, level=asked, since_ns=now_ns, better_since_ns=None)
    strict = _highest(signals(reading, settings, margin=settings.clear_margin_percent / 100))
    if strict >= state.level:
        return replace(seen, better_since_ns=None)
    since = state.better_since_ns if state.better_since_ns is not None else now_ns
    if now_ns - since < settings.clear_s * _NS:
        return replace(seen, better_since_ns=since)
    return replace(seen, level=strict, since_ns=now_ns, better_since_ns=None)
