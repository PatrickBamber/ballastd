"""A store error while a start ends must not leave a STARTING row that nobody looks after.

The fault is a real one: a second connection holds the write lock of the state file. The
store under test does not wait for it, so no test waits out the busy timeout.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from ballastd.errors import StateStoreBusy, StateStoreConflict
from ballastd.lease import Lease, ProcessIdentity
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    AdmissionTimeout,
    Orchestrator,
    OrchestratorConfig,
    ProbeSweepSource,
    Reaper,
    RecoveryBlocked,
    RecoveryOutcome,
    RecoveryReport,
    WorkloadBusy,
    recover,
)
from ballastd.store import DB_FILENAME, StateStore, WorkloadRecord
from ballastd.store.migrations import open_store
from ballastd.workload import LaunchSpec
from tests.test_orchestrator import assert_consistent, run
from tests.test_orchestrator_harness import (
    FAST,
    GIB,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

S = WorkloadState
CHARGE = 8 * GIB
SPECS = [spec("w", {"host": CHARGE}), spec("x", {"host": GIB}), spec("big", {"host": 56 * GIB})]
IMPATIENT = OrchestratorConfig(
    poll_interval_s=0.001,
    admission_timeout_s=0.05,
    kill_timeout_s=0.02,
    default_stop_grace_s=0.02,
    recovery_ready_timeout_s=1.0,
)


class WriteLock:
    """Another program that holds the write lock of the state file."""

    def __init__(self, store: StateStore) -> None:
        self._conn = sqlite3.connect(store.path, isolation_level=None, check_same_thread=False)
        store._live().execute("PRAGMA busy_timeout = 0")

    def take(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def drop(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def close(self) -> None:
        self.drop()
        self._conn.close()


class OwnedHost(SimHost):
    """A simulated host whose driver can reclaim a scope, as every real one can."""

    pinned = False
    """The scope cannot be emptied."""
    reclaims = 0
    on_launch: Callable[[], None] | None = None

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        try:
            return super().launch(workload_id, spec)
        finally:
            if self.on_launch is not None:
                self.on_launch()

    def scope_for(self, workload_id: str) -> str:
        return self.fake.scope_for(workload_id)

    def reclaim_scope(self, workload_id: str) -> bool:
        self.reclaims += 1
        if self.pinned:
            return False
        scope = self.scope_for(workload_id)
        for _, process, _ in self.fake.launched:
            if process.cgroup_path == scope and self.probe.populated.get(scope):
                self.kill(process)
                return False
        return True


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = make_store(tmp_path)
    yield s
    s.close()


@pytest.fixture
def lock(store: StateStore) -> Iterator[WriteLock]:
    held = WriteLock(store)
    yield held
    held.close()


def _state(orch: Orchestrator, wid: str = "w") -> WorkloadState:
    record = orch.store.get_workload(wid)
    assert record is not None
    return record.state


def _lease(orch: Orchestrator) -> Lease:
    lease = orch.store.get_lease_by_workload("w")
    assert lease is not None
    return lease


def _assert_held(orch: Orchestrator) -> None:
    assert _state(orch) is S.STARTING
    assert orch.ledger.entry("w").charges == {"host": CHARGE}
    assert _lease(orch).owner == "me"
    assert_consistent(orch)


def _assert_settled(orch: Orchestrator, state: WorkloadState = S.FAILED) -> None:
    assert _state(orch) is state
    assert orch.ledger.entries() == ()
    assert orch.store.list_leases() == ()
    assert "w" not in orch.status().unverified
    assert_consistent(orch)


async def _fail_start(orch: Orchestrator, host: OwnedHost, lock: WriteLock, how: str) -> None:
    """A launch that ends while the store is locked: ``rejected``, or started and not recorded."""
    if how == "rejected":
        host.behaviour["w"] = "fail"
    host.on_launch = lock.take
    with pytest.raises(StateStoreBusy):
        await orch.acquire("w", "me", workload_id="w", ttl_s=60.0)
    host.on_launch = None
    lock.drop()
    _assert_held(orch)
    assert _lease(orch).process is None


async def _restart(host: OwnedHost, path: Path) -> tuple[Orchestrator, RecoveryReport]:
    store, migration = open_store(path)
    try:
        return await recover(
            store=store,
            topology=host.topology,
            driver=host,
            sweeper=ProbeSweepSource(host.topology, host.probe, host.probe, host.probe),
            cgroups=host.probe,
            specs=SPECS,
            boot_id=host.boot_id,
            config=FAST,
            clock=ManualClock(10**12),
            migration=migration,
        )
    except BaseException:
        store.close()
        raise


async def _release(orch: Orchestrator) -> None:
    with suppress(WorkloadBusy):
        await orch.release(_lease(orch).lease_id, "me")


async def _drain(orch: Orchestrator) -> None:
    await orch.drain_all()


async def _operator_stop(orch: Orchestrator) -> None:
    task = orch.begin_reap("w", S.STOPPED)
    assert task is not None
    await task


async def _reap(orch: Orchestrator) -> None:
    results = await Reaper(orch).reap_once()
    assert [(r.decision.workload_id, r.decision.reason.value) for r in results] == [
        ("w", "start_failed")
    ]


ENDINGS = pytest.mark.parametrize("end", [_release, _drain, _operator_stop, _reap])
FAULTS = pytest.mark.parametrize("how", ["rejected", "unrecorded"])


@FAULTS
@ENDINGS
def test_a_start_without_a_process_ends_once_its_scope_is_empty(
    store: StateStore,
    lock: WriteLock,
    how: str,
    end: Callable[[Orchestrator], Awaitable[None]],
) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS, config=IMPATIENT)

    async def scenario() -> None:
        await _fail_start(orch, host, lock, how)
        host.pinned = True
        await end(orch)
        assert host.reclaims
        _assert_held(orch)
        assert "not verified" in orch.status().unverified["w"]
        host.pinned = False
        await end(orch)
        _assert_settled(orch)
        assert not any(host.is_alive(process) for _, process, _ in host.fake.launched)
        await orch.acquire("x", "other", workload_id="x")
        assert _state(orch, "x") is S.RUNNING

    run(scenario())


@FAULTS
@pytest.mark.parametrize("end", [_release, _drain])
@pytest.mark.parametrize("pinned", [False, True])
def test_the_daemon_starts_again_after_a_release_or_drain(
    *,
    tmp_path: Path,
    store: StateStore,
    lock: WriteLock,
    how: str,
    end: Callable[[Orchestrator], Awaitable[None]],
    pinned: bool,
) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS, config=IMPATIENT)

    async def scenario() -> None:
        await _fail_start(orch, host, lock, how)
        host.pinned = pinned
        await end(orch)
        store.close()
        host.pinned = False
        again, report = await _restart(host, tmp_path / DB_FILENAME)
        try:
            outcomes = [(a.previous, a.outcome) for a in report.actions]
            expected = [(S.STARTING, RecoveryOutcome.LAUNCH_UNCONFIRMED)]
            assert outcomes == (expected if pinned else [])
            _assert_settled(again)
        finally:
            again.store.close()

    run(scenario())


def test_the_charge_of_an_unproven_scope_keeps_others_out(
    store: StateStore, lock: WriteLock
) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS, config=IMPATIENT)

    async def scenario() -> None:
        await _fail_start(orch, host, lock, "unrecorded")
        host.pinned = True
        await _release(orch)
        with pytest.raises(AdmissionTimeout):
            await orch.acquire("big", "other", workload_id="big-1")
        host.pinned = False
        await _reap(orch)
        await orch.acquire("big", "other", workload_id="big-2")
        assert _state(orch, "big-2") is S.RUNNING

    run(scenario())


def test_releases_at_the_same_time_settle_the_start_once(
    store: StateStore, lock: WriteLock
) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS)

    async def scenario() -> None:
        await _fail_start(orch, host, lock, "unrecorded")
        lease_id = _lease(orch).lease_id
        records = await asyncio.gather(*(orch.release(lease_id, "me") for _ in range(3)))
        assert {r.state for r in records} == {S.FAILED}
        _assert_settled(orch)

    run(scenario())


def test_a_release_that_could_not_release_says_so_and_only_the_other_is_audited(
    store: StateStore, lock: WriteLock, caplog: pytest.LogCaptureFixture
) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS, config=IMPATIENT)

    async def scenario() -> None:
        await _fail_start(orch, host, lock, "unrecorded")
        lease_id = _lease(orch).lease_id
        host.pinned = True
        with pytest.raises(WorkloadBusy, match="still holds its charge"):
            await orch.release(lease_id, "me")
        _assert_held(orch)
        assert "event=lease.release" not in caplog.text
        host.pinned = False
        assert (await orch.release(lease_id, "me")).state is S.FAILED
        assert caplog.text.count("event=lease.release") == 1

    with caplog.at_level("INFO", logger="ballastd.audit"):
        run(scenario())


def test_a_store_that_is_still_locked_keeps_the_charge(store: StateStore, lock: WriteLock) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS)

    async def scenario() -> None:
        await _fail_start(orch, host, lock, "rejected")
        lock.take()
        await _reap(orch)
        lock.drop()
        _assert_held(orch)
        await _reap(orch)
        _assert_settled(orch)

    run(scenario())


def test_a_launch_under_way_is_never_abandoned(store: StateStore) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS)
    seen: list[str] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()

        async def look() -> None:
            assert _state(orch) is S.STARTING
            assert await Reaper(orch).scan() == ()
            assert orch.begin_reap("w", S.STOPPED) is None
            seen.append("w")

        host.on_launch = lambda: asyncio.run_coroutine_threadsafe(look(), loop).result(5)
        await orch.acquire("w", "me", workload_id="w")
        assert seen == ["w"]
        assert host.reclaims == 0
        assert _state(orch) is S.RUNNING

    run(scenario())


def _damage(path: Path) -> None:
    """The file that a release after a store error left behind up to 0.6.4."""
    with StateStore.create(path) as store:
        store.insert_workload(
            WorkloadRecord(
                workload_id="w",
                spec_name="w",
                owner="me",
                state=S.PENDING,
                charges={"host": CHARGE},
                created_at_ns=1,
                updated_at_ns=1,
            )
        )
        lease = Lease(
            lease_id="lease-w", workload_id="w", owner="me", created_at_ns=1, armed_at_ns=1
        )
        store.reserve_workload("w", lease, now_ns=2)
        store.transition_workload("w", S.STARTING, now_ns=3)
        with pytest.raises(StateStoreConflict, match="without a bound lease"):
            store.transition_workload("w", S.STOPPING, now_ns=4)
        with pytest.raises(StateStoreConflict, match="without a bound lease"):
            store.request_release("lease-w", owner="me", workload_id="w", now_ns=4)
        found = store.get_workload("w")
        assert found is not None
        assert found.state is S.STARTING
    conn = sqlite3.connect(path)
    conn.execute("UPDATE workloads SET state = 'stopping' WHERE workload_id = 'w'")
    conn.commit()
    conn.close()


def test_restart_repairs_a_stopping_row_without_a_process(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    _damage(path)
    host = OwnedHost(UMA)
    host.launch("w", SPECS[0].launch)

    async def scenario() -> None:
        host.pinned = True
        with pytest.raises(RecoveryBlocked, match="could not be verified empty"):
            await _restart(host, path)
        with StateStore.open(path) as kept:
            record = kept.get_workload("w")
            assert record is not None
            assert record.state is S.STOPPING
            assert record.charges == {"host": CHARGE}
            assert len(kept.list_leases()) == 1
        host.pinned = False
        orch, report = await _restart(host, path)
        try:
            assert [(a.previous, a.outcome, a.state) for a in report.actions] == [
                (S.STOPPING, RecoveryOutcome.LAUNCH_UNCONFIRMED, S.FAILED)
            ]
            assert not host.is_alive(host.process_of("w"))
            _assert_settled(orch)
        finally:
            orch.store.close()

    run(scenario())


async def _fail_ready(orch: Orchestrator, lock: WriteLock, ttl_s: float | None) -> None:
    with pytest.raises(StateStoreBusy):
        await orch.acquire("w", "me", workload_id="w", ttl_s=ttl_s)
    lock.drop()
    _assert_held(orch)
    assert _lease(orch).process is not None


@pytest.mark.parametrize("passes", [True, False])
@pytest.mark.parametrize("ttl_s", [60.0, None])
def test_the_reaper_ends_a_start_whose_result_could_not_be_written(
    *,
    store: StateStore,
    lock: WriteLock,
    passes: bool,
    ttl_s: float | None,
) -> None:
    """``passes``: readiness passed, or the process ended before it did."""
    host = OwnedHost(UMA)
    clock = ManualClock()

    def ready(wid: str, process: ProcessIdentity) -> bool:
        if wid != "w":
            return True
        lock.take()
        if not passes:
            host.crash_process(process)
        return passes

    orch = make_orchestrator(host, store, SPECS, clock=clock, readiness=ready, config=IMPATIENT)

    async def scenario() -> None:
        await _fail_ready(orch, lock, ttl_s)
        with pytest.raises(AdmissionTimeout, match="already starting"):
            await orch.acquire("x", "other", workload_id="x-1")
        clock.advance(3600)
        await _reap(orch)
        _assert_settled(orch)
        assert orch.endings["w"].outcome == "failed"
        assert not host.is_alive(host.process_of("w"))
        await orch.acquire("x", "other", workload_id="x-2")
        assert _state(orch, "x-2") is S.RUNNING

    run(scenario())


def test_an_operator_stop_ends_a_start_whose_result_could_not_be_written(
    store: StateStore, lock: WriteLock
) -> None:
    host = OwnedHost(UMA)

    def ready(wid: str, _: ProcessIdentity) -> bool:
        if wid == "w":
            lock.take()
        return True

    orch = make_orchestrator(host, store, SPECS, readiness=ready)

    async def scenario() -> None:
        await _fail_ready(orch, lock, None)
        await _operator_stop(orch)
        _assert_settled(orch, S.STOPPED)
        await orch.acquire("x", "other", workload_id="x")
        assert _state(orch, "x") is S.RUNNING

    run(scenario())


@pytest.mark.parametrize("ends", ["ready", "released", "shutdown"])
def test_a_resumed_start_tries_again_and_is_not_reaped(
    store: StateStore, lock: WriteLock, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """Nobody was told that it failed: its owner still relies on the lease."""
    monkeypatch.setattr("ballastd.orchestrator.engine.RESUME_RETRY_S", 0.05, raising=False)
    host = OwnedHost(UMA)
    failures = 0

    def ready(_wid: str, _process: ProcessIdentity) -> bool:
        nonlocal failures
        if failures < 2:
            failures += 1
            lock.take()
        return True

    orch = make_orchestrator(host, store, SPECS, readiness=ready)

    async def scenario() -> None:
        await _fail_ready(orch, lock, None)
        assert orch.resume_start("w")
        while failures < 2:
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.02)
        assert await Reaper(orch).reap_once() == ()
        _assert_held(orch)
        lock.drop()
        if ends == "released":
            await orch.release(_lease(orch).lease_id, "me")
        elif ends == "shutdown":
            orch.begin_shutdown()
        await orch.drain()
        expected = {"ready": S.RUNNING, "released": S.STOPPED, "shutdown": S.STARTING}
        assert _state(orch) is expected[ends]
        assert host.is_alive(host.process_of("w")) is (ends != "released")
        assert_consistent(orch)

    run(scenario())


def test_a_start_that_a_shutdown_interrupted_is_left_for_the_next_one(store: StateStore) -> None:
    host = OwnedHost(UMA)
    orch = make_orchestrator(host, store, SPECS, readiness=lambda *_: False)

    async def scenario() -> None:
        start = asyncio.create_task(orch.acquire("w", "me", workload_id="w"))
        while orch.readiness_detail("w") is None:
            await asyncio.sleep(0.001)
        orch.begin_shutdown()
        with pytest.raises(Exception, match="shutting down"):
            await start
        assert await Reaper(orch).reap_once() == ()
        assert orch.begin_reap("w", S.STOPPED) is None
        _assert_held(orch)
        assert host.is_alive(host.process_of("w"))

    run(scenario())
