"""The order of waiting work, as pure functions."""

from __future__ import annotations

from pathlib import Path
from random import Random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd import queuepolicy
from ballastd.queuepolicy import DEFAULT_POLICY, POLICIES, Rules, Share, Waiting, cleared, ordered

RAM = frozenset({"ram"})


def item(name: str, waited: float = 0.0, owner: str = "", **more: object) -> Waiting:
    fields: dict[str, object] = {"resources": RAM, **more}
    return Waiting(name, owner or name, waited, **fields)  # type: ignore[arg-type]


def order(items: list[Waiting], rules: Rules, shares: dict[str, Share] | None = None) -> str:
    return " ".join(each.id for each in ordered(items, rules, shares))


ITEMS = [
    item("a", 9, "ann", amount=4, priority=0, estimate_s=60.0, gives_up_in_s=50.0),
    item("b", 8, "ann", amount=4, priority=5, estimate_s=5.0),
    item("c", 7, "bob", amount=4, priority=2, gives_up_in_s=3.0),
    item("d", 6, "cat", amount=4, priority=5, estimate_s=30.0, gives_up_in_s=20.0),
]
EXPECTED = {
    "first_fit": "a b c d",
    "fifo": "a b c d",
    "priority": "b d c a",
    "shortest": "b d a c",
    "fair_share": "a c d b",
    "deadline": "c d a b",
}


def test_bcoord_has_the_same_rules() -> None:
    ours = Path(queuepolicy.__file__)
    root = Path(__file__).resolve().parents[1]
    theirs = root / "packages/coord/src/ballastd_coord/queuepolicy.py"
    if not (root / "packages").is_dir():
        pytest.skip("an unpacked sdist has no packages/")
    assert theirs.read_text(encoding="utf-8") == ours.read_text(encoding="utf-8")


def test_every_policy_has_its_expected_order() -> None:
    assert set(EXPECTED) == set(POLICIES)
    for name, wanted in EXPECTED.items():
        assert order(ITEMS, Rules(name)) == wanted, name


TIED = [
    item("b", 1, "ann", amount=4, priority=5, estimate_s=3.0, gives_up_in_s=3.0),
    item("a", 1, "bob", amount=4, priority=5, estimate_s=3.0, gives_up_in_s=3.0),
    item("c", 9, "cat", amount=4, priority=5, estimate_s=3.0, gives_up_in_s=3.0),
]
TIED_SHARES = {"ann": Share(0), "bob": Share(0), "cat": Share(0)}


@pytest.mark.parametrize("policy", POLICIES)
def test_equal_keys_break_ties_by_wait_then_id(policy: str) -> None:
    """Equal primary keys: whoever waited longer, then the smaller id. Input order is ignored."""
    rules = Rules(policy)
    assert order(TIED, rules, TIED_SHARES) == "c a b"
    assert order(list(reversed(TIED)), rules, TIED_SHARES) == "c a b"


@pytest.mark.parametrize("policy", ["shortest", "deadline"])
def test_a_missing_estimate_or_deadline_goes_last(policy: str) -> None:
    items = [
        item("late", 9, estimate_s=None, gives_up_in_s=None),
        item("soon", 1, estimate_s=1.0, gives_up_in_s=1.0),
        item("also", 8, estimate_s=None, gives_up_in_s=None),
    ]
    assert order(items, Rules(policy)) == "soon late also"


def test_fair_share_counts_held_bytes_and_queued_amounts_not_the_request_size() -> None:
    """A holder waits behind a newcomer. A second request of the holder waits behind both.
    The size of the request that is asked now does not move it."""
    items = [
        item("ann-big", 9, "ann", amount=40),
        item("bob", 1, "bob", amount=4),
        item("ann-small", 8, "ann", amount=4),
    ]
    shares = {"ann": Share(40), "bob": Share(0)}
    assert order(items, Rules("fair_share"), shares) == "bob ann-big ann-small"
    mixed = [
        item("large", 9, "ann", amount=40, priority=1, gives_up_in_s=20.0),
        item("small", 1, "bob", amount=1, priority=9, gives_up_in_s=2.0),
    ]
    assert order(mixed, Rules("priority")) == "small large"
    assert order(mixed, Rules("deadline")) == "small large"
    assert order(mixed, Rules("fair_share"), {"ann": Share(0), "bob": Share(8)}) == "large small"


def test_ageing_is_the_starvation_bound_when_a_holder_or_a_late_deadline_waits() -> None:
    held = item("held", 31.0, "ann", amount=40, priority=0, gives_up_in_s=50.0)
    fresh = item("fresh", 1.0, "bob", amount=4, priority=9, gives_up_in_s=1.0)
    shares = {"ann": Share(40), "bob": Share(0)}
    for policy in ("fair_share", "deadline", "priority"):
        rules = Rules(policy)
        assert order([held, fresh], rules, shares) == "fresh held", policy
        aged = Rules(policy, ageing_s=30.0)
        assert order([held, fresh], aged, shares) == "held fresh", policy


def test_an_owner_that_was_served_longest_ago_goes_first_among_equals() -> None:
    items = [item("a", 9, "ann"), item("b", 1, "bob"), item("c", 0, "cat")]
    shares = {"ann": Share(0, 1.0), "bob": Share(0, 5.0)}
    assert order(items, Rules("fair_share"), shares) == "c b a"
    assert order(items, Rules("fair_share"), {"cat": Share(10), "bob": Share(4)}) == "a b c"


@pytest.mark.parametrize("policy", POLICIES)
def test_an_aged_item_goes_first_under_every_policy(policy: str) -> None:
    aged = item("old", 31.0, "ann", priority=-9)
    items = [aged, *(item(f"n{n}", 1.0, priority=9, estimate_s=1.0) for n in range(3))]
    assert ordered(items, Rules(policy, ageing_s=30.0), {"ann": Share(99)})[0] is aged


def test_the_default_holds_nobody_back() -> None:
    assert Rules().policy == DEFAULT_POLICY
    turn = cleared(ordered(ITEMS, Rules()), Rules(), lambda _: False)
    assert turn == {"a", "b", "c", "d"}


def test_only_the_first_of_those_that_share_something_has_its_turn() -> None:
    rules = Rules("fifo")
    items = [
        item("a", 9),
        item("b", 8, resources=frozenset({"vram"})),
        item("c", 7, resources=frozenset({"ram", "vram"})),
        item("d", 6, resources=frozenset({"other"})),
    ]
    assert cleared(ordered(items, rules), rules, lambda _: False) == {"a", "b", "d"}


def test_backfill_passes_what_does_not_fit_until_that_has_aged() -> None:
    items = [item("big", 20), item("small", 5), item("tiny", 1)]
    for ageing, wanted in ((0.0, {"big", "small"}), (30.0, {"big", "small"}), (10.0, {"big"})):
        rules = Rules("fifo", ageing_s=ageing, backfill=True)
        assert cleared(ordered(items, rules), rules, lambda i: i.id != "big") == wanted


def test_wrong_rules_are_refused() -> None:
    for policy, ageing in (("random", 0.0), ("fifo", -1.0), ("fifo", float("nan"))):
        with pytest.raises(ValueError, match=r"queue policy|ageing_s"):
            Rules(policy, ageing)


waiting = st.builds(
    Waiting,
    id=st.uuids().map(str),
    owner=st.sampled_from(["ann", "bob", "cat"]),
    waited_s=st.floats(0, 100),
    amount=st.integers(0, 2**40),
    priority=st.integers(-1000, 1000),
    estimate_s=st.none() | st.floats(0.1, 1e6),
    gives_up_in_s=st.none() | st.floats(0, 60),
    resources=st.frozensets(st.sampled_from(["ram", "gpu0", "gpu1"]), min_size=1),
)


@given(
    items=st.lists(waiting, max_size=12, unique_by=lambda each: each.id),
    policy=st.sampled_from(sorted(POLICIES)),
    ageing=st.sampled_from([0.0, 30.0]),
    backfill=st.booleans(),
    held=st.dictionaries(st.sampled_from(["ann", "bob"]), st.integers(0, 2**40).map(Share)),
    seed=st.integers(0, 99),
)
def test_the_order_is_total_and_does_not_depend_on_the_input_order(
    items: list[Waiting],
    policy: str,
    ageing: float,
    backfill: bool,
    *,
    held: dict[str, Share],
    seed: int,
) -> None:
    rules = Rules(policy, ageing, backfill)
    found = ordered(items, rules, held)
    shuffled = Random(seed).sample(items, len(items))  # noqa: S311
    assert ordered(shuffled, rules, held) == found
    assert sorted(i.id for i in found) == sorted(i.id for i in items)
    turn = cleared(found, rules, lambda i: i.amount % 2 == 0)
    assert not items or found[0].id in turn, "somebody always has the turn"
