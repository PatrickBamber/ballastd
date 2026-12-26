"""Crash recovery: replay a real SQLite WAL store and reconcile it against the host.

A "crash" is modelled by abandoning the first orchestrator without any cleanup
(or by taking a consistent backup of the live WAL database mid-operation), then
reopening the file with :func:`open_store` and running :func:`recover` against
the same simulated host, whose processes survived the daemon.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from ballastd.lease import Lease, ProcessIdentity
from ballastd.lifecycle import WorkloadState
from ballastd.metrics import VllmReading
from ballastd.orchestrator import (
    Orchestrator,
    ProbeSweepSource,
    Reaper,
    ReapReason,
    RecoveryBlocked,
    RecoveryOutcome,
    RecoveryReport,
    recover,
)
from ballastd.orchestrator.cachewatch import CacheWatch
from ballastd.store import DB_FILENAME, StateStore, WorkloadRecord
from ballastd.store.migrations import open_store
from ballastd.topology import Topology
from ballastd.workload import WorkloadSpec
from tests.test_orchestrator import assert_consistent, run
from tests.test_orchestrator_harness import (
    FAST,
    GIB,
    OTHER_BOOT,
    SPLIT,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    spec,
)

S = WorkloadState
R = RecoveryOutcome

NAMES = (
    "run-alive",
    "run-dead",
    "run-kids",
    "stopping",
    "start-ready",
    "start-unready",
    "start-unbound",
    "reserved",
    "pending",
    "evicting",
    "oldboot",
    "stuck",
)
SPECS = [spec(n, {"host": 2 * GIB}) for n in NAMES]


async def _recover(
    host: SimHost,
    path: Path,
    *,
    topology: Topology | None = None,
    readiness: Callable[[str, ProcessIdentity], bool] | None = None,
    expected_cgroup: Callable[[str], str] | None = None,
    specs: list[WorkloadSpec] | None = None,
) -> tuple[Orchestrator, RecoveryReport]:
    store, migration = open_store(path)
    topo = topology or host.topology
    try:
        return await recover(
            store=store,
            topology=topo,
            driver=host,
            sweeper=ProbeSweepSource(topo, host.probe, host.probe, host.probe),
            cgroups=host.probe,
            specs=specs or SPECS,
            boot_id=host.boot_id,
            readiness=readiness,
            config=FAST,
            clock=ManualClock(10**12),
            expected_cgroup=expected_cgroup or (lambda wid: f"/ballast.slice/{wid}.scope"),
            migration=migration,
        )
    except BaseException:
        store.close()
        raise


def _record(wid: str, now: int = 1) -> WorkloadRecord:
    return WorkloadRecord(
        workload_id=wid,
        spec_name=wid,
        owner="agent",
        state=S.PENDING,
        charges={"host": 2 * GIB},
        created_at_ns=now,
        updated_at_ns=now,
    )


def _lease(wid: str, now: int = 1) -> Lease:
    return Lease(
        lease_id=f"lease-{wid}", workload_id=wid, owner="agent", created_at_ns=now, armed_at_ns=now
    )


def _starting(store: StateStore, wid: str, process: ProcessIdentity | None) -> None:
    store.insert_workload(_record(wid))
    store.reserve_workload(wid, _lease(wid), now_ns=2)
    store.transition_workload(wid, S.STARTING, now_ns=3)
    if process is not None:
        store.bind_lease(f"lease-{wid}", owner="agent", process=process)


def _crash_image(tmp_path: Path, host: SimHost) -> Path:
    """Build every pre-crash state in a real WAL store, then abandon it."""
    path = tmp_path / DB_FILENAME
    store = StateStore.create(path)
    orch = make_orchestrator(host, store, SPECS)
    host.behaviour["stuck"] = "unkillable"

    async def session() -> None:
        for wid in ("run-alive", "run-dead", "run-kids", "stopping", "oldboot", "stuck"):
            await orch.acquire(wid, "agent", workload_id=wid, lease_id=f"lease-{wid}")

    run(session())
    host.crash_process(host.process_of("run-dead"))
    host.die_leaving_children(host.process_of("run-kids"))
    # Crash mid-stop: STOPPING was persisted, the signal never sent.
    store.request_release("lease-stopping", owner="agent", workload_id="stopping", now_ns=10**9)
    store.request_release("lease-stuck", owner="agent", workload_id="stuck", now_ns=10**9)
    # Crash between launch+bind and readiness.
    for wid in ("start-ready", "start-unready"):
        proc = host.launch(wid, SPECS[0].launch)
        _starting(store, wid, proc)
    # Crash between launch and bind.
    _starting(store, "start-unbound", None)
    store.insert_workload(_record("reserved"))
    store.reserve_workload("reserved", _lease("reserved"), now_ns=2)
    store.insert_workload(_record("pending"))
    store.insert_workload(_record("evicting"))
    store.transition_workload("evicting", S.EVICTING, now_ns=2)
    # A lease bound in a previous boot: rewrite its process identity on disk.
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE leases SET boot_id = ? WHERE workload_id = 'oldboot'", (OTHER_BOOT,))
    conn.commit()
    conn.close()
    return path


def test_full_crash_recovery(tmp_path: Path) -> None:
    host = SimHost(UMA)
    path = _crash_image(tmp_path, host)
    oldboot_proc = host.process_of("oldboot")

    async def scenario() -> None:
        orch, report = await _recover(host, path, readiness=lambda wid, _: wid != "start-unready")
        expected = {
            "run-alive": (R.ADOPTED, S.RUNNING),
            "run-dead": (R.STOPPED, S.FAILED),
            "run-kids": (R.STOPPED, S.FAILED),
            "stopping": (R.STOPPED, S.STOPPED),
            "start-ready": (R.ADOPTED, S.RUNNING),
            "start-unready": (R.STOPPED, S.FAILED),
            "start-unbound": (R.LAUNCH_UNCONFIRMED, S.FAILED),
            "reserved": (R.CANCELLED, S.FAILED),
            "pending": (R.CANCELLED, S.FAILED),
            "evicting": (R.CANCELLED, S.FAILED),
            "oldboot": (R.PREVIOUS_BOOT, S.FAILED),
            "stuck": (R.STOP_UNVERIFIED, S.STOPPING),
        }
        got = {a.workload_id: (a.outcome, a.state) for a in report.actions}
        assert got == expected
        assert report.outcome("stuck") is R.STOP_UNVERIFIED
        with pytest.raises(KeyError):
            report.outcome("nope")
        assert report.migration is not None
        assert not report.migration.migrated
        for wid, (_, state) in expected.items():
            rec = orch.store.get_workload(wid)
            assert rec is not None
            assert rec.state is state, wid
        # Formal LeaseRecovery: the rebuilt live index equals the durable active rows.
        assert {e.workload_id: e.state for e in orch.ledger.entries()} == {
            "run-alive": S.RUNNING,
            "start-ready": S.RUNNING,
            "stuck": S.STOPPING,
        }
        assert_consistent(orch)
        # Orphaned children of run-kids were killed before the memory was credited.
        assert host.is_drained(host.process_of("run-kids"))
        # The previous-boot lease was reaped without touching any process.
        assert oldboot_proc not in host.fake.stop_requests

        # Post-recovery: the daemon serves, and the reaper finishes the stuck stop.
        await orch.acquire("pending", "agent", workload_id="fresh")
        host.release_children(host.process_of("stuck"))
        results = await Reaper(orch).reap_once()
        assert [(r.decision.workload_id, r.decision.reason, r.released) for r in results] == [
            ("stuck", ReapReason.STOP_RETRY, True)
        ]
        assert_consistent(orch)
        orch.store.close()

    run(scenario())

    # Recovery is idempotent: a second restart finds nothing left to reconcile.
    async def again() -> None:
        orch, report = await _recover(host, path)
        assert {a.workload_id for a in report.actions} <= {"run-alive", "start-ready", "fresh"}
        assert all(a.outcome is R.ADOPTED for a in report.actions)
        assert_consistent(orch)
        orch.store.close()

    run(again())


def test_crash_mid_eviction_snapshot(tmp_path: Path) -> None:
    """Back up the live WAL DB while an eviction switch is open, recover the copy."""
    host = SimHost(UMA)
    host.behaviour["victim"] = "stubborn"
    host.usage["victim"] = {"host": 40 * GIB}
    slow_victim = spec("victim", {"host": 40 * GIB}, stop_grace_s=5.0)
    big = spec("big", {"host": 40 * GIB})
    path = tmp_path / DB_FILENAME
    image = tmp_path / "crash.db"
    store = StateStore.create(path)
    orch = make_orchestrator(host, store, [slow_victim, big])

    async def session() -> None:
        await orch.acquire("victim", "a", workload_id="victim")
        task = asyncio.create_task(orch.acquire("big", "b", workload_id="big"))
        for _ in range(2000):
            await asyncio.sleep(0.001)
            if orch.ledger.locked_pools():
                break
        assert orch.ledger.locked_pools() == {"unified": "big"}
        src = sqlite3.connect(path)
        dst = sqlite3.connect(image)
        src.backup(dst)
        src.close()
        dst.close()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(session())
    store.close()
    host.behaviour["victim"] = "stubborn"

    async def scenario() -> None:
        fast_victim = spec("victim", {"host": 40 * GIB}, stop_grace_s=0.01)
        orch2, report = await _recover(host, image, specs=[fast_victim, big])
        got = {a.workload_id: (a.outcome, a.state) for a in report.actions}
        assert got == {
            "big": (R.CANCELLED, S.FAILED),
            "victim": (R.STOPPED, S.STOPPED),
        }
        assert orch2.ledger.locked_pools() == {}
        assert orch2.ledger.entries() == ()
        assert_consistent(orch2)
        orch2.store.close()

    run(scenario())


def test_unbound_start_with_populated_cgroup_blocks(tmp_path: Path) -> None:
    host = SimHost(UMA)
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as store:
        _starting(store, "start-unbound", None)
    host.probe.populated["/ballast.slice/start-unbound.scope"] = True

    def cgroup(wid: str) -> str:
        return f"/ballast.slice/{wid}.scope"

    async def scenario() -> None:
        with pytest.raises(RecoveryBlocked, match="never recorded"):
            await _recover(host, path, expected_cgroup=cgroup)
        host.probe.populated.clear()
        orch, report = await _recover(host, path, expected_cgroup=cgroup)
        assert report.outcome("start-unbound") is R.LAUNCH_UNCONFIRMED
        orch.store.close()

    run(scenario())


def test_topology_change_blocks_recovery(tmp_path: Path) -> None:
    host = SimHost(SPLIT)
    path = tmp_path / DB_FILENAME
    store = StateStore.create(path)
    orch = make_orchestrator(host, store, [spec("g", {"gpu1": GIB})])
    run(orch.acquire("g", "a", workload_id="g"))
    store.close()
    shrunk = Topology.split(
        ram_bytes=64 * GIB, ram_floor_bytes=4 * GIB, vram={"gpu0": ("nvidia:0", 24 * GIB, GIB)}
    )

    async def scenario() -> None:
        with pytest.raises(RecoveryBlocked, match="no longer fits"):
            await _recover(host, path, topology=shrunk)

    run(scenario())


def test_failed_initial_sweep_blocks_recovery(tmp_path: Path) -> None:
    host = SimHost(SPLIT)
    path = tmp_path / DB_FILENAME
    StateStore.create(path).close()
    host.probe.gpus = ()

    async def scenario() -> None:
        with pytest.raises(RecoveryBlocked, match="sweep"):
            await _recover(host, path)

    run(scenario())


def test_unknown_liveness_does_not_terminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ballastd.errors import DriverError  # noqa: PLC0415

    host = SimHost(UMA)
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as store:
        _starting(store, "run-alive", host.launch("run-alive", SPECS[0].launch))
        store.transition_workload("run-alive", S.RUNNING, now_ns=4)

    def unknown(process: ProcessIdentity) -> bool:
        raise DriverError("inspection failed")

    monkeypatch.setattr(host, "is_alive", unknown)
    orch, report = run(_recover(host, path))
    try:
        assert report.outcome("run-alive") is R.LIVENESS_UNKNOWN
        assert orch.ledger.entry("run-alive").state is S.RUNNING
        assert not host.fake.stop_requests
    finally:
        orch.store.close()


@pytest.mark.linux
@pytest.mark.skipif(sys.platform == "win32", reason="cgroup v2")
def test_runtime_reclaims_unbound_process_scope(tmp_path: Path) -> None:
    from ballastd.api.runtime import Components, DaemonRuntime, ServerSettings  # noqa: PLC0415
    from ballastd.drivers.process import ProcessDriver  # noqa: PLC0415
    from ballastd.probes import CgroupV2Probe  # noqa: PLC0415
    from tests.test_api import make_config  # noqa: PLC0415

    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("memory")
    group = root / "ballast/small"

    class Groups(CgroupV2Probe):
        def remove_scope(self, path: str) -> None:
            assert path == "/ballast/small"
            assert not self.is_populated(path)
            for child in group.iterdir():
                child.unlink()
            group.rmdir()

    groups = Groups(root, tmp_path / "proc")
    cfg = make_config(tmp_path)
    host = SimHost(cfg.topology)
    settings = ServerSettings(config=cfg, driver="process")

    def runtime(settings: ServerSettings) -> DaemonRuntime:
        driver = ProcessDriver(probe=groups)
        source = ProbeSweepSource(cfg.topology, host.probe, groups)
        return DaemonRuntime(settings, lambda *_: Components(driver, source, groups, host.boot_id))

    async def scenario() -> None:
        first = runtime(settings)
        await first.start()
        _starting(first.store, "small", None)
        await first.stop()
        group.mkdir(parents=True)
        (group / "cgroup.events").write_text("populated 1")
        (group / "cgroup.procs").write_text("")
        (group / "memory.current").write_text("123")
        changed = ServerSettings(
            config=make_config(tmp_path, cgroup_parent="/other"), driver="process"
        )
        with pytest.raises(RecoveryBlocked, match="original driver"):
            await runtime(changed).start()
        second = runtime(settings)
        starting = asyncio.create_task(second.start())
        async with asyncio.timeout(3):
            kill = group / "cgroup.kill"
            while not kill.exists() or not kill.read_text():  # created, then written
                await asyncio.sleep(0.001)
            assert kill.read_text() == "1"
            (group / "cgroup.events").write_text("populated 0")
            (group / "memory.current").write_text("0")
            (group / "memory.stat").write_text(
                "anon 0\nfile 0\nshmem 0\nunevictable 0\nfile_dirty 0\nfile_writeback 0\n"
            )
            await starting
        try:
            assert not group.exists()
            assert not second.store.list_leases()
            assert second.recovery is not None
            assert second.recovery.outcome("small") is R.LAUNCH_UNCONFIRMED
        finally:
            await second.stop()

    run(scenario())


def test_observing_never_changes_a_declared_charge(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    host = SimHost(UMA)
    host.usage["first"] = {"host": GIB // 64}
    argv = ["vllm", "serve", "m", "--kv-cache-memory-bytes", "4G"]
    llm = spec("llm", {"host": 8 * GIB}, launch={"argv": argv})
    declared = {"host": 8 * GIB}
    idle = VllmReading(kv_cache=0.01, running=1, kv_cache_bytes=4 * GIB, conversation_bytes=GIB)

    async def observe(orch: Orchestrator) -> None:
        watch = CacheWatch(orch.store, longest_gap_s=60)
        for turn in range(50):
            await orch.sweep()
            await orch.glance({"first"})
            watch.note("first", idle, turn * 30 * 10**9)

    def unchanged(orch: Orchestrator, workload_id: str) -> None:
        record = orch.store.get_workload(workload_id)
        assert record is not None
        assert record.charges == declared
        assert orch.ledger.entry(workload_id).charges == declared
        assert orch.spec("llm").charges == declared

    async def before() -> None:
        with StateStore.create(path) as store:
            orch = make_orchestrator(host, store, [llm])
            await orch.acquire("llm", "agent", workload_id="first")
            await observe(orch)
            unchanged(orch, "first")

    async def after() -> None:
        orch, _ = await _recover(host, path, specs=[llm])
        try:
            unchanged(orch, "first")
            await observe(orch)
            unchanged(orch, "first")
            await orch.acquire("llm", "agent", workload_id="second")
            unchanged(orch, "second")
        finally:
            orch.store.close()

    asyncio.run(before())
    asyncio.run(after())
