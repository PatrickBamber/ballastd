"""How much of the host is in swap, and how fast it moves. Pure, for people only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from ballastd.orchestrator.sweep import SwapReading
from ballastd.probes.protocol import SwapCounters

__all__ = ["SwapState", "SwapWatch"]

_NS: Final = 1_000_000_000


@dataclass(frozen=True, slots=True)
class SwapState:
    total_bytes: int
    used_bytes: int
    in_bytes_per_s: float | None = None
    """Read back. ``None`` until there are two readings to compare."""
    out_bytes_per_s: float | None = None


class SwapWatch:
    def __init__(self) -> None:
        self.state: SwapState | None = None
        self._base: tuple[int, SwapCounters] | None = None
        self._rates: tuple[float | None, float | None] = (None, None)

    def note(self, reading: SwapReading | None, now_ns: int) -> None:
        """Readings less than a second apart keep the rate that was found before."""
        if reading is None:
            self.state, self._base, self._rates = None, None, (None, None)
            return
        moved, base = reading.moved, self._base
        if moved is None:
            self._base, self._rates = None, (None, None)
        elif base is None:
            self._base = (now_ns, moved)
        elif now_ns - base[0] >= _NS:
            seconds, was = (now_ns - base[0]) / _NS, base[1]
            grown = (moved.in_bytes - was.in_bytes, moved.out_bytes - was.out_bytes)
            self._rates = (
                (None, None) if min(grown) < 0 else (grown[0] / seconds, grown[1] / seconds)
            )
            self._base = (now_ns, moved)
        self.state = SwapState(reading.total_bytes, reading.used_bytes, *self._rates)
