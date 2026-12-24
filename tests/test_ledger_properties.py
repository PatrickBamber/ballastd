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

import random

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    consumes,
    initialize,
    invariant,
    rule,
)

from ballastd.errors import AlreadyReleased, GateClosed, InvalidTransition, SwitchLocked
from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import LAUNCHED_STATES, WorkloadState
from ballastd.topology import Topology
from tests.helpers import (
    BIG_SPLIT,
    BIG_TOPOLOGIES,
    BIG_UMA,
    GIB,
    WorkloadFixture,
    build_ledger,
    floors,
    oracle_debt,
    oracle_headroom,
)

S = WorkloadState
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
    CAPACITY_USED = 0  # unmanaged usage starts at zero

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
