"""What ballastd saw of each workload lately, for people. Pure, in memory and bounded.

Nothing here is stored: after a restart of the daemon it starts again. No decision uses it.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Container, Mapping
from dataclasses import dataclass, field

from ballastd.metrics import VllmReading, tokens_since

__all__ = ["Event", "MemorySample", "RateSample", "Recorded", "WorkloadHistory"]

_NS = 1_000_000_000

SAMPLES = 360
SAMPLE_EVERY_NS = 5 * _NS
"""Together half an hour."""
EVENTS = 32
WORKLOADS = 64
"""With events. Of those beyond, the ones without news for the longest time are forgotten."""
_SHORTEST_NS = _NS
_LONGEST_NS = 60 * _NS


@dataclass(frozen=True, slots=True)
class MemorySample:
    at_ns: int
    usage: Mapping[str, int]
    """Bytes per memory domain that was measured."""


@dataclass(frozen=True, slots=True)
class RateSample:
    at_ns: int
    tokens_per_s: float
    """Generated tokens, on average since the reading before."""


@dataclass(frozen=True, slots=True)
class Event:
    at_ns: int
    name: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Recorded:
    memory: tuple[MemorySample, ...] = ()
    rates: tuple[RateSample, ...] = ()
    peak: Mapping[str, int] = field(default_factory=dict)
    """The most that was measured per domain, also between two samples."""
    pool_peak: Mapping[str, int] = field(default_factory=dict)
    """The most that was measured at one time per memory pool."""
    events: tuple[Event, ...] = ()
    """Oldest first."""


@dataclass(slots=True)
class _Track:
    memory: deque[MemorySample] = field(default_factory=lambda: deque(maxlen=SAMPLES))
    rates: deque[RateSample] = field(default_factory=lambda: deque(maxlen=SAMPLES))
    peak: dict[str, int] = field(default_factory=dict)
    pool_peak: dict[str, int] = field(default_factory=dict)
    counted: tuple[int, VllmReading] | None = None


class WorkloadHistory:
    def __init__(self) -> None:
        self._tracks: dict[str, _Track] = {}
        self._events: OrderedDict[str, deque[Event]] = OrderedDict()

    def used(
        self,
        workload_id: str,
        usage: Mapping[str, int],
        now_ns: int,
        *,
        pools: Mapping[str, int] | None = None,
    ) -> None:
        """One measurement. Nothing measured is no sample, not a zero."""
        if not usage:
            return
        track = self._tracks.setdefault(workload_id, _Track())
        for domain, amount in usage.items():
            track.peak[domain] = max(amount, track.peak.get(domain, 0))
        for pool, amount in (pools or {}).items():
            track.pool_peak[pool] = max(amount, track.pool_peak.get(pool, 0))
        if not track.memory or now_ns - track.memory[-1].at_ns >= SAMPLE_EVERY_NS:
            track.memory.append(MemorySample(now_ns, dict(usage)))

    def counted(self, workload_id: str, reading: VllmReading | None, now_ns: int) -> None:
        """What its server reported, ``None`` if it was not read. A rate needs two readings in
        a row, not too far apart, of counters that did not start again."""
        track = self._tracks.setdefault(workload_id, _Track())
        before = track.counted
        if reading is None:
            track.counted = None
            return
        if before is not None:
            elapsed = now_ns - before[0]
            tokens = tokens_since(before[1], reading, "generated")
            if tokens is not None and elapsed < _SHORTEST_NS:
                return
            if tokens is not None and elapsed <= _LONGEST_NS:
                track.rates.append(RateSample(now_ns, tokens * _NS / elapsed))
        track.counted = (now_ns, reading)

    def happened(self, workload_id: str, name: str, reason: str | None, now_ns: int) -> None:
        events = self._events.setdefault(workload_id, deque(maxlen=EVENTS))
        events.append(Event(now_ns, name, reason))
        self._events.move_to_end(workload_id)
        while len(self._events) > WORKLOADS:
            self._events.popitem(last=False)

    def keep_only(self, workload_ids: Container[str]) -> None:
        """Forget the samples of all others. Their events stay for a while."""
        self._tracks = {wid: t for wid, t in self._tracks.items() if wid in workload_ids}

    def of(self, workload_id: str) -> Recorded:
        track = self._tracks.get(workload_id, _Track())
        return Recorded(
            memory=tuple(track.memory),
            rates=tuple(track.rates),
            peak=dict(track.peak),
            pool_peak=dict(track.pool_peak),
            events=tuple(self._events.get(workload_id, ())),
        )
