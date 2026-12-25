"""Deterministic eviction planner: examples and Hypothesis properties.

The strongest property executes every feasible plan against a real
:class:`ChargeLedger` (formal ``BeginSwitch`` -> ``Verify`` -> ``Admit``) and
checks that the admission gate then opens, so the planner's gain model is
verified against the ledger's own accounting rather than a re-derivation.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import VictimInfo, plan_eviction, plan_reservation, release_gain
from ballastd.topology import Topology
from tests.helpers import WorkloadFixture, build_ledger, capacities

GIB = 2**30
S = WorkloadState

SMALL_UMA = Topology.unified(capacity_bytes=100 * GIB, floor_bytes=4 * GIB)
SMALL_SPLIT = Topology.split(
    ram_bytes=100 * GIB,
    ram_floor_bytes=4 * GIB,
    vram={"gpu0": ("nvidia:0", 48 * GIB, 2 * GIB), "gpu1": ("nvidia:1", 48 * GIB, 2 * GIB)},
)


def _uma(workloads: list[WorkloadFixture], external: int = 0) -> ChargeLedger:
    used = sum(sum(w.usage.values()) for w in workloads if w.state is not S.RESERVED)
    return build_ledger(SMALL_UMA, workloads, {"unified": 100 * GIB - used - external})


# -- examples --------------------------------------------------------------------------------


def test_no_deficit_needs_no_victims() -> None:
    ledger = _uma([WorkloadFixture("a", S.RUNNING, {"host": 10 * GIB}, {"host": 10 * GIB})])
    plan = plan_eviction(ledger, {"host": 10 * GIB}, [VictimInfo("a")])
    assert plan.feasible
    assert plan.victims == ()
    assert "feasible" in plan.describe()


def test_order_priority_then_idle_then_id_and_pruning() -> None:
    fixtures = [
        WorkloadFixture(w, S.RUNNING, {"host": 20 * GIB}, {"host": 20 * GIB})
        for w in ("a", "b", "c", "d")
    ]
    ledger = _uma(fixtures)  # headroom 20 GiB, need 4 + 30 = 34 -> evict one 20 GiB victim
    infos = [
        VictimInfo("a", priority=5, last_active_ns=1),
        VictimInfo("b", priority=1, last_active_ns=9),
        VictimInfo("c", priority=1, last_active_ns=3),
        VictimInfo("d", priority=1, last_active_ns=3),
    ]
    plan = plan_eviction(ledger, {"host": 30 * GIB}, infos, priority=5)
    assert plan.victims == ("c",)  # lowest priority, then longest idle, then id
    plan2 = plan_eviction(ledger, {"host": 50 * GIB}, list(reversed(infos)), priority=5)
    assert plan2.victims == ("c", "d")


def test_pruning_drops_victims_made_redundant_by_later_ones() -> None:
    fixtures = [
        WorkloadFixture("small", S.RUNNING, {"host": 5 * GIB}, {"host": 5 * GIB}),
        WorkloadFixture("large", S.RUNNING, {"host": 40 * GIB}, {"host": 40 * GIB}),
    ]
    ledger = _uma(fixtures)  # headroom 55
    infos = [VictimInfo("small", 0), VictimInfo("large", 1)]
    plan = plan_eviction(ledger, {"host": 85 * GIB}, infos, priority=1)
    assert plan.feasible
    assert plan.victims == ("large",)


def test_never_evicts_starting_pinned_target_or_claimed() -> None:
    fixtures = [
        WorkloadFixture("run", S.RUNNING, {"host": 30 * GIB}, {"host": 30 * GIB}),
        WorkloadFixture("start", S.STARTING, {"host": 30 * GIB}),
        WorkloadFixture("pin", S.RUNNING, {"host": 30 * GIB}, {"host": 30 * GIB}),
    ]
    ledger = _uma(fixtures)
    infos = [VictimInfo("start"), VictimInfo("pin", evictable=False), VictimInfo("run")]
    plan = plan_eviction(ledger, {"host": 60 * GIB}, infos)
    assert "start" not in plan.victims
    assert "pin" not in plan.victims
    assert not plan.feasible
    assert "infeasible" in plan.describe()
    # A duplicate reading of a victim does not duplicate it in the plan.
    plan = plan_eviction(ledger, {"host": 30 * GIB}, [VictimInfo("run"), VictimInfo("run", 9)])
    assert plan.victims == ("run",)


def test_switch_lock_and_unobserved_pools_are_reported() -> None:
    ledger = ChargeLedger(SMALL_UMA)
    plan = plan_eviction(ledger, {"host": GIB}, [])
    assert plan.reasons == ("unified: unobserved",)
    assert not plan.feasible
    assert "unobserved" in plan.describe()

    ledger = _uma(
        [
            WorkloadFixture("v", S.RUNNING, {"host": 60 * GIB}, {"host": 60 * GIB}),
            WorkloadFixture("x", S.RUNNING, {"host": 30 * GIB}, {"host": 30 * GIB}),
        ]
    )
    ledger.admit("cand", {"host": 50 * GIB})
    ledger.begin_eviction("cand", ["v"])
    plan = plan_eviction(ledger, {"host": 20 * GIB}, [VictimInfo("x")])
    assert any("locked" in r for r in plan.reasons)
    # The switch owner itself is not blocked by its own lock, and its victim is claimed.
    own = plan_eviction(
        ledger, {"host": 50 * GIB}, [VictimInfo("v"), VictimInfo("x")], workload_id="cand"
    )
    assert own.reasons == ()
    assert "v" not in own.victims


def test_gain_counts_usage_above_charge() -> None:
    ledger = _uma([WorkloadFixture("hog", S.RUNNING, {"host": 10 * GIB}, {"host": 25 * GIB})])
    assert release_gain(SMALL_UMA, ledger.entry("hog"), "unified") == 25 * GIB


def test_split_topology_only_touches_short_pools() -> None:
    fixtures = [
        WorkloadFixture("g0", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 40 * GIB}),
        WorkloadFixture("g1", S.RUNNING, {"gpu1": 40 * GIB}, {"gpu1": 40 * GIB}),
        WorkloadFixture("cpu", S.RUNNING, {"host": 10 * GIB}, {"host": 10 * GIB}),
    ]
    avail = {"ram": 90 * GIB, "gpu0-vram": 8 * GIB, "gpu1-vram": 8 * GIB}
    ledger = build_ledger(SMALL_SPLIT, fixtures, avail)
    plan = plan_eviction(
        ledger, {"gpu0": 20 * GIB, "host": 4 * GIB}, [VictimInfo(w) for w in ("cpu", "g0", "g1")]
    )
    assert plan.victims == ("g0",)
    assert plan.feasible


def _residents(*names: str, gib: int = 30) -> ChargeLedger:
    return _uma(
        [WorkloadFixture(n, S.RUNNING, {"host": gib * GIB}, {"host": gib * GIB}) for n in names]
    )


def test_a_higher_priority_is_never_a_victim_and_the_plan_says_so() -> None:
    ledger = _residents("important", gib=60)
    infos = [VictimInfo("important", priority=10)]
    for plan in (
        plan_eviction(ledger, {"host": 60 * GIB}, infos),
        plan_eviction(ledger, {"host": 60 * GIB}, infos, priority=9),
        plan_reservation(ledger, "unified", 60 * GIB, infos),
    ):
        assert not plan.feasible
        assert plan.victims == ()
        assert plan.outranked == ("important",)
        assert plan.reasons == ()
        assert "higher priority" in plan.describe()
        assert "important" in plan.describe()


@pytest.mark.parametrize("priority", [0, 10, -3])
def test_equal_priority_evicts_the_longest_idle_then_by_id(priority: int) -> None:
    ledger = _residents("a", "b", "c")
    infos = [
        VictimInfo("a", priority=priority, last_active_ns=7),
        VictimInfo("b", priority=priority, last_active_ns=2),
        VictimInfo("c", priority=priority, last_active_ns=2),
    ]
    plan = plan_eviction(ledger, {"host": 20 * GIB}, infos, priority=priority)
    assert plan.feasible
    assert plan.victims == ("b",)
    assert plan.outranked == ()
    more = plan_eviction(ledger, {"host": 50 * GIB}, infos[::-1], priority=priority)
    assert more.victims == ("b", "c")


@pytest.mark.parametrize("evictable", [True, False])
def test_a_higher_priority_evicts_a_lower_one_unless_it_is_pinned(evictable: bool) -> None:
    ledger = _residents("low", gib=60)
    infos = [VictimInfo("low", priority=0, evictable=evictable)]
    plan = plan_eviction(ledger, {"host": 60 * GIB}, infos, priority=10)
    assert plan.feasible is evictable
    assert plan.victims == (("low",) if evictable else ())
    assert plan.outranked == ()
    assert "higher priority" not in plan.describe()


def test_mixed_priorities_take_only_lower_and_equal_ones() -> None:
    ledger = _residents("zero", "five", "ten")
    infos = [VictimInfo("zero", 0), VictimInfo("five", 5), VictimInfo("ten", 10)]
    one = plan_eviction(ledger, {"host": 30 * GIB}, infos, priority=5)
    assert one.victims == ("zero",)
    both = plan_eviction(ledger, {"host": 60 * GIB}, infos, priority=5)
    assert both.feasible
    assert both.victims == ("zero", "five")
    assert both.outranked == ()
    short = plan_eviction(ledger, {"host": 90 * GIB}, infos, priority=5)
    assert not short.feasible
    assert "ten" not in short.victims
    assert short.outranked == ("ten",)


def test_outranked_is_sorted_and_names_only_those_ruled_out_by_priority_alone() -> None:
    fixtures = [
        WorkloadFixture(w, S.RUNNING, {"host": 15 * GIB}, {"host": 15 * GIB})
        for w in ("z", "b", "pinned", "low")
    ]
    fixtures.append(WorkloadFixture("start", S.STARTING, {"host": 15 * GIB}))
    ledger = _uma(fixtures)
    infos = [
        VictimInfo("z", 3),
        VictimInfo("b", 2),
        VictimInfo("pinned", 9, evictable=False),
        VictimInfo("start", 9),
        VictimInfo("low", -1),
    ]
    plan = plan_eviction(ledger, {"host": 90 * GIB}, infos, priority=1)
    assert not plan.feasible
    assert plan.outranked == ("b", "z")


def test_negative_priorities_are_compared_like_any_other() -> None:
    ledger = _residents("lowest", "below")
    infos = [VictimInfo("lowest", -10), VictimInfo("below", -2)]
    none = plan_eviction(ledger, {"host": 50 * GIB}, infos, priority=-11)
    assert none.victims == ()
    assert none.outranked == ("below", "lowest")
    short = plan_eviction(ledger, {"host": 80 * GIB}, infos, priority=-5)
    assert not short.feasible
    assert "below" not in short.victims
    assert short.outranked == ("below",)
    one = plan_eviction(ledger, {"host": 50 * GIB}, infos, priority=-2)
    assert one.victims == ("lowest",)
    assert plan_eviction(ledger, {"host": 50 * GIB}, infos).victims == ("lowest",)


def test_split_pools_report_only_those_that_would_help_a_short_pool() -> None:
    fixtures = [
        WorkloadFixture("gpu-high", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 40 * GIB}),
        WorkloadFixture("cpu-low", S.RUNNING, {"host": 80 * GIB}, {"host": 80 * GIB}),
        WorkloadFixture("cpu-high", S.RUNNING, {"host": 5 * GIB}, {"host": 5 * GIB}),
        WorkloadFixture("other-gpu", S.RUNNING, {"gpu1": 40 * GIB}, {"gpu1": 40 * GIB}),
    ]
    avail = {"ram": 15 * GIB, "gpu0-vram": 8 * GIB, "gpu1-vram": 8 * GIB}
    ledger = build_ledger(SMALL_SPLIT, fixtures, avail)
    infos = [
        VictimInfo("gpu-high", 10),
        VictimInfo("cpu-low", 0),
        VictimInfo("cpu-high", 10),
        VictimInfo("other-gpu", 10),
    ]
    plan = plan_eviction(ledger, {"gpu0": 20 * GIB, "host": 40 * GIB}, infos)
    assert not plan.feasible
    assert set(plan.victims) <= {"cpu-low"}
    assert plan.outranked == ("gpu-high",)
    raised = plan_eviction(ledger, {"gpu0": 20 * GIB, "host": 40 * GIB}, infos, priority=10)
    assert raised.feasible
    assert set(raised.victims) == {"gpu-high", "cpu-low"}


# -- properties ------------------------------------------------------------------------------

_DOMAINS = {"uma": ("host", "gpu0"), "split": ("host", "gpu0", "gpu1")}
_TOPO = {
    "uma": Topology.unified(capacity_bytes=100 * GIB, floor_bytes=4 * GIB),
    "split": SMALL_SPLIT,
}


@dataclass(frozen=True)
class Scenario:
    kind: str
    fixtures: list[WorkloadFixture]
    available: dict[str, int]
    target: dict[str, int]
    infos: list[VictimInfo]
    priority: int

    def ledger(self) -> ChargeLedger:
        return build_ledger(_TOPO[self.kind], self.fixtures, self.available)


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    kind = draw(st.sampled_from(["uma", "split"]))
    topology = _TOPO[kind]
    domains = _DOMAINS[kind]
    budget = {p.id: p.capacity_bytes - p.floor_bytes for p in topology.pools}
    room = {p.id: p.capacity_bytes for p in topology.pools}
    starting_pools: set[str] = set()
    fixtures: list[WorkloadFixture] = []
    for i in range(draw(st.integers(0, 6))):
        chosen = draw(st.lists(st.sampled_from(domains), min_size=1, max_size=2, unique=True))
        charges = {d: draw(st.integers(1, 12)) * GIB for d in chosen}
        per_pool = topology.aggregate_by_pool(charges)
        if any(per_pool[p] > budget[p] for p in per_pool):
            continue
        for p, c in per_pool.items():
            budget[p] -= c
        state = draw(st.sampled_from([S.RUNNING, S.RUNNING, S.RUNNING, S.STARTING, S.STOPPING]))
        if state is S.STARTING and starting_pools & set(per_pool):
            state = S.RUNNING
        if state is S.STARTING:
            starting_pools |= set(per_pool)
        usage: dict[str, int] = {}
        if state is not S.STARTING:
            for d in chosen:
                pool = topology.pool_of(d)
                amount = min(draw(st.integers(0, 14)) * GIB, room[pool])
                room[pool] -= amount
                usage[d] = amount
        fixtures.append(WorkloadFixture(f"w{i}", state, charges, usage))
    available = {p: r - draw(st.integers(0, r // GIB)) * GIB for p, r in room.items()}
    target_domains = draw(st.lists(st.sampled_from(domains), min_size=1, max_size=2, unique=True))
    target = {d: draw(st.integers(1, 40)) * GIB for d in target_domains}
    infos = [
        VictimInfo(
            w.workload_id,
            priority=draw(st.integers(0, 3)),
            last_active_ns=draw(st.integers(0, 5)),
            evictable=draw(st.booleans()) or draw(st.booleans()),
        )
        for w in fixtures
    ]
    priority = draw(st.integers(-1, 4))
    return Scenario(kind, fixtures, available, target, infos, priority)


@given(scenarios(), st.randoms(use_true_random=False))
def test_plan_properties(scenario: Scenario, rnd: random.Random) -> None:
    topology = _TOPO[scenario.kind]
    fixtures, target, infos = scenario.fixtures, scenario.target, scenario.infos
    ledger = scenario.ledger()
    state_of = {w.workload_id: w.state for w in fixtures}
    pinned = {i.workload_id for i in infos if not i.evictable}

    priority = scenario.priority

    plan = plan_eviction(ledger, target, infos, priority=priority)
    priority_of = {i.workload_id: i.priority for i in infos}

    # Determinism: input order never matters.
    shuffled = list(infos)
    rnd.shuffle(shuffled)
    assert plan_eviction(ledger, target, shuffled, priority=priority) == plan

    # Victims are distinct, RUNNING and evictable.
    assert len(set(plan.victims)) == len(plan.victims)
    for v in plan.victims:
        assert state_of[v] is S.RUNNING
        assert v not in pinned
        assert priority_of[v] <= priority

    required = {
        p: topology.pool(p).floor_bytes + c for p, c in topology.aggregate_by_pool(target).items()
    }
    headroom = {p: ledger.pool_headroom(p).headroom for p in required}

    def projected(victims: tuple[str, ...] | list[str]) -> dict[str, int]:
        return {
            p: (headroom[p] or 0) + sum(release_gain(topology, ledger.entry(v), p) for v in victims)
            for p in required
        }

    running = [i for i in infos if i.evictable and state_of[i.workload_id] is S.RUNNING]
    eligible = [i.workload_id for i in running if i.priority <= priority]
    all_out = projected(eligible)
    completeness = all(all_out[p] >= required[p] for p in required)
    assert plan.feasible == completeness

    short_pools = [p for p in required if all_out[p] < required[p]]
    outranked = sorted(
        i.workload_id
        for i in running
        if i.priority > priority
        and any(release_gain(topology, ledger.entry(i.workload_id), p) > 0 for p in short_pools)
    )
    assert plan.outranked == tuple(outranked)

    if plan.feasible:
        got = projected(plan.victims)
        assert all(got[p] >= required[p] for p in required)
        # Minimality: every victim is necessary.
        for v in plan.victims:
            rest = [x for x in plan.victims if x != v]
            short = projected(rest)
            assert any(short[p] < required[p] for p in required)

    # Executing the plan on the real ledger opens the admission gate.
    if plan.feasible and plan.victims:
        ledger.admit("target", target)
        ledger.begin_eviction("target", plan.victims)
        for v in plan.victims:
            ledger.verify_release(v, S.STOPPED, verified_at_ns=10**6)
        assert ledger.admission_gate("target").allowed
        ledger.reserve("target")


@given(scenarios())
def test_planning_is_a_dry_run(scenario: Scenario) -> None:
    ledger = scenario.ledger()
    before = (ledger.entries(), ledger.headroom(), ledger.credits(), ledger.generation)
    plan_eviction(ledger, scenario.target, scenario.infos, priority=scenario.priority)
    assert (ledger.entries(), ledger.headroom(), ledger.credits(), ledger.generation) == before


def test_capacities_helper_is_consistent() -> None:
    assert capacities(SMALL_UMA) == {"unified": 100 * GIB}
