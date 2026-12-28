"""What the guard decides about trees."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from ballastd.guard import policy
from ballastd.guard.model import (
    Decision,
    DecisionKind,
    Effect,
    Level,
    ProcessKey,
    ProcessRow,
    Tree,
    TreeKind,
)
from ballastd.guard.pressure import PressureState
from ballastd.guard.settings import GuardSettings

S = 1_000_000_000
GIB = 2**30
CONFIG = GuardSettings(
    unmanaged_action=Effect.STOP, guarded_action=Effect.STOP, declared_action="idle"
)


def tree(number: int, *, protected: str | None = None, memory: int = GIB) -> Tree:
    key = ProcessKey(number, number)
    row = ProcessRow(key, 1, "pytest", ("pytest",), memory, True)
    return Tree(key, TreeKind.TEST_RUNNER, "pytest", (row,), protected=protected)


def at(level: Level, since_s: float = 0, *, known: bool = True) -> PressureState:
    return PressureState(level=level, since_ns=int(since_s * S), known=known)


def run(
    history: policy.History,
    state: PressureState,
    trees: list[Tree],
    now_s: float,
    config: GuardSettings = CONFIG,
) -> tuple[policy.History, tuple[Decision, ...]]:
    now = int(now_s * S)
    found = policy.decide(state, trees, history, config, now)
    for each in found:
        held = history.held.get(each.root)
        forced = (
            held is not None
            and held.paused_at_ns is not None
            and now - held.paused_at_ns >= config.max_pause_s * S
        )
        history = policy.apply(history, each, now, forced=forced)
    return history, found


def did(found: tuple[Decision, ...]) -> list[tuple[str, int]]:
    return [(each.kind.value, each.root.pid) for each in found]


def test_lower_all_then_pause_the_newest_and_keep_one() -> None:
    trees = [tree(10), tree(20), tree(30)]
    history, found = run(policy.History(), at(Level.WARNING), trees, 1)
    assert did(found) == [
        ("deprioritise", 10),
        ("deprioritise", 20),
        ("deprioritise", 30),
        ("pause", 30),
    ]
    history, found = run(history, at(Level.WARNING), trees, 3)
    assert found == ()
    history, found = run(history, at(Level.WARNING), trees, 6)
    assert did(found) == [("pause", 20)]
    history, found = run(history, at(Level.WARNING), trees, 20)
    assert found == ()


def test_normal_resumes_the_longest_paused_one_at_a_time_then_restores() -> None:
    trees = [tree(10), tree(20), tree(30)]
    history = policy.History()
    for now in (1, 6):
        history, _ = run(history, at(Level.WARNING), trees, now)
    history, found = run(history, at(Level.NORMAL), trees, 11)
    assert did(found) == [("resume", 30)]
    history, found = run(history, at(Level.NORMAL), trees, 16)
    assert did(found) == [("resume", 20)]
    history, found = run(history, at(Level.NORMAL), trees, 17)
    assert did(found) == [("restore", 10), ("restore", 20), ("restore", 30)]
    assert history.held == {}


def test_turns_after_the_longest_pause() -> None:
    config = CONFIG.model_copy(update={"max_pause_s": 10.0, "guarded_action": Effect.PAUSE})
    config = config.model_copy(update={"unmanaged_action": Effect.PAUSE})
    trees = [tree(10), tree(20)]
    history = policy.History()
    paused: list[int] = []
    for now in range(1, 100):
        history, found = run(history, at(Level.WARNING), trees, now, config)
        paused += [each.root.pid for each in found if each.kind is DecisionKind.PAUSE]
        assert sum(each.paused for each in history.held.values()) <= 1
    assert paused[:4] == [20, 10, 20, 10]


def test_stop_only_after_critical_lasted_and_never_twice() -> None:
    trees = [tree(10), tree(20)]
    history, found = run(policy.History(), at(Level.CRITICAL, 0), trees, 1)
    assert ("pause", 20) in did(found)
    history, found = run(history, at(Level.CRITICAL, 0), trees, 21)
    assert did(found) == [("stop", 20)]
    history, found = run(history, at(Level.CRITICAL, 0), trees, 26)
    assert did(found) == [("stop", 10)]
    history, found = run(history, at(Level.CRITICAL, 0), trees, 31)
    assert found == ()


def test_off_or_unknown_or_no_longer_allowed_releases_at_once() -> None:
    trees = [tree(10), tree(20)]
    history, _ = run(policy.History(), at(Level.WARNING), trees, 1)
    for state, config in (
        (at(Level.WARNING, known=False), CONFIG),
        (at(Level.WARNING), CONFIG.model_copy(update={"enabled": False})),
        (at(Level.WARNING), CONFIG.model_copy(update={"unmanaged_action": Effect.OBSERVE})),
    ):
        _, found = run(history, state, trees, 2, config)
        assert ("resume", 20) in did(found)
        assert ("restore", 10) in did(found)


def test_protected_small_and_ignored_kinds_are_left_alone() -> None:
    state = at(Level.CRITICAL)
    trees = [tree(10, protected="x"), tree(20, memory=1)]
    assert run(policy.History(), state, trees, 100)[1] == ()
    config = CONFIG.model_copy(update={"act_on": ()})
    assert run(policy.History(), state, [tree(10)], 100, config)[1] == ()


def test_relief() -> None:
    state = at(Level.CRITICAL, 0)
    assert policy.relief(state, CONFIG, 1 * S) is None
    assert policy.relief(state, CONFIG, 5 * S) == "idle"
    assert policy.relief(state, CONFIG, 25 * S) == "idle"
    observe = CONFIG.model_copy(update={"declared_action": "observe"})
    assert policy.relief(state, observe, 25 * S) is None
    assert policy.relief(at(Level.CRITICAL, known=False), CONFIG, 25 * S) is None
    assert policy.relief(at(Level.WARNING), CONFIG, 25 * S) is None


@settings(max_examples=150, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(list(Level)),
            st.booleans(),
            st.integers(min_value=0, max_value=9),
            st.sets(st.integers(min_value=1, max_value=5)),
        ),
        max_size=40,
    ),
    st.sampled_from(list(Effect)),
)
def test_properties(steps: list[tuple[Level, bool, int, set[int]]], action: Effect) -> None:
    config = CONFIG.model_copy(
        update={"unmanaged_action": action, "max_pause_s": 15.0, "stop_after_s": 10.0}
    )
    history = policy.History()
    now, since, level, last = 1, 1, Level.NORMAL, None
    for next_level, known, wait, present in steps:
        now += wait
        if next_level is not level:
            level, since = next_level, now
        trees = [tree(n, protected="x" if n == 5 else None) for n in sorted(present)]
        history = policy.forget(history, [each.root for each in trees])
        history, found = run(history, at(level, since, known=known), trees, now, config)
        for each in found:
            assert each.root.pid != 5
            if not known:
                assert each.kind in (DecisionKind.RESUME, DecisionKind.RESTORE)
        steps_taken = [
            each for each in found if each.kind in (DecisionKind.PAUSE, DecisionKind.STOP)
        ]
        if steps_taken:
            assert len(steps_taken) == 1
            assert last is None or now - last >= config.action_gap_s
            last = now
        running = [
            each
            for each in trees
            if each.protected is None
            and each.root not in history.stopped
            and action.allows(Effect.PAUSE)
        ]
        if running and known and not any(d.kind is DecisionKind.STOP for d in found):
            resumable = [
                each for each in running if not history.held.get(each.root, policy.Held()).paused
            ]
            assert resumable or any(d.kind is DecisionKind.RESUME for d in found)


def test_three_trees_take_turns_round_after_round() -> None:
    config = CONFIG.model_copy(
        update={
            "max_pause_s": 10.0,
            "guarded_action": Effect.PAUSE,
            "unmanaged_action": Effect.PAUSE,
        }
    )
    trees = [tree(10), tree(20), tree(30), tree(40, memory=1)]
    history = policy.History()
    paused: list[tuple[int, int]] = []
    for now in range(1, 300):
        history, found = run(history, at(Level.WARNING), trees, now, config)
        paused += [(now, each.root.pid) for each in found if each.kind is DecisionKind.PAUSE]
        assert sum(each.paused for each in history.held.values()) <= 2
    late = [pid for now, pid in paused if now > 200]
    assert set(late) == {10, 20, 30}
