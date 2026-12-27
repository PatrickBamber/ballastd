"""Never call a workload idle that was used: every order of requests, readings and failures."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.metrics import OllamaReading, VllmReading
from ballastd.usage import Idle, InUse, Unknown, UseTracker

IDLE_AFTER = 100
QUIET = VllmReading(generated_tokens=5.0, prompt_tokens=7.0, running=0.0, waiting=0.0, kv_cache=0.0)


def use(tracker: UseTracker, *, lease: int = 0, since: int = 0) -> object:
    return tracker.use("w", lease_used_ns=lease, idle_after_ns=IDLE_AFTER, read_since_ns=since)


def see(
    tracker: UseTracker, reading: VllmReading | OllamaReading | None, asked: int, answered: int
) -> None:
    tracker.observe("w", reading, asked_at_ns=asked, answered_at_ns=answered)


def test_idle_needs_the_whole_time_without_use_since_it_was_first_seen() -> None:
    tracker = UseTracker()
    see(tracker, QUIET, 1000, 1010)
    see(tracker, QUIET, 1109, 1200)
    assert use(tracker) == InUse(1010)
    see(tracker, QUIET, 1110, 1201)
    assert use(tracker) == Idle(1010)


@pytest.mark.parametrize(
    "change",
    [{"running": 1.0}, {"waiting": 2.0}, {"generated_tokens": 6.0}, {"prompt_tokens": 8.0}],
)
def test_every_signal_of_use_starts_the_time_again(change: dict[str, Any]) -> None:
    tracker = UseTracker()
    see(tracker, QUIET, 0, 0)
    see(tracker, replace(QUIET, **change), 500, 510)
    assert use(tracker) == InUse(510)


def test_a_renewed_lease_is_use() -> None:
    tracker = UseTracker()
    see(tracker, QUIET, 0, 0)
    see(tracker, QUIET, 500, 500)
    assert use(tracker, lease=450) == InUse(450)


@pytest.mark.parametrize(
    "reading",
    [
        None,
        OllamaReading(()),
        replace(QUIET, running=None),
        replace(QUIET, waiting=None),
        replace(QUIET, generated_tokens=None),
        replace(QUIET, prompt_tokens=None),
    ],
)
def test_without_the_signals_it_is_unknown_and_never_idle(
    reading: VllmReading | OllamaReading | None,
) -> None:
    assert isinstance(use(UseTracker()), Unknown)
    fresh, seen = UseTracker(), UseTracker()
    see(seen, QUIET, 0, 0)
    for tracker in (fresh, seen):
        see(tracker, reading, 1000, 1000)
        assert isinstance(use(tracker), Unknown)


def test_old_figures_do_not_prove_that_nothing_runs() -> None:
    tracker = UseTracker()
    see(tracker, QUIET, 0, 0)
    see(tracker, QUIET, 500, 500)
    assert use(tracker, since=500) == Idle(0)
    assert isinstance(use(tracker, since=501), Unknown)


_STEP = st.tuples(
    st.integers(min_value=0, max_value=60),
    st.sampled_from(["read", "read", "read", "fail", "begin", "end", "renew", "restart"]),
)


@given(st.lists(_STEP, max_size=60), st.integers(min_value=0, max_value=200))
def test_what_was_used_lately_is_never_idle(steps: list[tuple[int, str]], reading_age: int) -> None:
    tracker = UseTracker()
    read_at = 0
    now, running, tokens, lease = 0, 0, 0.0, 0
    last_use = use_at_reading = ran = 0
    for wait, step in steps:
        now += wait
        if running:
            last_use = now
        match step:
            case "begin":
                running, tokens, last_use = running + 1, tokens + 3, now
            case "end" if running:
                running, tokens, last_use = running - 1, tokens + 2, now
            case "renew":
                lease = last_use = now
            case "restart":
                tracker = UseTracker()
            case "fail":
                see(tracker, None, now, now)
            case "read":
                see(tracker, VllmReading(tokens, tokens, float(running), 0.0), now, now)
                read_at, use_at_reading, ran = now, last_use, running
        found = use(tracker, lease=lease, since=now - reading_age)
        if isinstance(found, Idle):
            assert read_at >= now - reading_age
            assert ran == 0
            assert read_at - max(use_at_reading, lease) >= IDLE_AFTER
            assert found.since_ns >= max(use_at_reading, lease)


@pytest.mark.parametrize("gap", [None, replace(QUIET, running=1.0, generated_tokens=None)])
def test_after_a_gap_the_time_starts_again(gap: VllmReading | None) -> None:
    tracker = UseTracker()
    see(tracker, QUIET, 0, 0)
    see(tracker, gap, 400, 400)
    see(tracker, QUIET, 500, 500)
    assert use(tracker) == InUse(500)


def test_equal_totals_with_other_counters_are_use() -> None:
    tracker = UseTracker()
    see(tracker, QUIET, 0, 0)
    see(tracker, replace(QUIET, counters=frozenset({("t", "e=1", 5.0)})), 500, 500)
    assert use(tracker) == InUse(500)


def test_seen_is_forgotten_when_the_workload_stops() -> None:
    tracker = UseTracker()
    assert not tracker.seen("w")
    see(tracker, QUIET, 0, 0)
    assert tracker.seen("w")
    tracker.keep_only(())
    assert not tracker.seen("w")
