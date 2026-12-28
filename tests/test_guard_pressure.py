"""Levels that rise at once and fall only after a calm time."""

from __future__ import annotations

import pytest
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


def test_a_level_begins_anew_with_the_first_reading_after_a_gap() -> None:
    limit = S + int(STALE_S * S)
    first = advance(PressureState(), reading(5.0), SETTINGS, S)
    failed = advance(first, None, SETTINGS, limit - S)
    assert failed.known
    for state in (first, failed):
        assert advance(state, reading(5.0), SETTINGS, limit).since_ns == S
        assert advance(state, reading(5.0), SETTINGS, limit + 1).since_ns == limit + 1
        assert advance(state, reading(50.0), SETTINGS, limit).level is Level.CRITICAL
        assert advance(state, reading(50.0), SETTINGS, limit + 1).level is Level.NORMAL


@pytest.mark.parametrize("interval_s", [14.0, 20.0, 60.0])
def test_a_long_interval_is_no_gap_but_a_missed_reading_in_it_is(interval_s: float) -> None:
    config = GuardSettings(interval_s=interval_s)
    look = int((interval_s + 1.5) * S)
    state = advance(PressureState(), reading(5.0), config, S)
    for number in range(1, 5):
        state = advance(state, reading(5.0), config, S + number * look)
        assert state.since_ns == S
    missed = advance(state, None, config, S + 5 * look)
    assert advance(missed, reading(5.0), config, S + 6 * look).since_ns == S + 6 * look
