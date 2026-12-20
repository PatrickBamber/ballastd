"""Example-based tests of the charge ledger and the per-domain startup gate."""

from __future__ import annotations

import pytest

from ballastd.errors import (
    AlreadyReleased,
    DuplicateWorkload,
    GateClosed,
    InvalidTransition,
    LedgerError,
    StaleObservation,
    UnknownDomain,
    UnknownWorkload,
)
from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import WorkloadState
from tests.helpers import GIB, SPLIT, UMA, WorkloadFixture, build_ledger

S = WorkloadState


class TestHeadroomEquation:
    def test_running_workload_owes_unconsumed_charge(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("llm", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 30 * GIB})],
            {"unified": 100 * GIB},
        )
        ph = ledger.pool_headroom("unified")
        assert ph.debt == 10 * GIB
        assert ph.headroom == 90 * GIB

    def test_usage_above_charge_owes_nothing(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("llm", S.RUNNING, {"gpu0": 40 * GIB}, {"gpu0": 50 * GIB})],
            {"unified": 100 * GIB},
        )
        assert ledger.pool_headroom("unified").headroom == 100 * GIB

    def test_starting_workload_holds_full_charge_regardless_of_usage(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("llm", S.STARTING, {"gpu0": 40 * GIB}, {"gpu0": 39 * GIB})],
            {"unified": 100 * GIB},
        )
        assert ledger.pool_headroom("unified").debt == 40 * GIB
        assert ledger.pool_headroom("unified").headroom == 60 * GIB

    def test_stopping_workload_keeps_its_charge(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("llm", S.STOPPING, {"gpu0": 40 * GIB}, {"gpu0": 10 * GIB})],
            {"unified": 100 * GIB},
        )
        assert ledger.pool_headroom("unified").debt == 30 * GIB

    def test_pending_and_evicting_hold_nothing(self) -> None:
        ledger = build_ledger(
            UMA,
            [
                WorkloadFixture("a", S.PENDING, {"gpu0": 40 * GIB}),
                WorkloadFixture("b", S.EVICTING, {"host": 40 * GIB}),
            ],
            {"unified": 100 * GIB},
        )
        assert ledger.pool_headroom("unified").headroom == 100 * GIB

    def test_negative_headroom_is_not_clamped(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("llm", S.STARTING, {"gpu0": 80 * GIB})],
            {"unified": 50 * GIB},
        )
        assert ledger.pool_headroom("unified").headroom == -30 * GIB

    def test_uma_domains_share_one_pool(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("w", S.STARTING, {"host": 8 * GIB, "gpu0": 32 * GIB})],
            {"unified": 100 * GIB},
        )
        assert ledger.pool_headroom("unified").debt == 40 * GIB

    def test_split_domains_land_on_separate_pools(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture(
                    "w", S.STARTING, {"host": 8 * GIB, "gpu0": 20 * GIB, "gpu1-gtt": 2 * GIB}
                )
            ],
            {"ram": 60 * GIB, "gpu0-vram": 24 * GIB, "gpu1-vram": 16 * GIB},
        )
        hr = {p: ph.headroom for p, ph in ledger.headroom().items()}
        assert hr == {"ram": 50 * GIB, "gpu0-vram": 4 * GIB, "gpu1-vram": 16 * GIB}

    def test_per_domain_debt_does_not_net_across_domains(self) -> None:
        # Over-use on host must not hide un-used GPU charge on the same UMA pool.
        ledger = build_ledger(
            UMA,
            [
                WorkloadFixture(
                    "w",
                    S.RUNNING,
                    {"host": 4 * GIB, "gpu0": 20 * GIB},
                    {"host": 12 * GIB, "gpu0": 0},
                )
            ],
            {"unified": 100 * GIB},
        )
        assert ledger.pool_headroom("unified").debt == 20 * GIB

    def test_unobserved_pool_has_unknown_headroom(self) -> None:
        ledger = ChargeLedger(UMA)
        assert ledger.pool_headroom("unified").headroom is None


class TestStartupGate:
    def test_gate_opens_with_enough_headroom(self) -> None:
        ledger = build_ledger(
            UMA, [WorkloadFixture("w", S.PENDING, {"gpu0": 40 * GIB})], {"unified": 40 * GIB}
        )
        decision = ledger.begin_start("w")
        assert decision.allowed
        assert ledger.entry("w").state is S.STARTING
        assert ledger.pool_headroom("unified").headroom == 0

    def test_gate_closed_when_any_domain_short(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [WorkloadFixture("w", S.PENDING, {"host": 4 * GIB, "gpu0": 20 * GIB})],
            {"ram": 60 * GIB, "gpu0-vram": 19 * GIB, "gpu1-vram": 16 * GIB},
        )
        decision = ledger.gate("w")
        assert not decision.allowed
        assert [c.pool_id for c in decision.blocking] == ["gpu0-vram"]
        assert decision.blocking[0].shortfall == 1 * GIB
        with pytest.raises(GateClosed):
            ledger.begin_start("w")
        assert ledger.entry("w").state is S.PENDING

    def test_gate_sums_domains_sharing_a_pool(self) -> None:
        # 30 + 30 = 60 GiB on one UMA pool with 50 GiB headroom: must not pass
        # just because each domain individually fits.
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("w", S.PENDING, {"host": 30 * GIB, "gpu0": 30 * GIB})],
            {"unified": 50 * GIB},
        )
        decision = ledger.gate("w")
        assert not decision.allowed
        assert decision.checks[0].required == 60 * GIB

    def test_gate_closed_on_unobserved_pool(self) -> None:
        ledger = ChargeLedger(UMA)
        ledger.admit("w", {"gpu0": 1})
        decision = ledger.gate("w")
        assert not decision.allowed
        assert decision.checks[0].shortfall is None

    def test_gate_waits_for_verified_release_not_stop_request(self) -> None:
        ledger = build_ledger(
            UMA,
            [
                WorkloadFixture("old", S.RUNNING, {"gpu0": 60 * GIB}, {"gpu0": 60 * GIB}),
                WorkloadFixture("new", S.PENDING, {"gpu0": 60 * GIB}),
            ],
            {"unified": 20 * GIB},
            observed_at_ns=10,
        )
        ledger.transition("new", S.EVICTING)
        ledger.transition("old", S.STOPPING)
        assert not ledger.gate("new").allowed  # stop requested, not yet verified

        granted = ledger.verify_release("old", S.STOPPED, verified_at_ns=11)
        assert [(c.pool_id, c.bytes) for c in granted] == [("unified", 60 * GIB)]
        assert ledger.gate("new").allowed  # 20 GiB observed + 60 GiB verified credit
        ledger.begin_start("new")

    def test_gate_only_for_pending_or_evicting(self) -> None:
        ledger = build_ledger(
            UMA, [WorkloadFixture("w", S.RUNNING, {"gpu0": 1})], {"unified": 10 * GIB}
        )
        with pytest.raises(InvalidTransition):
            ledger.gate("w")

    def test_zero_charge_domain_still_requires_non_negative_headroom(self) -> None:
        ledger = build_ledger(
            SPLIT,
            [
                WorkloadFixture("hog", S.STARTING, {"host": 70 * GIB}),
                WorkloadFixture("w", S.PENDING, {"host": 0, "gpu0": 1 * GIB}),
            ],
            {"ram": 60 * GIB, "gpu0-vram": 24 * GIB, "gpu1-vram": 16 * GIB},
        )
        assert not ledger.gate("w").allowed


class TestReleaseCredits:
    def _ledger(self) -> ChargeLedger:
        return build_ledger(
            UMA,
            [WorkloadFixture("w", S.STOPPING, {"gpu0": 40 * GIB}, {"gpu0": 30 * GIB})],
            {"unified": 50 * GIB},
            observed_at_ns=10,
        )

    def test_release_credits_usage_until_next_observation(self) -> None:
        ledger = self._ledger()
        assert ledger.pool_headroom("unified").headroom == 40 * GIB
        ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        assert ledger.pool_headroom("unified").headroom == 80 * GIB
        ledger.observe_pool("unified", 80 * GIB, 21)  # now reflected by the probe
        ph = ledger.pool_headroom("unified")
        assert (ph.release_credit, ph.headroom) == (0, 80 * GIB)

    def test_observation_older_than_release_keeps_credit(self) -> None:
        ledger = self._ledger()
        ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        ledger.observe_pool("unified", 50 * GIB, 19)  # sampled before the release
        assert ledger.pool_headroom("unified").release_credit == 30 * GIB

    def test_release_is_credited_at_most_once(self) -> None:
        ledger = self._ledger()
        ledger.verify_release("w", S.STOPPED, verified_at_ns=20)
        with pytest.raises(AlreadyReleased):
            ledger.verify_release("w", S.STOPPED, verified_at_ns=21)
        assert ledger.pool_headroom("unified").release_credit == 30 * GIB

    def test_no_credit_if_observation_already_newer(self) -> None:
        ledger = self._ledger()
        assert ledger.verify_release("w", S.STOPPED, verified_at_ns=5) == ()

    def test_charged_workload_cannot_skip_release_verification(self) -> None:
        ledger = self._ledger()
        with pytest.raises(InvalidTransition):
            ledger.transition("w", S.STOPPED)

    def test_uncharged_workload_has_nothing_to_release(self) -> None:
        ledger = build_ledger(UMA, [WorkloadFixture("w", S.PENDING, {"gpu0": 1})], {"unified": 1})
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
        ledger = ChargeLedger(UMA)
        with pytest.raises((TypeError, ValueError)):
            ledger.admit("w", {"gpu0": bad})  # type: ignore[dict-item]
        with pytest.raises((TypeError, ValueError)):
            ledger.observe_pool("unified", bad, 1)  # type: ignore[arg-type]

    def test_stale_observation_rejected(self) -> None:
        ledger = ChargeLedger(UMA)
        ledger.observe_pool("unified", 10, 5)
        with pytest.raises(StaleObservation):
            ledger.observe_pool("unified", 10, 4)

    def test_usage_for_uncharged_domain_rejected(self) -> None:
        ledger = build_ledger(UMA, [WorkloadFixture("w", S.RUNNING, {"gpu0": 1})], {"unified": 1})
        with pytest.raises(LedgerError):
            ledger.record_usage("w", {"host": 1})

    def test_starting_only_through_gate(self) -> None:
        ledger = ChargeLedger(UMA)
        ledger.admit("w", {"gpu0": 1})
        with pytest.raises(InvalidTransition):
            ledger.transition("w", S.STARTING)

    def test_unknown_workload(self) -> None:
        with pytest.raises(UnknownWorkload):
            ChargeLedger(UMA).entry("nope")
