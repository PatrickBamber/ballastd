"""PSI / refault thrash guard."""

from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.errors import ProbeError
from ballastd.orchestrator import (
    ThrashDetected,
    ThrashGuard,
    ThrashThresholds,
    evaluate,
    refault_rates,
)
from ballastd.orchestrator.psi_guard import RefaultRates, RefaultSample, ThrashVerdict
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import MemoryPressure, PressureStall, RefaultCounters
from tests.test_orchestrator_harness import ManualClock

NS = 1_000_000_000


def stall(a10: float = 0.0, a60: float = 0.0, a300: float = 0.0) -> PressureStall:
    return PressureStall(avg10=a10, avg60=a60, avg300=a300, total_us=0)


def pressure(
    some: PressureStall | None = None, full: PressureStall | None = None
) -> MemoryPressure:
    return MemoryPressure(some=some or stall(), full=full or stall())


def counters(file: int = 0, anon: int = 0) -> RefaultCounters:
    return RefaultCounters(workingset_refault_file=file, workingset_refault_anon=anon, pgmajfault=0)


class BrokenProbe:
    def read_memory_pressure(self) -> MemoryPressure:
        raise ProbeError("/proc/pressure/memory: no such file")

    def read_refaults(self) -> RefaultCounters:
        raise OSError("vmstat unreadable")


def test_thresholds_validate() -> None:
    with pytest.raises(ValueError, match="percentage"):
        ThrashThresholds(some_avg10=101.0)
    with pytest.raises(ValueError, match="finite"):
        ThrashThresholds(refault_file_per_s=math.inf)
    with pytest.raises(ValueError, match="finite"):
        ThrashThresholds(full_avg60=-1.0)
    with pytest.raises(TypeError):
        ThrashThresholds(full_avg60=True)
    ThrashThresholds(some_avg10=None, refault_anon_per_s=None)


def test_calm_host_is_not_thrashing() -> None:
    verdict = evaluate(pressure(), RefaultRates(10.0, 1.0, 1.0), ThrashThresholds())
    assert not verdict.thrashing
    assert verdict.reason == "no thrashing detected"


@pytest.mark.parametrize(
    ("p", "metric"),
    [
        (pressure(some=stall(a10=60.0)), "psi.some.avg10"),
        (pressure(some=stall(a60=31.0)), "psi.some.avg60"),
        (pressure(full=stall(a10=20.0)), "psi.full.avg10"),
        (pressure(full=stall(a60=12.5)), "psi.full.avg60"),
    ],
)
def test_psi_windows_trip(p: MemoryPressure, metric: str) -> None:
    verdict = evaluate(p, None, ThrashThresholds())
    assert verdict.thrashing
    assert [s.metric for s in verdict.signals] == [metric]
    assert metric in verdict.reason


def test_avg300_only_when_configured() -> None:
    p = pressure(full=stall(a300=50.0))
    assert not evaluate(p, None, ThrashThresholds()).thrashing
    assert evaluate(p, None, ThrashThresholds(full_avg300=40.0)).thrashing


def test_refault_rates_trip_and_compute() -> None:
    rates = refault_rates(
        RefaultSample(0, counters(file=1_000, anon=0)),
        RefaultSample(2 * NS, counters(file=201_000, anon=60_000)),
    )
    assert rates == RefaultRates(100_000.0, 30_000.0, 2.0)
    verdict = evaluate(pressure(), rates, ThrashThresholds())
    assert {s.metric for s in verdict.signals} == {"refault.file_per_s", "refault.anon_per_s"}


def test_refault_rate_undefined_on_reset_or_no_time() -> None:
    a = RefaultSample(5, counters(file=10))
    assert refault_rates(a, RefaultSample(5, counters(file=20))) is None
    assert refault_rates(a, RefaultSample(6, counters(file=1))) is None


@given(
    st.integers(0, 10**12),
    st.integers(0, 10**12),
    st.integers(1, 10**12),
    st.floats(0, 100),
    st.floats(0, 100),
)
def test_evaluate_trips_iff_a_threshold_is_reached(
    f0: int, df: int, dt: int, some10: float, limit: float
) -> None:
    thresholds = ThrashThresholds(
        some_avg10=limit,
        some_avg60=None,
        full_avg10=None,
        full_avg60=None,
        refault_file_per_s=1e6,
        refault_anon_per_s=None,
    )
    rates = refault_rates(RefaultSample(0, counters(file=f0)), RefaultSample(dt, counters(f0 + df)))
    assert rates is not None
    verdict = evaluate(pressure(some=stall(a10=some10)), rates, thresholds)
    assert verdict.thrashing == (some10 >= limit or rates.file_per_s >= 1e6)


def test_guard_tracks_refault_baseline() -> None:
    probe = FakeProbe()
    clock = ManualClock(0)
    guard = ThrashGuard(probe, probe, clock=clock, min_rate_interval_s=1.0)
    assert guard.check().rates is None  # first sample is only a baseline
    clock.advance(0.5)
    probe.refaults = counters(file=10**9)
    assert guard.check().rates is None  # too soon: baseline kept
    clock.advance(1.0)
    verdict = guard.check()
    assert verdict.rates is not None
    assert verdict.thrashing
    with pytest.raises(ThrashDetected) as info:
        guard.require_admission_safe()  # rate reused within the min interval
    assert isinstance(info.value.verdict, ThrashVerdict)
    assert info.value.verdict.rates is not None
    clock.advance(2.0)
    assert not guard.check().thrashing  # counters flat again: rate drops to zero


def test_guard_counter_reset_clears_rate() -> None:
    probe = FakeProbe(refaults=counters(file=10**6))
    clock = ManualClock(0)
    guard = ThrashGuard(probe, probe, clock=clock, min_rate_interval_s=0.0)
    guard.check()
    clock.advance(1)
    probe.refaults = counters(file=0)
    assert guard.check().rates is None


def test_guard_fails_closed_on_probe_errors() -> None:
    broken = BrokenProbe()
    guard = ThrashGuard(broken, broken)
    verdict = guard.check()
    assert verdict.thrashing
    assert len(verdict.errors) == 2
    assert "probe unavailable" in verdict.reason
    lenient = ThrashGuard(broken, broken, fail_closed=False)
    assert not lenient.check().thrashing
    assert lenient.require_admission_safe().errors


def test_guard_rejects_bad_interval() -> None:
    probe = FakeProbe()
    with pytest.raises(ValueError, match="min_rate_interval_s"):
        ThrashGuard(probe, probe, min_rate_interval_s=-1)
