"""Idle/TTL and orphan lease reaper, and /proc liveness."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from ballastd.lease import Lease, ProcessIdentity
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    DriverLiveness,
    ProcessStatus,
    ProcfsLiveness,
    Reaper,
    ReapReason,
)
from ballastd.orchestrator.reaper import ReapDecision, expiry_reason
from ballastd.store import StateStore
from tests.test_orchestrator import assert_consistent, run
from tests.test_orchestrator_harness import (
    BOOT,
    GIB,
    OTHER_BOOT,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

S = WorkloadState


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = make_store(tmp_path)
    yield s
    s.close()


class StaticLiveness:
    def __init__(self, status: dict[int, ProcessStatus]) -> None:
        self.by_pid = status

    def status(self, process: ProcessIdentity) -> ProcessStatus:
        return self.by_pid.get(process.pid, ProcessStatus.ALIVE)


def test_idle_and_ttl_expiry_with_renewal(store: StateStore) -> None:
    host = SimHost(UMA)
    clock = ManualClock()
    specs = [spec("idle", {"host": GIB}, idle_ttl_s=10.0), spec("hard", {"host": GIB}, ttl_s=5.0)]
    orch = make_orchestrator(host, store, specs, clock=clock)
    reaper = Reaper(orch)

    async def scenario() -> None:
        idle = await orch.acquire("idle", "a", workload_id="idle")
        await orch.acquire("hard", "a", workload_id="hard")
        assert await reaper.reap_once() == ()
        clock.advance(6)
        orch.renew(idle.lease.lease_id, "a")
        results = await reaper.reap_once()
        assert [(r.decision.workload_id, r.decision.reason, r.released) for r in results] == [
            ("hard", ReapReason.TTL_EXPIRED, True)
        ]
        clock.advance(9)
        assert await reaper.reap_once() == ()  # renewed at +6: idle until +16
        clock.advance(2)
        results = await reaper.reap_once()
        assert [(r.decision.reason, r.released) for r in results] == [
            (ReapReason.IDLE_EXPIRED, True)
        ]
        for wid in ("idle", "hard"):
            rec = store.get_workload(wid)
            assert rec is not None
            assert rec.state is S.STOPPED
        assert orch.ledger.entries() == ()
        assert_consistent(orch)

    run(scenario())


def test_renewal_during_scan_wins(store: StateStore) -> None:
    host = SimHost(UMA)
    clock = ManualClock()
    orch = make_orchestrator(host, store, [spec("w", {"host": GIB}, idle_ttl_s=1.0)], clock=clock)
    reaper = Reaper(orch)

    async def scenario() -> None:
        res = await orch.acquire("w", "a", workload_id="w")
        clock.advance(2)
        decisions = await reaper.scan()
        assert [d.reason for d in decisions] == [ReapReason.IDLE_EXPIRED]
        # Expired leases cannot be renewed (no resurrection) ...
        with pytest.raises(Exception, match="expired"):
            orch.renew(res.lease.lease_id, "a")
        # ... but the synchronous re-check still guards against a lease that changed.
        assert reaper._still_due(decisions[0])
        assert not reaper._still_due(ReapDecision("w", "missing", ReapReason.IDLE_EXPIRED))

    run(scenario())


def test_orphans_are_reaped_as_failed(store: StateStore) -> None:
    host = SimHost(UMA)
    specs = [spec(w, {"host": GIB}) for w in ("dead", "recycled", "oldboot", "kids", "fine")]
    orch = make_orchestrator(host, store, specs)

    async def scenario() -> None:
        for s in specs:
            await orch.acquire(s.name, "a", workload_id=s.name)
        host.crash_process(host.process_of("dead"))
        host.die_leaving_children(host.process_of("kids"))
        liveness = StaticLiveness(
            {
                host.process_of("recycled").pid: ProcessStatus.RECYCLED,
                host.process_of("oldboot").pid: ProcessStatus.PREVIOUS_BOOT,
                host.process_of("fine").pid: ProcessStatus.UNKNOWN,
            }
        )
        default = DriverLiveness(host, BOOT)

        class Combined:
            def status(self, p: ProcessIdentity) -> ProcessStatus:
                s = liveness.status(p)
                return default.status(p) if s is ProcessStatus.ALIVE else s

        results = await Reaper(orch, Combined()).reap_once()
        got = {r.decision.workload_id: (r.decision.reason, r.released) for r in results}
        assert got == {
            "dead": (ReapReason.PROCESS_DEAD, True),
            "kids": (ReapReason.PROCESS_DEAD, True),  # children killed, then drained
            "recycled": (ReapReason.PID_RECYCLED, True),
            "oldboot": (ReapReason.PREVIOUS_BOOT, True),
        }
        for wid in got:
            rec = store.get_workload(wid)
            assert rec is not None
            assert rec.state is S.FAILED
        fine = store.get_workload("fine")
        assert fine is not None
        assert fine.state is S.RUNNING  # UNKNOWN never reaps
        assert_consistent(orch)

    run(scenario())


def test_stuck_stop_is_retried_and_busy_workloads_skipped(store: StateStore) -> None:
    host = SimHost(UMA)
    host.behaviour["w"] = "unkillable"
    orch = make_orchestrator(host, store, [spec("w", {"host": 8 * GIB})])
    reaper = Reaper(orch)

    async def scenario() -> None:
        res = await orch.acquire("w", "a", workload_id="w")
        rec = await orch.release(res.lease.lease_id, "a")
        assert rec.state is S.STOPPING
        assert orch.ledger.entry("w").state is S.STOPPING  # charge kept
        results = await reaper.reap_once()
        assert [(r.decision.reason, r.released) for r in results] == [
            (ReapReason.STOP_RETRY, False)
        ]
        orch._inflight.add("w")
        assert await reaper.scan() == ()
        orch._inflight.discard("w")
        host.release_children(host.process_of("w"))
        results = await reaper.reap_once()
        assert [(r.decision.reason, r.released) for r in results] == [(ReapReason.STOP_RETRY, True)]
        final = store.get_workload("w")
        assert final is not None
        assert final.state is S.STOPPED
        assert_consistent(orch)

    run(scenario())


def test_run_loop_stops_and_validates_interval(store: StateStore) -> None:
    host = SimHost(UMA)
    clock = ManualClock()
    orch = make_orchestrator(host, store, [spec("w", {"host": GIB}, ttl_s=1.0)], clock=clock)
    reaper = Reaper(orch)

    async def scenario() -> None:
        await orch.acquire("w", "a", workload_id="w")
        clock.advance(5)
        stop = asyncio.Event()
        loop_task = asyncio.create_task(reaper.run(0.001, stop))
        for _ in range(2000):
            await asyncio.sleep(0.001)
            rec = store.get_workload("w")
            if rec is not None and rec.state is S.STOPPED:
                break
        stop.set()
        await loop_task
        rec = store.get_workload("w")
        assert rec is not None
        assert rec.state is S.STOPPED
        with pytest.raises(ValueError, match="interval_s"):
            await reaper.run(0, stop)

    run(scenario())


def test_expiry_reason_prefers_hard_ttl() -> None:
    lease = Lease(
        lease_id="l", workload_id="w", owner="o", created_at_ns=0, armed_at_ns=0,
        ttl_s=1.0, idle_ttl_s=1.0,
    )  # fmt: skip
    assert expiry_reason(lease, 10**9 - 1) is None
    assert expiry_reason(lease, 10**9) is ReapReason.TTL_EXPIRED
    idle = lease.model_copy(update={"ttl_s": None})
    assert expiry_reason(idle, 10**9) is ReapReason.IDLE_EXPIRED


# -- /proc liveness ---------------------------------------------------------------------------


def _fake_proc(root: Path, pid: int, start: int, cgroup: str, comm: str = "py (w) x") -> None:
    d = root / str(pid)
    d.mkdir(parents=True)
    fields = ["S", *["0"] * 18, str(start), "0"]
    (d / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")
    (d / "cgroup").write_text(f"0::{cgroup}\n")


def _ident(pid: int, start: int, boot: str = BOOT) -> ProcessIdentity:
    return ProcessIdentity(
        boot_id=boot, pid=pid, start_time_ticks=start, cgroup_path="/ballast.slice/w.scope"
    )


def test_procfs_liveness(tmp_path: Path) -> None:
    (tmp_path / "sys/kernel/random").mkdir(parents=True)
    (tmp_path / "sys/kernel/random/boot_id").write_text(BOOT + "\n")
    _fake_proc(tmp_path, 10, 500, "/ballast.slice/w.scope")
    _fake_proc(tmp_path, 11, 500, "/user.slice/other.scope")
    (tmp_path / "12").mkdir()
    (tmp_path / "12" / "stat").write_text("12 (x) S 1\n")
    live = ProcfsLiveness(tmp_path)
    assert live.status(_ident(10, 500)) is ProcessStatus.ALIVE
    stat = tmp_path / "10/stat"
    stat.write_text(stat.read_text().replace(") S ", ") Z "))
    assert live.status(_ident(10, 500)) is ProcessStatus.DEAD
    assert live.status(_ident(10, 499)) is ProcessStatus.RECYCLED
    assert live.status(_ident(11, 500)) is ProcessStatus.ESCAPED
    assert live.status(_ident(12, 500)) is ProcessStatus.UNKNOWN
    assert live.status(_ident(99, 500)) is ProcessStatus.DEAD
    assert live.status(_ident(10, 500, OTHER_BOOT)) is ProcessStatus.PREVIOUS_BOOT
    assert ProcfsLiveness(tmp_path / "nope").status(_ident(10, 500)) is ProcessStatus.UNKNOWN
    assert ProcfsLiveness(tmp_path, boot_id=OTHER_BOOT).status(_ident(10, 500)) is (
        ProcessStatus.PREVIOUS_BOOT
    )


def test_driver_liveness() -> None:
    host = SimHost(UMA)
    proc = host.launch("w", spec("w", {"host": GIB}).launch)
    live = DriverLiveness(host, BOOT)
    assert live.status(proc) is ProcessStatus.ALIVE
    assert live.status(proc.model_copy(update={"boot_id": OTHER_BOOT})) is (
        ProcessStatus.PREVIOUS_BOOT
    )
    host.crash_process(proc)
    assert live.status(proc) is ProcessStatus.DEAD
