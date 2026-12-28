"""Daemon runtime: wires store, recovery, orchestrator and background loops.

Startup order (fail closed at every step):

1. take exclusive ownership of the state directory (a second daemon on the same
   state refuses to start), then open (and migrate) the SQLite WAL state store,
   or create it if absent;
2. run crash recovery (:func:`~ballastd.orchestrator.recovery.recover`), which
   rebuilds the ledger from durable rows and reconciles every non-terminal
   workload with the host *before* anything is served;
3. start the background probe sweep and the idle/TTL/orphan reaper.

Shutdown refuses new admissions, stops the loops, waits for
in-progress launches and stops, closes the store and releases the state lock.
Running workloads are deliberately **not** stopped: the next start adopts them
through recovery (a launch still unbound at exit is reclaimed there too). Windows
is the exception: it ends them when the daemon exits, because only a job object the
daemon holds can guarantee that no process of a workload is ever orphaned.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ballastd import __version__, failedoutput, hostos
from ballastd.advancedsettings import AdvancedBook, AdvancedSettings, AdvancedSettingsChange
from ballastd.api.auth import AuthConfig, ensure_bind_allowed, ensure_origins_allowed
from ballastd.audit import AuditEvent, AuditValue, audit, listen
from ballastd.autosettings import AutoSettingsChange, SettingsBook
from ballastd.config import DEFAULT_PORT, DaemonConfig, DriverKind, concrete_cgroup_parent
from ballastd.drivers.dispatch import DispatchDriver
from ballastd.drivers.docker import DockerDriver, container_id_of
from ballastd.drivers.macos_process import MacosProcessDriver
from ballastd.drivers.process import ProcessDriver
from ballastd.drivers.protocol import Driver
from ballastd.drivers.windows_process import WindowsProcessDriver
from ballastd.errors import BallastError, ConfigError
from ballastd.idlepolicy import POLICIES, IdleRules
from ballastd.lifecycle import WorkloadState
from ballastd.metrics import read_metrics
from ballastd.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    ProbeSweepSource,
    ProcfsLiveness,
    Reaper,
    RecoveryBlocked,
    RecoveryReport,
    SweepSource,
    ThrashGuard,
    WorkloadPolicy,
    recover,
)
from ballastd.orchestrator.attribution import HostAttributor, ReservationAttributor
from ballastd.orchestrator.bounded import BoundedSensor, BoundedSweeps, DaemonCalls
from ballastd.orchestrator.host_guard import HostGuard, HostVerdict
from ballastd.orchestrator.liveness import ProcessLiveness, read_boot_id
from ballastd.orchestrator.optimise import Optimiser, Reader
from ballastd.orchestrator.quickwatch import CALM_S, LoadSensor, QuickWatch
from ballastd.ownership import OwnershipBook, OwnershipChange
from ballastd.probes import (
    AllGpus,
    AmdGpuUsage,
    AmdSmi,
    CgroupV2Probe,
    DrmFdinfoProbe,
    LinuxUMAProbe,
    MacosPressureProbe,
    MacosPrivateMemory,
    NvmlProbe,
    ProcessGroupProbe,
    ProgramList,
    RocmSysfsProbe,
    SharedGpuUsage,
    WindowsGpuProbe,
    WindowsJobProbe,
    WindowsMemoryProbe,
)
from ballastd.probes.protocol import (
    CgroupProbe,
    GpuVendor,
    HostPressureProbe,
    SystemPressureProbe,
)
from ballastd.reservation import PidTarget
from ballastd.store import DB_FILENAME, StateStore
from ballastd.store.lock import StateDirLock
from ballastd.store.migrations import MigrationReport, open_store
from ballastd.telemetry import (
    TelemetryLog,
    decision_record,
    programs_record,
    sample_record,
    start_record,
    stop_record,
)
from ballastd.topology import PoolKind

if TYPE_CHECKING:
    from ballastd.links import ListenerState

__all__ = [
    "FAKE_BOOT_ID",
    "Components",
    "DaemonRuntime",
    "ServerSettings",
    "build_components",
    "macos_components",
]

log = logging.getLogger("ballastd")

_FIRST_READING_POLL_S = 0.25

_LAST_LOOK_S = 0.5
"""What :meth:`DaemonRuntime.stop` has at least, to see that nothing is under way."""

#: Boot id of the in-memory ``fake`` driver (it never spawns real processes).
FAKE_BOOT_ID = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True, slots=True)
class Components:
    driver: Driver
    sweeper: SweepSource
    cgroups: CgroupProbe
    boot_id: str
    guard: ThrashGuard | HostGuard | None = None
    liveness: ProcessLiveness | None = None
    """Reaper liveness (``None``: the driver's view)."""
    attributor: ReservationAttributor | None = None
    """Verifies reservation targets (``None``: this host cannot measure them)."""
    sensor: LoadSensor | None = None
    """For reading faster while a server works (``None``: never)."""
    pressure: SystemPressureProbe | None = None
    """What the system says about its memory, for people only (``None``: it says nothing)."""
    commit_limited: bool = False
    """The host has a commit limit (Windows), so the sweeper has to report it."""


def macos_components(
    config: DaemonConfig,
    probe: ProcessGroupProbe | None = None,
    pressure: HostPressureProbe | None = None,
) -> Components:
    """The ``process`` driver on macOS: process groups, ``ps`` and ``vm_stat``.

    There is no PSI. :class:`HostGuard` takes its place: the pressure level of the kernel, the
    segments of the compressor, swap and the disk behind it.
    Reservations can be attributed to a process with its descendants, not to a cgroup.
    A VRAM pool cannot be observed and is refused.
    """
    if any(p.kind is PoolKind.VRAM for p in config.topology.pools):
        raise ConfigError("macOS has no VRAM pools; run `ballast init --detect` on this host")
    groups = probe or ProcessGroupProbe(private=MacosPrivateMemory())
    native = MacosProcessDriver(Path(config.state_dir) / "launches", probe=groups)
    return Components(
        DispatchDriver(native, None),
        ProbeSweepSource(
            config.topology,
            groups.host,
            groups,
            targets=groups,
            targets_share_pages=True,
            trees=groups,
            swap=groups.host,
        ),
        groups,
        groups.host.read_boot_id(),
        HostGuard(pressure or MacosPressureProbe(), ProgramList(), config.advanced),
        attributor=HostAttributor(groups),
        pressure=groups.host,
    )


def build_components(config: DaemonConfig, driver: DriverKind) -> Components:
    """Default component wiring for a driver kind."""
    topology = config.topology
    if driver == "fake":
        from ballastd.drivers.demo import SyntheticHost  # noqa: PLC0415
        from ballastd.drivers.fake import FakeDriver  # noqa: PLC0415

        host = SyntheticHost(topology)
        # The fake driver spawns nothing: after a restart, a process it never
        # launched is positively gone (not "unknown"), so release can verify.
        fake = FakeDriver(boot_id=FAKE_BOOT_ID, exit_on_stop=True, unknown_is_gone=True)
        return Components(fake, host, host, FAKE_BOOT_ID)
    if driver == "demo":
        from ballastd.drivers.demo import DemoDriver, SyntheticHost  # noqa: PLC0415

        demo = DemoDriver()
        boot_id = demo.boot_id
        host = SyntheticHost(topology, demo.is_alive)
        host.bind_boot(boot_id)
        return Components(demo, host, host, boot_id)
    if hostos.is_macos():
        return macos_components(config)
    if hostos.is_windows():
        return _windows_components(config)
    cgroups = CgroupV2Probe()
    proc = LinuxUMAProbe()
    boot_id = read_boot_id()
    needs_gpu = any(p.kind is PoolKind.VRAM for p in topology.pools)
    # A unified-memory GPU has no VRAM pool: what processes allocate through it is
    # system RAM no cgroup is charged for, so it is always looked for.
    nvidia = NvmlProbe()
    sweeper = ProbeSweepSource(
        topology,
        proc,
        cgroups,
        AllGpus() if needs_gpu else None,
        gpu_processes=nvidia if needs_gpu else None,
        cgroup_of=cgroups.group_of_pid,
        shared_gpus=SharedGpuUsage(nvidia, nvidia, cgroups.group_of_pid),
        amd_gpus=AmdGpuUsage(
            RocmSysfsProbe(),
            DrmFdinfoProbe(),
            AmdSmi(),
            cgroup_of=cgroups.group_of_pid,
            scope_pids=cgroups.scope_pids,
        ),
        targets=cgroups,
        swap=proc,
    )
    guard = ThrashGuard(proc, proc) if config.daemon.psi_guard else None
    native = ProcessDriver(parent=concrete_cgroup_parent(config.daemon), probe=cgroups)
    # Always dispatch, so a container outlives the removal of its profile; native
    # workloads never invoke the docker CLI (see DispatchDriver).
    workload_driver = DispatchDriver(native, lambda ref: DockerDriver(ref, probe=cgroups))
    return Components(
        workload_driver,
        sweeper,
        cgroups,
        boot_id,
        guard,
        ProcfsLiveness(boot_id=boot_id),
        HostAttributor(cgroups),
        nvidia,
    )


def _windows_components(config: DaemonConfig) -> Components:
    """Job Objects for containment, PDH for GPU memory; Windows has no PSI to guard on."""
    topology = config.topology
    jobs = WindowsJobProbe()
    needs_gpu = any(p.kind is PoolKind.VRAM for p in topology.pools)
    gpus = WindowsGpuProbe() if needs_gpu else None
    sweeper = ProbeSweepSource(
        topology,
        WindowsMemoryProbe(),
        jobs,
        gpus,
        gpu_processes=gpus,
        process_vendors=frozenset(GpuVendor),
        cgroup_of=jobs.group_of_pid,
        targets=jobs,
        commit_limited=True,
    )
    driver = WindowsProcessDriver(jobs, parent=concrete_cgroup_parent(config.daemon))
    return Components(
        driver,
        sweeper,
        jobs,
        jobs.boot_id,
        attributor=HostAttributor(jobs),
        commit_limited=True,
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
    read_metrics: Reader = read_metrics
    links_dir: Path | None = None
    """Where linked machines are kept (:func:`ballastd.config.links_directory`)."""

    def __post_init__(self) -> None:
        if self.tcp:
            ensure_bind_allowed(self.host, self.auth)
        ensure_origins_allowed(self.config.api.origins, self.auth)


async def _wait(event: asyncio.Event, seconds: float) -> None:
    """Until ``event`` is set, which clears it, or ``seconds`` have passed."""
    with suppress(TimeoutError):
        await asyncio.wait_for(event.wait(), seconds)
    event.clear()


class DaemonRuntime:
    def __init__(
        self,
        settings: ServerSettings,
        components_factory: Callable[[DaemonConfig, DriverKind], Components] = build_components,
    ) -> None:
        self.settings = settings
        self._factory = components_factory
        self._orchestrator: Orchestrator | None = None
        self.on_shutdown: list[Callable[[], None]] = []
        self._end_by: float | None = None
        self._optimiser: Optimiser | None = None
        self._auto_settings: SettingsBook | None = None
        self._ownership: OwnershipBook | None = None
        self._advanced_settings: AdvancedBook | None = None
        self._bounded: list[BoundedSweeps | BoundedSensor] = []
        self._store: StateStore | None = None
        self._lock: StateDirLock | None = None
        self.components: Components | None = None
        self.recovery: RecoveryReport | None = None
        self.migration: MigrationReport | None = None
        self.last_reap_error: str | None = None
        self.listener: Callable[[], ListenerState] | None = None
        """How the listener for other machines does (``None``: there are no links)."""
        self.telemetry: TelemetryLog | None = None
        self._unlisten: list[Callable[[], None]] = []
        self._refused: frozenset[str] = frozenset()
        self._refused_lock = threading.Lock()
        self._noted = asyncio.Event()
        self._host_calls = DaemonCalls("ballastd-host")
        """Every blocking call of the loop that looks at the host."""
        self._stop = asyncio.Event()
        self._sweep_now, self._auto_now = asyncio.Event(), asyncio.Event()
        """Set when the interval changed, so that a shorter one does not wait for the longer one."""
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def orchestrator_or_none(self) -> Orchestrator | None:
        """The engine, or ``None`` before the daemon started (``/ready`` must answer then)."""
        return self._orchestrator

    @property
    def orchestrator(self) -> Orchestrator:
        if self._orchestrator is None:
            raise RuntimeError("daemon runtime not started")
        return self._orchestrator

    @property
    def optimiser(self) -> Optimiser:
        if self._optimiser is None:
            raise RuntimeError("daemon runtime not started")
        return self._optimiser

    @property
    def auto_settings(self) -> SettingsBook:
        if self._auto_settings is None:
            raise RuntimeError("daemon runtime not started")
        return self._auto_settings

    @property
    def ownership(self) -> OwnershipBook:
        if self._ownership is None:
            raise RuntimeError("daemon runtime not started")
        return self._ownership

    def change_ownership(self, change: OwnershipChange) -> None:
        """Saved, and in force from the next reservation on."""
        self.ownership.change(change)
        asked = change.model_dump(mode="json", exclude_unset=True)
        audit(
            "ownership.settings",
            **{k: ",".join(v) if isinstance(v, list) else v for k, v in asked.items()},
        )

    @property
    def advanced_settings(self) -> AdvancedBook:
        if self._advanced_settings is None:
            raise RuntimeError("daemon runtime not started")
        return self._advanced_settings

    def change_advanced_settings(self, change: AdvancedSettingsChange) -> None:
        """Saved, and in force at once."""
        self._apply_advanced(self.advanced_settings.change(change))
        self.optimiser.allow_age(self.sweep_max_age_s)
        if "sweep_interval_s" in change.model_fields_set:
            self._sweep_now.set()
            self._auto_now.set()
        audit("settings.advanced", **change.audited())

    def _apply_advanced(self, settings: AdvancedSettings) -> None:
        self.orchestrator.set_commit_guard(
            settings.commit(
                host_limited=self.components is not None and self.components.commit_limited
            )
        )
        self.orchestrator.set_queue_rules(settings.queue())
        for each in self._bounded:
            each.configure(settings)
        if self.host_guard is not None:
            self.host_guard.configure(settings)
        if self.telemetry is not None:
            self.telemetry.configure(settings)
        self._noted.set()

    @property
    def host_guard(self) -> HostGuard | None:
        guard = self.components.guard if self.components else None
        return guard if isinstance(guard, HostGuard) else None

    def change_auto_settings(self, change: AutoSettingsChange) -> None:
        """Saved, and in force from the next sample on."""
        self.optimiser.configure(self.auto_settings.change(change))
        audit("optimise.settings", **change.model_dump(exclude_unset=True))

    @property
    def store(self) -> StateStore:
        if self._store is None:
            raise RuntimeError("daemon runtime not started")
        return self._store

    @property
    def config(self) -> DaemonConfig:
        return self.settings.config

    @property
    def sweep_max_age_s(self) -> float:
        """Observations older than this are stale (``/ready`` fails, ``/status`` says so)."""
        book = self._advanced_settings
        settings = self.config.advanced if book is None else book.current
        return 3 * settings.sweep_interval_s + 5.0

    @property
    def background_tasks(self) -> tuple[asyncio.Task[None], ...]:
        return tuple(self._tasks)

    def _open_store(self) -> StateStore:
        """Own the state directory exclusively, then open, migrate or create the store."""
        state_dir = Path(self.config.state_dir)
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = StateDirLock.acquire(state_dir)
        try:
            db = state_dir / DB_FILENAME
            if db.exists() or db.is_symlink():
                store, self.migration = open_store(db)
            else:
                store = StateStore.create(db)
        except BaseException:
            lock.release()
            raise
        self._lock = lock
        return store

    def _release_lock(self) -> None:
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def _check_launch_context(self, store: StateStore) -> None:
        """Persist the driver and scope parent before admitting any workloads.

        The workload id in SQLite completes the deterministic scope path. Never
        search a different subtree after a configuration change or upgrade.
        """
        marker = Path(self.config.state_dir) / "launch-context"
        driver = self.settings.driver
        parent = concrete_cgroup_parent(self.config.daemon) if driver == "process" else ""
        context = driver + (" " + parent if parent else "")
        leases = store.list_leases()
        if marker.is_symlink() or (
            marker.exists() and (not marker.is_file() or marker.stat().st_nlink != 1)
        ):
            raise RecoveryBlocked("unsafe launch context file")
        previous = marker.read_text() if marker.exists() else None
        if previous == context:
            return
        if leases and previous is not None:
            raise RecoveryBlocked("restore the original driver and cgroup_parent for active leases")
        if any(
            lease.process is None
            and (r := store.get_workload(lease.workload_id)) is not None
            and r.state is WorkloadState.STARTING
            for lease in leases
        ):
            raise RecoveryBlocked("unbound legacy launch has no recorded scope")
        # A docker workload's scope is its container's cgroup, outside the parent;
        # it is recognised by path, so it does not depend on the current profiles.
        if driver == "process" and any(
            lease.process is not None
            and lease.process.cgroup_path.rpartition("/")[0] != parent
            and container_id_of(lease.process.cgroup_path) is None
            for lease in leases
        ):
            raise RecoveryBlocked("active scope outside configured cgroup_parent")
        with marker.open("w") as stream:
            stream.write(context)
            stream.flush()
            os.fsync(stream.fileno())

    async def start(self) -> None:
        cfg = self.config
        components = self._factory(cfg, self.settings.driver)
        self.components = components
        store = self._open_store()
        advanced = AdvancedBook(cfg.advanced, Path(cfg.state_dir))
        self._advanced_settings = advanced
        if advanced.problem is not None:
            log.warning("advanced: %s; the configuration is used instead", advanced.problem)
        if self.host_guard is not None:
            self.host_guard.configure(advanced.current)
        sweeps = BoundedSweeps(components.sweeper, advanced.current.probe_timeout_s)
        self._bounded = [sweeps]
        try:
            self._check_launch_context(store)
            policies = {
                name: WorkloadPolicy(priority=p.priority, evictable=p.evictable)
                for name, p in cfg.policies.items()
            }
            orchestrator, report = await recover(
                store=store,
                topology=cfg.topology,
                driver=components.driver,
                sweeper=sweeps,
                cgroups=components.cgroups,
                specs=cfg.workloads,
                boot_id=components.boot_id,
                policies=policies,
                guard=components.guard,
                attributor=components.attributor,
                config=OrchestratorConfig(
                    admission_timeout_s=cfg.daemon.admission_timeout_s,
                    eviction_cooldown_s=cfg.daemon.eviction_cooldown_s,
                ),
                migration=self.migration,
            )
        except BaseException:
            store.close()
            self._release_lock()
            raise
        self._store = store
        orchestrator.keep_output = partial(failedoutput.keep, Path(self.config.state_dir))
        self._orchestrator = orchestrator
        self._start_telemetry(advanced.current, components.boot_id)
        self._apply_advanced(advanced.current)
        self.recovery = report
        for rid, why in report.dropped_reservations:
            log.warning("recovery: dropped reservation %s (%s)", rid, why)
        for action in report.actions:
            log.warning(
                "recovery: %s %s -> %s (%s) %s",
                action.workload_id,
                action.previous.value,
                action.state.value,
                action.outcome.value,
                action.detail,
            )
        book = SettingsBook(cfg.auto_optimise, Path(cfg.state_dir))
        self._auto_settings = book
        if book.problem is not None:
            log.warning("auto optimise: %s; the configuration is used instead", book.problem)
        self._ownership = OwnershipBook(cfg.ownership, Path(cfg.state_dir))
        if self._ownership.problem is not None:
            log.warning("ownership: %s; the configuration is used instead", self._ownership.problem)
        idle_after = cfg.daemon.idle_after_s
        self._optimiser = Optimiser(
            orchestrator,
            {
                name: IdleRules(
                    idle_after_s=p.idle_after_s or idle_after,
                    reclaim=p.reclaim_idle,
                    evictable=p.evictable,
                    recent_uses=p.recent_uses,
                    recent_within_s=p.recent_within_s,
                )
                for name, p in cfg.policies.items()
            },
            idle_after_s=idle_after,
            policy=POLICIES[cfg.daemon.optimise_policy],
            read=self.settings.read_metrics,
            max_age_s=self.sweep_max_age_s,
            settings=book.current,
        )
        reaper = Reaper(orchestrator, components.liveness)
        self._tasks = [
            asyncio.create_task(self._use_loop(self._optimiser), name="ballastd-use"),
            asyncio.create_task(self._auto_loop(), name="ballastd-auto"),
            asyncio.create_task(self._sweep_loop(), name="ballastd-sweep"),
            asyncio.create_task(self._reap_loop(reaper), name="ballastd-reaper"),
        ]
        if self.telemetry is not None or self.host_guard is not None:
            self._tasks.append(asyncio.create_task(self._host_loop(), name="ballastd-host"))
        if components.sensor is not None:
            sensor = BoundedSensor(components.sensor, advanced.current.probe_timeout_s)
            self._bounded.append(sensor)
            quick = QuickWatch(
                orchestrator, self._optimiser.cache, self.settings.read_metrics, sensor
            )
            self._tasks.append(asyncio.create_task(self._quick_loop(quick), name="ballastd-quick"))

    def _start_telemetry(self, settings: AdvancedSettings, boot_id: str) -> None:
        """The crash log, for real hosts only, and what the guard and the ledger tell it."""
        loop = asyncio.get_running_loop()
        if (guard := self.host_guard) is not None:
            guard.on_admission = self._guard_judged
            self._know_managed(guard)

            def changed(event: AuditEvent, _: Mapping[str, AuditValue]) -> None:
                if event.startswith(("lease.", "reservation.", "workload.")):
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(self._know_managed, guard)

            self._unlisten.append(listen(changed))
        if self.settings.driver != "process":
            return
        telemetry = TelemetryLog(
            Path(self.config.state_dir) / "telemetry", settings, boot_id=boot_id
        )
        telemetry.note(start_record(__version__))

        def decided(event: AuditEvent, fields: Mapping[str, AuditValue]) -> None:
            telemetry.note(decision_record(event, fields))
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._noted.set)

        self.telemetry = telemetry
        self._unlisten.append(listen(decided))

    async def _stop_telemetry(self, longest: float) -> None:
        """A write that hangs is left behind after ``longest`` seconds. The last one does not wait
        for a look at the host that still hangs."""
        while self._unlisten:
            self._unlisten.pop()()
        if self.telemetry is not None:
            telemetry, self.telemetry = self.telemetry, None
            telemetry.note(stop_record())
            try:
                await asyncio.wait_for(
                    DaemonCalls("ballastd-log-end").run(telemetry.close), longest
                )
            except TimeoutError:
                log.warning("shutdown: the crash log could not be ended within %.3gs", longest)

    def _guard_judged(self, verdict: HostVerdict, *, programs: bool = True) -> None:
        """Said once for each set of reasons, however often a client asks again. A verdict
        without a look at the other ``programs`` leaves what was said of them as it is."""
        names = {s.name for s in verdict.signals if s.refuses} if verdict.refusing else set()
        with self._refused_lock:
            before = self._refused
            unseen = not programs and verdict.enforced
            found = frozenset(names | (before & {"processes"}) if unseen else names)
            self._refused = found
            if found and found != before:
                audit("guard.refuse", signals=",".join(sorted(found)))
            elif before and not found:
                audit("guard.clear")

    def _know_managed(self, guard: HostGuard) -> None:
        """What the ledger counts already is no other program. Asked again after each change."""
        if self._stop.is_set():
            return
        leases = (lease.process for lease in self.store.list_leases())
        targets = (r.target for r in self.store.list_reservations())
        guard.managed = frozenset(
            [p.pid for p in leases if p is not None]
            + [t.pid for t in targets if isinstance(t, PidTarget)]
        )

    async def _look_at_host(self) -> bool:
        """One entry of the crash log: the figures first, as ``ps`` can take long on a host that
        is short of memory. Whether the guard refuses new work."""
        guard, telemetry = self.host_guard, self.telemetry
        verdict = HostVerdict(False, (), None)
        if guard is not None:
            self._know_managed(guard)
            verdict = await self._host_calls.run(partial(guard.check, programs=False))
            self._guard_judged(verdict, programs=False)
        if telemetry is not None:
            ledger = self.orchestrator.ledger
            rooms = ((p.kind, ledger.pool_headroom(p.id)) for p in ledger.topology.pools)
            pools = [
                (kind.value, room.observed_available, room.headroom)
                for kind, room in rooms
                if room.observed_available is not None and room.headroom is not None
            ]
            telemetry.note(sample_record(verdict, pools))
            await self._host_calls.run(telemetry.flush)
            count = self.advanced_settings.current.telemetry_processes
            if guard is not None and count and self.advanced_settings.current.telemetry_log:
                programs = await self._host_calls.run(guard.read_programs)
                if programs:
                    telemetry.note(programs_record(programs, count))
                    await self._host_calls.run(telemetry.flush)
        return verdict.refusing

    async def _host_loop(self) -> None:
        clock = asyncio.get_running_loop().time
        while not self._stop.is_set():
            refusing = False
            try:
                refusing = await self._look_at_host()
            except Exception:
                log.exception("looking at the memory of this host failed")
            looked = clock()
            while not self._stop.is_set():
                settings = self.advanced_settings.current
                pause = settings.telemetry_interval_s
                if refusing:
                    pause = min(pause, settings.telemetry_pressure_interval_s)
                left = looked + pause - clock()
                if left <= 0:
                    break
                try:
                    await asyncio.wait_for(self._noted.wait(), left)
                except TimeoutError:
                    break
                self._noted.clear()
                if self.telemetry is not None:
                    await self._host_calls.run(self.telemetry.flush)

    async def _sleep(self, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), seconds)

    async def _sweep_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.orchestrator.sweep()
            except BallastError as exc:
                log.warning("probe sweep failed: %s", exc)
            except Exception:  # visible as the orchestrator's last_sweep_error, too
                log.exception("probe sweep crashed")
            try:
                self.optimiser.sample_pressure()
            except Exception:
                log.exception("automatic pressure sampling failed")
            await _wait(self._sweep_now, self.advanced_settings.current.sweep_interval_s)

    async def _auto_loop(self) -> None:
        while not self._stop.is_set():
            await _wait(self._auto_now, max(1.0, self.advanced_settings.current.sweep_interval_s))
            try:
                await self.optimiser.automatic()
            except Exception:
                log.exception("automatic optimisation failed")

    async def _wait_for_use_reading(self, optimiser: Optimiser) -> None:
        remaining = optimiser.interval_s
        while remaining > 0 and not self._stop.is_set():
            if optimiser.awaiting_first_reading():
                return
            pause = min(_FIRST_READING_POLL_S, remaining)
            await self._sleep(pause)
            remaining -= pause

    async def _use_loop(self, optimiser: Optimiser) -> None:
        while not self._stop.is_set():
            try:
                await optimiser.observe()
                await self._wait_for_use_reading(optimiser)
                continue
            except BallastError as exc:
                log.warning("reading the use of workloads failed: %s", exc)
            except Exception:
                log.exception("reading the use of workloads crashed")
            await self._sleep(optimiser.interval_s)

    async def _quick_loop(self, quick: QuickWatch) -> None:
        while not self._stop.is_set():
            pause = CALM_S
            try:
                pause = await quick.step()
            except BallastError as exc:
                log.warning("reading a busy server failed: %s", exc)
            except Exception:
                log.exception("reading a busy server crashed")
            await self._sleep(pause)

    async def _reap_loop(self, reaper: Reaper) -> None:
        interval = self.config.daemon.reap_interval_s
        while not self._stop.is_set():
            await self._sleep(interval)
            if self._stop.is_set():
                return
            try:
                for result in await reaper.reap_once():
                    if not result.released:  # verified releases are in the audit log
                        log.warning(
                            "reaped %s (%s): release not verified yet; charge kept",
                            result.decision.workload_id,
                            result.decision.reason.value,
                        )
                self.last_reap_error = None
            except BallastError as exc:
                self.last_reap_error = f"{type(exc).__name__}: {exc}"
                log.warning("reaper pass failed: %s", exc)
            except Exception as exc:  # a crashed loop must be visible, not silent
                self.last_reap_error = f"{type(exc).__name__}: {exc}"
                log.exception("reaper pass crashed")

    def begin_shutdown(self) -> float:
        """Refuse new admissions and end readiness probing (idempotent, never waits).

        ``shutdown_timeout_s`` begins with the first call after the start. Returns when it ends, as
        ``time.monotonic`` counts."""
        book = self._advanced_settings
        settings = self.config.advanced if book is None else book.current
        end_by = self._end_by or time.monotonic() + settings.shutdown_timeout_s
        if self._orchestrator is not None:
            self._orchestrator.begin_shutdown()
            self._end_by = end_by
        for notify in self.on_shutdown:
            notify()
        return end_by

    def time_to_end(self) -> float:
        """How long the end of the daemon may still take, in seconds."""
        return max(0.0, self.begin_shutdown() - time.monotonic())

    async def stop(self, drain_timeout_s: float = 30.0) -> None:
        """Ends within ``shutdown_timeout_s``, counted from :meth:`begin_shutdown`. If a
        launch or a stop still runs by then, the store stays open and the state directory locked
        until the process is gone: no other daemon takes them over while a worker of this one can
        still act."""
        left = max(_LAST_LOOK_S, self.time_to_end())
        self._end_by = None
        try:
            await self._stop_within(left, drain_timeout_s)
        finally:
            for each in self._bounded:
                each.close()

    async def _stop_within(self, longest: float, drain_timeout_s: float) -> None:
        end_by = time.monotonic() + longest

        def left() -> float:
            return max(_LAST_LOOK_S, end_by - time.monotonic())

        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        if self._orchestrator is not None:
            first = min(drain_timeout_s, longest)
            try:
                await asyncio.wait_for(self._orchestrator.drain(), first)
            except TimeoutError:
                # Never transfer ownership while a worker can still launch or bind.
                log.warning("shutdown: launches/stops still in progress after %.3gs", first)
                try:
                    await asyncio.wait_for(self._orchestrator.drain(), longest - first)
                except TimeoutError:
                    log.error(
                        "shutdown: gave up after %.3gs; the next start settles what is left",
                        longest,
                    )
                    await self._stop_telemetry(left())
                    return
        await self._stop_telemetry(left())
        if self._store is not None:
            self._store.close()
            self._store = None
        self._release_lock()
