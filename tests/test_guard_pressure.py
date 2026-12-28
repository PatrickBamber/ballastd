"""Levels that rise at once and fall only after a calm time."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from ballastd.guard.model import HostReading, Level
from ballastd.guard.pressure import STALE_S, PressureState, advance
from ballastd.guard.settings import GuardSettings

SETTINGS = GuardSettings()
TOTAL = 100_000
S = 1_000_000_000


def reading(percent: float) -> HostReading:
    return HostReading(at_ns=0, total=TOTAL, available=int(TOTAL * percent / 100))


@given(st.lists(st.floats(min_value=14.0, max_value=16.0), min_size=2, max_size=60))
def test_a_reading_around_a_threshold_does_not_flap(values: list[float]) -> None:
    state = advance(PressureState(), reading(14.0), SETTINGS, S)
    for index, value in enumerate(values):
        state = advance(state, reading(value), SETTINGS, S * (3 + 2 * index))
        assert state.level is Level.WARNING


def test_falls_only_after_a_calm_time_and_gets_unknown_without_readings() -> None:
    state = advance(PressureState(), reading(5.0), SETTINGS, S)
    assert state.level is Level.CRITICAL
    state = advance(state, reading(50.0), SETTINGS, 3 * S)
    assert state.level is Level.CRITICAL
    state = advance(state, reading(50.0), SETTINGS, 14 * S)
    assert state.level is Level.NORMAL
    state = advance(state, None, SETTINGS, 14 * S + int(STALE_S * S))
    assert state.known
    assert not advance(state, None, SETTINGS, 40 * S).known
