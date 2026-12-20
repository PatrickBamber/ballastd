"""Hypothesis property tests for the ChargeLedger invariants.

Invariants exercised:

1. Headroom equals the reference equation (no hidden terms).
2. No double counting: every (workload, domain) charge contributes to exactly
   one pool, once; admission order is irrelevant.
3. Headroom is never overstated relative to the physical truth of a simulated
   host, including across stale observations and verified releases.
4. STARTING workloads hold their full charge whatever their observed usage.
5. Negative headroom is reported as-is, never clamped.
6. The startup gate admits iff every pool touched by the candidate's domains
   has headroom for the candidate's summed charge in that pool.
7. Released memory is credited at most once.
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
    precondition,
    rule,
)

from ballastd.errors import AlreadyReleased, GateClosed
from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import CHARGED_STATES, WorkloadState
from ballastd.topology import Topology
from tests.helpers import (
    GIB,
    SPLIT,
    TOPOLOGIES,
    UMA,
    WorkloadFixture,
    build_ledger,
    oracle_debt,
    oracle_headroom,
)

S = WorkloadState
_BYTES = st.integers(min_value=0, max_value=256 * GIB)
_STATES = st.sampled_from([S.PENDING, S.EVICTING, S.STARTING, S.RUNNING, S.STOPPING])


@st.composite
def scenarios(
    draw: st.DrawFn, topology: Topology | None = None
) -> tuple[Topology, list[WorkloadFixture], dict[str, int]]:
    topo = topology or draw(st.sampled_from(TOPOLOGIES))
    domains = list(topo.domain_ids)
    n = draw(st.integers(min_value=0, max_value=6))
    workloads: list[WorkloadFixture] = []
    for i in range(n):
        chosen = draw(st.lists(st.sampled_from(domains), min_size=1, unique=True))
        charges = {d: draw(_BYTES) for d in chosen}
        state = draw(_STATES)
        usage = (
            {d: draw(_BYTES) for d in draw(st.lists(st.sampled_from(chosen), unique=True))}
            if state in CHARGED_STATES
            else {}
        )
        workloads.append(WorkloadFixture(f"w{i}", state, charges, usage))
    available = {p: draw(st.integers(min_value=0, max_value=512 * GIB)) for p in topo.pool_ids}
    return topo, workloads, available


def _headroom(ledger: ChargeLedger) -> dict[str, int | None]:
    return {p: ph.headroom for p, ph in ledger.headroom().items()}


@given(scenarios())
def test_headroom_matches_reference_equation(
    scenario: tuple[Topology, list[WorkloadFixture], dict[str, int]],
) -> None:
    topo, workloads, available = scenario
    ledger = build_ledger(topo, workloads, available)
    assert _headroom(ledger) == oracle_headroom(topo, workloads, available)


@given(scenarios(), st.randoms(use_true_random=False))
def test_no_double_counting_and_order_independent(
    scenario: tuple[Topology, list[WorkloadFixture], dict[str, int]],
    rnd: random.Random,
) -> None:
    topo, workloads, available = scenario
    shuffled = list(workloads)
    rnd.shuffle(shuffled)
    a = build_ledger(topo, workloads, available)
    b = build_ledger(topo, shuffled, available)
    assert _headroom(a) == _headroom(b)

    # Each (workload, domain) debt appears exactly once across all pools.
    total_debt = sum(ph.debt for ph in a.headroom().values())
    assert total_debt == sum(oracle_debt(topo, workloads).values())


@given(scenarios())
def test_headroom_never_exceeds_observed_without_credits(
    scenario: tuple[Topology, list[WorkloadFixture], dict[str, int]],
) -> None:
    topo, workloads, available = scenario
    ledger = build_ledger(topo, workloads, available)
    for pool_id, ph in ledger.headroom().items():
        assert ph.release_credit == 0
        assert ph.headroom is not None
        assert ph.headroom <= available[pool_id]


@given(scenarios(), st.data())
def test_adding_a_charged_workload_never_increases_headroom(
    scenario: tuple[Topology, list[WorkloadFixture], dict[str, int]],
    data: st.DataObject,
) -> None:
    topo, workloads, available = scenario
    domains = data.draw(st.lists(st.sampled_from(topo.domain_ids), min_size=1, unique=True))
    extra = WorkloadFixture(
        "extra",
        data.draw(st.sampled_from(sorted(CHARGED_STATES))),
        {d: data.draw(_BYTES) for d in domains},
        {d: data.draw(_BYTES) for d in domains},
    )
    before = _headroom(build_ledger(topo, workloads, available))
    after = _headroom(build_ledger(topo, [*workloads, extra], available))
    for pool_id in topo.pool_ids:
        b, a = before[pool_id], after[pool_id]
        assert a is not None
        assert b is not None
        assert a <= b


@given(scenarios(), st.data())
def test_starting_holds_full_charge_regardless_of_usage(
    scenario: tuple[Topology, list[WorkloadFixture], dict[str, int]],
    data: st.DataObject,
) -> None:
    topo, workloads, available = scenario
    starting = [w for w in workloads if w.state is S.STARTING]
    assume(starting)
    ledger = build_ledger(topo, workloads, available)
    before = _headroom(ledger)
    for w in starting:
        ledger.record_usage(w.workload_id, {d: data.draw(_BYTES) for d in w.charges})
    assert _headroom(ledger) == before
    for w in starting:
        entry = ledger.entry(w.workload_id)
        assert all(entry.debt(d) == c for d, c in w.charges.items())


@given(st.sampled_from(TOPOLOGIES), st.data())
def test_negative_headroom_is_not_clamped(topo: Topology, data: st.DataObject) -> None:
    domain = data.draw(st.sampled_from(topo.domain_ids))
    pool = topo.pool_of(domain)
    available = data.draw(st.integers(min_value=0, max_value=64 * GIB))
    overshoot = data.draw(st.integers(min_value=1, max_value=64 * GIB))
    w = WorkloadFixture("hog", S.STARTING, {domain: available + overshoot})
    ledger = build_ledger(topo, [w], dict.fromkeys(topo.pool_ids, available))
    assert ledger.pool_headroom(pool).headroom == -overshoot


@given(scenarios(), st.data())
def test_startup_gate_respects_every_domain(
    scenario: tuple[Topology, list[WorkloadFixture], dict[str, int]],
    data: st.DataObject,
) -> None:
    topo, workloads, available = scenario
    domains = data.draw(st.lists(st.sampled_from(topo.domain_ids), min_size=1, unique=True))
    candidate = WorkloadFixture(
        "cand",
        data.draw(st.sampled_from([S.PENDING, S.EVICTING])),
        {d: data.draw(_BYTES) for d in domains},
    )
    ledger = build_ledger(topo, [*workloads, candidate], available)
    expected_headroom = oracle_headroom(topo, workloads, available)
    required = topo.aggregate_by_pool(candidate.charges)
    expected_allowed = all(expected_headroom[p] >= need for p, need in required.items())

    decision = ledger.gate("cand")
    assert decision.allowed is expected_allowed
    assert {c.pool_id: c.required for c in decision.checks} == required

    if expected_allowed:
        ledger.begin_start("cand")
        after = _headroom(ledger)
        for pool_id, need in required.items():
            assert after[pool_id] == expected_headroom[pool_id] - need
            post = after[pool_id]
            assert post is not None
            assert post >= 0
    else:
        with pytest.raises(GateClosed):
            ledger.begin_start("cand")
        assert ledger.entry("cand").state is candidate.state


# -- stateful simulation against a ground-truth host -------------------------------------


class LedgerVsHost(RuleBasedStateMachine):
    """Drive the ledger alongside a simulated host whose true free memory is known.

    The host is sampled in "sweeps" that observe every pool and every charged
    workload's usage at one instant; releases happen between sweeps, so pool
    observations are routinely stale when the gate is evaluated.
    """

    topology: Topology = UMA
    CAPACITY = 4096 * GIB

    workloads = Bundle("workloads")

    def __init__(self) -> None:
        super().__init__()
        self.ledger = ChargeLedger(self.topology)
        self.now = 0
        self.next_id = 0
        self.charges: dict[str, dict[str, int]] = {}
        self.state: dict[str, WorkloadState] = {}
        self.true_usage: dict[str, dict[str, int]] = {}
        self.unmanaged = dict.fromkeys(self.topology.pool_ids, 0)
        self.last_available: dict[str, int] = {}
        self.credit_since_sweep: dict[str, dict[str, int]] = {p: {} for p in self.topology.pool_ids}
        self.released: set[str] = set()

    # -- helpers ---------------------------------------------------------------------

    def _true_free(self, pool_id: str) -> int:
        used = sum(
            amount
            for usage in self.true_usage.values()
            for d, amount in usage.items()
            if self.topology.pool_of(d) == pool_id
        )
        return self.CAPACITY - self.unmanaged[pool_id] - used

    def _fixtures(self) -> list[WorkloadFixture]:
        return [
            WorkloadFixture(wid, st_, self.charges[wid], self.ledger.entry(wid).usage)
            for wid, st_ in self.state.items()
        ]

    def _oracle(self) -> dict[str, int]:
        granted = {p: sum(c.values()) for p, c in self.credit_since_sweep.items()}
        return oracle_headroom(self.topology, self._fixtures(), self.last_available, granted)

    # -- rules -----------------------------------------------------------------------

    @initialize()
    def first_sweep(self) -> None:
        self._sweep_with({}, dict.fromkeys(self.topology.pool_ids, 0))

    def _sweep_with(self, usage: dict[str, dict[str, int]], unmanaged: dict[str, int]) -> None:
        self.now += 1
        self.unmanaged = unmanaged
        for wid, u in usage.items():
            self.true_usage[wid] = u
            self.ledger.record_usage(wid, u)
        for pool_id in self.topology.pool_ids:
            available = self._true_free(pool_id)
            self.ledger.observe_pool(pool_id, available, self.now)
            self.last_available[pool_id] = available
            self.credit_since_sweep[pool_id] = {}

    @rule(data=st.data())
    def sweep(self, data: st.DataObject) -> None:
        usage = {
            wid: {d: data.draw(st.integers(0, 2 * c + GIB)) for d, c in self.charges[wid].items()}
            for wid, s in self.state.items()
            if s in CHARGED_STATES
        }
        unmanaged = {p: data.draw(st.integers(0, 64 * GIB)) for p in self.topology.pool_ids}
        self._sweep_with(usage, unmanaged)

    @precondition(lambda self: len(self.state) < 6)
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
    def try_start(self, wid: str) -> None:
        if self.state.get(wid) not in (S.PENDING, S.EVICTING):
            return
        expected = self._oracle()
        required = self.topology.aggregate_by_pool(self.charges[wid])
        allowed = all(expected[p] >= need for p, need in required.items())
        if allowed:
            self.ledger.begin_start(wid)
            self.state[wid] = S.STARTING
            self.true_usage[wid] = {}
        else:
            with pytest.raises(GateClosed):
                self.ledger.begin_start(wid)

    @rule(wid=workloads)
    def evict_wait(self, wid: str) -> None:
        if self.state.get(wid) is S.PENDING:
            self.ledger.transition(wid, S.EVICTING)
            self.state[wid] = S.EVICTING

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
        if state not in CHARGED_STATES:
            self.ledger.transition(wid, S.STOPPED)
        else:
            if final is S.STOPPED and state is not S.STOPPING:
                final = S.FAILED
            self.now += 1
            sample = self.topology.aggregate_by_pool(self.ledger.entry(wid).usage)
            self.ledger.verify_release(wid, final, self.now)
            for pool_id, amount in sample.items():
                if amount > 0:
                    self.credit_since_sweep[pool_id][wid] = amount
            self.true_usage.pop(wid, None)
        del self.state[wid]
        self.released.add(wid)
        with pytest.raises(AlreadyReleased):
            self.ledger.verify_release(wid, S.STOPPED, self.now + 1)

    @rule(wid=consumes(workloads), data=st.data())
    def late_verified_release(self, wid: str, data: st.DataObject) -> None:
        """The process exits, a sweep sees the memory freed, *then* the exit is verified.

        The ledger still holds the workload's pre-exit usage sample, so crediting
        it again here would count the freed memory twice.
        """
        state = self.state.get(wid)
        if state not in CHARGED_STATES:
            return
        self.now += 1
        exited_at = self.now
        self.true_usage.pop(wid, None)
        others = {
            w: {d: data.draw(st.integers(0, 2 * c + GIB)) for d, c in self.charges[w].items()}
            for w, s in self.state.items()
            if s in CHARGED_STATES and w != wid
        }
        self._sweep_with(others, self.unmanaged)
        final = S.STOPPED if state is S.STOPPING else S.FAILED
        assert self.ledger.verify_release(wid, final, exited_at) == ()
        del self.state[wid]
        self.released.add(wid)

    # -- invariants --------------------------------------------------------------------

    @invariant()
    def matches_reference(self) -> None:
        actual = {p: ph.headroom for p, ph in self.ledger.headroom().items()}
        assert actual == self._oracle()

    @invariant()
    def never_overstated(self) -> None:
        for pool_id, ph in self.ledger.headroom().items():
            assert ph.headroom is not None
            assert ph.headroom <= self._true_free(pool_id)

    @invariant()
    def credited_at_most_once(self) -> None:
        ids = [c.workload_id + "@" + c.pool_id for c in self.ledger.credits()]
        assert len(ids) == len(set(ids))
        assert {c.workload_id for c in self.ledger.credits()} <= self.released


class SplitLedgerVsHost(LedgerVsHost):
    topology = SPLIT


TestLedgerVsHostUMA = LedgerVsHost.TestCase
TestLedgerVsHostSplit = SplitLedgerVsHost.TestCase
