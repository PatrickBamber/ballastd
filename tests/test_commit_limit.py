"""Windows' commit limit (RAM plus page files) in the ledger, planner, engine and probe."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from ballastd.advancedsettings import AdvancedSettingsChange
from ballastd.api import runtime as runtime_module
from ballastd.api.runtime import Components, DaemonRuntime, ServerSettings
from ballastd.api.server import create_app
from ballastd.drivers.fake import FakeDriver
from ballastd.errors import GateClosed
from ballastd.ledger import ChargeLedger, CommitGuard, CommitReading, ProbeSweep
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import Orchestrator
from ballastd.orchestrator.errors import AdmissionTimeout, InsufficientMemory
from ballastd.orchestrator.planner import VictimInfo, plan_eviction, plan_reservation
from ballastd.orchestrator.sweep import ProbeSweepSource
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import GpuMemory, GpuVendor, MemInfo
from ballastd.probes.windows_memory import WindowsMemoryProbe, parse_physical_memory
from ballastd.topology import Topology
from ballastd.win32 import PhysicalMemory
from ballastd.workload import WorkloadSpec
from tests.asgi import running
from tests.test_api import make_config
from tests.test_orchestrator_harness import (
    BOOT,
    GIB,
    SPLIT,
    UMA,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)
from tests.windows_fakes import FakeWindows


@dataclass
class CommitHost(SimHost):
    """A Windows-like host: everything that is used, VRAM too, is also committed."""

    commit_limit: int = 100 * GIB
    committed_elsewhere: int = 0
    commit_lost: bool = False

    def refresh(self) -> None:
        super().refresh()
        if self.commit_lost:
            self.probe.meminfo = self.probe.meminfo.model_copy(
                update={"commit_limit": None, "commit_available": None}
            )
            return
        used = sum(sum(u.values()) for u in self.probe.workload_usage.values())
        self.probe.meminfo = self.probe.meminfo.model_copy(
            update={
                "commit_limit": self.commit_limit,
                "commit_available": max(0, self.commit_limit - self.committed_elsewhere - used),
            }
        )


def sweep(ledger: ChargeLedger, commit: CommitReading | None, **usage: dict[str, int]) -> None:
    pools = ledger.topology.pool_ids
    ledger.apply_sweep(
        ProbeSweep(
            ledger.generation + 1,
            ledger.generation + 1,
            {p: ledger.topology.pool(p).capacity_bytes for p in pools}
            if not usage
            else {
                p: ledger.topology.pool(p).capacity_bytes
                - sum(
                    n
                    for u in usage.values()
                    for d, n in u.items()
                    if ledger.topology.pool_of(d) == p
                )
                for p in pools
            },
            usage,
            {},
            commit,
        )
    )


def test_plenty_of_ram_but_no_commit_is_refused() -> None:
    ledger = ChargeLedger(UMA)
    sweep(ledger, CommitReading(80 * GIB, 5 * GIB))
    ledger.admit("a", {"host": 8 * GIB})
    decision = ledger.admission_gate("a")
    assert all(c.ok for c in decision.checks)
    assert not decision.allowed
    assert decision.commit is not None
    assert (decision.commit.required, decision.commit.headroom) == (9 * GIB, 5 * GIB)
    assert decision.commit.shortfall == 4 * GIB


def test_a_host_without_a_commit_limit_needs_no_reading() -> None:
    ledger = ChargeLedger(UMA)
    sweep(ledger, None)
    ledger.admit("a", {"host": 8 * GIB})
    assert ledger.commit_headroom() is None
    assert ledger.admission_gate("a").commit is None
    assert ledger.admission_gate("a").allowed
    assert ledger.reservation_gate("r", "unified", 8 * GIB).allowed
    ledger.reserve("a")
    assert ledger.startup_gate("a").allowed
    plan = plan_eviction(ledger, {"host": 8 * GIB}, [])
    assert plan.feasible
    assert "commit unobserved" not in plan.describe()


def _refused_in_every_gate(ledger: ChargeLedger) -> None:
    ledger.admit("new", {"host": 8 * GIB})
    for decision in (
        ledger.admission_gate("new"),
        ledger.reservation_gate("r", "unified", 1),
        ledger.startup_gate("reserved"),
    ):
        assert not decision.allowed
        assert "commit unobserved" in decision.reasons
        assert decision.commit is None
        assert "commit unobserved" in str(GateClosed(decision))


def _with_a_reserved_workload() -> ChargeLedger:
    ledger = ChargeLedger(UMA)
    sweep(ledger, CommitReading(80 * GIB, 60 * GIB))
    ledger.admit("reserved", {"host": GIB})
    ledger.reserve("reserved")
    return ledger


def test_an_enforced_guard_without_a_reading_refuses_every_gate() -> None:
    ledger = _with_a_reserved_workload()
    sweep(ledger, None)
    ledger.set_commit_guard(CommitGuard(True, GIB))
    _refused_in_every_gate(ledger)
    ledger.set_commit_guard(CommitGuard(False, GIB))
    assert ledger.admission_gate("new").allowed
    assert ledger.reservation_gate("r", "unified", 1).allowed
    assert ledger.startup_gate("reserved").allowed


def test_a_guard_refuses_on_a_ledger_that_never_saw_a_reading() -> None:
    ledger = ChargeLedger(UMA)
    ledger.set_commit_guard(CommitGuard(True, GIB))
    sweep(ledger, None)
    ledger.admit("a", {"host": 8 * GIB})
    assert not ledger.admission_gate("a").allowed
    assert not ledger.reservation_gate("r", "unified", 1).allowed
    with pytest.raises(GateClosed, match="commit unobserved"):
        ledger.reserve("a")


def test_a_reading_that_was_lost_is_missed_without_a_guard_being_set() -> None:
    ledger = _with_a_reserved_workload()
    sweep(ledger, None)
    _refused_in_every_gate(ledger)


def test_an_unobserved_commit_limit_evicts_nothing() -> None:
    ledger = ChargeLedger(UMA)
    ledger.restore("old", WorkloadState.RUNNING, {"host": 40 * GIB})
    sweep(ledger, CommitReading(80 * GIB, 60 * GIB), old={"host": 40 * GIB})
    sweep(ledger, None, old={"host": 40 * GIB})
    victims = [VictimInfo("old")]
    for plan in (
        plan_eviction(ledger, {"host": 40 * GIB}, victims),
        plan_reservation(ledger, "unified", 40 * GIB, victims),
    ):
        assert not plan.feasible
        assert plan.victims == ()
        assert plan.commit is None
        assert "commit unobserved" in plan.reasons
    ledger.admit("new", {"host": 40 * GIB})
    with pytest.raises(GateClosed):
        ledger.begin_eviction("new", ["old"])
    with pytest.raises(GateClosed):
        ledger.begin_reservation_eviction("r", "unified", 40 * GIB, ["old"])
    assert ledger.entry("old").state is WorkloadState.RUNNING


def test_debts_of_ram_and_vram_add_up_and_measured_usage_is_not_owed_twice() -> None:
    ledger = ChargeLedger(SPLIT)
    sweep(ledger, CommitReading(100 * GIB, 60 * GIB))
    ledger.admit("a", {"host": 10 * GIB, "gpu0": 20 * GIB})
    ledger.reserve("a")
    ledger.reserve_memory("r", "gpu1-vram", 5 * GIB)
    found = ledger.commit_headroom()
    assert found is not None
    assert (found.debt, found.reservation_debt) == (30 * GIB, 5 * GIB)
    assert found.headroom == 25 * GIB
    assert found.admissible == 24 * GIB
    ledger.begin_start("a")
    sweep(ledger, CommitReading(100 * GIB, 45 * GIB), a={"gpu0": 15 * GIB})
    found = ledger.commit_headroom()
    assert found is not None
    assert found.debt == 15 * GIB
    assert found.headroom == 45 * GIB - 20 * GIB


def test_a_vram_charge_needs_commit_and_the_floor_and_switch_apply_at_once() -> None:
    ledger = ChargeLedger(SPLIT)
    sweep(ledger, CommitReading(100 * GIB, 20 * GIB))
    ledger.admit("a", {"gpu0": 20 * GIB})
    assert not ledger.admission_gate("a").allowed
    assert not ledger.reservation_gate("r", "gpu0-vram", 20 * GIB).allowed
    ledger.set_commit_guard(CommitGuard(True, 0))
    assert ledger.admission_gate("a").allowed
    ledger.set_commit_guard(CommitGuard(True, GIB))
    assert not ledger.admission_gate("a").allowed
    ledger.set_commit_guard(CommitGuard(False, GIB))
    assert ledger.admission_gate("a").commit is None
    assert ledger.admission_gate("a").allowed
    found = ledger.commit_headroom()
    assert found is not None
    assert not found.enforced


def test_startup_needs_the_commit_floor() -> None:
    ledger = ChargeLedger(UMA)
    sweep(ledger, CommitReading(100 * GIB, 30 * GIB))
    ledger.admit("a", {"host": 10 * GIB})
    ledger.reserve("a")
    assert ledger.startup_gate("a").allowed
    sweep(ledger, CommitReading(100 * GIB, 10 * GIB))
    assert not ledger.startup_gate("a").allowed


def run(
    tmp_path: Path,
    host: CommitHost,
    specs: list[WorkloadSpec],
    scenario: Callable[[Orchestrator], Awaitable[None]],
) -> None:
    orch = make_orchestrator(host, make_store(tmp_path), specs)

    async def go() -> None:
        try:
            await scenario(orch)
        finally:
            await orch.drain()
            orch.store.close()

    asyncio.run(go())


def test_eviction_makes_room_in_the_commit_limit(tmp_path: Path) -> None:
    host = CommitHost(UMA, commit_limit=64 * GIB, committed_elsewhere=30 * GIB)
    specs = [spec("old", {"host": 20 * GIB}), spec("new", {"host": 20 * GIB})]

    async def scenario(orch: Orchestrator) -> None:
        first = await orch.acquire("old", "me")
        host.probe.workload_usage[first.workload_id] = {"host": 20 * GIB}
        host.refresh()
        await orch.sweep()
        plan = orch.plan("new")
        assert all(p.satisfied for p in plan.pools)
        assert plan.commit is not None
        assert plan.victims == (first.workload_id,)
        assert plan.feasible
        assert plan.commit.recovered == 20 * GIB
        second = await orch.acquire("new", "me")
        assert second.evicted == (first.workload_id,)

    run(tmp_path, host, specs, scenario)


def test_no_commit_and_nothing_to_evict_is_insufficient_memory(tmp_path: Path) -> None:
    host = CommitHost(UMA, commit_limit=64 * GIB, committed_elsewhere=60 * GIB)

    async def scenario(orch: Orchestrator) -> None:
        with pytest.raises(InsufficientMemory, match="commit limit"):
            await orch.acquire("new", "me")
        with pytest.raises(InsufficientMemory, match="commit limit") as refused:
            await orch.reserve(10 * GIB, "me", ttl_s=60)
        assert refused.value.shortage is not None
        assert refused.value.shortage.admissible_bytes == 3 * GIB

    run(tmp_path, host, [spec("new", {"host": 8 * GIB})], scenario)


def test_a_charge_above_the_commit_limit_is_refused_although_others_start(
    tmp_path: Path,
) -> None:
    host = CommitHost(UMA, commit_limit=16 * GIB)

    async def scenario(orch: Orchestrator) -> None:
        await orch.reserve(2 * GIB, "me", ttl_s=60)
        await orch.acquire("small", "me")
        with pytest.raises(InsufficientMemory):
            await orch.acquire("big", "me")

    run(tmp_path, host, [spec("small", {"host": GIB}), spec("big", {"host": 40 * GIB})], scenario)


def test_a_reservation_waits_for_commit_and_the_switch_wakes_it(tmp_path: Path) -> None:
    host = CommitHost(UMA, commit_limit=64 * GIB, committed_elsewhere=60 * GIB)

    async def scenario(orch: Orchestrator) -> None:
        waiting = asyncio.create_task(orch.reserve(10 * GIB, "me", ttl_s=60, wait_s=5))
        for _ in range(100):
            await asyncio.sleep(0.001)
        assert not waiting.done()
        orch.set_commit_guard(CommitGuard(False, GIB))
        await asyncio.wait_for(waiting, 2)

    run(tmp_path, host, [], scenario)


def test_without_a_reading_nothing_is_started_or_evicted(tmp_path: Path) -> None:
    host = CommitHost(UMA, commit_limit=64 * GIB)

    async def scenario(orch: Orchestrator) -> None:
        first = await orch.acquire("old", "me")
        host.commit_lost = True
        host.refresh()
        orch.set_commit_guard(CommitGuard(True, GIB))
        with pytest.raises(AdmissionTimeout, match="commit unobserved"):
            await orch.acquire("new", "me")
        with pytest.raises(AdmissionTimeout, match="commit unobserved"):
            await orch.reserve(GIB, "me", ttl_s=60)
        assert orch.ledger.entry(first.workload_id).state is WorkloadState.RUNNING
        assert orch.ledger.reservations() == ()
        assert orch._admissible("unified") is None

    specs = [spec("old", {"host": 40 * GIB}), spec("new", {"host": 40 * GIB})]
    run(tmp_path, host, specs, scenario)


@pytest.mark.parametrize("limited", [True, False])
def test_an_unobserved_commit_limit_is_unknown_room(tmp_path: Path, limited: bool) -> None:
    host = SimHost(make_config(tmp_path).topology)
    components = Components(
        FakeDriver(boot_id=BOOT),
        ProbeSweepSource(host.topology, host.probe, host.probe, host.probe),
        host.probe,
        BOOT,
        commit_limited=limited,
    )
    settings = ServerSettings(config=make_config(tmp_path), driver="fake")

    async def go() -> None:
        app = create_app(settings, components_factory=lambda *_: components)
        async with running(app) as client:
            await app.state.service.runtime.orchestrator.sweep()
            (pool,) = (await client.request("GET", "/status")).data["pools"]
            assert (pool["admissible_bytes"] is None) is limited
            advice = (await client.request("GET", "/headroom")).data
            assert (advice["limiting_factor"] == "telemetry_unavailable") is limited
            assert ("the commit limit cannot be read" in advice["reason"]) is limited
            assert (advice["scale_action"] == "scale_up") is not limited

    asyncio.run(go())


@pytest.mark.parametrize("limited", [True, False])
def test_the_daemon_takes_the_limit_from_the_platform(tmp_path: Path, limited: bool) -> None:
    host = SimHost(make_config(tmp_path).topology)
    components = Components(
        FakeDriver(boot_id=BOOT),
        ProbeSweepSource(host.topology, host.probe, host.probe, host.probe),
        host.probe,
        BOOT,
        commit_limited=limited,
    )
    settings = ServerSettings(config=make_config(tmp_path), driver="fake")

    async def go() -> None:
        runtime = DaemonRuntime(settings, lambda *_: components)
        await runtime.start()
        try:
            ledger = runtime.orchestrator.ledger
            assert ledger.commit_guard.host_limited is limited
            assert ledger.commit_unobserved(1) is limited
            runtime.change_advanced_settings(AdvancedSettingsChange(commit_guard=False))
            assert not ledger.commit_unobserved(1)
            runtime.change_advanced_settings(AdvancedSettingsChange(commit_guard=True))
            assert ledger.commit_guard.host_limited is limited
            assert ledger.commit_unobserved(1) is limited
        finally:
            await runtime.stop()

    asyncio.run(go())


def test_only_windows_wiring_says_the_host_has_a_commit_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path)
    assert not runtime_module.build_components(config, "fake").commit_limited

    class Jobs:
        boot_id = BOOT

        def group_of_pid(self, pid: int) -> None:
            return None

    monkeypatch.setattr(runtime_module, "WindowsJobProbe", Jobs)
    monkeypatch.setattr(runtime_module, "WindowsMemoryProbe", lambda: None)
    monkeypatch.setattr(runtime_module, "WindowsProcessDriver", lambda jobs, parent: None)
    monkeypatch.setattr(runtime_module, "concrete_cgroup_parent", lambda daemon: "/ballast")
    assert runtime_module._windows_components(config).commit_limited


def test_perf_info_is_scaled_by_the_page_size() -> None:
    host = FakeWindows()
    host.performance = (4096, 20 * GIB // 4096, 15 * GIB // 4096)
    memory = host.api.physical_memory()
    assert (memory.commit_limit, memory.commit_available) == (20 * GIB, 5 * GIB)


@pytest.mark.parametrize("how", ["failing", "missing"])
def test_without_perf_info_the_memory_status_figures_count(how: str) -> None:
    host = FakeWindows()
    host.performance = None if how == "failing" else "missing"
    memory = host.api.physical_memory()
    assert (memory.commit_limit, memory.commit_available) == (72 * GIB, 45 * GIB)


def test_the_probe_reports_commit_and_clamps_it() -> None:
    info = parse_physical_memory(PhysicalMemory(8 * GIB, 4 * GIB, 10 * GIB, 11 * GIB))
    assert (info.commit_limit, info.commit_available) == (10 * GIB, 10 * GIB)
    assert WindowsMemoryProbe(FakeWindows().api).read_meminfo().commit_limit


def test_meminfo_has_both_commit_figures_or_neither() -> None:
    base = {"mem_total": 8, "mem_available": 4, "swap_total": 0, "swap_free": 0}
    assert MemInfo.model_validate(base).commit_limit is None
    with pytest.raises(ValueError, match="commit"):
        MemInfo.model_validate({**base, "commit_limit": 8})
    with pytest.raises(ValueError, match="commit"):
        MemInfo.model_validate({**base, "commit_limit": 8, "commit_available": 9})


def test_nothing_is_evicted_for_more_than_the_whole_limit() -> None:
    """Measured usage may include shared pages, so it can promise more than the limit has."""
    ledger = ChargeLedger(UMA)
    ledger.restore("old", WorkloadState.RUNNING, {"host": 8 * GIB})
    sweep(ledger, CommitReading(16 * GIB, 15 * GIB), old={"host": 8 * GIB})
    victims = [VictimInfo("old")]
    for plan in (
        plan_eviction(ledger, {"host": 18 * GIB}, victims),
        plan_reservation(ledger, "unified", 18 * GIB, victims),
    ):
        assert plan.commit is not None
        assert plan.commit.projected == 16 * GIB
        assert not plan.feasible
    assert plan_eviction(ledger, {"host": 15 * GIB}, victims).feasible


def test_a_host_with_vram_pools_only_reads_the_commit_limit() -> None:
    topology = Topology.model_validate(
        {
            "pools": [
                {
                    "id": "vram",
                    "kind": "vram",
                    "capacity_bytes": 16 * GIB,
                    "floor_bytes": 0,
                    "device": "nvidia:0",
                }
            ],
            "domains": [{"id": "gpu", "kind": "device", "pool": "vram", "device": "nvidia:0"}],
        }
    )
    probe = FakeProbe(
        meminfo=parse_physical_memory(PhysicalMemory(32 * GIB, 20 * GIB, 40 * GIB, 2 * GIB)),
        gpus=(GpuMemory(vendor=GpuVendor.NVIDIA, index=0, vram_total=16 * GIB, vram_used=0),),
    )
    source = ProbeSweepSource(topology, probe, probe, probe, commit_limited=True)
    assert source.read({}).commit == CommitReading(40 * GIB, 2 * GIB)
