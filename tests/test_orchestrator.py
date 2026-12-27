"""Async orchestrator engine: admission, eviction, startup gate, rollback, release."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Any, TypeVar

import pytest

from ballastd.errors import DriverError, LeaseExpired, LeaseOwnerMismatch, ProbeError, UnknownLease
from ballastd.lease import ProcessIdentity
from ballastd.lifecycle import CHARGED_STATES, WorkloadState
from ballastd.orchestrator import (
    EvictionNotApproved,
    InsufficientMemory,
    Orchestrator,
    OrchestratorConfig,
    StartFailed,
    ThrashDetected,
    ThrashGuard,
    UnknownSpec,
    WorkloadBusy,
    WorkloadPolicy,
)
from ballastd.probes.protocol import MemoryPressure, PressureStall
from ballastd.store import StateStore
from ballastd.workload import LaunchSpec
from tests.test_orchestrator_harness import (
    GIB,
    SPLIT,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

S = WorkloadState
T = TypeVar("T")


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def assert_consistent(orch: Orchestrator) -> None:
    """LeaseRecovery/VerifiedTimers: durable leases == charged ledger entries."""
    store = orch.store
    store.validate()
    charged = {e.workload_id for e in orch.ledger.entries() if e.state in CHARGED_STATES}
    leased = {lease.workload_id for lease in store.list_leases()}
    assert charged == leased
    for entry in orch.ledger.entries():
        record = store.get_workload(entry.workload_id)
        assert record is not None
        assert record.state is entry.state
    assert not orch.critical_held


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = make_store(tmp_path)
    yield s
    s.close()


# -- basic acquire / release ---------------------------------------------------------------


def test_acquire_runs_and_charges(store: StateStore) -> None:
    host = SimHost(UMA)
    host.usage["llm"] = {"host": 2 * GIB, "gpu0": 10 * GIB}
    orch = make_orchestrator(host, store, [spec("llm", {"host": 4 * GIB, "gpu0": 16 * GIB})])

    async def scenario() -> None:
        result = await orch.acquire("llm", "agent-a", workload_id="llm", idle_ttl_s=60.0)
        assert result.evicted == ()
        assert result.lease.armed
        assert result.lease.process is not None
        assert result.lease.idle_ttl_s == 60.0
        await orch.sweep()
        unified = orch.status().headroom["unified"]
        # available 52 GiB, debt (4-2)+(16-10) = 8 GiB
        assert unified.observed_available == 52 * GIB
        assert unified.debt == 8 * GIB
        assert_consistent(orch)
        rec = await orch.release(result.lease.lease_id, "agent-a")
        assert rec.state is S.STOPPED
        assert orch.ledger.entries() == ()
        assert_consistent(orch)

    run(scenario())


def test_unknown_spec_and_owner_checks(store: StateStore) -> None:
    host = SimHost(UMA)
    orch = make_orchestrator(host, store, [spec("a", {"host": GIB})])

    async def scenario() -> None:
        with pytest.raises(UnknownSpec):
            await orch.acquire("nope", "agent")
        res = await orch.acquire("a", "agent", workload_id="a")
        with pytest.raises(LeaseOwnerMismatch):
            await orch.release(res.lease.lease_id, "intruder")
        with pytest.raises(UnknownLease):
            await orch.release("no-such-lease", "agent")
        with pytest.raises(LeaseOwnerMismatch):
            orch.renew(res.lease.lease_id, "intruder")
        renewed = orch.renew(res.lease.lease_id, "agent")
        assert renewed.last_renewed_at_ns is not None
        await orch.release(res.lease.lease_id, "agent")

    run(scenario())


# -- eviction ---------------------------------------------------------------------------------


def _uma_with_residents(store: StateStore, policies: dict[str, WorkloadPolicy]) -> Orchestrator:
    host = SimHost(UMA)
    for wid in ("low", "high", "big"):
        host.usage[wid] = {"host": 20 * GIB} if wid != "big" else {"host": 30 * GIB}
    specs = [
        spec("low", {"host": 20 * GIB}),
        spec("high", {"host": 20 * GIB}),
        spec("big", {"host": 30 * GIB}),
    ]
    return make_orchestrator(host, store, specs, policies=policies, clock=ManualClock())


def test_eviction_prefers_low_priority_and_arms_lease_after_release(store: StateStore) -> None:
    orch = _uma_with_residents(
        store, {"low": WorkloadPolicy(priority=0), "high": WorkloadPolicy(priority=10)}
    )

    async def scenario() -> None:
        await orch.acquire("high", "a", workload_id="high")
        await orch.acquire("low", "a", workload_id="low")
        plan = orch.plan("big")
        assert plan.feasible
        assert plan.victims == ("low",)
        before = (orch.ledger.entries(), store.list_workloads(), store.list_leases())
        assert (orch.ledger.entries(), store.list_workloads(), store.list_leases()) == before

        result = await orch.acquire("big", "b", workload_id="big")
        assert result.evicted == ("low",)
        low = store.get_workload("low")
        assert low is not None
        assert low.state is S.STOPPED
        high = store.get_workload("high")
        assert high is not None
        assert high.state is S.RUNNING
        # StartTimer strictly after EvictionDone: armed after the victim's verified release.
        assert result.lease.armed_at_ns is not None
        assert result.lease.armed_at_ns > low.updated_at_ns
        assert_consistent(orch)

    run(scenario())


def test_pinned_victims_are_never_evicted(store: StateStore) -> None:
    orch = _uma_with_residents(
        store, {"low": WorkloadPolicy(evictable=False), "high": WorkloadPolicy(evictable=False)}
    )

    async def scenario() -> None:
        await orch.acquire("high", "a", workload_id="high")
        await orch.acquire("low", "a", workload_id="low")
        with pytest.raises(InsufficientMemory) as info:
            await orch.acquire("big", "b", workload_id="big")
        assert not info.value.plan.feasible
        for wid in ("high", "low"):
            rec = store.get_workload(wid)
            assert rec is not None
            assert rec.state is S.RUNNING
        big = store.get_workload("big")
        assert big is not None
        assert big.state is S.FAILED
        assert store.get_lease_by_workload("big") is None
        assert_consistent(orch)

    run(scenario())


def test_orphan_children_delay_credit_until_drained(store: StateStore) -> None:
    orch = _uma_with_residents(store, {})
    host = orch.driver
    assert isinstance(host, SimHost)
    host.behaviour["low"] = "orphan"

    async def scenario() -> None:
        await orch.acquire("low", "a", workload_id="low")
        await orch.acquire("high", "a", workload_id="high")
        result = await orch.acquire("big", "b", workload_id="big")
        assert result.evicted == ("low",)
        proc = host.process_of("low")
        # SIGTERM left a child behind; only SIGKILL drained the cgroup.
        assert proc in host.fake.stop_requests
        assert host.is_drained(proc)
        assert_consistent(orch)

    run(scenario())


def test_unapproved_victims_are_refused_before_anything_stops(store: StateStore) -> None:
    orch = _uma_with_residents(store, {"high": WorkloadPolicy(priority=10)})
    host = orch.driver
    assert isinstance(host, SimHost)

    async def scenario() -> None:
        await orch.acquire("low", "a", workload_id="low")
        await orch.acquire("high", "a", workload_id="high")
        for approved in ((), ("high",)):
            with pytest.raises(EvictionNotApproved) as refusal:
                await orch.acquire("big", "b", approved_victims=approved)
            assert refusal.value.unapproved == ("low",)
        assert host.fake.stop_requests == []
        assert orch.ledger.entry("low").state is S.RUNNING
        assert orch.ledger.entry("high").state is S.RUNNING
        assert orch.ledger.locked_pools() == {}
        assert [lease.owner for lease in store.list_leases()] == ["a", "a"]
        assert_consistent(orch)
        result = await orch.acquire("big", "b", approved_victims=("low", "gone"))
        assert result.evicted == ("low",)
        assert_consistent(orch)

    run(scenario())


def test_unverifiable_victim_rolls_back_request_and_keeps_charge(store: StateStore) -> None:
    orch = _uma_with_residents(store, {"high": WorkloadPolicy(evictable=False)})
    host = orch.driver
    assert isinstance(host, SimHost)
    host.behaviour["low"] = "unkillable"

    async def scenario() -> None:
        await orch.acquire("low", "a", workload_id="low")
        await orch.acquire("high", "a", workload_id="high")
        with pytest.raises(Exception, match="could not be verified"):
            await orch.acquire("big", "b", workload_id="big")
        big = store.get_workload("big")
        assert big is not None
        assert big.state is S.FAILED
        low = orch.ledger.entry("low")
        assert low.state is S.STOPPING  # still charged: release never verified
        assert "low" in orch.status().unverified
        assert orch.ledger.locked_pools() == {}
        assert_consistent(orch)

    run(scenario())


PATIENT = OrchestratorConfig(poll_interval_s=0.001, admission_timeout_s=60.0, kill_timeout_s=0.05)


def _residents(
    store: StateStore, sizes: dict[str, int], priorities: dict[str, int], **pinned: bool
) -> tuple[Orchestrator, SimHost]:
    host = SimHost(UMA)
    for name, gib in sizes.items():
        host.usage[name] = {"host": gib * GIB}
    specs = [spec(name, {"host": gib * GIB}) for name, gib in sizes.items()]
    policies = {
        name: WorkloadPolicy(priority=priorities.get(name, 0), evictable=not pinned.get(name))
        for name in sizes
    }
    orch = make_orchestrator(
        host, store, specs, policies=policies, clock=ManualClock(), config=PATIENT
    )
    return orch, host


def test_a_lower_priority_cannot_evict_a_higher_one(store: StateStore) -> None:
    orch, host = _residents(store, {"important": 40, "batch": 40}, {"important": 10})

    async def scenario() -> None:
        held = await orch.acquire("important", "a", workload_id="important")
        plan = orch.plan("batch")
        assert not plan.feasible
        assert plan.victims == ()
        assert plan.outranked == ("important",)
        assert "higher priority" in plan.describe()
        assert "important" in plan.describe()
        with pytest.raises(InsufficientMemory, match=r"higher priority.*important") as refused:
            await asyncio.wait_for(orch.acquire("batch", "b", workload_id="batch"), 2.0)
        assert refused.value.plan.outranked == ("important",)
        assert host.fake.stop_requests == []
        assert orch.ledger.entry("important").state is S.RUNNING
        assert orch.ledger.locked_pools() == {}
        assert [e.workload_id for e in orch.ledger.entries()] == ["important"]
        assert store.get_lease_by_workload("batch") is None
        assert [lease.lease_id for lease in store.list_leases()] == [held.lease.lease_id]
        assert_consistent(orch)

    run(scenario())


def test_approving_a_higher_priority_victim_does_not_evict_it(store: StateStore) -> None:
    sizes = {"important": 30, "idle": 20, "batch": 40}
    orch, host = _residents(store, sizes, {"important": 10})

    async def scenario() -> None:
        await orch.acquire("important", "a", workload_id="important")
        await orch.acquire("idle", "a", workload_id="idle")
        with pytest.raises(InsufficientMemory, match="higher priority"):
            await asyncio.wait_for(
                orch.acquire("batch", "b", approved_victims=("idle", "important")), 2.0
            )
        assert host.fake.stop_requests == []
        assert orch.ledger.entry("important").state is S.RUNNING
        assert orch.ledger.entry("idle").state is S.RUNNING
        assert orch.ledger.locked_pools() == {}
        assert_consistent(orch)

    run(scenario())


@pytest.mark.parametrize("priority", [0, 10])
def test_equal_priority_evicts_the_longest_idle(store: StateStore, priority: int) -> None:
    sizes = {"first": 20, "second": 20, "next": 30}
    orch, _ = _residents(store, sizes, dict.fromkeys(sizes, priority))

    async def scenario() -> None:
        first = await orch.acquire("first", "a", workload_id="first")
        await orch.acquire("second", "a", workload_id="second")
        orch.renew(first.lease.lease_id, "a")
        assert orch.plan("next").victims == ("second",)
        result = await orch.acquire("next", "b", workload_id="next")
        assert result.evicted == ("second",)
        assert orch.ledger.entry("first").state is S.RUNNING
        assert_consistent(orch)

    run(scenario())


@pytest.mark.parametrize("priority", [0, 10])
def test_two_models_of_equal_priority_swap_back_and_forth(store: StateStore, priority: int) -> None:
    host = SimHost(UMA)
    specs = [spec(name, {"host": 40 * GIB}) for name in ("a", "b")]
    policies = {name: WorkloadPolicy(priority=priority) for name in ("a", "b")}
    clock = ManualClock()
    orch = make_orchestrator(host, store, specs, policies=policies, clock=clock)

    async def scenario() -> None:
        running = (await orch.acquire("a", "x")).workload_id
        for name in ("b", "a", "b", "a"):
            result = await orch.acquire(name, "x")
            assert result.evicted == (running,)
            running = result.workload_id
            clock.advance(3600)
        assert_consistent(orch)

    run(scenario())


@pytest.mark.parametrize("pinned", [False, True])
def test_a_higher_priority_takes_a_lower_one_unless_pinned(store: StateStore, pinned: bool) -> None:
    orch, host = _residents(store, {"batch": 40, "urgent": 40}, {"urgent": 10}, batch=pinned)

    async def scenario() -> None:
        await orch.acquire("batch", "a", workload_id="batch")
        if pinned:
            with pytest.raises(InsufficientMemory) as refused:
                await asyncio.wait_for(orch.acquire("urgent", "b", workload_id="urgent"), 2.0)
            assert refused.value.plan.outranked == ()
            assert host.fake.stop_requests == []
            assert orch.ledger.entry("batch").state is S.RUNNING
        else:
            result = await orch.acquire("urgent", "b", workload_id="urgent")
            assert result.evicted == ("batch",)
            with pytest.raises(InsufficientMemory) as again:
                await asyncio.wait_for(orch.acquire("batch", "a", workload_id="batch-2"), 2.0)
            assert again.value.plan.outranked == ("urgent",)
            assert orch.ledger.entry("urgent").state is S.RUNNING
        assert orch.ledger.locked_pools() == {}
        assert_consistent(orch)

    run(scenario())


# -- thrash guard ---------------------------------------------------------------------------


def test_thrash_guard_blocks_admission_but_not_release(store: StateStore) -> None:
    host = SimHost(UMA)
    guard = ThrashGuard(host.probe, host.probe)
    orch = make_orchestrator(host, store, [spec("a", {"host": GIB})], guard=guard)

    async def scenario() -> None:
        res = await orch.acquire("a", "agent", workload_id="a")
        hot = PressureStall(avg10=80.0, avg60=50.0, avg300=10.0, total_us=1)
        host.probe.pressure = MemoryPressure(some=hot, full=hot)
        with pytest.raises(ThrashDetected) as info:
            await orch.acquire("a", "agent", workload_id="a2")
        assert info.value.code == "memory_thrashing"
        assert "psi.some.avg10" in info.value.verdict.reason
        assert store.get_workload("a2") is None
        orch.status()
        rec = await orch.release(res.lease.lease_id, "agent")
        assert rec.state is S.STOPPED

    run(scenario())


# -- startup gate & concurrency -------------------------------------------------------------


def test_one_cold_start_per_pool_and_parallel_gpus(store: StateStore) -> None:
    host = SimHost(SPLIT)
    gates = {w: threading.Event() for w in ("g0a", "g0b", "g1")}
    seen_ready_calls: list[str] = []

    def readiness(wid: str, _: ProcessIdentity) -> bool:
        seen_ready_calls.append(wid)
        return gates[wid].wait(0.001) or gates[wid].is_set()

    specs = [spec(w, {"gpu0" if w.startswith("g0") else "gpu1": 4 * GIB}) for w in gates]
    specs = [s.model_copy(update={"startup_timeout_s": 5.0}) for s in specs]
    orch = make_orchestrator(host, store, specs, readiness=readiness)

    async def scenario() -> None:
        tasks = [asyncio.create_task(orch.acquire(w, "a", workload_id=w)) for w in gates]
        for _ in range(2000):
            await asyncio.sleep(0.001)
            st = orch.status()
            if st.starting["gpu0-vram"] and st.starting["gpu1-vram"]:
                break
        st = orch.status()
        assert len(st.starting["gpu0-vram"]) == 1  # OneStartup on gpu0
        assert st.starting["gpu1-vram"] == ("g1",)  # gpu1 starts concurrently
        first = st.starting["gpu0-vram"][0]
        second = "g0b" if first == "g0a" else "g0a"
        assert orch.ledger.entry(second).state is S.RESERVED
        assert not orch.critical_held  # nothing held across the readiness wait
        gates["g1"].set()
        gates[first].set()
        gates[second].set()
        results = await asyncio.gather(*tasks)
        assert {r.workload_id for r in results} == set(gates)
        assert_consistent(orch)

    run(scenario())


def test_status_and_other_pools_progress_while_launch_blocks(store: StateStore) -> None:
    host = SimHost(SPLIT)
    host.launch_gate["slow"] = threading.Event()
    specs = [spec("slow", {"gpu0": GIB}), spec("fast", {"gpu1": GIB})]
    orch = make_orchestrator(host, store, specs)

    async def scenario() -> None:
        slow = asyncio.create_task(orch.acquire("slow", "a", workload_id="slow"))
        for _ in range(2000):
            await asyncio.sleep(0.001)
            if orch.status().starting["gpu0-vram"]:
                break
        assert orch.status().starting["gpu0-vram"] == ("slow",)
        fast = await asyncio.wait_for(orch.acquire("fast", "a", workload_id="fast"), 2)
        assert fast.workload_id == "fast"
        assert not slow.done()
        host.launch_gate["slow"].set()
        await slow
        assert_consistent(orch)

    run(scenario())


# -- rollback ------------------------------------------------------------------------------


def test_readiness_failure_rolls_back_and_frees_gate(store: StateStore) -> None:
    host = SimHost(UMA)
    ready = {"bad": False, "good": True}
    orch = make_orchestrator(
        host,
        store,
        [spec("bad", {"host": 8 * GIB}), spec("good", {"host": 8 * GIB})],
        readiness=lambda wid, _: ready[wid],
    )

    async def scenario() -> None:
        with pytest.raises(StartFailed, match="not ready"):
            await orch.acquire("bad", "a", workload_id="bad")
        bad = store.get_workload("bad")
        assert bad is not None
        assert bad.state is S.FAILED
        assert store.get_lease_by_workload("bad") is None
        assert orch.status().starting["unified"] == ()
        assert host.is_drained(host.process_of("bad"))
        await orch.acquire("good", "a", workload_id="good")
        assert_consistent(orch)

    run(scenario())


def test_readiness_exception_and_early_exit(store: StateStore) -> None:
    host = SimHost(UMA)

    def boom(wid: str, proc: ProcessIdentity) -> bool:
        if wid == "dies":
            host.crash_process(proc)
            return False
        raise RuntimeError("probe crashed")

    specs = [
        spec("raises", {"host": GIB}, startup_timeout_s=3.0),
        spec("dies", {"host": GIB}, startup_timeout_s=10.0),
    ]
    orch = make_orchestrator(host, store, specs, readiness=boom)

    async def scenario() -> None:
        with pytest.raises(StartFailed, match="RuntimeError"):
            await orch.acquire("raises", "a", workload_id="raises")
        with pytest.raises(StartFailed, match="exited"):
            await orch.acquire("dies", "a", workload_id="dies")
        assert orch.ledger.entries() == ()
        assert_consistent(orch)

    run(scenario())


def test_launch_failure_releases_reservation(store: StateStore) -> None:
    host = SimHost(UMA)
    host.behaviour["w"] = "fail"
    orch = make_orchestrator(host, store, [spec("w", {"host": 30 * GIB})])

    async def scenario() -> None:
        with pytest.raises(StartFailed, match="launch failed"):
            await orch.acquire("w", "a", workload_id="w")
        assert orch.ledger.entries() == ()
        assert store.list_leases() == ()
        await orch.sweep()
        assert orch.status().headroom["unified"].headroom == 64 * GIB
        assert_consistent(orch)

    run(scenario())


def test_cancelled_request_does_not_leak(store: StateStore) -> None:
    host = SimHost(UMA)
    host.launch_gate["w"] = threading.Event()
    orch = make_orchestrator(host, store, [spec("w", {"host": 8 * GIB})])

    async def scenario() -> None:
        task = asyncio.create_task(orch.acquire("w", "a", workload_id="w"))
        for _ in range(2000):
            await asyncio.sleep(0.001)
            if orch.status().starting["unified"]:
                break
        reserved = store.get_lease_by_workload("w")
        assert reserved is not None
        with pytest.raises(WorkloadBusy):
            await orch.release(reserved.lease_id, "a")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        orch.begin_shutdown()
        draining = asyncio.create_task(orch.drain())
        await asyncio.sleep(0)
        assert not draining.done()
        host.launch_gate["w"].set()
        await draining
        assert orch.ledger.entry("w").state is S.RUNNING
        lease = store.get_lease_by_workload("w")
        assert lease is not None
        await orch.release(lease.lease_id, "a")
        assert_consistent(orch)

    run(scenario())


def test_cancel_before_launch_rolls_back(store: StateStore) -> None:
    host = SimHost(UMA)
    blocker = threading.Event()
    host.launch_gate["first"] = blocker
    orch = make_orchestrator(
        host, store, [spec("first", {"host": 4 * GIB}), spec("second", {"host": 4 * GIB})]
    )

    async def scenario() -> None:
        first = asyncio.create_task(orch.acquire("first", "a", workload_id="first"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(orch.acquire("second", "a", workload_id="second"))
        for _ in range(2000):
            await asyncio.sleep(0.001)
            entry = orch.ledger.entries()
            if any(e.workload_id == "second" and e.state is S.RESERVED for e in entry):
                break
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        rec = store.get_workload("second")
        assert rec is not None
        assert rec.state is S.FAILED
        blocker.set()
        await first
        assert_consistent(orch)

    run(scenario())


def test_probe_failure_fails_closed(store: StateStore) -> None:
    host = SimHost(SPLIT)
    orch = make_orchestrator(host, store, [spec("w", {"gpu0": GIB})])
    host.probe.gpus = ()  # the GPU vanished from the probe

    async def scenario() -> None:
        with pytest.raises(ProbeError):
            await orch.acquire("w", "a", workload_id="w")
        rec = store.get_workload("w")
        assert rec is not None
        assert rec.state is S.FAILED
        assert_consistent(orch)

    run(scenario())


def test_insufficient_without_victims(store: StateStore) -> None:
    host = SimHost(UMA)
    host.external["unified"] = 40 * GIB
    host.refresh()
    orch = make_orchestrator(host, store, [spec("w", {"host": 30 * GIB})])

    async def scenario() -> None:
        with pytest.raises(InsufficientMemory, match="need"):
            await orch.acquire("w", "a", workload_id="w")
        assert_consistent(orch)

    run(scenario())


@pytest.mark.parametrize("reason", ["expiry", "pressure"])
def test_waiting_reservation_rechecked(store: StateStore, reason: str) -> None:
    host = SimHost(UMA)
    gate = host.launch_gate["first"] = threading.Event()
    clock = ManualClock()
    orch = make_orchestrator(
        host,
        store,
        [spec("a", {"host": GIB})],
        clock=clock,
        guard=ThrashGuard(host.probe, host.probe),
    )

    async def scenario() -> None:
        first = asyncio.create_task(orch.acquire("a", "agent", workload_id="first"))
        async with asyncio.timeout(3):
            while not orch.status().starting["unified"]:
                await asyncio.sleep(0.001)
            second = asyncio.create_task(
                orch.acquire("a", "agent", workload_id="second", ttl_s=1.0)
            )
            while store.get_lease_by_workload("second") is None:
                await asyncio.sleep(0.001)
            if reason == "expiry":
                clock.advance(2)
            else:
                hot = PressureStall(avg10=90.0, avg60=80.0, avg300=45.0, total_us=1)
                host.probe.pressure = MemoryPressure(some=hot, full=hot)
            gate.set()
            await first
            with pytest.raises(LeaseExpired if reason == "expiry" else ThrashDetected):
                await second
        assert [wid for wid, _, _ in host.fake.launched] == ["first"]
        assert store.get_lease_by_workload("second") is None
        assert_consistent(orch)

    run(scenario())


def test_expired_during_readiness_is_stopped(store: StateStore) -> None:
    host = SimHost(UMA)
    clock = ManualClock()

    def ready(wid: str, process: ProcessIdentity) -> bool:
        clock.advance(2)
        return True

    orch = make_orchestrator(host, store, [spec("a", {"host": GIB})], clock=clock, readiness=ready)
    with pytest.raises(LeaseExpired):
        run(orch.acquire("a", "agent", workload_id="w", ttl_s=1.0))
    assert host.fake.stop_requests
    assert not store.list_leases()


def test_uncertain_launch_keeps_charge(store: StateStore) -> None:
    class Uncertain(SimHost):
        def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
            super().launch(workload_id, spec)
            raise DriverError("identity probe failed")

    host = Uncertain(UMA)
    orch = make_orchestrator(host, store, [spec("a", {"host": GIB})])
    with pytest.raises(StartFailed):
        run(orch.acquire("a", "agent", workload_id="w"))
    assert orch.status().inconsistent
    assert orch.ledger.entry("w").state is S.STARTING
    assert store.get_lease_by_workload("w") is not None


def test_late_readiness_is_rejected(store: StateStore) -> None:
    def slow(wid: str, process: ProcessIdentity) -> bool:
        threading.Event().wait(0.1)
        return True

    late = spec("a", {"host": GIB}, startup_timeout_s=0.05)
    orch = make_orchestrator(SimHost(UMA), store, [late], readiness=slow)
    with pytest.raises(StartFailed, match="not ready within"):
        run(orch.acquire("a", "agent"))
    assert not store.list_leases()


def test_pool_attribution_and_unknown_drainage() -> None:
    from ballastd.orchestrator.engine import attribute_usage  # noqa: PLC0415
    from ballastd.orchestrator.verify import ReleaseCheck  # noqa: PLC0415
    from ballastd.probes.protocol import ScopeState  # noqa: PLC0415

    assert attribute_usage(UMA, {"gpu0": GIB}, {"host": 123}) == ({"gpu0": 123}, 0)
    assert attribute_usage(SPLIT, {"gpu0": GIB}, {"host": 123}) == ({}, 123)
    assert not ReleaseCheck(False, None, ScopeState.RELEASED).verified


def test_gpu_usage_by_device_and_cgroup(monkeypatch: pytest.MonkeyPatch) -> None:
    from ballastd.hostsetup import calibrate  # noqa: PLC0415
    from ballastd.orchestrator import ProbeSweepSource  # noqa: PLC0415
    from ballastd.probes.protocol import GpuProcessMemory, GpuVendor  # noqa: PLC0415

    host = SimHost(SPLIT)
    probe = host.probe
    process = host.launch("w", spec("a", {"gpu0": GIB}).launch)
    probe.pid_groups = {20: process.cgroup_path + "/worker", 21: process.cgroup_path + "-other"}
    probe.gpu_processes = tuple(
        GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=index, pid=pid, used_bytes=amount)
        for index, pid, amount in [(0, 20, 10), (1, 20, 20), (0, 21, 100)]
    )
    source = ProbeSweepSource(
        SPLIT, probe, probe, probe, gpu_processes=probe, cgroup_of=probe.group_of_pid
    )
    assert source.read({"w": process}).usage["w"] == {"gpu0": 10, "gpu1": 20}
    monkeypatch.setattr("ballastd.hostsetup.AllGpus", lambda: probe)
    result = calibrate(SPLIT, samples=1, meminfo=probe, pressure=probe)
    assert len(result.pools) == 3


def test_omitted_usage_cannot_verify_release(
    store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ballastd.orchestrator import ProbeSweepSource, SweepReading  # noqa: PLC0415

    host = SimHost(UMA)
    orch = make_orchestrator(host, store, [spec("a", {"host": GIB})])

    async def scenario() -> None:
        started = await orch.acquire("a", "agent", workload_id="w")
        monkeypatch.setattr(
            ProbeSweepSource, "read", lambda *_: SweepReading({"unified": 64 * GIB})
        )
        await orch.release(started.lease.lease_id, "agent")
        assert orch.ledger.entry("w").state is S.STOPPING
        assert store.get_lease_by_workload("w") is not None
        assert "no usage" in orch.status().unverified["w"]

    run(scenario())
