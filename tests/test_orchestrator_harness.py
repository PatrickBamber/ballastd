"""Simulated host for orchestrator tests: a FakeDriver whose processes consume
memory visible through a FakeProbe, with scriptable stop behaviour.

Also holds a few sanity tests of the simulation itself.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ballastd.drivers.fake import FakeDriver
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import LaunchRejected
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger
from ballastd.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    ProbeSweepSource,
    ReadinessCheck,
    ThrashGuard,
    WorkloadPolicy,
)
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import GpuMemory, GpuVendor, MemInfo
from ballastd.store import DB_FILENAME, StateStore
from ballastd.topology import PoolKind, Topology
from ballastd.workload import LaunchSpec, WorkloadSpec

GIB = 2**30
BOOT = "00000000-0000-4000-8000-000000000000"
OTHER_BOOT = "11111111-1111-4111-8111-111111111111"

UMA = Topology.unified(capacity_bytes=64 * GIB, floor_bytes=4 * GIB, gpu_domains=("gpu0",))
SPLIT = Topology.split(
    ram_bytes=64 * GIB,
    ram_floor_bytes=4 * GIB,
    vram={"gpu0": ("nvidia:0", 24 * GIB, 1 * GIB), "gpu1": ("nvidia:1", 24 * GIB, 1 * GIB)},
)

FAST = OrchestratorConfig(
    poll_interval_s=0.001,
    admission_timeout_s=2.0,
    kill_timeout_s=0.05,
    default_stop_grace_s=0.05,
    recovery_ready_timeout_s=0.05,
)


def spec(name: str, charges: Mapping[str, int], **extra: object) -> WorkloadSpec:
    return WorkloadSpec.model_validate(
        {
            "name": name,
            "launch": {"argv": ["/usr/bin/true"]},
            "charges": dict(charges),
            "startup_timeout_s": 0.05,
            "stop_grace_s": 0.02,
            **extra,
        }
    )


class ManualClock:
    """Monotonic test clock: advances 1 us per read, plus explicit jumps."""

    def __init__(self, start_ns: int = 1_000_000) -> None:
        self.now = start_ns
        self._lock = threading.Lock()

    def __call__(self) -> int:
        with self._lock:
            self.now += 1_000
            return self.now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += round(seconds * 1e9)


@dataclass
class SimHost:
    """Driver + probe pair simulating processes that occupy pool memory.

    ``behaviour[workload_id]``:

    * ``"clean"`` (default): exits and drains on SIGTERM.
    * ``"stubborn"``: ignores SIGTERM; SIGKILL drains it.
    * ``"orphan"``: main PID exits on SIGTERM but a worker child keeps the
      cgroup populated and the memory in use; SIGKILL drains it.
    * ``"unkillable"``: the cgroup never drains (D-state children).
    * ``"fail"``: launch raises.
    """

    topology: Topology
    boot_id: str = BOOT
    fake: FakeDriver = field(init=False)
    probe: FakeProbe = field(default_factory=FakeProbe)
    usage: dict[str, dict[str, int]] = field(default_factory=dict)
    behaviour: dict[str, str] = field(default_factory=dict)
    external: dict[str, int] = field(default_factory=dict)
    """Memory used by things ballastd does not manage, per pool."""
    launch_gate: dict[str, threading.Event] = field(default_factory=dict)
    _owners: dict[str, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.fake = FakeDriver(boot_id=self.boot_id)
        self.refresh()

    # -- memory model -----------------------------------------------------------

    def _used(self, pool_id: str) -> int:
        total = self.external.get(pool_id, 0)
        for per_domain in self.probe.workload_usage.values():
            for domain, amount in per_domain.items():
                if self.topology.pool_of(domain) == pool_id:
                    total += amount
        return total

    def refresh(self) -> None:
        gpus: list[GpuMemory] = []
        for pool in self.topology.pools:
            free = pool.capacity_bytes - self._used(pool.id)
            if pool.kind is PoolKind.VRAM:
                assert pool.device is not None
                index = int(pool.device.split(":")[1])
                gpus.append(
                    GpuMemory(
                        vendor=GpuVendor.NVIDIA,
                        index=index,
                        vram_total=pool.capacity_bytes,
                        vram_used=pool.capacity_bytes - free,
                    )
                )
            else:
                self.probe.meminfo = MemInfo(
                    mem_total=pool.capacity_bytes,
                    mem_available=free,
                    swap_total=0,
                    swap_free=0,
                )
        self.probe.gpus = tuple(gpus)

    # -- Driver protocol --------------------------------------------------------------

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        gate = self.launch_gate.get(workload_id)
        if gate is not None:
            assert gate.wait(5), "launch gate never opened"
        with self.lock:
            if self.behaviour.get(workload_id) == "fail":
                raise LaunchRejected(f"cannot exec {workload_id}")
            ident = self.fake.launch(workload_id, spec)
            self._owners[ident.cgroup_path] = workload_id
            self.probe.populated[ident.cgroup_path] = True
            self.probe.workload_usage[workload_id] = dict(self.usage.get(workload_id, {}))
            self.refresh()
            return ident

    def request_stop(self, process: ProcessIdentity) -> None:
        with self.lock:
            self.fake.request_stop(process)
            mode = self.behaviour.get(self._owners.get(process.cgroup_path, ""), "clean")
            if mode == "clean":
                self._drain(process)
            elif mode == "orphan":
                self.fake.finish(process)
                self.fake.set_children(process, 1)

    def kill(self, process: ProcessIdentity) -> None:
        with self.lock:
            mode = self.behaviour.get(self._owners.get(process.cgroup_path, ""), "clean")
            if mode == "unkillable":
                self.fake.finish(process, ExitStatus(signal=9))
                self.fake.set_children(process, 1)
                return
            self.fake.kill(process)
            self._drain(process)

    def is_alive(self, process: ProcessIdentity) -> bool:
        with self.lock:
            return self.fake.is_alive(process)

    def is_drained(self, process: ProcessIdentity) -> bool:
        with self.lock:
            return self.fake.is_drained(process)

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        return self.fake.exit_status(process)

    # -- test controls ---------------------------------------------------------------

    def _drain(self, process: ProcessIdentity) -> None:
        self.fake.finish(process)
        self.fake.set_children(process, 0)
        self.probe.populated[process.cgroup_path] = False
        wid = self._owners.get(process.cgroup_path)
        if wid is not None:
            self.probe.workload_usage.pop(wid, None)
        self.refresh()

    def crash_process(self, process: ProcessIdentity) -> None:
        """The workload dies on its own (e.g. OOM-killed), cgroup drains."""
        with self.lock:
            self._drain(process)

    def die_leaving_children(self, process: ProcessIdentity) -> None:
        with self.lock:
            self.fake.finish(process, ExitStatus(returncode=1))
            self.fake.set_children(process, 1)

    def release_children(self, process: ProcessIdentity) -> None:
        with self.lock:
            self.behaviour[self._owners[process.cgroup_path]] = "clean"
            self._drain(process)

    def process_of(self, workload_id: str) -> ProcessIdentity:
        for wid, ident, _ in self.fake.launched:
            if wid == workload_id:
                return ident
        raise KeyError(workload_id)


def make_store(tmp_path: Path) -> StateStore:
    return StateStore.create(tmp_path / DB_FILENAME)


def make_orchestrator(
    host: SimHost,
    store: StateStore,
    specs: list[WorkloadSpec],
    *,
    clock: Callable[[], int] | None = None,
    policies: Mapping[str, WorkloadPolicy] | None = None,
    guard: ThrashGuard | None = None,
    readiness: ReadinessCheck | None = None,
    config: OrchestratorConfig = FAST,
    ledger: ChargeLedger | None = None,
) -> Orchestrator:
    return Orchestrator(
        store=store,
        ledger=ledger or ChargeLedger(host.topology),
        driver=host,
        sweeper=ProbeSweepSource(host.topology, host.probe, host.probe, host.probe),
        cgroups=host.probe,
        specs=specs,
        boot_id=host.boot_id,
        policies=policies,
        guard=guard,
        readiness=readiness,
        config=config,
        clock=clock or ManualClock(),
    )


# -- sanity tests of the simulation ---------------------------------------------------------


def test_sim_launch_consumes_and_stop_releases_memory() -> None:
    host = SimHost(UMA)
    host.usage["w"] = {"host": 2 * GIB, "gpu0": 6 * GIB}
    s = spec("w", {"host": 4 * GIB})
    proc = host.launch("w", s.launch)
    assert host.probe.meminfo.mem_available == 56 * GIB
    assert host.probe.is_populated(proc.cgroup_path)
    host.request_stop(proc)
    assert host.is_drained(proc)
    assert host.probe.meminfo.mem_available == 64 * GIB


def test_sim_orphan_children_hold_cgroup_until_kill() -> None:
    host = SimHost(SPLIT)
    host.behaviour["w"] = "orphan"
    host.usage["w"] = {"gpu0": 8 * GIB}
    proc = host.launch("w", spec("w", {"gpu0": GIB}).launch)
    host.request_stop(proc)
    assert not host.is_alive(proc)
    assert not host.is_drained(proc)
    assert host.probe.gpus[0].vram_available == 16 * GIB
    host.kill(proc)
    assert host.is_drained(proc)
    assert host.probe.gpus[0].vram_available == 24 * GIB
