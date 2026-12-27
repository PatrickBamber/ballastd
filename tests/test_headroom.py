"""The pure recommendation of live headroom: limiting factor, scale action, limits."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.headroom import (
    GuardReading,
    GuardState,
    HeadroomLimits,
    HeadroomSnapshot,
    LimitingFactor,
    Recommendation,
    Room,
    ScaleAction,
    recommend,
)

MIB = 2**20
W = 1024 * MIB
R = 1024 * MIB

LIMITS = HeadroomLimits(
    per_worker_mib=1024, reserve_mib=1024, max_recommended_slots=16, swapout_mib_per_s=32
)


def room(admissible: int, debt: int = 0, unattributed: int = 0) -> Room:
    return Room(admissible, debt, unattributed)


def holding(usable_workers: int, extra: int = 0, debt: int = 0, unattributed: int = 0) -> Room:
    return room(R + usable_workers * W + extra, debt, unattributed)


def refusing(
    factor: LimitingFactor = LimitingFactor.GUARD_ACTIVE,
    *,
    critical: bool = False,
    detail: str = "",
) -> GuardReading:
    return GuardReading(GuardState.REFUSING, factor, critical, detail)


def answer(memory: Room | None, limits: HeadroomLimits = LIMITS, **more: Any) -> Recommendation:
    return recommend(HeadroomSnapshot(memory=memory, **more), limits)


def expect(
    found: Recommendation,
    factor: LimitingFactor,
    action: ScaleAction,
    recommended: int,
    safe: int,
) -> None:
    assert (
        found.limiting_factor,
        found.scale_action,
        found.recommended_additional_workers,
        found.safe_total_concurrency,
    ) == (factor, action, recommended, safe)
    assert found.reason


def test_vocabulary() -> None:
    assert {f.value for f in LimitingFactor} == {
        "memory",
        "commit_limit",
        "memory_pressure",
        "swap",
        "active_reservations",
        "guard_active",
        "max_slots_cap",
        "admission_closed",
        "telemetry_unavailable",
    }
    assert {a.value for a in ScaleAction} == {"scale_up", "hold", "scale_down"}
    assert {g.value for g in GuardState} == {"clear", "refusing", "unreadable"}


def test_memory_limits_the_count_and_is_said_in_mib() -> None:
    found = answer(room(R + 4300 * MIB), active_workers=2)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 4, 6)
    assert found.available_headroom_mib == 4300
    assert found.shortfall_mib == 0
    assert "1024" in found.reason
    assert "4300" in found.reason


def test_exactly_one_worker_fits() -> None:
    found = answer(room(R + W))
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 1, 1)


def test_one_byte_less_than_a_worker() -> None:
    found = answer(room(R + W - 1), active_workers=3)
    expect(found, LimitingFactor.MEMORY, ScaleAction.HOLD, 0, 3)
    assert found.available_headroom_mib == 1023


@pytest.mark.parametrize("admissible", [0, R, R - 1, 1])
def test_zero_headroom_and_a_reserve_larger_than_available(admissible: int) -> None:
    found = answer(room(admissible), active_workers=2)
    expect(found, LimitingFactor.MEMORY, ScaleAction.HOLD, 0, 2)
    assert found.available_headroom_mib == 0
    assert found.shortfall_mib == 0


def test_cap_below_what_fits() -> None:
    limits = replace(LIMITS, max_recommended_slots=4)
    found = answer(holding(10), limits, active_workers=1)
    expect(found, LimitingFactor.MAX_SLOTS_CAP, ScaleAction.SCALE_UP, 3, 4)


@pytest.mark.parametrize("active", [4, 9])
def test_cap_reached_or_below_the_active_workers(active: int) -> None:
    limits = replace(LIMITS, max_recommended_slots=4)
    found = answer(holding(10), limits, active_workers=active)
    expect(found, LimitingFactor.MAX_SLOTS_CAP, ScaleAction.HOLD, 0, active)


def test_cap_equal_to_what_fits_is_not_the_cap() -> None:
    limits = replace(LIMITS, max_recommended_slots=3)
    found = answer(holding(3), limits)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 3, 3)


def test_cap_comes_before_reservations_and_commit() -> None:
    limits = replace(LIMITS, max_recommended_slots=1)
    found = answer(holding(3, debt=8 * W), limits, commit=holding(2))
    expect(found, LimitingFactor.MAX_SLOTS_CAP, ScaleAction.SCALE_UP, 1, 1)


def test_active_reservations_limit_when_more_would_fit_without_them() -> None:
    found = answer(holding(2, debt=2 * W, unattributed=2 * W), active_workers=1)
    expect(found, LimitingFactor.ACTIVE_RESERVATIONS, ScaleAction.SCALE_UP, 2, 3)


def test_a_hold_too_small_to_cost_a_worker_is_not_named() -> None:
    found = answer(holding(2, debt=W - 1), active_workers=1)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 2, 3)


def test_reservations_held_against_one_room_while_the_other_limits() -> None:
    found = answer(holding(5, debt=4 * W), commit=holding(2))
    expect(found, LimitingFactor.COMMIT_LIMIT, ScaleAction.SCALE_UP, 2, 2)


def test_the_smaller_commit_limit() -> None:
    found = answer(holding(5), commit=holding(2))
    expect(found, LimitingFactor.COMMIT_LIMIT, ScaleAction.SCALE_UP, 2, 2)
    assert found.available_headroom_mib == 2048


@pytest.mark.parametrize("commit", [holding(2), holding(3)])
def test_a_tie_or_a_larger_commit_limit_is_memory(commit: Room) -> None:
    found = answer(holding(2), commit=commit)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 2, 2)


def test_commit_smaller_by_one_byte() -> None:
    found = answer(holding(2, 1), commit=holding(2))
    assert found.limiting_factor is LimitingFactor.COMMIT_LIMIT


def test_switching_holds() -> None:
    found = answer(holding(5), switching=True, active_workers=2)
    expect(found, LimitingFactor.ACTIVE_RESERVATIONS, ScaleAction.HOLD, 0, 2)
    assert found.available_headroom_mib == 5120


@pytest.mark.parametrize("rate", [32 * MIB, 33 * MIB, 1e12])
def test_swapping_out_at_the_limit_holds(rate: float) -> None:
    found = answer(holding(5), swapout_bytes_per_s=rate, active_workers=2)
    expect(found, LimitingFactor.SWAP, ScaleAction.HOLD, 0, 2)


@pytest.mark.parametrize("rate", [None, 0.0, 32 * MIB - 1])
def test_below_the_swap_limit_or_unknown_yet(rate: float | None) -> None:
    found = answer(holding(5), swapout_bytes_per_s=rate)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 5, 5)


def test_a_swap_limit_of_zero_turns_the_check_off() -> None:
    limits = replace(LIMITS, swapout_mib_per_s=0)
    found = answer(holding(5), limits, swapout_bytes_per_s=1e12)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 5, 5)


@pytest.mark.parametrize("rate", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_a_swap_rate_that_cannot_be_is_unreadable(rate: float) -> None:
    found = answer(holding(5), swapout_bytes_per_s=rate, active_workers=1)
    expect(found, LimitingFactor.TELEMETRY_UNAVAILABLE, ScaleAction.HOLD, 0, 1)


@pytest.mark.parametrize(
    "factor",
    [LimitingFactor.MEMORY_PRESSURE, LimitingFactor.SWAP, LimitingFactor.GUARD_ACTIVE],
)
def test_a_refusing_guard_names_the_factor(factor: LimitingFactor) -> None:
    guard = refusing(factor, detail="the guard says stop")
    found = answer(holding(5), guard=guard, active_workers=2)
    expect(found, factor, ScaleAction.HOLD, 0, 2)
    assert "the guard says stop" in found.reason


@pytest.mark.parametrize("active", [0, 1, 4])
def test_a_critical_guard_sheds_one(active: int) -> None:
    guard = refusing(LimitingFactor.MEMORY_PRESSURE, critical=True)
    found = answer(holding(5), guard=guard, active_workers=active)
    expect(found, LimitingFactor.MEMORY_PRESSURE, ScaleAction.SCALE_DOWN, 0, max(0, active - 1))
    assert found.shortfall_mib == 0


def test_critical_without_refusing_means_nothing() -> None:
    guard = GuardReading(GuardState.CLEAR, critical=True)
    found = answer(holding(2), guard=guard)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_UP, 2, 2)


def everything_wrong() -> HeadroomSnapshot:
    return HeadroomSnapshot(
        memory=holding(0, debt=20 * W),
        commit=None,
        guard=GuardReading(GuardState.UNREADABLE, detail="guard unreadable"),
        swapout_bytes_per_s=1e12,
        active_workers=3,
        switching=True,
        closed="a drain is in progress",
        problem="the last sweep failed",
    )


def test_precedence_of_each_factor_over_the_next() -> None:
    limits = replace(LIMITS, max_recommended_slots=1)
    bad = everything_wrong()

    def factor(snapshot: HeadroomSnapshot) -> LimitingFactor:
        found = recommend(snapshot, limits)
        assert found.recommended_additional_workers == 0 or snapshot.closed is None
        return found.limiting_factor

    assert factor(bad) is LimitingFactor.TELEMETRY_UNAVAILABLE
    assert "the last sweep failed" in recommend(bad, limits).reason
    observed = replace(bad, problem=None)
    assert factor(observed) is LimitingFactor.TELEMETRY_UNAVAILABLE
    readable = replace(observed, guard=refusing(LimitingFactor.SWAP, detail="swap files"))
    assert factor(readable) is LimitingFactor.ADMISSION_CLOSED
    assert "a drain is in progress" in recommend(readable, limits).reason
    open_again = replace(readable, closed=None, swapout_bytes_per_s=None)
    assert factor(open_again) is LimitingFactor.SWAP
    pressed = replace(
        open_again,
        guard=refusing(LimitingFactor.MEMORY_PRESSURE),
        swapout_bytes_per_s=1e12,
    )
    assert factor(pressed) is LimitingFactor.MEMORY_PRESSURE
    calm = replace(pressed, guard=GuardReading())
    assert factor(calm) is LimitingFactor.SWAP
    still = replace(calm, swapout_bytes_per_s=None)
    assert factor(still) is LimitingFactor.ACTIVE_RESERVATIONS
    idle = replace(still, switching=False, memory=holding(5), active_workers=1)
    assert factor(idle) is LimitingFactor.MAX_SLOTS_CAP


def test_closed_holds_and_says_why() -> None:
    found = answer(holding(5), closed="the daemon is closing", active_workers=2)
    expect(found, LimitingFactor.ADMISSION_CLOSED, ScaleAction.HOLD, 0, 2)
    assert "the daemon is closing" in found.reason
    assert found.available_headroom_mib == 5120


@pytest.mark.parametrize(
    "more",
    [{"problem": "no recent successful sweep"}, {}],
    ids=["problem", "no memory"],
)
def test_unknown_telemetry_holds_even_in_a_shortage(more: dict[str, Any]) -> None:
    memory = room(-10 * W) if more else None
    guard = refusing(LimitingFactor.MEMORY_PRESSURE, critical=True)
    found = answer(memory, commit=room(-10 * W), guard=guard, active_workers=3, **more)
    expect(found, LimitingFactor.TELEMETRY_UNAVAILABLE, ScaleAction.HOLD, 0, 3)
    assert found.available_headroom_mib is None
    assert found.shortfall_mib == 0


def test_an_unreadable_guard_never_scales_up() -> None:
    found = answer(holding(5), guard=GuardReading(GuardState.UNREADABLE), active_workers=1)
    expect(found, LimitingFactor.TELEMETRY_UNAVAILABLE, ScaleAction.HOLD, 0, 1)


@pytest.mark.parametrize(
    "more",
    [
        {"guard": GuardReading(GuardState.UNREADABLE)},
        {"closed": "a drain is in progress"},
        {"swapout_bytes_per_s": 1e12},
        {"switching": True},
    ],
)
def test_a_proven_shortage_sheds_whatever_else_holds(more: dict[str, Any]) -> None:
    found = answer(room(-2 * W), active_workers=5, **more)
    assert found.scale_action is ScaleAction.SCALE_DOWN
    assert found.recommended_additional_workers == 0
    assert found.safe_total_concurrency == 3
    assert found.shortfall_mib == 2048


@pytest.mark.parametrize(
    ("deficit", "shortfall", "shed"),
    [
        (1, 1, 1),
        (MIB, 1, 1),
        (MIB + 1, 2, 1),
        (W, 1024, 1),
        (W + 1, 1025, 2),
        (3 * W, 3072, 3),
        (3 * W + 1, 3073, 4),
    ],
)
def test_shed_count_and_shortfall_round_up(deficit: int, shortfall: int, shed: int) -> None:
    found = answer(room(-deficit), active_workers=10)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_DOWN, 0, 10 - shed)
    assert found.shortfall_mib == shortfall
    assert found.available_headroom_mib == 0


@pytest.mark.parametrize("active", [0, 1])
def test_shedding_never_goes_below_zero(active: int) -> None:
    found = answer(room(-50 * W), active_workers=active)
    expect(found, LimitingFactor.MEMORY, ScaleAction.SCALE_DOWN, 0, 0)


@pytest.mark.parametrize("admissible", [-2 * W, -W, -1])
def test_unattributed_reservations_alone_never_shed(admissible: int) -> None:
    held = room(admissible, debt=2 * W, unattributed=2 * W)
    found = answer(held, active_workers=2)
    assert found.scale_action is ScaleAction.HOLD
    assert found.safe_total_concurrency == 2
    assert found.shortfall_mib == 0


def test_the_shortage_left_after_unattributed_reservations_is_proven() -> None:
    held = room(-3000 * MIB, debt=1000 * MIB, unattributed=1000 * MIB)
    found = answer(held, active_workers=5)
    assert found.scale_action is ScaleAction.SCALE_DOWN
    assert found.shortfall_mib == 2000
    assert found.safe_total_concurrency == 3


def test_the_worst_room_counts_for_the_shortage() -> None:
    found = answer(room(-W), commit=room(-3 * W), active_workers=5)
    assert found.shortfall_mib == 3072
    assert found.safe_total_concurrency == 2


@pytest.mark.parametrize(
    "name",
    ["per_worker_mib", "reserve_mib", "max_recommended_slots", "swapout_mib_per_s"],
)
@pytest.mark.parametrize(
    ("value", "error"),
    [(-1, ValueError), (True, TypeError), (False, TypeError), (1.0, TypeError), ("1", TypeError)],
)
def test_invalid_limits(name: str, value: object, error: type[Exception]) -> None:
    given_values: dict[str, Any] = {
        "per_worker_mib": 1,
        "reserve_mib": 0,
        "max_recommended_slots": 1,
        "swapout_mib_per_s": 0,
        name: value,
    }
    with pytest.raises(error):
        HeadroomLimits(**given_values)


@pytest.mark.parametrize("name", ["per_worker_mib", "max_recommended_slots"])
def test_limits_that_may_not_be_zero(name: str) -> None:
    with pytest.raises(ValueError, match=name):
        replace(LIMITS, **{name: 0})


def test_limits_that_may_be_zero() -> None:
    limits = HeadroomLimits(1, 0, 1, 0)
    assert answer(room(MIB), limits).recommended_additional_workers == 1


sizes = st.integers(-64 * W, 64 * W) | st.integers(-64, 64).map(lambda n: n * W)
amounts = st.integers(0, 64 * W) | st.integers(0, 64).map(lambda n: n * W)


@st.composite
def rooms(draw: st.DrawFn) -> Room:
    debt = draw(amounts)
    return Room(draw(sizes), debt, draw(st.integers(0, debt)))


guards = st.builds(
    GuardReading,
    state=st.sampled_from(list(GuardState)),
    factor=st.sampled_from(
        [LimitingFactor.MEMORY_PRESSURE, LimitingFactor.SWAP, LimitingFactor.GUARD_ACTIVE]
    ),
    critical=st.booleans(),
)
usual = st.just(GuardReading()) | guards
snapshots = st.builds(
    HeadroomSnapshot,
    memory=st.none() | rooms() | rooms(),
    commit=st.none() | rooms(),
    guard=usual,
    swapout_bytes_per_s=st.none() | st.floats(0, 1e9) | st.just(float("nan")),
    active_workers=st.integers(0, 40),
    switching=st.sampled_from([False, False, True]),
    closed=st.sampled_from([None, None, "a drain is in progress"]),
    problem=st.sampled_from([None, None, "no recent successful sweep"]),
)
limit_sets = st.builds(
    HeadroomLimits,
    per_worker_mib=st.integers(1, 8192),
    reserve_mib=st.integers(0, 8192),
    max_recommended_slots=st.integers(1, 64),
    swapout_mib_per_s=st.integers(0, 64),
)


@given(snapshot=snapshots, limits=limit_sets)
def test_invariants(snapshot: HeadroomSnapshot, limits: HeadroomLimits) -> None:
    found = recommend(snapshot, limits)
    count = found.recommended_additional_workers
    active = snapshot.active_workers
    assert count >= 0
    assert found.safe_total_concurrency >= 0
    assert found.shortfall_mib >= 0
    assert (found.scale_action is ScaleAction.SCALE_UP) == (count > 0)
    if found.scale_action is ScaleAction.SCALE_DOWN:
        assert found.safe_total_concurrency <= active
    else:
        assert found.safe_total_concurrency == active + count
    if count:
        assert snapshot.memory is not None
        assert snapshot.problem is None
        assert snapshot.closed is None
        assert snapshot.guard.state is GuardState.CLEAR
        assert not snapshot.switching
        held = [r for r in (snapshot.memory, snapshot.commit) if r is not None]
        needed = count * limits.per_worker_mib * MIB + limits.reserve_mib * MIB
        assert needed <= min(r.admissible_bytes for r in held)
        assert active + count <= limits.max_recommended_slots


@given(snapshot=snapshots, limits=limit_sets, more=amounts, data=st.data())
def test_more_reservation_debt_never_raises_the_recommendation(
    snapshot: HeadroomSnapshot, limits: HeadroomLimits, more: int, data: st.DataObject
) -> None:
    unmeasured = data.draw(st.integers(0, more))

    def owing(found: Room | None) -> Room | None:
        if found is None:
            return None
        return Room(
            found.admissible_bytes - more,
            found.reservation_debt_bytes + more,
            found.unattributed_bytes + unmeasured,
        )

    later = replace(snapshot, memory=owing(snapshot.memory), commit=owing(snapshot.commit))
    before = recommend(snapshot, limits).recommended_additional_workers
    assert recommend(later, limits).recommended_additional_workers <= before
