"""Example-based tests of the charge ledger, admission/startup gates and sweeps.

Regression tests for the M1 interrogate findings are named after the finding.
"""

from __future__ import annotations

import pytest

from ballastd.errors import (
    AlreadyReleased,
    DuplicateWorkload,
    GateClosed,
    InvalidSweep,
    InvalidTransition,
    LedgerError,
    StaleObservation,
    SwitchLocked,
    UnknownDomain,
    UnknownWorkload,
    UnsatisfiableCharge,
)
from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import WorkloadState
from ballastd.topology import Topology
from tests.helpers import GIB, SPLIT, UMA, WorkloadFixture, build_ledger, capacities

S = WorkloadState


def _uma(available: int, *workloads: WorkloadFixture) -> ChargeLedger:
    return build_ledger(UMA, list(workloads), {"unified": available})


class TestHeadroomEquation:
    def test_running_workload_owes_unconsumed_charge(self) -> None:
        ledger = _uma(
            60 * GIB, WorkloadFixture("llm", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 30 * GIB})
        )
        ph = ledger.pool_headroom("unified")
        assert (ph.debt, ph.headroom, ph.floor) == (10 * GIB, 50 * GIB, 4 * GIB)

    def test_usage_above_charge_owes_nothing(self) -> None:
        ledger = _uma(
            60 * GIB, WorkloadFixture("llm", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 50 * GIB})
        )
        assert ledger.pool_headroom("unified").headroom == 60 * GIB

    def test_reserved_holds_full_charge(self) -> None:
        ledger = _uma(80 * GIB, WorkloadFixture("llm", S.RESERVED, {"gpu0": 40 * GIB}))
        assert ledger.pool_headroom("unified").debt == 40 * GIB

    @pytest.mark.parametrize(("used", "owed"), [(0, 40), (39, 1), (40, 0), (50, 0)])
    def test_starting_owes_what_it_does_not_use_yet(self, used: int, owed: int) -> None:
        usage = {"gpu0": used * GIB} if used else {}
        ledger = _uma(60 * GIB, WorkloadFixture("llm", S.STARTING, {"gpu0": 40 * GIB}, usage))
        ph = ledger.pool_headroom("unified")
        assert (ph.debt, ph.settling, ph.workload_used) == (owed * GIB, owed * GIB, used * GIB)
        assert ph.headroom == (60 - owed) * GIB

    def test_an_unmeasured_domain_of_a_starting_workload_stays_owed(self) -> None:
        charges = {"host": 8 * GIB, "gpu0": 32 * GIB}
        ledger = _uma(80 * GIB, WorkloadFixture("llm", S.STARTING, charges, {"host": 6 * GIB}))
        assert ledger.pool_headroom("unified").debt == 34 * GIB

    def test_starting_again_forgets_what_was_measured(self) -> None:
        ledger = _uma(80 * GIB, WorkloadFixture("llm", S.RESERVED, {"gpu0": 40 * GIB}))
        ledger.begin_start("llm")
        ph = ledger.pool_headroom("unified")
        assert (ph.debt, ph.settling) == (40 * GIB, 40 * GIB)

    def test_what_others_use_is_the_rest_of_the_pool(self) -> None:
        ledger = _uma(
            60 * GIB, WorkloadFixture("llm", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 30 * GIB})
        )
        ledger.restore_reservation("r", "unified", 4 * GIB, attributed=True)
        ledger.apply_sweep(
            ProbeSweep(3, 20, {"unified": 60 * GIB}, {"llm": {"gpu0": 30 * GIB}}, {"r": 6 * GIB})
        )
        ph = ledger.pool_headroom("unified")
        assert (ph.workload_used, ph.reservation_used) == (30 * GIB, 6 * GIB)
        assert ph.other_used == (128 - 60 - 30 - 6) * GIB
        assert ledger.headroom()["unified"].reserved_in_use == 4 * GIB

    def test_stopping_workload_keeps_its_charge(self) -> None:
        ledger = _uma(
            60 * GIB, WorkloadFixture("llm", S.STOPPING, {"gpu0": 40 * GIB}, {"gpu0": 10 * GIB})
        )
        assert ledger.pool_headroom("unified").debt == 30 * GIB

    def test_pending_holds_nothing(self) -> None:
        ledger = _uma(100 * GIB, WorkloadFixture("a", S.PENDING, {"gpu0": 40 * GIB}))
        assert ledger.pool_headroom("unified").headroom == 100 * GIB

    def test_negative_headroom_is_not_clamped(self) -> None:
        ledger = _uma(50 * GIB, WorkloadFixture("llm", S.STARTING, {"gpu0": 80 * GIB}))
        assert ledger.pool_headroom("unified").headroom == -30 * GIB

    def test_uma_domains_share_one_pool(self) -> None:
        ledger = _uma(
            100 * GIB, WorkloadFixture("w", S.RESERVED, {"host": 8 * GIB, "gpu0": 32 * GIB})
        )
        assert ledger.pool_headroom("unified").debt == 40 * GIB

    def test_split_domains_land_on_separate_pools(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture(
                    "w", S.RESERVED, {"host": 8 * GIB, "gpu0": 20 * GIB, "gpu1-gtt": 2 * GIB}
                )
            ],
            {"ram": 60 * GIB, "gpu0-vram": 24 * GIB, "gpu1-vram": 16 * GIB},
        )
        hr = {p: ph.headroom for p, ph in ledger.headroom().items()}
        assert hr == {"ram": 50 * GIB, "gpu0-vram": 4 * GIB, "gpu1-vram": 16 * GIB}

    def test_per_domain_debt_does_not_net_across_domains(self) -> None:
        ledger = _uma(
            80 * GIB,
            WorkloadFixture(
                "w",
                S.RUNNING,
                {"host": 4 * GIB, "gpu0": 20 * GIB},
                {"host": 12 * GIB, "gpu0": 0},
            ),
        )
        assert ledger.pool_headroom("unified").debt == 20 * GIB

    def test_unobserved_pool_has_unknown_headroom(self) -> None:
        assert ChargeLedger(UMA).pool_headroom("unified").headroom is None


class TestSafetyFloor:
    """P0-01 (Astra): admission requires ``headroom >= floor + charge``."""

    def test_admission_at_exact_floor_boundary(self) -> None:
        # 8 GiB available, 4 GiB floor: a 4 GiB charge fits exactly...
        ledger = _uma(8 * GIB, WorkloadFixture("w", S.PENDING, {"gpu0": 4 * GIB}))
        assert ledger.admission_gate("w").allowed
        ledger.reserve("w")
        assert ledger.pool_headroom("unified").headroom == 4 * GIB  # == floor

    def test_admission_one_byte_short_of_floor(self) -> None:
        ledger = _uma(8 * GIB, WorkloadFixture("w", S.PENDING, {"gpu0": 4 * GIB + 1}))
        decision = ledger.admission_gate("w")
        assert not decision.allowed
        assert decision.blocking[0].shortfall == 1
        with pytest.raises(GateClosed) as exc:
            ledger.reserve("w")
        assert exc.value.decision is not None
        assert "need" in str(exc.value)
        assert ledger.entry("w").state is S.PENDING

    def test_astra_scenario_full_pool_rejected(self) -> None:
        # Available 8 GiB, charge 8 GiB, floor 4 GiB: the model rejects this.
        ledger = _uma(8 * GIB, WorkloadFixture("w", S.PENDING, {"gpu0": 8 * GIB}))
        assert not ledger.admission_gate("w").allowed

    def test_zero_charge_still_needs_floor(self) -> None:
        ledger = _uma(
            50 * GIB,
            WorkloadFixture("hog", S.RESERVED, {"host": 47 * GIB}),
            WorkloadFixture("w", S.PENDING, {"host": 0}),
        )
        assert ledger.pool_headroom("unified").headroom == 3 * GIB
        assert not ledger.admission_gate("w").allowed

    def test_shared_pool_charges_are_summed_against_floor(self) -> None:
        ledger = _uma(
            50 * GIB, WorkloadFixture("w", S.PENDING, {"host": 23 * GIB, "gpu0": 23 * GIB})
        )
        decision = ledger.admission_gate("w")
        assert decision.checks[0].required == 4 * GIB + 46 * GIB
        assert decision.allowed
        ledger2 = _uma(
            50 * GIB, WorkloadFixture("w", S.PENDING, {"host": 23 * GIB, "gpu0": 23 * GIB + 1})
        )
        assert not ledger2.admission_gate("w").allowed

    def test_startup_rechecks_floor_after_pressure(self) -> None:
        # Reserved with room to spare, then external pressure eats the headroom.
        ledger = _uma(50 * GIB, WorkloadFixture("w", S.RESERVED, {"gpu0": 20 * GIB}))
        ledger.apply_sweep(ProbeSweep(3, 20, {"unified": 23 * GIB}))
        decision = ledger.startup_gate("w")
        assert decision.checks[0].required == 4 * GIB  # own reservation already counted
        assert decision.checks[0].headroom == 3 * GIB
        with pytest.raises(GateClosed):
            ledger.begin_start("w")

    def test_unsatisfiable_charge_rejected_at_admission(self) -> None:
        with pytest.raises(UnsatisfiableCharge):
            ChargeLedger(UMA).admit("w", {"gpu0": 124 * GIB + 1})
        ChargeLedger(UMA).admit("w", {"gpu0": 124 * GIB})


class TestOneStartupPerPool:
    """P0-02 (Astra): at most one STARTING workload per physical pool."""

    def test_second_start_in_same_uma_pool_blocked(self) -> None:
        ledger = _uma(
            100 * GIB,
            WorkloadFixture("a", S.RESERVED, {"host": 20}),
            WorkloadFixture("b", S.RESERVED, {"gpu0": 20}),
        )
        ledger.begin_start("a")
        decision = ledger.startup_gate("b")
        assert not decision.allowed
        assert any("already starting" in r for r in decision.reasons)
        with pytest.raises(GateClosed):
            ledger.begin_start("b")
        ledger.transition("a", S.RUNNING)
        ledger.begin_start("b")

    def test_gtt_shares_the_ram_pool(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture("a", S.RESERVED, {"host": GIB}),
                WorkloadFixture("b", S.RESERVED, {"gpu1-gtt": GIB}),
            ],
            capacities(SPLIT),
        )
        ledger.begin_start("a")
        assert not ledger.startup_gate("b").allowed

    def test_disjoint_discrete_pools_start_in_parallel(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture("a", S.RESERVED, {"gpu0": GIB}),
                WorkloadFixture("b", S.RESERVED, {"gpu1": GIB}),
            ],
            capacities(SPLIT),
        )
        ledger.begin_start("a")
        ledger.begin_start("b")

    def test_multi_pool_candidate_blocked_by_any_overlap(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture("a", S.RESERVED, {"gpu0": GIB}),
                WorkloadFixture("b", S.RESERVED, {"host": GIB, "gpu0": GIB}),
            ],
            capacities(SPLIT),
        )
        ledger.begin_start("a")
        assert not ledger.startup_gate("b").allowed


class TestRawStringBypass:
    """P0-03 (Astra): raw strings must never stand in for lifecycle states."""

    @pytest.mark.parametrize("dst", ["starting", "reserved", "stopped", "running", 3, None])
    def test_transition_rejects_non_members(self, dst: object) -> None:
        ledger = ChargeLedger(UMA)
        ledger.admit("a", {"host": 100})
        with pytest.raises(TypeError):
            ledger.transition("a", dst)  # type: ignore[arg-type]
        assert ledger.entry("a").state is S.PENDING

    def test_verify_release_rejects_raw_string(self) -> None:
        ledger = _uma(50 * GIB, WorkloadFixture("a", S.RUNNING, {"host": GIB}))
        with pytest.raises(TypeError):
            ledger.verify_release("a", "stopped", 99)  # type: ignore[arg-type]

    def test_gated_states_unreachable_via_transition(self) -> None:
        ledger = _uma(50 * GIB, WorkloadFixture("a", S.PENDING, {"host": GIB}))
        for dst in (S.RESERVED, S.EVICTING):
            with pytest.raises(InvalidTransition):
                ledger.transition("a", dst)


_OLD_USAGE = {"old": {"gpu0": 60 * GIB}, "old2": {"host": 10 * GIB}}


class TestEvictionSwitch:
    """P1-01 (Astra): eviction is an exclusive switch with explicit victims."""

    def _ledger(self) -> ChargeLedger:
        return _uma(
            20 * GIB,
            WorkloadFixture("old", S.RUNNING, {"gpu0": 60 * GIB}, {"gpu0": 60 * GIB}),
            WorkloadFixture("old2", S.RUNNING, {"host": 10 * GIB}, {"host": 10 * GIB}),
            WorkloadFixture("new", S.PENDING, {"gpu0": 20 * GIB}),
            WorkloadFixture("rival", S.PENDING, {"host": GIB}),
        )

    def test_admission_requires_verified_victims_even_with_headroom(self) -> None:
        ledger = self._ledger()
        ledger.begin_eviction("new", ["old", "old"])  # duplicates collapse
        assert ledger.entry("new").victims == frozenset({"old"})
        assert ledger.entry("old").state is S.STOPPING
        # Unrelated memory frees up: capacity is now enough, but the victim is unverified.
        ledger.apply_sweep(
            ProbeSweep(
                3,
                20,
                {"unified": 40 * GIB},
                {"old": {"gpu0": 60 * GIB}, "old2": {"host": 10 * GIB}},
            )
        )
        decision = ledger.admission_gate("new")
        assert all(c.ok for c in decision.checks)
        assert not decision.allowed
        assert any("not verified" in r for r in decision.reasons)
        ledger.verify_release("old", S.STOPPED, verified_at_ns=21)
        ledger.reserve("new")

    def test_switch_locks_competing_admissions_in_its_pools(self) -> None:
        ledger = self._ledger()
        ledger.begin_eviction("new", ["old"])
        ledger.apply_sweep(
            ProbeSweep(
                3,
                20,
                {"unified": 40 * GIB},
                {"old": {"gpu0": 60 * GIB}, "old2": {"host": 10 * GIB}},
            )
        )
        decision = ledger.admission_gate("rival")
        assert any("locked by eviction switch of new" in r for r in decision.reasons)
        with pytest.raises(GateClosed):
            ledger.reserve("rival")
        with pytest.raises(SwitchLocked):
            ledger.begin_eviction("rival", ["old2"])

    def test_victim_cannot_belong_to_two_switches(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture("v", S.RUNNING, {"host": GIB, "gpu0": 20 * GIB}),
                WorkloadFixture("a", S.PENDING, {"gpu0": 20 * GIB}),
                WorkloadFixture("b", S.PENDING, {"host": 61 * GIB}),
            ],
            {"ram": 60 * GIB, "gpu0-vram": 4 * GIB, "gpu1-vram": 16 * GIB},
        )
        ledger.begin_eviction("a", ["v"])
        with pytest.raises(SwitchLocked):
            ledger.begin_eviction("b", ["v"])

    def test_eviction_refused_when_admission_already_possible(self) -> None:
        ledger = _uma(
            100 * GIB,
            WorkloadFixture("old", S.RUNNING, {"gpu0": 10 * GIB}),
            WorkloadFixture("new", S.PENDING, {"gpu0": 10 * GIB}),
        )
        with pytest.raises(InvalidTransition):
            ledger.begin_eviction("new", ["old"])

    def test_cancelling_switch_releases_lock(self) -> None:
        ledger = self._ledger()
        ledger.begin_eviction("new", ["old"])
        ledger.transition("new", S.STOPPED)
        assert ledger.locked_pools() == {}


class TestReservation:
    """P1-02 (Astra): admission records a charged reservation before startup."""

    def test_two_reservations_cannot_share_capacity(self) -> None:
        ledger = _uma(
            50 * GIB,
            WorkloadFixture("a", S.PENDING, {"gpu0": 30 * GIB}),
            WorkloadFixture("b", S.PENDING, {"gpu0": 30 * GIB}),
        )
        ledger.reserve("a")
        assert not ledger.admission_gate("b").allowed

    def test_reservation_cancel_drops_charge(self) -> None:
        ledger = _uma(50 * GIB, WorkloadFixture("a", S.PENDING, {"gpu0": 30 * GIB}))
        ledger.reserve("a")
        ledger.transition("a", S.STOPPED)
        assert ledger.pool_headroom("unified").debt == 0
        assert ledger.credits() == ()


class TestSweeps:
    """P0-04 and P1-08 (Astra): atomic, complete, physically possible sweeps."""

    def test_release_credit_cannot_exceed_capacity(self) -> None:
        # Astra's scenario: pool of 100, availability 80, usage grows to 60 unobserved.
        topo = Topology.unified(capacity_bytes=100, floor_bytes=1)
        ledger = ChargeLedger(topo)
        ledger.apply_sweep(ProbeSweep(1, 0, {"unified": 100}))
        ledger.admit("w", {"host": 60})
        ledger.reserve("w")
        ledger.begin_start("w")
        ledger.transition("w", S.RUNNING)
        ledger.apply_sweep(ProbeSweep(2, 1, {"unified": 80}, {"w": {"host": 20}}))
        # Usage can no longer be recorded independently of availability:
        with pytest.raises(InvalidSweep, match="exceeds capacity"):
            ledger.apply_sweep(ProbeSweep(3, 2, {"unified": 80}, {"w": {"host": 60}}))
        ledger.verify_release("w", S.FAILED, verified_at_ns=5)
        ph = ledger.pool_headroom("unified")
        assert ph.observed_available is not None
        assert ph.observed_available + ph.release_credit <= 100
        assert ph.headroom == 100

    def test_credit_dropped_by_next_sweep_even_if_sampled_before_release(self) -> None:
        ledger = _uma(
            50 * GIB, WorkloadFixture("w", S.STOPPING, {"gpu0": 40 * GIB}, {"gpu0": 30 * GIB})
        )
        ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        assert ledger.pool_headroom("unified").release_credit == 30 * GIB
        ledger.apply_sweep(ProbeSweep(3, 19, {"unified": 50 * GIB}, {"w": {"gpu0": 30 * GIB}}))
        assert ledger.pool_headroom("unified").release_credit == 0  # conservative

    def test_failed_sweep_changes_nothing(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [WorkloadFixture("w", S.RUNNING, {"host": GIB}, {"host": GIB})],
            {"ram": 30 * GIB, "gpu0-vram": 10 * GIB, "gpu1-vram": 10 * GIB},
        )
        before = (ledger.headroom(), ledger.generation, ledger.entry("w"))
        bad = ProbeSweep(
            3, 20, {"ram": 40 * GIB, "gpu0-vram": 99 * GIB, "gpu1-vram": 1}, {"w": {"host": 1}}
        )
        with pytest.raises(InvalidSweep):
            ledger.apply_sweep(bad)
        assert (ledger.headroom(), ledger.generation, ledger.entry("w")) == before

    @pytest.mark.parametrize(
        ("generation", "observed_at"),
        [(2, 30), (1, 30), (3, 9)],
    )
    def test_stale_sweeps_rejected(self, generation: int, observed_at: int) -> None:
        ledger = _uma(10 * GIB)
        with pytest.raises(StaleObservation):
            ledger.apply_sweep(ProbeSweep(generation, observed_at, {"unified": GIB}))

    def test_incomplete_sweeps_rejected(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [WorkloadFixture("w", S.RUNNING, {"host": GIB})],
            {"ram": GIB, "gpu0-vram": GIB, "gpu1-vram": GIB},
        )
        full = {"ram": GIB, "gpu0-vram": GIB, "gpu1-vram": GIB}
        with pytest.raises(InvalidSweep, match="exactly pools"):
            ledger.apply_sweep(ProbeSweep(3, 20, {"ram": GIB}, {"w": {}}))
        with pytest.raises(InvalidSweep, match="lacks usage"):
            ledger.apply_sweep(ProbeSweep(3, 20, full))
        with pytest.raises(InvalidSweep, match="unknown workload"):
            ledger.apply_sweep(ProbeSweep(3, 20, full, {"w": {}, "ghost": {}}))
        with pytest.raises(InvalidSweep, match="no charge"):
            ledger.apply_sweep(ProbeSweep(3, 20, full, {"w": {"gpu0": 1}}))

    def test_usage_for_unlaunched_workload_rejected(self) -> None:
        ledger = _uma(10 * GIB, WorkloadFixture("r", S.RESERVED, {"host": GIB}))
        with pytest.raises(InvalidSweep, match="no process"):
            ledger.apply_sweep(ProbeSweep(3, 20, {"unified": GIB}, {"r": {"host": 1}}))

    def test_availability_above_capacity_rejected(self) -> None:
        ledger = ChargeLedger(UMA)
        with pytest.raises(InvalidSweep):
            ledger.apply_sweep(ProbeSweep(1, 0, {"unified": 128 * GIB + 1}))

    @pytest.mark.parametrize("bad", [-1, 1.5, True, 2**63])
    def test_invalid_sweep_values_rejected(self, bad: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            ProbeSweep(1, 0, {"unified": bad})  # type: ignore[dict-item]


class TestReleaseCredits:
    def _ledger(self) -> ChargeLedger:
        return _uma(
            50 * GIB, WorkloadFixture("w", S.STOPPING, {"gpu0": 40 * GIB}, {"gpu0": 30 * GIB})
        )

    def test_release_credits_usage_until_next_sweep(self) -> None:
        ledger = self._ledger()
        assert ledger.pool_headroom("unified").headroom == 40 * GIB
        ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        assert ledger.pool_headroom("unified").headroom == 80 * GIB
        ledger.apply_sweep(ProbeSweep(3, 21, {"unified": 80 * GIB}))
        ph = ledger.pool_headroom("unified")
        assert (ph.release_credit, ph.headroom) == (0, 80 * GIB)

    def test_release_is_credited_at_most_once(self) -> None:
        ledger = self._ledger()
        ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        with pytest.raises(AlreadyReleased):
            ledger.verify_release("w", S.STOPPED, verified_at_ns=21)
        assert ledger.pool_headroom("unified").release_credit == 30 * GIB

    @pytest.mark.parametrize("verified_at", [5, 10])
    def test_no_credit_unless_sweep_strictly_predates_release(self, verified_at: int) -> None:
        # The build sweep is observed at t=10; equality means it may already reflect it.
        assert self._ledger().verify_release("w", S.STOPPED, verified_at_ns=verified_at) == ()

    def test_launched_workload_cannot_skip_release_verification(self) -> None:
        with pytest.raises(InvalidTransition):
            self._ledger().transition("w", S.STOPPED)

    def test_unlaunched_workload_has_nothing_to_release(self) -> None:
        ledger = _uma(GIB, WorkloadFixture("w", S.PENDING, {"gpu0": 1}))
        with pytest.raises(InvalidTransition):
            ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        ledger.transition("w", S.STOPPED)
        assert ledger.finished_state("w") is S.STOPPED


class TestLedgerInputValidation:
    def test_duplicate_admission_rejected(self) -> None:
        ledger = ChargeLedger(UMA)
        ledger.admit("w", {"gpu0": 1})
        with pytest.raises(DuplicateWorkload):
            ledger.admit("w", {"gpu0": 1})

    def test_reusing_a_finished_id_rejected(self) -> None:
        ledger = ChargeLedger(UMA)
        ledger.admit("w", {"gpu0": 1})
        ledger.transition("w", S.STOPPED)
        with pytest.raises(DuplicateWorkload):
            ledger.admit("w", {"gpu0": 1})

    def test_unknown_domain_rejected(self) -> None:
        with pytest.raises(UnknownDomain):
            ChargeLedger(UMA).admit("w", {"gpu7": 1})

    def test_empty_charges_rejected(self) -> None:
        with pytest.raises(LedgerError):
            ChargeLedger(UMA).admit("w", {})

    @pytest.mark.parametrize("bad", [-1, 1.5, True, float("nan"), 2**63])
    def test_invalid_byte_values_rejected(self, bad: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            ChargeLedger(UMA).admit("w", {"gpu0": bad})  # type: ignore[dict-item]

    def test_unknown_workload(self) -> None:
        with pytest.raises(UnknownWorkload):
            ChargeLedger(UMA).entry("nope")
