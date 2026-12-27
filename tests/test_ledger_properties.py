"""Hypothesis property tests for the ChargeLedger invariants.

Each formal invariant of ``formal/BallastdLedger.tla`` that the ledger owns is
exercised:

* ``ExactLedger``: headroom equals the reference equation; no double counting.
* ``SafeDecision``: every admission/startup leaves headroom >= floor, and
  headroom never exceeds the physical truth of a simulated host.
* ``OneStartup``: at most one STARTING workload per physical pool.
* ``VerifiedCredit``/``UniqueCredit``: credit only after verified release,
  at most once, never above physical capacity.
* Switch exclusivity: a pool is owned by at most one eviction switch, and a
  switching candidate is admitted only after its victims are verified.

Plus: RESERVED holds its full charge and STARTING owes what it does not use
yet; negative headroom is not clamped; the gates admit exactly when the
reference says so.
"""

from __future__ import annotations

import asyncio
import os
import random
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    consumes,
    initialize,
    invariant,
    precondition,
    rule,
)

from ballastd.errors import (
    AlreadyReleased,
    GateClosed,
    InvalidTransition,
    LeaseAlreadyArmed,
    LeaseAlreadyBound,
    LeaseError,
    LeaseExpired,
    LeaseOwnerMismatch,
    LeaseTimeError,
    SwitchLocked,
    UnknownReservation,
)
from ballastd.lease import Lease, ProcessIdentity, arm, bind, check_release, is_expired, renew
from ballastd.ledger import ChargeLedger, CommitGuard, CommitReading, ProbeSweep
from ballastd.lifecycle import LAUNCHED_STATES, WorkloadState
from ballastd.orchestrator import OrchestratorConfig, RecentlyEvicted
from ballastd.orchestrator.evictions import COOLED, Evictions
from ballastd.orchestrator.planner import (
    EvictionPlan,
    VictimInfo,
    plan_eviction,
    plan_reservation,
)
from ballastd.topology import Topology
from tests.helpers import (
    BIG_SPLIT,
    BIG_TOPOLOGIES,
    BIG_UMA,
    BOOT_ID,
    GIB,
    WorkloadFixture,
    build_ledger,
    capacities,
    floors,
    oracle_debt,
    oracle_headroom,
)
from tests.test_orchestrator_harness import (
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

S = WorkloadState
_EXAMPLES = int(os.environ.get("BALLASTD_FUZZ_EXAMPLES", "60"))
_BOUNDED = settings(max_examples=_EXAMPLES, deadline=None)
_BYTES = st.integers(min_value=0, max_value=256 * GIB)
_STATES = st.sampled_from([S.PENDING, S.RESERVED, S.STARTING, S.RUNNING, S.STOPPING])

Scenario = tuple[Topology, list[WorkloadFixture], dict[str, int]]


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    topo = draw(st.sampled_from(BIG_TOPOLOGIES))
    domains = list(topo.domain_ids)
    n = draw(st.integers(min_value=0, max_value=6))
    workloads: list[WorkloadFixture] = []
    starting_pools: set[str] = set()
    for i in range(n):
        chosen = draw(st.lists(st.sampled_from(domains), min_size=1, unique=True))
        charges = {d: draw(_BYTES) for d in chosen}
        state = draw(_STATES)
        pools = {topo.pool_of(d) for d in chosen}
        if state is S.STARTING:
            if pools & starting_pools:
                state = S.RESERVED  # OneStartup: cannot build two starters in one pool
            else:
                starting_pools |= pools
        usage = (
            {d: draw(_BYTES) for d in draw(st.lists(st.sampled_from(chosen), unique=True))}
            if state in LAUNCHED_STATES
            else {}
        )
        workloads.append(WorkloadFixture(f"w{i}", state, charges, usage))
    available = {p: draw(st.integers(min_value=0, max_value=512 * GIB)) for p in topo.pool_ids}
    return topo, workloads, available


def _headroom(ledger: ChargeLedger) -> dict[str, int | None]:
    return {p: ph.headroom for p, ph in ledger.headroom().items()}


@given(scenarios())
def test_headroom_matches_reference_equation(scenario: Scenario) -> None:
    topo, workloads, available = scenario
    ledger = build_ledger(topo, workloads, available)
    assert _headroom(ledger) == oracle_headroom(topo, workloads, available)


@given(scenarios(), st.randoms(use_true_random=False))
def test_no_double_counting_and_order_independent(scenario: Scenario, rnd: random.Random) -> None:
    topo, workloads, available = scenario
    shuffled = list(workloads)
    rnd.shuffle(shuffled)
    a = build_ledger(topo, workloads, available)
    b = build_ledger(topo, shuffled, available)
    assert _headroom(a) == _headroom(b)
    total_debt = sum(ph.debt for ph in a.headroom().values())
    assert total_debt == sum(oracle_debt(topo, workloads).values())


@given(scenarios())
def test_headroom_never_exceeds_observed_without_credits(scenario: Scenario) -> None:
    topo, workloads, available = scenario
    for pool_id, ph in build_ledger(topo, workloads, available).headroom().items():
        assert ph.release_credit == 0
        assert ph.headroom is not None
        assert ph.headroom <= available[pool_id]


@given(scenarios(), st.data())
def test_starting_usage_lowers_only_its_own_debt(scenario: Scenario, data: st.DataObject) -> None:
    topo, workloads, available = scenario
    starting = [w for w in workloads if w.state is S.STARTING]
    assume(starting)
    ledger = build_ledger(topo, workloads, available)
    launched = {
        e.workload_id: (
            {d: data.draw(_BYTES) for d in e.charges} if e.state is S.STARTING else dict(e.usage)
        )
        for e in ledger.entries()
        if e.state in LAUNCHED_STATES
    }
    ledger.apply_sweep(ProbeSweep(3, 20, available, launched))
    for e in ledger.entries():
        if e.state is S.STARTING:
            used = launched[e.workload_id]
            assert all(e.debt(d) == max(0, c - used[d]) for d, c in e.charges.items())
        elif e.state is S.RESERVED:
            assert all(e.debt(d) == c for d, c in e.charges.items())
    for ph in ledger.headroom().values():
        assert 0 <= ph.settling <= ph.debt


@given(scenarios(), st.data())
def test_reservations_separate_observed_and_conservative_headroom(
    scenario: Scenario, data: st.DataObject
) -> None:
    topo, workloads, available = scenario
    ledger = build_ledger(topo, workloads, available)
    unreserved = oracle_headroom(topo, workloads, available)
    held = dict.fromkeys(topo.pool_ids, 0)
    for i, pool_id in enumerate(topo.pool_ids):
        ledger.restore_reservation(f"rsv-{i}", pool_id, amount := data.draw(_BYTES.filter(bool)))
        held[pool_id] = amount
    for pool_id, ph in ledger.headroom().items():
        assert ph.observed_headroom == unreserved[pool_id]
        assert ph.headroom == unreserved[pool_id] - held[pool_id]
        assert ph.admissible == ph.headroom - topo.pool(pool_id).floor_bytes
        assert ph.capacity == topo.pool(pool_id).capacity_bytes


@given(st.sampled_from(BIG_TOPOLOGIES), st.data())
def test_negative_headroom_is_not_clamped(topo: Topology, data: st.DataObject) -> None:
    domain = data.draw(st.sampled_from(topo.domain_ids))
    pool = topo.pool_of(domain)
    available = data.draw(st.integers(min_value=0, max_value=64 * GIB))
    overshoot = data.draw(st.integers(min_value=1, max_value=64 * GIB))
    w = WorkloadFixture("hog", S.STARTING, {domain: available + overshoot})
    ledger = build_ledger(topo, [w], dict.fromkeys(topo.pool_ids, available))
    assert ledger.pool_headroom(pool).headroom == -overshoot


@given(scenarios(), st.data())
def test_admission_gate_enforces_floor_on_every_pool(
    scenario: Scenario, data: st.DataObject
) -> None:
    topo, workloads, available = scenario
    domains = data.draw(st.lists(st.sampled_from(topo.domain_ids), min_size=1, unique=True))
    candidate = WorkloadFixture("cand", S.PENDING, {d: data.draw(_BYTES) for d in domains})
    ledger = build_ledger(topo, [*workloads, candidate], available)
    expected = oracle_headroom(topo, workloads, available)
    floor = floors(topo)
    required = topo.aggregate_by_pool(candidate.charges)
    expected_allowed = all(expected[p] >= floor[p] + need for p, need in required.items())

    decision = ledger.admission_gate("cand")
    assert decision.allowed is expected_allowed
    assert {c.pool_id: c.required for c in decision.checks} == {
        p: floor[p] + need for p, need in required.items()
    }
    if expected_allowed:
        ledger.reserve("cand")
        for pool_id, need in required.items():
            post = ledger.pool_headroom(pool_id).headroom
            assert post == expected[pool_id] - need
            assert post >= floor[pool_id]  # SafeDecision
    else:
        with pytest.raises(GateClosed):
            ledger.reserve("cand")
        assert ledger.entry("cand").state is S.PENDING


@given(scenarios())
def test_startup_gate_enforces_one_startup_and_floor(scenario: Scenario) -> None:
    topo, workloads, available = scenario
    ledger = build_ledger(topo, workloads, available)
    floor = floors(topo)
    for w in workloads:
        if w.state is not S.RESERVED:
            continue
        pools = {topo.pool_of(d) for d in w.charges}
        busy = {
            topo.pool_of(d) for x in ledger.entries() if x.state is S.STARTING for d in x.charges
        }
        hr = _headroom(ledger)
        expected = not (pools & busy) and all(
            (h := hr[p]) is not None and h >= floor[p] for p in pools
        )
        assert ledger.startup_gate(w.workload_id).allowed is expected
        if expected:
            ledger.begin_start(w.workload_id)
    for pool_id in topo.pool_ids:
        assert len(ledger.starting_in(pool_id)) <= 1  # OneStartup


# -- stateful simulation against a ground-truth host -------------------------------------


class LedgerVsHost(RuleBasedStateMachine):
    """Drive the ledger alongside a simulated host whose true free memory is known.

    The host is sampled in atomic sweeps; releases, starts and evictions happen
    between sweeps, so observations are routinely stale when gates run.
    """

    topology: Topology = BIG_UMA

    workloads = Bundle("workloads")

    def __init__(self) -> None:
        super().__init__()
        self.ledger = ChargeLedger(self.topology)
        self.now = 0
        self.generation = 0
        self.next_id = 0
        self.charges: dict[str, dict[str, int]] = {}
        self.state: dict[str, WorkloadState] = {}
        self.victims: dict[str, frozenset[str]] = {}
        self.true_usage: dict[str, dict[str, int]] = {}
        self.unmanaged = dict.fromkeys(self.topology.pool_ids, 0)
        self.last_available: dict[str, int] = {}
        self.sample: dict[str, dict[str, int]] = {}
        self.credit_since_sweep: dict[str, dict[str, int]] = {p: {} for p in self.topology.pool_ids}
        self.released: set[str] = set()
        self.floor = floors(self.topology)

    # -- helpers ---------------------------------------------------------------------

    def _pool_usage(self, pool_id: str, usage: dict[str, dict[str, int]]) -> int:
        return sum(
            amount
            for per in usage.values()
            for d, amount in per.items()
            if self.topology.pool_of(d) == pool_id
        )

    def _true_free(self, pool_id: str) -> int:
        cap = self.topology.pool(pool_id).capacity_bytes
        return cap - self.unmanaged[pool_id] - self._pool_usage(pool_id, self.true_usage)

    def _fixtures(self) -> list[WorkloadFixture]:
        return [
            WorkloadFixture(wid, s, self.charges[wid], self.sample.get(wid, {}))
            for wid, s in self.state.items()
        ]

    def _oracle(self) -> dict[str, int]:
        granted = {p: sum(c.values()) for p, c in self.credit_since_sweep.items()}
        return oracle_headroom(self.topology, self._fixtures(), self.last_available, granted)

    def _pools(self, wid: str) -> set[str]:
        return {self.topology.pool_of(d) for d in self.charges[wid]}

    def _locks(self, exclude: str) -> set[str]:
        return {
            p
            for w, s in self.state.items()
            if s is S.EVICTING and w != exclude
            for p in self._pools(w)
        }

    def _sweep(self, usage: dict[str, dict[str, int]], unmanaged: dict[str, int]) -> None:
        self.now += 1
        self.generation += 1
        self.unmanaged = unmanaged
        for wid, u in usage.items():
            self.true_usage[wid] = u
        available = {p: self._true_free(p) for p in self.topology.pool_ids}
        self.ledger.apply_sweep(ProbeSweep(self.generation, self.now, available, usage))
        self.last_available = available
        self.sample = {w: dict(u) for w, u in usage.items()}
        self.credit_since_sweep = {p: {} for p in self.topology.pool_ids}

    def _draw_usage(
        self, data: st.DataObject, skip: str | None = None
    ) -> dict[str, dict[str, int]]:
        return {
            wid: {d: data.draw(st.integers(0, 2 * c + GIB)) for d, c in self.charges[wid].items()}
            for wid, s in self.state.items()
            if s in LAUNCHED_STATES and wid != skip
        }

    # -- rules -----------------------------------------------------------------------

    @initialize()
    def first_sweep(self) -> None:
        self._sweep({}, dict.fromkeys(self.topology.pool_ids, 0))

    @rule(data=st.data())
    def sweep(self, data: st.DataObject) -> None:
        unmanaged = {p: data.draw(st.integers(0, 64 * GIB)) for p in self.topology.pool_ids}
        self._sweep(self._draw_usage(data), unmanaged)

    @rule(target=workloads, data=st.data())
    def admit(self, data: st.DataObject) -> str:
        wid = f"w{self.next_id}"
        self.next_id += 1
        domains = data.draw(
            st.lists(st.sampled_from(self.topology.domain_ids), min_size=1, unique=True)
        )
        charges = {d: data.draw(st.integers(0, 96 * GIB)) for d in domains}
        self.ledger.admit(wid, charges)
        self.charges[wid] = charges
        self.state[wid] = S.PENDING
        return wid

    @rule(wid=workloads)
    def try_reserve(self, wid: str) -> None:
        if self.state.get(wid) not in (S.PENDING, S.EVICTING):
            return
        expected = self._oracle()
        need = self.topology.aggregate_by_pool(self.charges[wid])
        allowed = (
            not (self._pools(wid) & self._locks(wid))
            and all(v in self.released for v in self.victims.get(wid, ()))
            and all(expected[p] >= self.floor[p] + n for p, n in need.items())
        )
        if allowed:
            self.ledger.reserve(wid)
            self.state[wid] = S.RESERVED
            self.victims.pop(wid, None)
            for p in need:  # SafeDecision
                post = self.ledger.pool_headroom(p).headroom
                assert post is not None
                assert post >= self.floor[p]
        else:
            with pytest.raises(GateClosed):
                self.ledger.reserve(wid)

    @rule(wid=workloads, data=st.data())
    def try_evict(self, wid: str, data: st.DataObject) -> None:
        if self.state.get(wid) is not S.PENDING:
            return
        claimed = {v for vs in self.victims.values() for v in vs}
        candidates = sorted(
            w
            for w, s in self.state.items()
            if s in LAUNCHED_STATES and w not in claimed and self._pools(w) & self._pools(wid)
        )
        if not candidates:
            return
        chosen = data.draw(st.lists(st.sampled_from(candidates), min_size=1, max_size=3))
        try:
            self.ledger.begin_eviction(wid, chosen)
        except (SwitchLocked, InvalidTransition):
            return
        self.state[wid] = S.EVICTING
        self.victims[wid] = frozenset(chosen)
        for v in chosen:
            self.state[v] = S.STOPPING

    @rule(wid=workloads)
    def try_start(self, wid: str) -> None:
        if self.state.get(wid) is not S.RESERVED:
            return
        hr = self._oracle()
        busy = {p for w, s in self.state.items() if s is S.STARTING for p in self._pools(w)}
        allowed = not (self._pools(wid) & busy) and all(
            hr[p] >= self.floor[p] for p in self._pools(wid)
        )
        if allowed:
            self.ledger.begin_start(wid)
            self.state[wid] = S.STARTING
            self.true_usage[wid] = {}
            self.sample.pop(wid, None)
        else:
            with pytest.raises(GateClosed):
                self.ledger.begin_start(wid)

    @rule(wid=workloads)
    def advance(self, wid: str) -> None:
        nxt = {S.STARTING: S.RUNNING, S.RUNNING: S.STOPPING}.get(self.state.get(wid, S.FAILED))
        if nxt is not None:
            self.ledger.transition(wid, nxt)
            self.state[wid] = nxt

    @rule(wid=consumes(workloads), final=st.sampled_from([S.STOPPED, S.FAILED]))
    def release(self, wid: str, final: WorkloadState) -> None:
        state = self.state.get(wid)
        if state is None:
            return
        if state not in LAUNCHED_STATES:
            self.ledger.transition(wid, S.STOPPED)
            self.victims.pop(wid, None)
        else:
            if final is S.STOPPED and state is not S.STOPPING:
                final = S.FAILED
            self.now += 1
            usage = self.sample.get(wid, {})
            self.ledger.verify_release(wid, final, self.now)
            for pool_id, amount in self.topology.aggregate_by_pool(usage).items():
                if amount > 0:
                    self.credit_since_sweep[pool_id][wid] = amount
            self.true_usage.pop(wid, None)
        del self.state[wid]
        self.released.add(wid)
        with pytest.raises(AlreadyReleased):
            self.ledger.verify_release(wid, S.STOPPED, self.now + 1)

    @rule(wid=consumes(workloads), data=st.data())
    def late_verified_release(self, wid: str, data: st.DataObject) -> None:
        """The cgroup drains, a sweep sees the memory freed, *then* release is verified."""
        state = self.state.get(wid)
        if state not in LAUNCHED_STATES:
            return
        self.now += 1
        drained_at = self.now
        self.true_usage.pop(wid, None)
        usage = self._draw_usage(data, skip=wid)
        usage[wid] = {}  # the probe still sees the (empty) cgroup
        self._sweep(usage, self.unmanaged)
        final = S.STOPPED if state is S.STOPPING else S.FAILED
        assert self.ledger.verify_release(wid, final, drained_at) == ()
        del self.state[wid]
        self.released.add(wid)

    # -- invariants --------------------------------------------------------------------

    @invariant()
    def exact_ledger(self) -> None:
        actual = {p: ph.headroom for p, ph in self.ledger.headroom().items()}
        assert actual == self._oracle()

    @invariant()
    def never_overstated(self) -> None:
        for pool_id, ph in self.ledger.headroom().items():
            assert ph.headroom is not None
            assert ph.headroom <= self._true_free(pool_id)
            assert ph.observed_available is not None
            capacity = self.topology.pool(pool_id).capacity_bytes
            assert ph.observed_available + ph.release_credit <= capacity

    @invariant()
    def one_startup(self) -> None:
        for pool_id in self.topology.pool_ids:
            assert len(self.ledger.starting_in(pool_id)) <= 1

    @invariant()
    def exclusive_switches(self) -> None:
        owners: dict[str, str] = {}
        for e in self.ledger.entries():
            if e.state is S.EVICTING:
                for d in e.charges:
                    pool = self.topology.pool_of(d)
                    assert owners.setdefault(pool, e.workload_id) == e.workload_id

    @invariant()
    def credited_at_most_once(self) -> None:
        keys = [(c.workload_id, c.pool_id) for c in self.ledger.credits()]
        assert len(keys) == len(set(keys))
        assert {c.workload_id for c in self.ledger.credits()} <= self.released


class SplitLedgerVsHost(LedgerVsHost):
    topology = BIG_SPLIT


TestLedgerVsHostUMA = LedgerVsHost.TestCase
TestLedgerVsHostSplit = SplitLedgerVsHost.TestCase


SMALL_UMA = Topology.unified(capacity_bytes=256 * GIB, floor_bytes=8 * GIB, gpu_domains=("gpu0",))
SMALL_SPLIT = Topology.split(
    ram_bytes=256 * GIB,
    ram_floor_bytes=8 * GIB,
    vram={"gpu0": ("nvidia:0", 256 * GIB, 1 * GIB), "gpu1": ("amd:0", 256 * GIB, 0)},
    gtt_domains={"gpu1-gtt": "amd:0"},
)


@dataclass
class _Hold:
    """The model of one reservation; ``victims`` is non-empty while it switches."""

    pool: str
    size: int
    victims: frozenset[str] = frozenset()
    active: bool = True
    attributed: bool = False
    use: int = 0
    measured: int | None = None

    @property
    def debt(self) -> int:
        return max(0, self.size - (self.measured or 0)) if self.active else 0


class ReservationLedgerVsHost(LedgerVsHost):
    """Adds ``Reserve``, ``Attribute``, ``HoldUse``, ``Unreserve`` and reservation switches.

    The pools are small, so gates close and evictions really happen.
    """

    topology = SMALL_UMA

    def __init__(self) -> None:
        self.holds: dict[str, _Hold] = {}
        self.next_hold = 0
        super().__init__()

    def _true_free(self, pool_id: str) -> int:
        return super()._true_free(pool_id) - sum(
            h.use for h in self.holds.values() if h.pool == pool_id
        )

    def _oracle(self) -> dict[str, int]:
        headroom = super()._oracle()
        for h in self.holds.values():
            headroom[h.pool] -= h.debt
        return headroom

    def _locks(self, exclude: str) -> set[str]:
        return super()._locks(exclude) | {
            h.pool for rid, h in self.holds.items() if not h.active and rid != exclude
        }

    def _sweep(self, usage: dict[str, dict[str, int]], unmanaged: dict[str, int]) -> None:
        """A sweep of a host that can never use more than it has, measuring every target."""
        room = {p: self.topology.pool(p).capacity_bytes for p in self.topology.pool_ids}

        def take(pool_id: str, amount: int) -> int:
            taken = min(amount, room[pool_id])
            room[pool_id] -= taken
            return taken

        self.unmanaged = {p: take(p, n) for p, n in unmanaged.items()}
        self.true_usage = {
            wid: {d: take(self.topology.pool_of(d), n) for d, n in per.items()}
            for wid, per in usage.items()
        }
        for h in self.holds.values():
            h.use = take(h.pool, h.use)
            h.measured = h.use if h.active and h.attributed else None
        self.now += 1
        self.generation += 1
        self.last_available = dict(room)
        self.sample = {w: dict(u) for w, u in self.true_usage.items()}
        self.credit_since_sweep = {p: {} for p in self.topology.pool_ids}
        held = {rid: h.use for rid, h in self.holds.items()}
        self.ledger.apply_sweep(
            ProbeSweep(self.generation, self.now, room, self.true_usage, held=held)
        )
        self._exact_and_flat()

    def _exact_and_flat(self) -> None:
        """``ExactLedger`` and ``FlatHold`` against a budget from physical capacity."""
        debt = oracle_debt(self.topology, self._fixtures())
        for pool_id, ph in self.ledger.headroom().items():
            mine = [h for h in self.holds.values() if h.pool == pool_id]
            budget = (
                self.topology.pool(pool_id).capacity_bytes
                - self.unmanaged[pool_id]
                - self._pool_usage(pool_id, self.true_usage)
                - debt[pool_id]
                - sum(max(h.size, h.use) if h.active else h.use for h in mine)
            )
            twice = sum(min(h.size, h.use) for h in mine if h.active and not h.attributed)
            assert ph.headroom == budget - twice

    @rule(target=LedgerVsHost.workloads, data=st.data())
    def launch(self, data: st.DataObject) -> str:
        """Admit, reserve, start and finish in one step, so that victims exist."""
        wid = str(self.admit(data))
        self.try_reserve(wid)
        self.try_start(wid)
        if self.state[wid] is S.STARTING:
            self.advance(wid)
        return wid

    @rule(target=LedgerVsHost.workloads, data=st.data())
    def switch_workload(self, data: st.DataObject) -> str:
        """Admit a workload that does not fit and let it take the switch."""
        wid = f"w{self.next_id}"
        self.next_id += 1
        domain = data.draw(st.sampled_from(self.topology.domain_ids))
        pool_id = self.topology.pool_of(domain)
        largest = self.topology.pool(pool_id).capacity_bytes - self.floor[pool_id]
        too_much = max(1, min(largest, self._oracle()[pool_id] - self.floor[pool_id] + 1))
        self.charges[wid] = {domain: data.draw(st.integers(too_much, largest))}
        self.ledger.admit(wid, self.charges[wid])
        self.state[wid] = S.PENDING
        self.try_evict(wid, data)
        return wid

    def _fits(self, rid: str, pool_id: str, size: int) -> bool:
        return self._oracle()[pool_id] >= self.floor[pool_id] + size

    def _new_hold(self, data: st.DataObject) -> tuple[str, str, int]:
        rid = f"r{self.next_hold}"
        self.next_hold += 1
        pool_id = data.draw(st.sampled_from(self.topology.pool_ids))
        return rid, pool_id, data.draw(st.integers(1, 200 * GIB))

    @rule(data=st.data())
    def reserve_flat(self, data: st.DataObject) -> None:
        rid, pool_id, size = self._new_hold(data)
        if pool_id not in self._locks(rid) and self._fits(rid, pool_id, size):
            self.ledger.reserve_memory(rid, pool_id, size)
            self.holds[rid] = _Hold(pool_id, size)
            post = self.ledger.pool_headroom(pool_id).headroom
            assert post is not None
            assert post >= self.floor[pool_id]
        else:
            with pytest.raises(GateClosed):
                self.ledger.reserve_memory(rid, pool_id, size)

    @rule(data=st.data())
    def switch_reservation(self, data: st.DataObject) -> None:
        rid, pool_id, size = self._new_hold(data)
        largest = self.topology.pool(pool_id).capacity_bytes - self.floor[pool_id]
        too_much = max(1, min(largest, self._oracle()[pool_id] - self.floor[pool_id] + 1))
        size = data.draw(st.just(size) | st.integers(too_much, largest))
        claimed = {v for vs in self.victims.values() for v in vs}
        claimed |= {v for h in self.holds.values() for v in h.victims}
        candidates = sorted(
            w
            for w, s in self.state.items()
            if s in LAUNCHED_STATES and w not in claimed and pool_id in self._pools(w)
        )
        if not candidates:
            return
        chosen = data.draw(st.lists(st.sampled_from(candidates), min_size=1, max_size=3))
        if pool_id in self._locks(rid):
            with pytest.raises(SwitchLocked):
                self.ledger.begin_reservation_eviction(rid, pool_id, size, chosen)
        elif self._fits(rid, pool_id, size):
            with pytest.raises(InvalidTransition):
                self.ledger.begin_reservation_eviction(rid, pool_id, size, chosen)
        else:
            self.ledger.begin_reservation_eviction(rid, pool_id, size, chosen)
            self.holds[rid] = _Hold(pool_id, size, frozenset(chosen), active=False)
            for v in chosen:
                self.state[v] = S.STOPPING

    @precondition(lambda self: any(not h.active for h in self.holds.values()))
    @rule(data=st.data())
    def activate_reservation(self, data: st.DataObject) -> None:
        rid = data.draw(st.sampled_from([r for r, h in self.holds.items() if not h.active]))
        h = self.holds[rid]
        allowed = (
            h.pool not in self._locks(rid)
            and h.victims <= self.released
            and self._fits(rid, h.pool, h.size)
        )
        if allowed:
            self.ledger.reserve_memory(rid, h.pool, h.size)
            h.active, h.victims = True, frozenset()
        else:
            with pytest.raises(GateClosed):
                self.ledger.reserve_memory(rid, h.pool, h.size)

    @precondition(lambda self: any(h.active for h in self.holds.values()))
    @rule(data=st.data())
    def attribute_hold(self, data: st.DataObject) -> None:
        rid = data.draw(st.sampled_from([r for r, h in self.holds.items() if h.active]))
        self.ledger.attribute_reservation(rid)
        self.holds[rid].attributed = True

    @precondition(lambda self: any(h.active for h in self.holds.values()))
    @rule(data=st.data())
    def hold_use(self, data: st.DataObject) -> None:
        """The job allocates or frees, even beyond its reservation, and a sweep sees it."""
        rid = data.draw(st.sampled_from([r for r, h in self.holds.items() if h.active]))
        self.holds[rid].use = data.draw(st.integers(0, self.holds[rid].size + GIB))
        self._sweep(self._draw_usage(data), self.unmanaged)

    @precondition(lambda self: bool(self.holds))
    @rule(data=st.data())
    def unreserve(self, data: st.DataObject) -> None:
        rid = data.draw(st.sampled_from(list(self.holds)))
        self.ledger.cancel_reservation(rid)
        del self.holds[rid]
        with pytest.raises(UnknownReservation):
            self.ledger.cancel_reservation(rid)
        with pytest.raises(UnknownReservation):
            self.ledger.attribute_reservation(rid)

    @invariant()
    def no_lost_reservations(self) -> None:
        actual = {
            r.reservation_id: (r.pool_id, r.bytes, r.active, r.victims, r.debt)
            for r in self.ledger.reservations()
        }
        assert actual == {
            rid: (h.pool, h.size, h.active, h.victims, h.debt) for rid, h in self.holds.items()
        }

    @invariant()
    def one_switch_per_pool(self) -> None:
        pools = [r.pool_id for r in self.ledger.reservations() if not r.active]
        for e in self.ledger.entries():
            if e.state is S.EVICTING:
                pools.extend({self.topology.pool_of(d) for d in e.charges})
        assert len(pools) == len(set(pools))


class SplitReservationLedgerVsHost(ReservationLedgerVsHost):
    topology = SMALL_SPLIT


TestReservationLedgerUMA = ReservationLedgerVsHost.TestCase
TestReservationLedgerSplit = SplitReservationLedgerVsHost.TestCase
for _case in (TestReservationLedgerUMA, TestReservationLedgerSplit):
    _case.settings = settings(
        max_examples=max(1, _EXAMPLES // 2), stateful_step_count=40, deadline=None
    )
del _case


@_BOUNDED
@given(st.sampled_from((SMALL_UMA, SMALL_SPLIT)), st.data())
def test_reservation_switch_from_eviction_to_release(topo: Topology, data: st.DataObject) -> None:
    domain = data.draw(st.sampled_from(topo.domain_ids))
    pool_id = topo.pool_of(domain)
    pool = topo.pool(pool_id)
    largest = pool.capacity_bytes - pool.floor_bytes
    charge = data.draw(st.integers(2, largest))
    used = data.draw(st.integers(0, charge))
    free = data.draw(st.integers(pool.floor_bytes, pool.capacity_bytes - charge + pool.floor_bytes))
    free = min(free, pool.capacity_bytes - used)
    available = {**capacities(topo), pool_id: free}
    victim = WorkloadFixture("victim", S.RUNNING, {domain: charge}, {domain: used})
    ledger = build_ledger(topo, [victim], available)
    admissible = free - (charge - used) - pool.floor_bytes
    lowest = max(1, admissible + 1)
    highest = min(largest, admissible + charge)
    assume(lowest <= highest)
    size = data.draw(st.integers(lowest, highest))

    ledger.begin_reservation_eviction("switch", pool_id, size, ["victim"])
    assert ledger.locked_pools() == {pool_id: "switch"}
    assert ledger.reservation("switch").debt == 0
    assert ledger.entry("victim").state is S.STOPPING
    with pytest.raises(GateClosed):
        ledger.reserve_memory("switch", pool_id, size)

    ledger.verify_release("victim", S.STOPPED, 100)
    ledger.reserve_memory("switch", pool_id, size)
    assert ledger.locked_pools() == {}
    assert ledger.reservation("switch").debt == size
    headroom = ledger.pool_headroom(pool_id).headroom
    assert headroom is not None
    assert headroom >= pool.floor_bytes
    ledger.cancel_reservation("switch")
    with pytest.raises(UnknownReservation):
        ledger.cancel_reservation("switch")


def _observe_commit(
    ledger: ChargeLedger, available: dict[str, int], reading: CommitReading | None
) -> None:
    usage = {e.workload_id: dict(e.usage) for e in ledger.entries() if e.state in LAUNCHED_STATES}
    held = {r.reservation_id: r.usage for r in ledger.reservations() if r.usage is not None}
    ledger.apply_sweep(ProbeSweep(3, 20, available, usage, held=held, commit=reading))


def _draw_commit(data: st.DataObject) -> CommitReading:
    free = data.draw(st.integers(0, 2048 * GIB))
    return CommitReading(free + data.draw(st.integers(0, 512 * GIB)), free)


@_BOUNDED
@given(scenarios(), st.data())
def test_commit_guard_only_refuses_more(scenario: Scenario, data: st.DataObject) -> None:
    topo, workloads, available = scenario
    domains = data.draw(st.lists(st.sampled_from(topo.domain_ids), min_size=1, unique=True))
    candidate = WorkloadFixture("cand", S.PENDING, {d: data.draw(_BYTES) for d in domains})
    plain = build_ledger(topo, [*workloads, candidate], available)
    guarded = build_ledger(topo, [*workloads, candidate], available)
    pool_id = data.draw(st.sampled_from(topo.pool_ids))
    held = data.draw(_BYTES.filter(bool))
    for ledger in (plain, guarded):
        ledger.restore_reservation("held", pool_id, held)
    reading = _draw_commit(data)
    floor = data.draw(st.integers(0, 64 * GIB))
    guarded.set_commit_guard(CommitGuard(floor_bytes=floor))
    _observe_commit(plain, available, None)
    _observe_commit(guarded, available, reading)

    headroom = reading.available - sum(oracle_debt(topo, workloads).values()) - held
    found = guarded.commit_headroom()
    assert found is not None
    assert found.headroom == headroom

    ask = data.draw(_BYTES.filter(bool))
    gates = [("cand", sum(candidate.charges.values()))]
    pairs = [(plain.admission_gate(w), guarded.admission_gate(w), n) for w, n in gates]
    pairs.extend(
        (plain.startup_gate(w.workload_id), guarded.startup_gate(w.workload_id), 0)
        for w in workloads
        if w.state is S.RESERVED
    )
    pairs.append(
        (
            plain.reservation_gate("new", pool_id, ask),
            guarded.reservation_gate("new", pool_id, ask),
            ask,
        )
    )
    for without, with_guard, charge in pairs:
        assert with_guard.checks == without.checks
        assert with_guard.allowed is (without.allowed and headroom >= floor + charge)

    guarded.set_commit_guard(CommitGuard(enforced=False, floor_bytes=floor))
    assert guarded.admission_gate("cand") == plain.admission_gate("cand")


@dataclass
class _Planning:
    ledger: ChargeLedger
    available: dict[str, int]
    candidates: list[VictimInfo]
    required: dict[str, int]
    charge: int
    priority: int
    plan: EvictionPlan
    pool: str | None

    def run(self, candidates: Sequence[VictimInfo]) -> EvictionPlan:
        if self.pool is not None:
            return plan_reservation(
                self.ledger,
                self.pool,
                self.charge,
                candidates,
                reservation_id="target",
                priority=self.priority,
            )
        return plan_eviction(
            self.ledger,
            self.ledger.entry("target").charges,
            candidates,
            workload_id="target",
            priority=self.priority,
        )

    def gain(self, workload_id: str, pool_id: str | None) -> int:
        entry = self.ledger.entry(workload_id)
        return sum(
            max(charge, entry.usage.get(d, 0))
            for d, charge in entry.charges.items()
            if pool_id is None or self.ledger.topology.pool_of(d) == pool_id
        )

    def commit_recovered(self, victims: Sequence[str]) -> int:
        found = self.ledger.commit_headroom()
        assert found is not None
        owed = sum(
            self.ledger.entry(v).debt(d) for v in victims for d in self.ledger.entry(v).charges
        )
        most = found.limit - found.observed_available + owed
        return min(sum(self.gain(v, None) for v in victims), most)

    def covers(self, victims: Sequence[str]) -> bool:
        for pool_id, need in self.required.items():
            headroom = self.ledger.pool_headroom(pool_id).headroom
            assert headroom is not None
            if headroom + sum(self.gain(v, pool_id) for v in victims) < need:
                return False
        found = self.ledger.commit_headroom()
        if found is None or not found.enforced:
            return True
        return found.headroom + self.commit_recovered(victims) >= found.floor + self.charge

    def eligible(self) -> dict[str, VictimInfo]:
        """The most evictable reading of each id that may be a victim, whatever its priority."""
        best: dict[str, VictimInfo] = {}
        for info in sorted(self.candidates, key=lambda i: (not i.evictable, i.sort_key)):
            best.setdefault(info.workload_id, info)
        running = {e.workload_id for e in self.ledger.entries() if e.state is S.RUNNING}
        return {
            wid: info
            for wid, info in best.items()
            if info.evictable
            and wid != "target"
            and wid in running
            and wid not in self.ledger.claimed_victims()
            and self.ledger.pools_of(wid) & set(self.required)
        }


@st.composite
def plannings(draw: st.DrawFn, *, commit: bool) -> _Planning:
    topo, workloads, available = draw(scenarios())
    revived: set[str] = draw(st.sets(st.sampled_from([f"w{i}" for i in range(6)])))
    workloads = [
        WorkloadFixture(w.workload_id, S.RUNNING, w.charges, w.usage)
        if w.state is S.STOPPING and w.workload_id in revived
        else w
        for w in workloads
    ]
    domains = draw(st.lists(st.sampled_from(topo.domain_ids), min_size=1, unique=True))
    target = WorkloadFixture("target", S.PENDING, {d: draw(_BYTES) for d in domains})
    pool = draw(st.none() | st.sampled_from(topo.pool_ids))
    fixtures = [*workloads, target] if pool is None else workloads
    ledger = build_ledger(topo, fixtures, available)
    running = [w for w in workloads if w.state is S.RUNNING]
    switch = draw(st.booleans())
    if running and switch:
        victim = draw(st.sampled_from(running))
        locked = topo.pool_of(next(iter(victim.charges)))
        size = topo.pool(locked).capacity_bytes - topo.pool(locked).floor_bytes
        ledger.begin_reservation_eviction("switch", locked, size, [victim.workload_id])
    if commit:
        free = draw(st.integers(0, 1024 * GIB))
        _observe_commit(
            ledger, available, CommitReading(free + draw(st.integers(0, 2048 * GIB)), free)
        )
    names = [w.workload_id for w in workloads] + ["target", "ghost"]
    candidates = draw(
        st.lists(
            st.builds(
                VictimInfo,
                workload_id=st.sampled_from(names),
                priority=st.integers(-2, 2),
                last_active_ns=st.integers(0, 3),
                evictable=st.sampled_from([True, True, True, False]),
            ),
            max_size=12,
        )
    )
    if pool is None:
        charge = sum(target.charges.values())
        required = {
            p: topo.pool(p).floor_bytes + n
            for p, n in topo.aggregate_by_pool(target.charges).items()
        }
    else:
        charge = draw(_BYTES)
        required = {pool: topo.pool(pool).floor_bytes + charge}
    priority = draw(st.integers(-2, 2))
    planning = _Planning(
        ledger,
        available,
        candidates,
        required,
        charge,
        priority,
        EvictionPlan(None, (), ()),
        pool,
    )
    planning.plan = planning.run(candidates)
    return planning


@_BOUNDED
@given(st.booleans().flatmap(lambda c: plannings(commit=c)), st.randoms(use_true_random=False))
def test_plan_victims_are_eligible_deterministic_minimal_and_sound(
    planning: _Planning, rnd: random.Random
) -> None:
    plan = planning.plan
    shuffled = list(planning.candidates)
    rnd.shuffle(shuffled)
    again = planning.run(shuffled)
    assert (again.victims, again.outranked) == (plan.victims, plan.outranked)
    assert again == plan

    eligible = planning.eligible()
    assert len(plan.victims) == len(set(plan.victims))
    for victim in plan.victims:
        assert victim in eligible
        assert eligible[victim].priority <= planning.priority

    if plan.reasons:
        assert plan.victims == plan.outranked == ()
        assert not plan.feasible
    if not plan.feasible:
        return
    assert plan.outranked == ()
    assert all(p.projected is not None and p.projected >= p.required for p in plan.pools)
    assert {p.pool_id: p.required for p in plan.pools} == planning.required
    assert plan.commit is None or plan.commit.projected >= plan.commit.required
    assert planning.covers(plan.victims)
    for victim in plan.victims:
        assert not planning.covers([v for v in plan.victims if v != victim])


@_BOUNDED
@given(plannings(commit=False))
def test_plan_is_complete_reports_outranked_and_release_delivers(planning: _Planning) -> None:
    """Without a commit limit: infeasible means no allowed set works; feasible really admits."""
    plan, ledger = planning.plan, planning.ledger
    if plan.reasons:
        return
    eligible = planning.eligible()
    allowed = [w for w, i in eligible.items() if i.priority <= planning.priority]
    assert plan.feasible is planning.covers(allowed)

    short = [p.pool_id for p in plan.pools if not p.satisfied]
    assert plan.outranked == tuple(
        sorted(
            w
            for w, i in eligible.items()
            if i.priority > planning.priority and any(planning.gain(w, p) > 0 for p in short)
        )
    )
    if not plan.feasible:
        return
    for victim in plan.victims:
        ledger.verify_release(victim, S.FAILED, 100)
    for p in plan.pools:
        assert ledger.pool_headroom(p.pool_id).headroom == p.projected
    if planning.pool is None:
        assert ledger.admission_gate("target").allowed
    elif planning.charge:
        assert ledger.reservation_gate("target", planning.pool, planning.charge).allowed


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="planner._choose covers the commit deficit with uncapped gains, "
    "but feasibility uses the capped _commit_recovered",
)
def test_commit_plan_finds_the_victim_that_really_returns_commit() -> None:
    """``shared`` is first in order but returns no commit; ``owing`` alone would do."""
    ledger = build_ledger(
        BIG_UMA,
        [
            WorkloadFixture("shared", S.RUNNING, {"host": 10 * GIB}, {"host": 10 * GIB}),
            WorkloadFixture("owing", S.RUNNING, {"host": 10 * GIB}),
        ],
        {"unified": 512 * GIB},
    )
    ledger.set_commit_guard(CommitGuard(floor_bytes=0))
    _observe_commit(ledger, {"unified": 512 * GIB}, CommitReading(10 * GIB, 10 * GIB))
    candidates = [VictimInfo("shared", priority=-1), VictimInfo("owing")]
    assert plan_eviction(ledger, {"host": 10 * GIB}, candidates[1:]).feasible
    assert plan_eviction(ledger, {"host": 10 * GIB}, candidates).feasible


_NS = 1_000_000_000
_OTHER_BOOT = "6f1c2c1e-0000-4000-8000-000000000002"
_TTL = st.sampled_from([None, 1.0, 5.0, 10.0])
_INSTANT = st.integers(0, 30).map(lambda s: s * _NS)
_LEASE_OP = st.tuples(
    st.sampled_from(["arm", "bind", "renew", "release"]),
    _INSTANT,
    st.sampled_from(["me", "me", "other"]),
    st.sampled_from([BOOT_ID, BOOT_ID, _OTHER_BOOT]),
)


@dataclass
class _LeaseModel:
    ttl: float | None
    idle: float | None
    created: int
    armed: int | None = None
    renewed: int | None = None
    bound: bool = False
    revision: int = 0

    def expired(self, now: int) -> bool:
        if self.armed is None:
            return False
        ends = [] if self.ttl is None else [self.armed + int(self.ttl) * _NS]
        if self.idle is not None:
            ends.append(max(self.armed, self.renewed or 0) + int(self.idle) * _NS)
        return bool(ends) and now >= min(ends)

    def refusal(self, op: str, now: int, owner: str, boot: str) -> type[LeaseError] | None:
        if op == "arm":
            if self.armed is not None:
                return LeaseAlreadyArmed
            return LeaseTimeError if now < self.created else None
        if op == "bind":
            return LeaseAlreadyBound if self.bound else None
        if owner != "me":
            return LeaseOwnerMismatch
        return self._renew_refusal(now, boot) if op == "renew" else None

    def _renew_refusal(self, now: int, boot: str) -> type[LeaseError] | None:
        if self.armed is None:
            return LeaseError
        if self.bound and boot != BOOT_ID:
            return LeaseExpired
        if now < max(self.armed, self.renewed or 0):
            return LeaseTimeError
        return LeaseExpired if self.expired(now) else None

    def accept(self, op: str, now: int) -> None:
        if op == "release":
            return
        self.revision += 1
        if op == "arm":
            self.armed = now
        elif op == "renew":
            self.renewed = now
        else:
            self.bound = True


def _apply(lease: Lease, op: str, now: int, owner: str, boot: str) -> Lease:
    if op == "arm":
        return arm(lease, eviction_verified_at_ns=now)
    if op == "bind":
        process = ProcessIdentity(boot_id=BOOT_ID, pid=7, start_time_ticks=1, cgroup_path="/a/b")
        return bind(lease, process)
    if op == "renew":
        return renew(lease, owner=owner, now_ns=now, boot_id=boot)
    check_release(lease, owner=owner)
    return lease


@_BOUNDED
@given(_TTL, _TTL, st.lists(_LEASE_OP, max_size=25))
def test_lease_lifecycle_against_a_model(
    ttl: float | None, idle: float | None, ops: list[tuple[str, int, str, str]]
) -> None:
    model = _LeaseModel(ttl, idle, created=5 * _NS)
    lease = Lease(
        lease_id="lease-1",
        workload_id="w",
        owner="me",
        created_at_ns=model.created,
        ttl_s=ttl,
        idle_ttl_s=idle,
    )
    for op, now, owner, boot in ops:
        before = lease
        refusal = model.refusal(op, now, owner, boot)
        if refusal is not None:
            with pytest.raises(refusal) as refused:
                _apply(lease, op, now, owner, boot)
            assert type(refused.value) is refusal
        else:
            lease = _apply(lease, op, now, owner, boot)
            model.accept(op, now)
        assert lease.revision == model.revision
        assert (lease == before) is (refusal is not None or op == "release")
        assert (lease.armed_at_ns, lease.last_renewed_at_ns) == (model.armed, model.renewed)
        assert is_expired(lease, now_ns=now) is model.expired(now)


_HOUR_NS = 3600 * _NS
_COOL_OP = st.tuples(
    st.sampled_from(["began", "began", "ended", "wait"]),
    st.sampled_from(["a", "b"]),
    st.sampled_from([COOLED, COOLED, COOLED, "operator_stop", "idle_reclaimed"]),
    st.sampled_from([1, 59, 899, 901, 3599, 3601]),
    st.integers(0, 7),
)


@dataclass
class _Cooled:
    spec: str
    lease: str
    cooldown: float
    row: int
    at: int
    ended: bool = False


@_BOUNDED
@given(st.sampled_from([0.0, 1.0, 60.0, 1800.0]), st.lists(_COOL_OP, max_size=60))
def test_cooldown_doubles_is_capped_and_lasts_while_stopping(
    base: float, ops: list[tuple[str, str, str, int, int]]
) -> None:
    evictions = Evictions(base)
    now = 0
    last: dict[str, _Cooled] = {}
    open_stops: dict[str, _Cooled] = {}
    for n, (op, name, reason, seconds, pick) in enumerate(ops):
        if op == "wait":
            now += seconds * _NS
        elif op == "began":
            before = last.get(name)
            row = 1
            if before is not None and not before.ended:
                row = before.row
            elif before is not None and now - before.at < _HOUR_NS:
                row = before.row + 1
            cooldown = 0.0
            if reason == COOLED and base:
                cooldown = min(base * 2.0 ** (row - 1), max(base, 900.0))
            record = _Cooled(name, f"l{n}", cooldown, row, now)
            evictions.began(f"w{n}", name, record.lease, reason, now, owner="o")
            evictions.began(f"w{n}", name, record.lease, COOLED, now + 1, owner="o")
            open_stops[f"w{n}"] = record
            if cooldown:
                last[name] = record
        elif open_stops:
            wid = list(open_stops)[pick % len(open_stops)]
            record = open_stops.pop(wid)
            evictions.ended(wid, now)
            record.ended, record.at = True, now
            if record.cooldown:
                others = [r for r in open_stops.values() if r.spec == record.spec and r.cooldown]
                head = others[0] if others else record
                last[record.spec] = _Cooled(
                    head.spec,
                    head.lease,
                    head.cooldown,
                    last[record.spec].row,
                    head.at,
                    head.ended,
                )
        for spec_name in ("a", "b"):
            found = evictions.cooling(spec_name, now)
            newest = last.get(spec_name)
            expected = newest is not None and (
                not newest.ended or now - newest.at < newest.cooldown * _NS
            )
            assert (found is not None) is expected
            if any(r.spec == spec_name and r.cooldown for r in open_stops.values()):
                assert found is not None
            if found is not None and newest is not None:
                assert (found.lease_id, found.cooldown_s) == (newest.lease, newest.cooldown)
                left = found.retry_after_s(now)
                assert left is not None
                assert 0 < left <= found.cooldown_s <= max(base, 900.0)


@pytest.mark.parametrize("approve", [False, True])
@pytest.mark.parametrize("waited_s", [0, 59, 60, 61])
def test_a_cooling_profile_evicts_nobody(waited_s: int, approve: bool) -> None:
    async def scenario(directory: Path) -> None:
        clock = ManualClock()
        with make_store(directory) as store:
            orch = make_orchestrator(
                SimHost(UMA),
                store,
                [spec(name, {"host": 40 * GIB}) for name in ("a", "b")],
                clock=clock,
                config=OrchestratorConfig(
                    poll_interval_s=0.001, admission_timeout_s=2.0, eviction_cooldown_s=60.0
                ),
            )
            await orch.acquire("a", "x")
            second = await orch.acquire("b", "y")
            clock.advance(waited_s)
            victims = [second.workload_id] if approve else None
            if waited_s < 60:
                with pytest.raises(RecentlyEvicted):
                    await orch.acquire("a", "x", approved_victims=victims)
                assert [lease.owner for lease in store.list_leases()] == ["y"]
            else:
                third = await orch.acquire("a", "x", approved_victims=victims)
                assert third.evicted == (second.workload_id,)

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(scenario(Path(directory)))
