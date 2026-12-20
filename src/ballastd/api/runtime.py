"""Daemon runtime: wires store, recovery, orchestrator and background loops.

Startup order (fail closed at every step):

1. open (and migrate) the SQLite WAL state store, or create it if absent;
2. run crash recovery (:func:`~ballastd.orchestrator.recovery.recover`), which
   rebuilds the ledger from durable rows and reconciles every non-terminal
   workload with the host *before* anything is served;
3. start the background probe sweep and the idle/TTL/orphan reaper.

Shutdown stops the loops, waits (bounded) for in-progress stops and closes the
store. Running workloads are deliberately **not** stopped: the next start
adopts them through recovery.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ballastd.api.auth import AuthConfig, ensure_bind_allowed
from ballastd.config import DEFAULT_PORT, DaemonConfig, DriverKind
from ballastd.drivers.protocol import Driver
from ballastd.errors import BallastError, ProbeError
from ballastd.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    ProbeSweepSource,
    ProcfsLiveness,
    Reaper,
    RecoveryReport,
    SweepSource,
    ThrashGuard,
    WorkloadPolicy,
    recover,
)
from ballastd.orchestrator.liveness import ProcessLiveness, read_boot_id
from ballastd.probes import CgroupV2Probe, LinuxUMAProbe, NvmlProbe, RocmSysfsProbe
from ballastd.probes.protocol import CgroupProbe, GpuMemory
from ballastd.store import DB_FILENAME, StateStore
from ballastd.store.migrations import MigrationReport, open_store
from ballastd.topology import PoolKind

__all__ = [
    "FAKE_BOOT_ID",
    "Components",
    "DaemonRuntime",
    "ServerSettings",
    "build_components",
]

log = logging.getLogger("ballastd")

#: Boot id of the in-memory ``fake`` driver (it never spawns real processes).
FAKE_BOOT_ID = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True, slots=True)
class Components:
    driver: Driver
    sweeper: SweepSource
    cgroups: CgroupProbe
    boot_id: str
    guard: ThrashGuard | None = None
    liveness: ProcessLiveness | None = None
    """Reaper liveness (``None``: the driver's view)."""


class _AllGpus:
    """NVIDIA + AMD GPU memory in one read; fails only if every source fails."""

    def __init__(self) -> None:
        self._sources = (NvmlProbe(), RocmSysfsProbe())

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        cards: list[GpuMemory] = []
        errors: list[str] = []
        for source in self._sources:
            try:
                cards.extend(source.read_gpu_memory())
            except ProbeError as exc:
                errors.append(str(exc))
        if not cards and len(errors) == len(self._sources):
            raise ProbeError("; ".join(errors))
        return tuple(cards)


def build_components(config: DaemonConfig, driver: DriverKind) -> Components:
    """Default component wiring for a driver kind."""
    topology = config.topology
    if driver == "fake":
        from ballastd.drivers.demo import SyntheticHost  # noqa: PLC0415
        from ballastd.drivers.fake import FakeDriver  # noqa: PLC0415

        host = SyntheticHost(topology)
        return Components(
            FakeDriver(boot_id=FAKE_BOOT_ID, exit_on_stop=True), host, host, FAKE_BOOT_ID
        )
    if driver == "demo":
        from ballastd.drivers.demo import DemoDriver, SyntheticHost  # noqa: PLC0415

        demo = DemoDriver()
        boot_id = demo.boot_id
        host = SyntheticHost(topology, demo.is_alive)
        host.bind_boot(boot_id)
        return Components(demo, host, host, boot_id)
    from ballastd.drivers.process import ProcessDriver  # noqa: PLC0415

    cgroups = CgroupV2Probe()
    proc = LinuxUMAProbe()
    boot_id = read_boot_id()
    needs_gpu = any(p.kind is PoolKind.VRAM for p in topology.pools)
    sweeper = ProbeSweepSource(topology, proc, cgroups, _AllGpus() if needs_gpu else None)
    guard = ThrashGuard(proc, proc) if config.daemon.psi_guard else None
    return Components(
        ProcessDriver(parent=config.daemon.cgroup_parent, probe=cgroups),
        sweeper,
        cgroups,
        boot_id,
        guard,
        ProcfsLiveness(boot_id=boot_id),
    )


@dataclass(frozen=True, slots=True)
class ServerSettings:
    config: DaemonConfig
    driver: DriverKind
    auth: AuthConfig = field(default_factory=AuthConfig)
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    uds: Path | None = None
    tcp: bool = True

    def __post_init__(self) -> None:
        if self.tcp:
            ensure_bind_allowed(self.host, self.auth)


class DaemonRuntime:
    def __init__(
        self,
        settings: ServerSettings,
        components_factory: Callable[[DaemonConfig, DriverKind], Components] = build_components,
    ) -> None:
        self.settings = settings
        self._factory = components_factory
        self._orchestrator: Orchestrator | None = None
        self._store: StateStore | None = None
        self.components: Components | None = None
        self.recovery: RecoveryReport | None = None
        self.migration: MigrationReport | None = None
        self.last_sweep_ok: float | None = None
        self.last_sweep_error: str | None = None
        self.last_reap_error: str | None = None
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def orchestrator(self) -> Orchestrator:
        if self._orchestrator is None:
            raise RuntimeError("daemon runtime not started")
        return self._orchestrator

    @property
    def store(self) -> StateStore:
        if self._store is None:
            raise RuntimeError("daemon runtime not started")
        return self._store

    @property
    def config(self) -> DaemonConfig:
        return self.settings.config

    def _open_store(self) -> StateStore:
        state_dir = Path(self.config.state_dir)
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = state_dir / DB_FILENAME
        if db.exists() or db.is_symlink():
            store, self.migration = open_store(db)
            return store
        return StateStore.create(db)

    async def start(self) -> None:
        cfg = self.config
        components = self._factory(cfg, self.settings.driver)
        self.components = components
        store = self._open_store()
        try:
            policies = {
                name: WorkloadPolicy(priority=p.priority, evictable=p.evictable)
                for name, p in cfg.policies.items()
            }
            orchestrator, report = await recover(
                store=store,
                topology=cfg.topology,
                driver=components.driver,
                sweeper=components.sweeper,
                cgroups=components.cgroups,
                specs=cfg.workloads,
                boot_id=components.boot_id,
                policies=policies,
                guard=components.guard,
                config=OrchestratorConfig(admission_timeout_s=cfg.daemon.admission_timeout_s),
                migration=self.migration,
            )
        except BaseException:
            store.close()
            raise
        self._store = store
        self._orchestrator = orchestrator
        self.recovery = report
        self.last_sweep_ok = time.monotonic()  # recovery ran a successful sweep
        for action in report.actions:
            log.warning(
                "recovery: %s %s -> %s (%s) %s",
                action.workload_id,
                action.previous.value,
                action.state.value,
                action.outcome.value,
                action.detail,
            )
        reaper = Reaper(orchestrator, components.liveness)
        self._tasks = [
            asyncio.create_task(self._sweep_loop(), name="ballastd-sweep"),
            asyncio.create_task(self._reap_loop(reaper), name="ballastd-reaper"),
        ]

    async def _sleep(self, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), seconds)

    async def _sweep_loop(self) -> None:
        interval = self.config.daemon.sweep_interval_s
        while not self._stop.is_set():
            try:
                await self.orchestrator.sweep()
            except BallastError as exc:
                self.last_sweep_error = f"{type(exc).__name__}: {exc}"
                log.warning("probe sweep failed: %s", exc)
            else:
                self.last_sweep_ok = time.monotonic()
                self.last_sweep_error = None
            await self._sleep(interval)

    async def _reap_loop(self, reaper: Reaper) -> None:
        interval = self.config.daemon.reap_interval_s
        while not self._stop.is_set():
            await self._sleep(interval)
            if self._stop.is_set():
                return
            try:
                for result in await reaper.reap_once():
                    log.warning(
                        "reaped %s (%s): released=%s",
                        result.decision.workload_id,
                        result.decision.reason.value,
                        result.released,
                    )
                self.last_reap_error = None
            except BallastError as exc:
                self.last_reap_error = f"{type(exc).__name__}: {exc}"
                log.warning("reaper pass failed: %s", exc)

    async def stop(self, drain_timeout_s: float = 10.0) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        if self._orchestrator is not None:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._orchestrator.drain(), drain_timeout_s)
        if self._store is not None:
            self._store.close()
            self._store = None
