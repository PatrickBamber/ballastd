"""Faster readings while a server works, and a sweep that a launch overtakes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from ballastd.errors import ProbeError
from ballastd.lifecycle import LAUNCHED_STATES
from ballastd.metrics import MetricsSource, VllmReading
from ballastd.orchestrator.cachewatch import CacheWatch
from ballastd.orchestrator.engine import Orchestrator
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.orchestrator.quickwatch import CALM_S, QUICK_S, QuickWatch
from ballastd.orchestrator.sweep import ProbeSweepSource, SweepReading
from ballastd.store import StateStore
from tests.helpers import UMA
from tests.test_orchestrator_harness import (
    GIB,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

SOURCE = {"kind": "vllm", "url": "http://127.0.0.1:9"}


class Sensor:
    def __init__(self) -> None:
        self.direct = True
        self.working: bool | None = False

    def busy(self) -> bool | None:
        return self.working


class Server:
    def __init__(self) -> None:
        self.asked = 0
        self.running = 0.0

    def read(self, _: MetricsSource, __: float) -> VllmReading:
        self.asked += 1
        return VllmReading(running=self.running, kv_cache=0.5)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    with make_store(tmp_path) as opened:
        yield opened


@pytest.fixture
def host() -> SimHost:
    return SimHost(UMA, usage={"llm": {"gpu0": 4 * GIB}})


def watched(host: SimHost, store: StateStore, clock: ManualClock) -> Orchestrator:
    llm = spec("llm", {"gpu0": 8 * GIB}, metrics=SOURCE)
    return make_orchestrator(host, store, [llm], clock=clock)


def test_a_short_peak_is_seen_and_no_decision_changes(host: SimHost, store: StateStore) -> None:
    clock, sensor, server = ManualClock(), Sensor(), Server()
    orch = watched(host, store, clock)
    watch = QuickWatch(orch, CacheWatch(orch.store, longest_gap_s=60), server.read, sensor)

    async def scenario() -> None:
        assert await watch.step() == CALM_S
        await orch.acquire("llm", "me", workload_id="llm")
        await orch.sweep()
        before = orch.ledger.headroom()
        assert await watch.step() == QUICK_S
        assert await watch.step() == QUICK_S
        assert server.asked == 1
        sensor.working, server.running = True, 1.0
        host.probe.workload_usage["llm"] = {"gpu0": 7 * GIB}
        host.refresh()
        assert await watch.step() == QUICK_S
        host.probe.workload_usage["llm"] = {"gpu0": 4 * GIB}
        host.refresh()
        assert orch.history.of("llm").pool_peak == {"unified": 7 * GIB}
        assert orch.ledger.headroom() == before
        assert orch.ledger.entry("llm").usage == {"gpu0": 4 * GIB}

    asyncio.run(scenario())


def test_an_idle_server_is_asked_every_two_seconds_only(host: SimHost, store: StateStore) -> None:
    clock, sensor, server = ManualClock(), Sensor(), Server()
    orch = watched(host, store, clock)
    watch = QuickWatch(orch, CacheWatch(orch.store, longest_gap_s=60), server.read, sensor)

    async def scenario() -> None:
        await orch.acquire("llm", "me", workload_id="llm")
        for _ in range(16):
            await watch.step()
            clock.now += 250_000_000
        assert server.asked == 2
        server.running = 1.0
        clock.now += 2_000_000_000
        for _ in range(4):
            await watch.step()
        assert server.asked == 6
        sensor.direct = False
        assert await watch.step() == CALM_S
        assert server.asked == 6

    asyncio.run(scenario())


def test_starts_at_the_same_moment_do_not_fail_each_other(store: StateStore) -> None:
    names = ["a", "b", "c", "d"]
    host = SimHost(UMA, usage={name: {"host": GIB} for name in names})
    specs = [spec(name, {"host": 4 * GIB}) for name in names]
    guard = ThrashGuard(host.probe, host.probe, fail_closed=False)
    orch = make_orchestrator(host, store, specs, guard=guard)
    real = ProbeSweepSource(UMA, host.probe, host.probe)
    missed: list[str] = []

    class Slow:
        def read(self, workloads: Mapping[str, Any], *rest: Any) -> SweepReading:
            found = real.read(workloads, *rest)
            time.sleep(0.02)
            entries = orch.ledger.entries()
            launched = {e.workload_id for e in entries if e.state in LAUNCHED_STATES}
            missed.extend(launched - workloads.keys())
            return found

    async def scenario() -> None:
        orch._sweeper = Slow()
        await asyncio.gather(*(orch.acquire(name, "me", workload_id=name) for name in names))
        assert missed
        await orch.sweep()
        assert {e.debt("host") for e in orch.ledger.entries()} == {3 * GIB}

    asyncio.run(scenario())


def test_a_figure_that_was_asked_for_and_is_missing_still_fails(store: StateStore) -> None:
    host = SimHost(UMA)
    orch = make_orchestrator(host, store, [spec("a", {"host": GIB})])

    class Forgetful:
        def read(self, *_: Any) -> SweepReading:
            return SweepReading({"unified": 0})

    async def scenario() -> None:
        await orch.acquire("a", "me", workload_id="a")
        orch._sweeper = Forgetful()
        with pytest.raises(ProbeError, match="no usage for a"):
            await orch.sweep()

    asyncio.run(scenario())
