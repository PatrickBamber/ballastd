"""Which idle workloads Optimise offers: the default policy, and that it can be replaced."""

from __future__ import annotations

from dataclasses import replace
from typing import get_args

import pytest

from ballastd.idlepolicy import POLICIES, IdleRules, IdleWorkload, PolicyName, RecentUse
from ballastd.metrics import VllmReading
from ballastd.usage import USES_KEPT, UseTracker

S = 1_000_000_000
NOW = 10_000 * S
QUIET = VllmReading(generated_tokens=1.0, prompt_tokens=1.0, running=0.0, waiting=0.0)
BUSY = replace(QUIET, running=1.0)


def idle(*seconds_ago: int, **rules: float) -> IdleWorkload:
    uses = tuple(NOW - ago * S for ago in seconds_ago)
    given = replace(IdleRules(900.0), **rules)  # type: ignore[arg-type]
    return IdleWorkload("chat", given, NOW, NOW - 900 * S, uses)


@pytest.mark.parametrize(
    ("workload", "reason"),
    [
        (idle(), None),
        (idle(3000, 1000), None),
        (idle(3600, 2000, 1000), "recently active: used 3 times in the last 60 min"),
        (idle(3601, 2000, 1000), None),
        (idle(1000, recent_uses=1), "recently active: used once in the last 60 min"),
        (idle(9, 5, recent_uses=2, recent_within_s=30.0), "used 2 times in the last 30 s"),
        (idle(80, recent_uses=1, recent_within_s=89.0), "used once in the last 89 s"),
        (idle(3000, 2000, 1000, recent_uses=0), None),
    ],
)
def test_what_was_used_several_times_lately_is_held_back(
    workload: IdleWorkload, reason: str | None
) -> None:
    found = RecentUse().keep(workload)
    assert found is None if reason is None else reason in (found or "")


def test_every_name_has_a_policy_and_off_offers_nothing() -> None:
    assert set(POLICIES) == set(get_args(PolicyName))
    assert "off" in (POLICIES["off"].keep(idle()) or "")


def seen(*steps: tuple[int, VllmReading | None]) -> tuple[int, ...]:
    tracker = UseTracker()
    for second, reading in steps:
        tracker.observe("w", reading, asked_at_ns=second * S, answered_at_ns=second * S)
    return tuple(at // S for at in tracker.uses("w"))


def test_uses_are_counted_apart_only_after_a_quiet_minute() -> None:
    more = replace(QUIET, generated_tokens=2.0)
    assert seen((0, QUIET), (15, QUIET)) == ()
    assert seen((0, BUSY)) == (0,)
    assert seen((0, QUIET), (15, more), (30, more)) == (15,), "over between two readings"
    assert seen(*((at, BUSY) for at in range(0, 600, 15))) == (585,), "one long request"
    assert seen((0, BUSY), (30, QUIET), (59, BUSY), (90, QUIET), (119, BUSY)) == (59, 119)
    assert seen((0, BUSY), (15, None), (75, BUSY), (150, BUSY)) == (150,), "never seen quiet"


def test_a_server_that_started_again_was_not_used_by_that() -> None:
    fresh = replace(QUIET, generated_tokens=0.0, prompt_tokens=0.0)
    assert seen((0, QUIET), (100, fresh), (200, fresh)) == ()
    assert seen((0, QUIET), (100, fresh), (200, QUIET)) == (200,)


def test_a_reading_that_failed_is_no_use_and_forgets_none() -> None:
    assert seen((0, BUSY), (100, None), (200, QUIET)) == (0,)


def test_only_so_many_uses_are_kept() -> None:
    steps = [((at * 100, BUSY), (at * 100 + 50, QUIET)) for at in range(USES_KEPT + 20)]
    uses = seen(*(step for pair in steps for step in pair))
    assert (len(uses), uses[-1]) == (USES_KEPT, (USES_KEPT + 19) * 100)
