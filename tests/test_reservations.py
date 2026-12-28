"""Memory reservations: pure model, ledger accounting, store, migration, orchestrator."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any, TypeVar

import pytest
from pydantic import ValidationError

from ballastd.errors import (
    GateClosed,
    LedgerError,
    ReservationExpired,
    ReservationOwnerMismatch,
    StateStoreConflict,
    StateStoreCorrupt,
    SwitchLocked,
    UnknownPool,
    UnknownReservation,
    UnsatisfiableCharge,
)
from ballastd.ledger import ChargeLedger, PoolHeadroom, ProbeSweep
from ballastd.lifecycle import CHARGED_STATES, WorkloadState
from ballastd.orchestrator import (
    AdmissionTimeout,
    Draining,
    InsufficientMemory,
    Orchestrator,
    Reaper,
    ShuttingDown,
    WorkloadPolicy,
    plan_reservation,
    recover,
)
from ballastd.orchestrator.planner import VictimInfo
from ballastd.reservation import (
    AttributionTarget,
    CgroupTarget,
    PidTarget,
    Reservation,
    check_owner,
    is_expired,
    renew,
    ttl_ns,
)
from ballastd.store import DB_FILENAME, SCHEMA_VERSION, StateStore
from ballastd.store.migrations import SCHEMA_SNAPSHOTS, migrate
from ballastd.store.schema import APPLICATION_ID
from ballastd.topology import Topology
from tests.helpers import BOOT_ID, UMA, WorkloadFixture, build_ledger
from tests.test_orchestrator_harness import (
    BOOT,
    OTHER_BOOT,
    SPLIT,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)
from tests.test_orchestrator_harness import UMA as SIM_UMA

S = WorkloadState
GIB = 2**30
T = TypeVar("T")
OTHER = "11111111-1111-4111-8111-111111111111"


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def make_reservation(**changes: Any) -> Reservation:
    base: dict[str, Any] = {
        "reservation_id": "rsv-1",
        "pool_id": "unified",
        "bytes_": 8 * GIB,
        "owner": "render",
        "boot_id": BOOT_ID,
        "ttl_s": 60.0,
        "now_ns": 1_000,
    }
    return Reservation.create(**{**base, **changes})


# -- pure model ---------------------------------------------------------------------------


class TestModel:
    def test_create_and_expiry(self) -> None:
        r = make_reservation(label="video render")
        assert r.expires_at_ns == 1_000 + 60 * 10**9
        assert not is_expired(r, now_ns=r.expires_at_ns - 1)
        assert is_expired(r, now_ns=r.expires_at_ns)
        assert r.revision == 0

    @pytest.mark.parametrize(
        "changes",
        [
            {"bytes_": 0},
            {"ttl_s": 0.0},
            {"ttl_s": 86_401.0},
            {"owner": "Bad Owner"},
            {"label": "two\nlines"},
            {"label": ""},
            {"boot_id": "not-a-uuid"},
        ],
    )
    def test_invalid_values_rejected(self, changes: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            make_reservation(**changes)

    def test_inconsistent_deadline_rejected(self) -> None:
        data = make_reservation().model_dump()
        with pytest.raises(ValidationError, match="expires_at_ns"):
            Reservation.model_validate({**data, "expires_at_ns": data["expires_at_ns"] + 1})
        with pytest.raises(ValidationError, match="renewed_at_ns"):
            Reservation.model_validate({**data, "renewed_at_ns": 0, "expires_at_ns": ttl_ns(60)})

    def test_renew_extends_and_bumps_revision(self) -> None:
        r = make_reservation()
        later = renew(r, owner="render", now_ns=5_000, boot_id=BOOT_ID)
        assert later.renewed_at_ns == 5_000
        assert later.expires_at_ns == 5_000 + ttl_ns(60.0)
        assert later.revision == 1
        shorter = renew(later, owner="render", now_ns=6_000, boot_id=BOOT_ID, ttl_s=1.0)
        assert shorter.ttl_s == 1.0
        assert shorter.expires_at_ns == 6_000 + 10**9

    def test_renew_refusals(self) -> None:
        r = make_reservation()
        with pytest.raises(ReservationOwnerMismatch):
            renew(r, owner="intruder", now_ns=2_000, boot_id=BOOT_ID)
        with pytest.raises(ReservationOwnerMismatch):
            check_owner(r, "intruder")
        with pytest.raises(ReservationExpired, match="previous boot"):
            renew(r, owner="render", now_ns=2_000, boot_id=OTHER)
        with pytest.raises(ReservationExpired, match="expired"):
            renew(r, owner="render", now_ns=r.expires_at_ns, boot_id=BOOT_ID)


# -- ledger -------------------------------------------------------------------------------


def _free_ledger(topology: Topology = UMA) -> ChargeLedger:
    ledger = ChargeLedger(topology)
    ledger.apply_sweep(ProbeSweep(1, 1, {p.id: p.capacity_bytes for p in topology.pools}))
    return ledger


class TestLedger:
    def test_active_reservation_reduces_headroom(self) -> None:
        ledger = _free_ledger()  # 128 GiB, floor 4 GiB
        ledger.reserve_memory("rsv-a", "unified", 20 * GIB)
        ph = ledger.pool_headroom("unified")
        assert ph.reserved == 20 * GIB
        assert ph.debt == 0
        assert ph.headroom == 108 * GIB

    def test_observed_vs_conservative_headroom(self) -> None:
        """An external job filling its reservation lowers both views by what it allocated."""
        ledger = _free_ledger()  # 128 GiB, floor 4 GiB
        ledger.admit("w", {"gpu0": 30 * GIB})
        ledger.reserve("w")
        ledger.reserve_memory("rsv-a", "unified", 12 * GIB)
        before = ledger.pool_headroom("unified")
        assert before.capacity == 128 * GIB
        assert before.observed_headroom == 98 * GIB
        assert before.headroom == 86 * GIB
        assert before.admissible == 82 * GIB

        ledger.apply_sweep(ProbeSweep(2, 2, {"unified": 118 * GIB}))
        after = ledger.pool_headroom("unified")
        assert after.observed_headroom == 88 * GIB
        assert after.headroom == 76 * GIB  # the job's 10 GiB count twice, on purpose
        assert after.admissible == 72 * GIB

        ledger.cancel_reservation("rsv-a")
        freed = ledger.pool_headroom("unified")
        assert freed.observed_headroom == freed.headroom == 88 * GIB

    def test_gates_use_the_conservative_bound(self) -> None:
        ledger = _free_ledger()
        ledger.reserve_memory("rsv-a", "unified", 12 * GIB)
        ledger.apply_sweep(ProbeSweep(2, 2, {"unified": 20 * GIB}))
        ph = ledger.pool_headroom("unified")
        assert ph.admissible == 4 * GIB
        assert ledger.reservation_gate("rsv-b", "unified", 4 * GIB).allowed
        # Fits the observed headroom (20 >= 4 + 5), but not the admission bound (8).
        assert not ledger.reservation_gate("rsv-b", "unified", 4 * GIB + 1).allowed

    def test_admissible_is_negative_below_the_floor(self) -> None:
        ledger = _free_ledger()
        ledger.reserve_memory("rsv-a", "unified", 12 * GIB)
        ledger.apply_sweep(ProbeSweep(2, 2, {"unified": 13 * GIB}))
        ph = ledger.pool_headroom("unified")
        assert (ph.headroom, ph.admissible) == (GIB, -3 * GIB)

    def test_pool_headroom_positional_order_is_stable(self) -> None:
        ph = PoolHeadroom("unified", 4, 50, 1, 2, 12)
        assert (ph.floor, ph.reserved, ph.headroom, ph.capacity) == (4, 12, 37, 0)
        assert ph.unattributed == ph.reservation_debt == 12  # unknown is owed in full

    def test_unobserved_pool_has_unknown_telemetry(self) -> None:
        ph = ChargeLedger(UMA).pool_headroom("unified")
        assert ph.capacity == 128 * GIB
        assert (ph.observed_headroom, ph.headroom, ph.admissible) == (None, None, None)

    def test_reservation_blocks_workload_admission(self) -> None:
        ledger = _free_ledger()
        ledger.reserve_memory("rsv-a", "unified", 100 * GIB)
        ledger.admit("w", {"gpu0": 30 * GIB})
        decision = ledger.admission_gate("w")
        assert not decision.allowed
        assert decision.blocking[0].shortfall == 6 * GIB  # 28 GiB headroom vs 4 + 30
        ledger.cancel_reservation("rsv-a")
        assert ledger.admission_gate("w").allowed

    def test_reservations_count_against_each_other(self) -> None:
        ledger = _free_ledger()
        ledger.reserve_memory("rsv-a", "unified", 100 * GIB)
        with pytest.raises(GateClosed):
            ledger.reserve_memory("rsv-b", "unified", 25 * GIB)
        ledger.reserve_memory("rsv-b", "unified", 24 * GIB)  # exactly floor left
        assert ledger.pool_headroom("unified").headroom == 4 * GIB
        with pytest.raises(LedgerError, match="already exists"):
            ledger.reserve_memory("rsv-b", "unified", GIB)

    def test_unsatisfiable_unknown_and_unobserved(self) -> None:
        ledger = ChargeLedger(UMA)
        with pytest.raises(UnsatisfiableCharge):
            ledger.check_reservation("r", "unified", 125 * GIB)
        with pytest.raises(UnknownPool):
            ledger.reserve_memory("r", "vram9", GIB)
        with pytest.raises(LedgerError):
            ledger.reserve_memory("r", "unified", 0)
        with pytest.raises(GateClosed):  # never observed: headroom unknown, fail closed
            ledger.reserve_memory("r", "unified", GIB)
        with pytest.raises(UnknownReservation):
            ledger.cancel_reservation("r")

    def test_split_pools_are_independent(self) -> None:
        ledger = _free_ledger(SPLIT)
        ledger.reserve_memory("rsv-v", "gpu0-vram", 20 * GIB)
        assert ledger.pool_headroom("gpu0-vram").headroom == 4 * GIB
        assert ledger.pool_headroom("gpu1-vram").reserved == 0
        assert ledger.pool_headroom("ram").reserved == 0

    def test_eviction_switch_locks_pool_until_victims_released(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("victim", S.RUNNING, {"gpu0": 80 * GIB}, {"gpu0": 80 * GIB})],
            {"unified": 48 * GIB},
        )
        assert not ledger.reservation_gate("rsv", "unified", 60 * GIB).allowed
        ledger.begin_reservation_eviction("rsv", "unified", 60 * GIB, ["victim"])
        assert ledger.entry("victim").state is S.STOPPING
        assert ledger.locked_pools() == {"unified": "rsv"}
        assert "victim" in ledger.claimed_victims()
        assert ledger.pool_headroom("unified").reserved == 0  # owes nothing while switching
        # Another workload or reservation cannot take the pool meanwhile.
        ledger.admit("other", {"host": GIB})
        assert any("locked" in r for r in ledger.admission_gate("other").reasons)
        assert ledger.reservation_gate("rsv-2", "unified", GIB).reasons
        with pytest.raises(SwitchLocked):
            ledger.begin_reservation_eviction("rsv-2", "unified", 60 * GIB, ["victim"])
        with pytest.raises(GateClosed, match="victims not verified"):
            ledger.reserve_memory("rsv", "unified", 60 * GIB)
        ledger.verify_release("victim", S.STOPPED, 20)
        with pytest.raises(LedgerError, match="different amount"):
            ledger.reserve_memory("rsv", "unified", 61 * GIB)
        ledger.reserve_memory("rsv", "unified", 60 * GIB)
        assert ledger.locked_pools() == {}
        assert ledger.pool_headroom("unified").reserved == 60 * GIB

    def test_eviction_switch_refusals(self) -> None:
        ledger = build_ledger(
            UMA,
            [WorkloadFixture("v", S.RUNNING, {"gpu0": 10 * GIB}, {"gpu0": 10 * GIB})],
            {"unified": 118 * GIB},
        )
        with pytest.raises(LedgerError, match="at least one victim"):
            ledger.begin_reservation_eviction("r", "unified", 120 * GIB, [])
        with pytest.raises(UnsatisfiableCharge):
            ledger.begin_reservation_eviction("r", "unified", 125 * GIB, ["v"])
        from ballastd.errors import InvalidTransition  # noqa: PLC0415

        with pytest.raises(InvalidTransition, match="without eviction"):
            ledger.begin_reservation_eviction("r", "unified", GIB, ["v"])

    def test_restore_skips_the_gate(self) -> None:
        ledger = ChargeLedger(UMA)  # unobserved: a fresh reservation would be refused
        ledger.restore_reservation("rsv", "unified", 10 * GIB)
        assert ledger.reservation("rsv").active
        with pytest.raises(LedgerError):
            ledger.restore_reservation("rsv", "unified", 10 * GIB)

    def test_plan_reservation_picks_lowest_priority_evictable(self) -> None:
        ledger = build_ledger(
            UMA,
            [
                WorkloadFixture("cheap", S.RUNNING, {"gpu0": 30 * GIB}, {"gpu0": 30 * GIB}),
                WorkloadFixture("dear", S.RUNNING, {"gpu0": 30 * GIB}, {"gpu0": 30 * GIB}),
                WorkloadFixture("pinned", S.RUNNING, {"gpu0": 30 * GIB}, {"gpu0": 30 * GIB}),
            ],
            {"unified": 38 * GIB},
        )
        candidates = [
            VictimInfo("cheap", priority=-5),
            VictimInfo("dear", priority=5),
            VictimInfo("pinned", priority=-10, evictable=False),
        ]
        plan = plan_reservation(ledger, "unified", 60 * GIB, candidates, priority=5)
        assert plan.feasible
        assert plan.victims == ("cheap",)
        too_big = plan_reservation(ledger, "unified", 100 * GIB, candidates, priority=5)
        assert not too_big.feasible  # the pinned workload is never evicted
        assert set(too_big.victims) == {"cheap", "dear"}


# -- store and migration -----------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = make_store(tmp_path)
    yield s
    s.close()


class TestStore:
    def test_insert_list_renew_delete(self, store: StateStore) -> None:
        r = store.insert_reservation(make_reservation())
        assert store.list_reservations() == (r,)
        assert store.get_reservation("rsv-1") == r
        with pytest.raises(StateStoreConflict):
            store.insert_reservation(make_reservation())
        with pytest.raises(StateStoreConflict, match="revision 0"):
            store.insert_reservation(
                make_reservation(reservation_id="rsv-2").model_copy(update={"revision": 1})
            )
        renewed = store.renew_reservation("rsv-1", owner="render", now_ns=9_000, boot_id=BOOT_ID)
        assert renewed.revision == 1
        assert store.get_reservation("rsv-1") == renewed
        with pytest.raises(ReservationOwnerMismatch):
            store.delete_reservation("rsv-1", owner="intruder")
        assert store.delete_reservation("rsv-1", owner="render") == renewed
        assert store.list_reservations() == ()
        with pytest.raises(UnknownReservation):
            store.delete_reservation("rsv-1", owner=None)
        with pytest.raises(UnknownReservation):
            store.renew_reservation("rsv-1", owner="render", now_ns=9_500, boot_id=BOOT_ID)

    def test_survives_reopen(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as s:
            s.insert_reservation(make_reservation(label="bench"))
        with StateStore.open(path) as s:
            (r,) = s.list_reservations()
            assert (r.reservation_id, r.label, r.bytes) == ("rsv-1", "bench", 8 * GIB)

    @pytest.mark.parametrize(
        "target",
        [
            CgroupTarget(cgroup_path="/a/b", cgroup_inode=2**63 - 1),
            PidTarget(pid=7, start_time_ticks=99),
        ],
    )
    def test_target_identity_survives_reopen(
        self, tmp_path: Path, target: AttributionTarget
    ) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as s:
            s.insert_reservation(make_reservation())
            named = s.attribute_reservation(
                "rsv-1", target, owner="render", now_ns=9_000, boot_id=BOOT_ID
            )
        with StateStore.open(path) as s:
            assert s.list_reservations() == (named,)
            assert s.list_reservations()[0].target == target

    def test_invalid_row_fails_closed(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as s:
            s.insert_reservation(make_reservation())
        conn = sqlite3.connect(path)
        conn.execute("UPDATE reservations SET expires_at_ns = expires_at_ns + 5")
        conn.commit()
        conn.close()
        with pytest.raises(StateStoreCorrupt, match="invalid reservation row"):
            StateStore.open(path)

    @pytest.mark.parametrize(
        "row",
        [
            ("r", "p", 0, "o", None, BOOT_ID, 1.0, 0, 0, 1, 0),  # bytes > 0
            ("r", "p", 1, "o", None, BOOT_ID, 0.0, 0, 0, 1, 0),  # ttl_s >= 0.001
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 5, 4, 9, 0),  # renewed >= created
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 4, 4, 0),  # expires > renewed
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 0, 1, -1),  # revision >= 0
            (
                "r",
                "p",
                1,
                "o",
                None,
                BOOT_ID,
                1.0,
                0,
                0,
                1,
                0,
                None,
                None,
                5,
                None,
            ),  # pid needs start
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 0, 1, 0, None, None, 0, 1),  # pid > 0
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 0, 1, 0, "/a", 7, 5, 1),  # one target only
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 0, 1, 0, "/a"),  # cgroup needs inode
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 0, 1, 0, None, 7),  # inode needs cgroup
            ("r", "p", 1, "o", None, BOOT_ID, 1.0, 0, 0, 1, 0, "/a", 0),  # inode > 0
        ],
    )
    def test_check_constraints(self, tmp_path: Path, row: tuple[object, ...]) -> None:
        path = tmp_path / DB_FILENAME
        StateStore.create(path).close()
        conn = sqlite3.connect(path)
        try:
            padded = (*row, *(None,) * (16 - len(row)))
            insert = "INSERT INTO reservations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
                conn.execute(insert, padded)
        finally:
            conn.close()


def _v2_db(path: Path) -> Path:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN")
    for stmt in SCHEMA_SNAPSHOTS[2]:
        conn.execute(stmt)
    conn.execute("INSERT INTO workloads VALUES ('done', 'llama', 'agent', 'stopped', 1, 2)")
    conn.execute("INSERT INTO workload_charges VALUES ('done', 'host', 1024)")
    conn.execute("PRAGMA user_version = 2")
    conn.execute("COMMIT")
    conn.close()
    return path


def test_v2_to_v3_migration_adds_reservations(tmp_path: Path) -> None:
    path = _v2_db(tmp_path / DB_FILENAME)
    report = migrate(path)
    assert (report.from_version, report.to_version) == (2, SCHEMA_VERSION)
    assert report.applied == (
        "memory reservations",
        "reservation attribution targets",
        "times of successful starts",
        "use of the KV cache",
        "identity of reservation owners",
        "launch configuration of the KV cache figures",
        "scopes that a process escaped from",
    )
    with StateStore.open(path) as s:
        assert s.schema_version == SCHEMA_VERSION
        assert s.list_reservations() == ()
        done = s.get_workload("done")
        assert done is not None
        assert done.state is S.STOPPED
        s.insert_reservation(make_reservation())
    assert not migrate(path).migrated


def test_v2_with_stray_reservations_table_is_refused(tmp_path: Path) -> None:
    path = _v2_db(tmp_path / DB_FILENAME)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE reservations (x)")
    conn.commit()
    conn.close()
    with pytest.raises(StateStoreCorrupt, match="differs from schema v2"):
        migrate(path)


# -- orchestrator ----------------------------------------------------------------------------


def assert_consistent(orch: Orchestrator) -> None:
    orch.store.validate()
    charged = {e.workload_id for e in orch.ledger.entries() if e.state in CHARGED_STATES}
    assert charged == {lease.workload_id for lease in orch.store.list_leases()}
    stored = {(r.reservation_id, r.pool_id, r.bytes) for r in orch.store.list_reservations()}
    active = {(r.reservation_id, r.pool_id, r.bytes) for r in orch.ledger.reservations()}
    assert stored == active
    assert not orch.critical_held


SPECS = [
    spec("small", {"host": 20 * GIB}),
    spec("big", {"host": 30 * GIB}),
    spec("pinned", {"host": 10 * GIB}),
]
POLICIES = {
    "small": WorkloadPolicy(priority=-1),
    "pinned": WorkloadPolicy(evictable=False),
}


def _uma_orch(
    store: StateStore,
    clock: ManualClock | None = None,
    policies: dict[str, WorkloadPolicy] = POLICIES,
) -> tuple[SimHost, Orchestrator]:
    host = SimHost(SIM_UMA)  # 64 GiB, floor 4 GiB
    for name, gib in (("small", 20), ("big", 30), ("pinned", 10)):
        host.usage[name] = {"host": gib * GIB}
    return host, make_orchestrator(host, store, SPECS, policies=policies, clock=clock)


class TestOrchestrator:
    def test_reserve_counts_against_plan_acquire_and_reservations(self, store: StateStore) -> None:
        _, orch = _uma_orch(store, policies={"pinned": WorkloadPolicy(evictable=False)})

        async def scenario() -> None:
            res = await orch.reserve(25 * GIB, "render", ttl_s=60.0, label="4k render")
            r = res.reservation
            assert (r.pool_id, r.bytes, r.label) == ("unified", 25 * GIB, "4k render")
            assert res.evicted == ()
            assert orch.ledger.pool_headroom("unified").headroom == 39 * GIB
            assert orch.plan("big").feasible  # 39 >= 30 + 4 floor
            await orch.acquire("big", "agent", workload_id="big")
            small = orch.plan("small")  # 9 GiB left < 20 + 4: only by evicting big
            assert small.victims == ("big",)
            assert small.pools[0].headroom == 9 * GIB
            with pytest.raises(InsufficientMemory):
                await orch.reserve(6 * GIB, "other", ttl_s=60.0, evict=False)  # 6 + 4 > 9
            assert_consistent(orch)

        run(scenario())

    def test_reserve_evicts_lower_priority_but_never_pinned(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            await orch.acquire("pinned", "p", workload_id="pinned")
            # headroom 30 GiB: 35 GiB needs `small` (priority -1) evicted, `pinned` stays.
            refused = orch.reserve(35 * GIB, "render", ttl_s=60.0, evict=False)
            with pytest.raises(InsufficientMemory, match="eviction is disabled"):
                await refused
            assert orch.ledger.entry("small").state is S.RUNNING  # nothing was stopped
            res = await orch.reserve(35 * GIB, "render", ttl_s=60.0)
            assert res.evicted == ("small",)
            assert res.plan is not None
            assert orch.ledger.finished_state("small") is S.STOPPED
            assert orch.ledger.entry("pinned").state is S.RUNNING
            assert not host.probe.workload_usage.get("small")  # verified reclaim
            # Even evicting everything evictable cannot make room past the pinned workload.
            with pytest.raises(InsufficientMemory):
                await orch.reserve(16 * GIB, "more", ttl_s=60.0)
            assert_consistent(orch)

        run(scenario())

    @pytest.mark.parametrize("priority", [1, 0])
    def test_a_reservation_counts_as_priority_zero(self, store: StateStore, priority: int) -> None:
        host, orch = _uma_orch(store, policies={"big": WorkloadPolicy(priority=priority)})

        async def scenario() -> None:
            await orch.acquire("big", "a", workload_id="big")
            if priority:
                with pytest.raises(InsufficientMemory, match=r"higher priority.*big"):
                    await asyncio.wait_for(orch.reserve(40 * GIB, "render", ttl_s=60.0), 1.0)
                assert host.fake.stop_requests == []
                assert orch.ledger.entry("big").state is S.RUNNING
                assert orch.ledger.locked_pools() == {}
                assert orch.ledger.reservations() == ()
                assert orch.store.list_reservations() == ()
                assert [lease.owner for lease in orch.store.list_leases()] == ["a"]
            else:
                res = await orch.reserve(40 * GIB, "render", ttl_s=60.0)
                assert res.evicted == ("big",)
            assert_consistent(orch)

        run(scenario())

    def test_callers_that_saw_the_same_room_all_get_it_in_turn(self, store: StateStore) -> None:
        """Eight callers see 60 GiB free and each want 25: with ``wait_s`` none fails."""
        _, orch = _uma_orch(store)
        held: list[int] = []

        async def job(number: int) -> None:
            made = await orch.reserve(25 * GIB, f"job-{number}", ttl_s=60.0, wait_s=20.0)
            held.append(orch.ledger.pool_headroom("unified").reserved)
            await asyncio.sleep(0.02)
            orch.release_reservation(made.reservation.reservation_id, f"job-{number}")

        async def scenario() -> None:
            await orch.sweep()
            await asyncio.wait_for(asyncio.gather(*(job(n) for n in range(8))), 15)
            assert len(held) == 8
            assert max(held) == 50 * GIB
            assert orch.store.list_reservations() == ()
            assert_consistent(orch)

        run(scenario())

    def test_a_refusal_says_what_fits_and_when_to_ask_again(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.reserve(50 * GIB, "first", ttl_s=60.0)
            for wait_s in (None, 0.1):
                with pytest.raises(InsufficientMemory) as refused:
                    await orch.reserve(25 * GIB, "second", ttl_s=60.0, wait_s=wait_s)
                (told,) = refused.value.details()
                assert told["pool"] == "unified"
                assert told["requested_bytes"] == 25 * GIB
                assert told["admissible_bytes"] == 10 * GIB
                assert told["retry_after_s"] == 1.0
                waited = told["waited_s"]
                assert isinstance(waited, float)
                assert (waited >= 0.1) == (wait_s is not None)
            assert orch.status().reserving == frozenset()

        run(scenario())

    def test_who_waits_for_room_measures_nothing_meanwhile(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.reserve(50 * GIB, "first", ttl_s=60.0)
            before = orch.ledger.generation
            waiting = [
                asyncio.ensure_future(orch.reserve(25 * GIB, "next", ttl_s=60.0, wait_s=0.6))
                for _ in range(10)
            ]
            found = await asyncio.gather(*waiting, return_exceptions=True)
            assert all(isinstance(each, InsufficientMemory) for each in found)
            assert orch.ledger.generation - before <= 2 * len(waiting)

        run(scenario())

    def test_a_drain_ends_the_wait_for_room(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.reserve(50 * GIB, "first", ttl_s=60.0)
            waiting = asyncio.ensure_future(
                orch.reserve(25 * GIB, "second", ttl_s=60.0, wait_s=30.0)
            )
            await asyncio.sleep(0.05)
            assert orch.status().reserving == frozenset(), "it holds up nothing meanwhile"
            await asyncio.wait_for(orch.drain_all(), 5)
            with pytest.raises(Draining):
                await waiting
            assert orch.store.list_reservations() == ()

        run(scenario())

    def test_shutdown_ends_the_wait_for_room(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.reserve(50 * GIB, "first", ttl_s=60.0)
            waiting = asyncio.ensure_future(
                orch.reserve(25 * GIB, "second", ttl_s=60.0, wait_s=30.0)
            )
            await asyncio.sleep(0.05)
            orch.begin_shutdown()
            with pytest.raises(ShuttingDown):
                await asyncio.wait_for(waiting, 5)

        run(scenario())

    def test_workload_waits_while_reservation_switch_holds_pool(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "stubborn"  # needs a kill: the switch is held a while

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            reserving = asyncio.ensure_future(orch.reserve(50 * GIB, "render", ttl_s=60.0))
            while not orch.ledger.locked_pools():
                await asyncio.sleep(0)
            assert orch.status().reserving
            with pytest.raises((InsufficientMemory, AdmissionTimeout)):
                # Locked first, then short once the reservation is active.
                await orch.acquire("big", "b")
            res = await reserving
            assert res.evicted == ("small",)
            assert orch.ledger.locked_pools() == {}
            assert_consistent(orch)

        run(scenario())

    def test_both_reservations_report_time_waiting_for_eviction(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "stubborn"

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            first = asyncio.create_task(orch.reserve(50 * GIB, "first", ttl_s=60))
            while not orch.ledger.locked_pools():
                await asyncio.sleep(0)
            second = await orch.reserve(5 * GIB, "second", ttl_s=60)
            assert second.queue_wait_ns > 0
            assert (await first).queue_wait_ns > 0

        run(scenario())

    def test_cancelled_reservation_gives_up_its_switch(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "unkillable"

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            task = asyncio.ensure_future(orch.reserve(50 * GIB, "render", ttl_s=60.0))
            while not orch.ledger.locked_pools():
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert orch.ledger.locked_pools() == {}
            assert orch.ledger.reservations() == ()
            assert orch.store.list_reservations() == ()
            # The victim keeps its charge until its release is verified (fail closed).
            assert orch.ledger.entry("small").state is S.STOPPING
            await orch.drain()

        run(scenario())

    def test_renew_release_and_owner_checks(self, store: StateStore) -> None:
        clock = ManualClock()
        _, orch = _uma_orch(store, clock)

        async def scenario() -> None:
            r = (await orch.reserve(GIB, "render", ttl_s=10.0)).reservation
            clock.advance(8)
            renewed = orch.renew_reservation(r.reservation_id, "render")
            assert renewed.expires_at_ns > r.expires_at_ns
            with pytest.raises(ReservationOwnerMismatch):
                orch.renew_reservation(r.reservation_id, "intruder")
            with pytest.raises(ReservationOwnerMismatch):
                orch.release_reservation(r.reservation_id, "intruder")
            assert orch.ledger.pool_headroom("unified").reserved == GIB
            orch.release_reservation(r.reservation_id, "render")
            assert orch.ledger.pool_headroom("unified").reserved == 0
            with pytest.raises(UnknownReservation):
                orch.release_reservation(r.reservation_id, "render")
            assert_consistent(orch)

        run(scenario())

    def test_expiry_via_sweep_and_reaper(self, store: StateStore) -> None:
        clock = ManualClock()
        _, orch = _uma_orch(store, clock)
        reaper = Reaper(orch)

        async def scenario() -> None:
            short = (await orch.reserve(GIB, "a", ttl_s=5.0)).reservation
            long = (await orch.reserve(2 * GIB, "b", ttl_s=500.0)).reservation
            clock.advance(6)
            with pytest.raises(ReservationExpired):
                orch.renew_reservation(short.reservation_id, "a")
            await reaper.reap_once()
            assert [r.reservation_id for r in reaper.expired_reservations] == [short.reservation_id]
            assert [r.reservation_id for r in orch.store.list_reservations()] == [
                long.reservation_id
            ]
            assert orch.ledger.pool_headroom("unified").reserved == 2 * GIB
            clock.advance(600)
            await orch.sweep()  # every sweep drops expired reservations too
            assert orch.store.list_reservations() == ()
            assert orch.ledger.pool_headroom("unified").reserved == 0
            assert_consistent(orch)

        run(scenario())

    def test_pool_resolution(self, tmp_path: Path) -> None:
        host = SimHost(SPLIT)
        store = make_store(tmp_path)
        orch = make_orchestrator(host, store, [])

        async def scenario() -> None:
            from ballastd.errors import ReservationInvalid  # noqa: PLC0415

            with pytest.raises(ReservationInvalid, match="name one with `pool`"):
                await orch.reserve(GIB, "a", ttl_s=60.0)
            with pytest.raises(UnknownPool):
                await orch.reserve(GIB, "a", pool_id="nope", ttl_s=60.0)
            r = (await orch.reserve(GIB, "a", pool_id="gpu1-vram", ttl_s=60.0)).reservation
            assert orch.ledger.pool_headroom("gpu1-vram").reserved == GIB
            assert orch.ledger.pool_headroom("gpu0-vram").reserved == 0
            assert r.pool_id == "gpu1-vram"

        try:
            run(scenario())
        finally:
            store.close()

    def test_drain_releases_everything(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            await orch.acquire("pinned", "p", workload_id="pinned")
            await orch.reserve(5 * GIB, "render", ttl_s=60.0)
            report = await orch.drain_all()
            assert report.ok
            assert sorted(lease.workload_id for lease in report.released_leases) == [
                "pinned",
                "small",
            ]
            assert sorted(report.stopped_workloads) == ["pinned", "small"]
            assert len(report.released_reservations) == 1
            assert orch.store.list_leases() == ()
            assert orch.store.list_reservations() == ()
            assert not host.probe.workload_usage  # every scope verified empty
            assert orch.ledger.pool_headroom("unified").headroom == 64 * GIB
            assert not orch.status().draining
            await orch.acquire("small", "a")  # an ordinary drain does not close the daemon
            closing = await orch.drain_all(close=True)
            assert closing.ok
            with pytest.raises(ShuttingDown):
                await orch.acquire("small", "a")
            with pytest.raises(ShuttingDown):
                await orch.reserve(GIB, "x", ttl_s=60.0)
            assert_consistent(orch)

        run(scenario())

    def test_drain_reports_unverified_release(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "unkillable"

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            report = await orch.drain_all()
            assert not report.ok
            (error,) = report.errors
            assert (error.kind, error.code, error.workload_id) == (
                "lease",
                "release_unverified",
                "small",
            )
            assert report.released_leases == ()
            assert orch.ledger.entry("small").state is S.STOPPING  # charge kept

        run(scenario())

    def test_admission_refused_while_draining(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "stubborn"

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            drain = asyncio.ensure_future(orch.drain_all())
            while not orch.status().draining:
                await asyncio.sleep(0)
            with pytest.raises(Draining):
                await orch.reserve(GIB, "x", ttl_s=60.0)
            with pytest.raises(Draining):
                await orch.acquire("pinned", "p")
            assert (await drain).ok

        run(scenario())


class TestRecovery:
    def _recover(self, host: SimHost, store: StateStore, clock: ManualClock) -> Any:
        return recover(
            store=store,
            topology=host.topology,
            driver=host,
            sweeper=make_orchestrator(host, store, SPECS)._sweeper,
            cgroups=host.probe,
            specs=SPECS,
            boot_id=host.boot_id,
            policies=POLICIES,
            clock=clock,
        )

    def test_reservations_survive_restart_and_stale_ones_are_dropped(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        clock = ManualClock()
        store = StateStore.create(path)
        now = clock()
        expires_soon = Reservation.create(
            reservation_id="rsv-soon", pool_id="unified", bytes_=GIB, owner="a",
            boot_id=BOOT, ttl_s=1.0, now_ns=now,
        )  # fmt: skip
        live = expires_soon.model_copy(
            update={"reservation_id": "rsv-live", "ttl_s": 600.0,
                    "expires_at_ns": now + ttl_ns(600.0)}
        )  # fmt: skip
        old_boot = live.model_copy(update={"reservation_id": "rsv-old", "boot_id": OTHER_BOOT})
        for r in (expires_soon, live, old_boot):
            store.insert_reservation(Reservation.model_validate(r.model_dump()))
        store.close()
        clock.advance(2)

        host = SimHost(SIM_UMA)
        with StateStore.open(path) as reopened:
            orch, report = run(self._recover(host, reopened, clock))
            assert report.restored_reservations == ("rsv-live",)
            assert dict(report.dropped_reservations) == {
                "rsv-old": f"made in boot {OTHER_BOOT}",
                "rsv-soon": "expired",
            }
            assert [r.reservation_id for r in reopened.list_reservations()] == ["rsv-live"]
            assert orch.ledger.pool_headroom("unified").reserved == GIB
            assert_consistent(orch)

    def test_reservation_on_removed_pool_is_dropped(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        clock = ManualClock()
        with StateStore.create(path) as store:
            store.insert_reservation(
                Reservation.create(
                    reservation_id="rsv-gone", pool_id="gpu0-vram", bytes_=GIB, owner="a",
                    boot_id=BOOT, ttl_s=600.0, now_ns=clock(),
                )
            )  # fmt: skip
        host = SimHost(SIM_UMA)
        with StateStore.open(path) as reopened:
            _, report = run(self._recover(host, reopened, clock))
            ((rid, why),) = report.dropped_reservations
            assert rid == "rsv-gone"
            assert "no longer fits" in why
            assert reopened.list_reservations() == ()


# -- regression: interrogate findings on 4e9baf7 ---------------------------------------


class TestShutdownWaitsForReservationsAndDrains:
    """``Orchestrator.drain()`` (runtime shutdown) must not return mid-reserve/mid-drain."""

    def test_waits_for_reservation_admission(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "stubborn"  # eviction takes a SIGKILL round

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            reserving = asyncio.ensure_future(orch.reserve(50 * GIB, "r", ttl_s=60.0))
            while not orch.status().reserving:
                await asyncio.sleep(0)
            orch.begin_shutdown()  # as DaemonRuntime.stop() does, before closing the store
            shutdown = asyncio.ensure_future(orch.drain())
            await asyncio.sleep(0)
            assert not shutdown.done()  # the admission is still running
            await shutdown
            # drain() returned only after the admission settled (here: refused by the
            # shutdown once its eviction finished), so the store can be closed safely.
            assert reserving.done()
            assert not orch.status().reserving
            with pytest.raises(ShuttingDown):
                reserving.result()
            assert orch.store.list_reservations() == ()
            assert_consistent(orch)

        run(scenario())

    def test_waits_for_drain_all(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)

        async def scenario() -> None:
            # A drain_all between its steps (no stop or launch task outstanding yet).
            orch._draining += 1
            shutdown = asyncio.ensure_future(orch.drain())
            for _ in range(5):
                await asyncio.sleep(0)
            assert not shutdown.done()
            orch._draining -= 1
            orch._notify()
            await asyncio.wait_for(shutdown, 2.0)

        run(scenario())

    def test_waits_for_drain_all_end_to_end(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "stubborn"

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            draining = asyncio.ensure_future(orch.drain_all())
            while not orch.status().draining:
                await asyncio.sleep(0)
            await orch.drain()
            assert draining.done()  # drain_all finished before shutdown could close the store
            assert draining.result().ok

        run(scenario())

    def test_idle_drain_returns_immediately(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)
        run(asyncio.wait_for(orch.drain(), 1.0))


class TestDrainClose:
    def test_clean_close_refuses_new_work(self, store: StateStore) -> None:
        _, orch = _uma_orch(store)

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            report = await orch.drain_all(close=True)
            assert report.ok
            assert orch.closing
            with pytest.raises(ShuttingDown):
                await orch.reserve(GIB, "x", ttl_s=60.0)

        run(scenario())

    def test_failed_close_does_not_wedge_the_daemon(self, store: StateStore) -> None:
        host, orch = _uma_orch(store)
        host.behaviour["small"] = "unkillable"

        async def scenario() -> None:
            await orch.acquire("small", "a", workload_id="small")
            report = await orch.drain_all(close=True)
            assert not report.ok
            assert not orch.closing  # the aborted teardown leaves it serving
            assert not orch.status().draining
            made = await orch.reserve(GIB, "x", ttl_s=60.0)
            assert made.reservation.bytes == GIB

        run(scenario())


class TestRecoveryClockReset:
    def test_future_timestamped_reservations_are_dropped(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        clock = ManualClock(start_ns=10**12)
        now = clock()
        ahead = now + 30 * 10**9  # e.g. persisted before a reboot that reset the clock
        with StateStore.create(path) as s:
            s.insert_reservation(
                Reservation.create(
                    reservation_id="rsv-future", pool_id="unified", bytes_=GIB, owner="a",
                    boot_id=BOOT, ttl_s=600.0, now_ns=ahead,
                )
            )  # fmt: skip
            s.insert_reservation(
                Reservation.create(
                    reservation_id="rsv-now", pool_id="unified", bytes_=GIB, owner="a",
                    boot_id=BOOT, ttl_s=600.0, now_ns=now,
                )
            )  # fmt: skip
        host = SimHost(SIM_UMA)
        with StateStore.open(path) as reopened:
            orch, report = run(TestRecovery()._recover(host, reopened, clock))
            assert report.restored_reservations == ("rsv-now",)
            assert dict(report.dropped_reservations) == {
                "rsv-future": "timestamped in the future (clock reset)"
            }
            assert [r.reservation_id for r in reopened.list_reservations()] == ["rsv-now"]
            assert orch.ledger.pool_headroom("unified").reserved == GIB


def test_v3_to_v4_keeps_reservations_unattributed(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    for stmt in SCHEMA_SNAPSHOTS[3]:
        conn.execute(stmt)
    old = make_reservation()
    conn.execute(
        "INSERT INTO reservations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            old.reservation_id, old.pool_id, old.bytes, old.owner, old.label, old.boot_id,
            old.ttl_s, old.created_at_ns, old.renewed_at_ns, old.expires_at_ns, old.revision,
        ),
    )  # fmt: skip
    conn.execute("PRAGMA user_version = 3")
    conn.close()
    assert migrate(path).applied == (
        "reservation attribution targets",
        "times of successful starts",
        "use of the KV cache",
        "identity of reservation owners",
        "launch configuration of the KV cache figures",
        "scopes that a process escaped from",
    )
    with StateStore.open(path) as s:
        assert s.list_reservations() == (old,)
        assert s.list_reservations()[0].attribution == "unattributed"


def test_v4_to_v5_adds_an_empty_table_of_start_times(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    for stmt in SCHEMA_SNAPSHOTS[4]:
        conn.execute(stmt)
    conn.execute("INSERT INTO workloads VALUES ('done', 'llama', 'agent', 'stopped', 1, 2)")
    conn.execute("INSERT INTO workload_charges VALUES ('done', 'host', 1024)")
    conn.execute("PRAGMA user_version = 4")
    conn.close()
    assert migrate(path).applied == (
        "times of successful starts",
        "use of the KV cache",
        "identity of reservation owners",
        "launch configuration of the KV cache figures",
        "scopes that a process escaped from",
    )
    with StateStore.open(path) as s:
        assert s.get_workload("done") is not None
        assert s.start_times("llama") == ()
        s.add_start_time("llama", 1)
        assert s.start_times("llama") == (1,)


class TestFrozenMigrations:
    def test_snapshot_9_pins_the_live_schema(self) -> None:
        from ballastd.store import migrations  # noqa: PLC0415

        assert SCHEMA_VERSION == 9, "freeze v10 per the migrations module docstring"
        from ballastd.store.schema import SCHEMA_STATEMENTS  # noqa: PLC0415

        assert migrations._V9_STATEMENTS == SCHEMA_STATEMENTS
        assert SCHEMA_SNAPSHOTS[9] == migrations._V9_STATEMENTS
        assert SCHEMA_SNAPSHOTS[8] == migrations._V8_STATEMENTS
        assert SCHEMA_SNAPSHOTS[7] == migrations._V7_STATEMENTS
        assert SCHEMA_SNAPSHOTS[6] == migrations._V6_STATEMENTS
        assert SCHEMA_SNAPSHOTS[5] == migrations._V5_STATEMENTS
        assert SCHEMA_SNAPSHOTS[4] == migrations._V4_STATEMENTS
        assert SCHEMA_SNAPSHOTS[3] == migrations._V3_STATEMENTS

    def test_v2_to_v3_never_reads_the_live_schema(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ballastd.store import migrations  # noqa: PLC0415

        # A future schema module must not change what the v2 -> v3 step creates.
        monkeypatch.setattr(migrations, "SCHEMA_STATEMENTS", ("CREATE TABLE v5_only (x)",))
        path = _v2_db(tmp_path / DB_FILENAME)
        conn = sqlite3.connect(path)
        try:
            migrations._v2_to_v3(conn)
            names = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
        finally:
            conn.close()
        assert "reservations" in names
        assert "v5_only" not in names
