"""Swap: measured per workload and host, shown to people, and never credited as usage."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ballastd.orchestrator.swapwatch import SwapWatch
from ballastd.orchestrator.sweep import MemorySplit, ProbeSweepSource, SwapReading, SweepReading
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.linux_uma import LinuxUMAProbe
from ballastd.probes.protocol import SwapCounters
from ballastd.store import StateStore
from tests.helpers import UMA
from tests.test_orchestrator_harness import GIB, SimHost, make_orchestrator, make_store, spec
from tests.test_release_semantics import put, scope, with_stat

S = 1_000_000_000


@pytest.fixture
def groups(tmp_path: Path) -> CgroupV2Probe:
    root = tmp_path / "cg"
    put(root / "cgroup.controllers", "memory")
    scope(root, "job", populated=True, procs="7", stat=with_stat(swapcached=300, zswap=100))
    return CgroupV2Probe(root, tmp_path)


@pytest.mark.parametrize(("swap", "expected"), [("1000", 600), ("350", 0), (None, None)])
def test_what_is_in_memory_as_well_counts_once(
    groups: CgroupV2Probe, swap: str | None, expected: int | None
) -> None:
    if swap is not None:
        put(groups.root / "ballast/job/memory.swap.current", swap)
    assert groups.read_workload_usage("job", "/ballast/job").swapped_bytes == expected


def test_the_counters_are_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not hasattr(os, "sysconf"):
        monkeypatch.setattr(os, "sysconf", {"SC_PAGE_SIZE": 4096}.__getitem__, raising=False)
    put(tmp_path / "vmstat", "pswpin 2\npswpout 3\n")
    found = LinuxUMAProbe(tmp_path).read_swap_counters()
    assert found.out_bytes * 2 == found.in_bytes * 3
    assert found.in_bytes >= 2 * 4096


def moved(back: int, out: int) -> SwapReading:
    return SwapReading(100, 40, SwapCounters(in_bytes=back, out_bytes=out))


def test_a_rate_needs_two_readings() -> None:
    watch = SwapWatch()
    rates = []
    for at, reading in [
        (0, moved(0, 0)),
        (2 * S, moved(20, 40)),
        (2 * S + 1, moved(9999, 9999)),
        (4 * S, moved(0, 0)),
        (6 * S, moved(2, 0)),
        (7 * S, SwapReading(100, 40)),
    ]:
        watch.note(reading, at)
        assert watch.state is not None
        rates.append((watch.state.in_bytes_per_s, watch.state.out_bytes_per_s))
    none = (None, None)
    assert rates == [none, (10.0, 20.0), (10.0, 20.0), none, (1.0, 0.0), none]
    watch.note(None, 8 * S)
    assert watch.state is None


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    with make_store(tmp_path) as opened:
        yield opened


def test_swapped_memory_is_shown_but_stays_owed(store: StateStore) -> None:
    host = SimHost(UMA, usage={"a": {"host": 4 * GIB}})
    orch = make_orchestrator(host, store, [spec("a", {"host": 10 * GIB})])

    class Swapping:
        def read(self, *args: Any) -> SweepReading:
            found = ProbeSweepSource(UMA, host.probe, host.probe).read(*args)
            split = {"a": MemorySplit(host_bytes=1, swapped_bytes=3 * GIB)}
            return replace(found, split=split, swap=SwapReading(8 * GIB, 3 * GIB))

    async def scenario() -> None:
        await orch.acquire("a", "me", workload_id="a")
        await orch.sweep()
        before = orch.ledger.headroom()["unified"].headroom
        orch._sweeper = Swapping()
        await orch.sweep()
        entry = orch.ledger.entry("a")
        assert entry.usage == {"host": 4 * GIB}
        assert orch.usage_with_swap("a", entry.usage) == {"host": 7 * GIB}
        assert entry.debt("host") == 6 * GIB
        assert orch.ledger.headroom()["unified"].headroom == before
        assert orch.history.of("a").pool_peak == {"unified": 7 * GIB}
        assert orch.swap is not None
        assert orch.swap.used_bytes == 3 * GIB

    asyncio.run(scenario())
