"""What is remembered of a workload: bounded, and never a made-up figure."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from ballastd import history
from ballastd.history import WorkloadHistory

S = 1_000_000_000


def test_the_peak_also_counts_what_no_sample_shows() -> None:
    seen = WorkloadHistory()
    for second, usage in enumerate([10, 99, 20, 20, 20, 30]):
        seen.used("a", {"gpu0": usage}, second * S)
    found = seen.of("a")
    assert [(m.at_ns // S, m.usage["gpu0"]) for m in found.memory] == [(0, 10), (5, 30)]
    assert found.peak == {"gpu0": 99}


def test_nothing_measured_leaves_no_sample() -> None:
    seen = WorkloadHistory()
    seen.used("a", {}, S)
    assert seen.of("a") == history.Recorded()


def test_a_rate_needs_two_readings_in_a_row_of_the_same_counter() -> None:
    seen = WorkloadHistory()
    for second, tokens in [(0, 100), (10, 600), (20, None), (30, 900), (40, 5), (50, 25)]:
        seen.counted("a", tokens, second * S)
    seen.counted("a", 1000, 500 * S)
    seen.counted("a", 1001, 500 * S + S // 10)
    assert [(r.at_ns // S, r.tokens_per_s) for r in seen.of("a").rates] == [(10, 50.0), (50, 2.0)]


def test_samples_end_with_the_workload_and_events_stay() -> None:
    seen = WorkloadHistory()
    seen.used("a", {"host": 1}, 0)
    seen.happened("a", "failed", "orphan_process_dead", S)
    seen.keep_only({"b"})
    found = seen.of("a")
    assert (found.memory, found.peak) == ((), {})
    assert [(e.name, e.reason) for e in found.events] == [("failed", "orphan_process_dead")]


@given(st.lists(st.tuples(st.integers(0, 100), st.integers(0, 50)), max_size=400))
def test_it_never_grows_beyond_its_bounds(steps: list[tuple[int, int]]) -> None:
    seen = WorkloadHistory()
    now = 0
    for workload, seconds in steps:
        now += seconds * S
        seen.used(str(workload % 3), {"host": seconds}, now)
        seen.happened(str(workload), "ready", None, now)
    names = [str(n) for n in range(101)]
    assert sum(bool(seen.of(n).events) for n in names) <= history.WORKLOADS
    assert all(len(seen.of(n).events) <= history.EVENTS for n in names)


def test_only_the_last_samples_are_kept() -> None:
    seen = WorkloadHistory()
    for index in range(history.SAMPLES + 50):
        seen.used("a", {"host": index}, index * 5 * S)
        seen.counted("a", index * 10.0, index * 5 * S)
    found = seen.of("a")
    assert (len(found.memory), len(found.rates)) == (history.SAMPLES, history.SAMPLES)
    assert found.memory[-1].usage["host"] == history.SAMPLES + 49
