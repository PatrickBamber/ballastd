"""Reads faster while a model server works, so that short peaks are seen. For people only.

A sweep every two seconds misses most peaks that are shorter. While a vLLM server has
requests, its ``/metrics`` and its own memory are read every 250 ms. Nothing here enters a
decision: admission uses full sweeps alone.

The memory of a server is only read this often where that is cheap, which is where the NVIDIA
library answers directly (:mod:`ballastd.probes.libnvml`). It also says at almost no cost
whether a GPU works at all, so an idle server is not asked more often than before.
"""

from __future__ import annotations

import asyncio
from typing import Final, Protocol

from ballastd.metrics import VllmReading
from ballastd.orchestrator.cachewatch import CacheWatch
from ballastd.orchestrator.engine import Orchestrator
from ballastd.orchestrator.optimise import Reader, metrics_sources

__all__ = ["LoadSensor", "QuickWatch"]

QUICK_S: Final = 0.25
CALM_S: Final = 2.0
_TIMEOUT_S: Final = 1.5
_NS: Final = 1_000_000_000


class LoadSensor(Protocol):
    @property
    def direct(self) -> bool:
        """Whether GPU memory can be read cheaply."""
        ...

    def busy(self) -> bool | None:
        """Whether a GPU computed lately; ``None``: not known."""
        ...


class QuickWatch:
    def __init__(
        self, orchestrator: Orchestrator, cache: CacheWatch, read: Reader, sensor: LoadSensor
    ) -> None:
        self._orch = orchestrator
        self._cache = cache
        self._read = read
        self._sensor = sensor
        self._asked_ns: int | None = None
        self._busy = False

    async def step(self) -> float:
        """One look. Returns after how many seconds the next one is due."""
        sources = {w: s for w, s in metrics_sources(self._orch).items() if s.kind == "vllm"}
        if not sources:
            return CALM_S
        working = await asyncio.to_thread(self._sensor.busy)
        if not self._sensor.direct:
            return CALM_S
        now = self._orch.now_ns()
        lately = self._asked_ns is not None and now - self._asked_ns < CALM_S * _NS
        if lately and not working and not self._busy:
            return QUICK_S
        self._asked_ns = now
        readings = await asyncio.gather(
            *(asyncio.to_thread(self._read, source, _TIMEOUT_S) for source in sources.values())
        )
        busy = set()
        for workload_id, reading in zip(sources, readings, strict=True):
            if isinstance(reading, VllmReading) and reading.running:
                busy.add(workload_id)
                self._cache.note(workload_id, reading, self._orch.now_ns(), extra=True)
        self._busy = bool(busy)
        if busy:
            await self._orch.glance(busy)
        return QUICK_S
