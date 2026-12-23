"""Live figures for the web GUI: measured when somebody looks, never in the background.

A rate needs two samples. The first request, or one after a long pause, therefore has
none, and says so with ``None`` instead of a zero.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ballastd.api.schemas import (
    ActivityResponse,
    HostActivityView,
    LoadedModelView,
    WorkloadActivityView,
)
from ballastd.metrics import (
    MetricsSource,
    OllamaReading,
    Reading,
    VllmReading,
    read_metrics,
    tokens_since,
)
from ballastd.probes.activity import HostCounters, read_host_counters

__all__ = ["ActivityMonitor"]

_FRESH_S = 2.0
_STALE_S = 20.0
_TIMEOUT_S = 1.5


@dataclass(frozen=True, slots=True)
class _Sample:
    at: float
    host: HostCounters
    readings: Mapping[str, tuple[MetricsSource, Reading]]


_NOTHING = _Sample(-_STALE_S, HostCounters(), {})


class ActivityMonitor:
    """Several viewers share one sample, so more of them do not mean more requests."""

    def __init__(
        self,
        read_host: Callable[[], HostCounters] | None = read_host_counters,
        read_source: Callable[[MetricsSource, float], Reading | None] = read_metrics,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read_host = read_host
        self._read_source = read_source
        self._clock = clock
        self._lock = asyncio.Lock()
        self._last = _NOTHING
        self._view: ActivityResponse | None = None

    async def view(self, sources: Mapping[str, MetricsSource]) -> ActivityResponse:
        """``sources``: where each running workload, by id, reports its figures."""
        async with self._lock:
            if self._view is None or self._clock() - self._last.at >= _FRESH_S:
                sample = await self._sample(sources)
                self._view = _compare(self._last, sample)
                self._last = sample
            shown = tuple(w for w in self._view.workloads if w.workload_id in sources)
            return self._view.model_copy(update={"workloads": shown})

    async def _sample(self, sources: Mapping[str, MetricsSource]) -> _Sample:
        host = HostCounters()
        if self._read_host is not None:
            host = await asyncio.to_thread(self._read_host)
        at = self._clock()
        found = await asyncio.gather(
            *(asyncio.to_thread(self._read_source, s, _TIMEOUT_S) for s in sources.values())
        )
        readings = {
            workload_id: (source, reading)
            for (workload_id, source), reading in zip(sources.items(), found, strict=True)
            if reading is not None
        }
        return _Sample(at, host, readings)


def _growth(before: float | None, now: float | None) -> float | None:
    """``None`` as well if a counter started again."""
    return None if before is None or now is None or now < before else now - before


def _compare(before: _Sample, now: _Sample) -> ActivityResponse:
    seconds = now.at - before.at
    if not 0 < seconds < _STALE_S:
        before, seconds = _NOTHING, 1.0

    def per_second(grown: float | None) -> float | None:
        return None if grown is None else grown / seconds

    def rate(was: float | None, current: float | None) -> float | None:
        return per_second(_growth(was, current))

    ticks = _growth(before.host.cpu_total, now.host.cpu_total)
    idle = _growth(before.host.cpu_idle, now.host.cpu_idle)
    busy = None if not ticks or idle is None else max(0.0, min(100.0, 100 * (1 - idle / ticks)))
    workloads = []
    for workload_id, (source, reading) in sorted(now.readings.items()):
        if isinstance(reading, OllamaReading):
            models = tuple(
                LoadedModelView(name=m.name, bytes=m.bytes, vram_bytes=m.vram_bytes)
                for m in reading.models
            )
            view = WorkloadActivityView(workload_id=workload_id, source="ollama", models=models)
        else:
            earlier = before.readings.get(workload_id)
            was = VllmReading()
            if earlier is not None and earlier[0] == source and isinstance(earlier[1], VllmReading):
                was = earlier[1]
            view = WorkloadActivityView(
                workload_id=workload_id,
                source="vllm",
                generated_tokens_per_s=per_second(tokens_since(was, reading, "generated")),
                prompt_tokens_per_s=per_second(tokens_since(was, reading, "prompt")),
                generated_tokens=reading.generated_tokens,
                prompt_tokens=reading.prompt_tokens,
                requests_running=reading.running,
                requests_waiting=reading.waiting,
                kv_cache_percent=None if reading.kv_cache is None else 100 * reading.kv_cache,
            )
        workloads.append(view)
    return ActivityResponse(
        host=HostActivityView(
            cpu_percent=busy,
            net_received_bytes_per_s=rate(before.host.net_received, now.host.net_received),
            net_sent_bytes_per_s=rate(before.host.net_sent, now.host.net_sent),
        ),
        workloads=tuple(workloads),
    )
