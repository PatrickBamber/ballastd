"""Building complete :class:`~ballastd.ledger.ProbeSweep` readings from probes.

A :class:`SweepSource` is synchronous (it may read ``/proc``, sysfs or NVML)
and is always called off the event loop. It reports availability for every
pool and usage for every workload and attributed reservation it is asked
about, from one pass.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.orchestrator.attribution import AttributedHold, measurable
from ballastd.probes.protocol import (
    GpuMemory,
    GpuMemoryProbe,
    GpuProcessProbe,
    GpuVendor,
    MemInfoProbe,
    ProcessUsageProbe,
    WorkloadUsageProbe,
)
from ballastd.probes.usage import CgroupOf, SharedGpuReading, SharedGpuUsage, in_scope
from ballastd.reservation import CgroupTarget, PidTarget
from ballastd.strict import FrozenDict
from ballastd.topology import (
    DomainId,
    DomainKind,
    MemoryPool,
    PoolId,
    PoolKind,
    Topology,
    normalize_device,
)

__all__ = ["ProbeSweepSource", "SweepReading", "SweepSource"]

_NO_HOLDS: Mapping[str, AttributedHold] = FrozenDict()


def _empty_usage() -> Mapping[str, Mapping[DomainId, int]]:
    return FrozenDict()


def _empty_held() -> Mapping[str, int]:
    return FrozenDict()


@dataclass(frozen=True, slots=True)
class SweepReading:
    available: Mapping[PoolId, int]
    usage: Mapping[str, Mapping[DomainId, int]] = field(default_factory=_empty_usage)
    held: Mapping[str, int] = field(default_factory=_empty_held)
    """Bytes each attributed reservation's target uses in the reservation's pool.
    One that could not be measured is absent (its reservation is held in full)."""


@runtime_checkable
class SweepSource(Protocol):
    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] = _NO_HOLDS,
    ) -> SweepReading:
        """Availability of every pool and usage of each listed workload, in one pass.

        Every listed workload must appear in ``usage``. A workload whose process
        is ``None`` (not yet bound) or whose cgroup verifiably no longer exists
        reports no usage; a usage that cannot be observed raises
        :class:`~ballastd.errors.ProbeError` (it is never reported as zero).
        A reservation in ``holds`` is client-chosen and must not be able to fail
        a sweep: if it cannot be measured it is left out of ``held``.
        """
        ...


def _owner(group: str, scopes: Mapping[str, str]) -> str | None:
    """The workload whose scope contains ``group`` (scopes may have sub-groups)."""
    for workload_id, scope in scopes.items():
        if in_scope(group, scope):
            return workload_id
    return None


def _holder(
    pid: int,
    group: str,
    pool_id: PoolId,
    holds: Mapping[str, AttributedHold],
    measured: Mapping[str, int],
) -> str | None:
    """The measured reservation of ``pool_id`` whose target this GPU process belongs to."""
    for rid in measured:
        hold = holds[rid]
        if hold.pool_id != pool_id:
            continue
        target = hold.target
        if isinstance(target, CgroupTarget):
            if in_scope(group, target.cgroup_path):
                return rid
        elif target.pid == pid:
            return rid
    return None


class ProbeSweepSource:
    """Default sweep source over the M1 probe protocols.

    * RAM / unified pools: ``MemAvailable`` (capped at the pool's capacity), the
      lower of a reading before and one after usage was measured, so memory that
      moves meanwhile is never seen both as available and as used. *Active* page
      cache is counted in both by the kernel; what workloads use is therefore
      never reported as available as well, whatever ``MemAvailable`` says.
    * VRAM pools: the GPU whose ``vendor:index``, UUID or PCI bus id matches the
      pool's device selector; ``vram_total - reserved - used`` (capped).
    * Usage: the workload's cgroup usage. A removed cgroup reports nothing; any
      other read failure fails the whole sweep (fail closed).
    * Device usage (with ``gpu_processes`` and ``cgroup_of``): each process's
      memory on a VRAM-pool GPU is attributed to the workload whose cgroup
      contains it, in that pool. Platforms without per-process telemetry
      (AMD) report no device usage; the charge then stays fully reserved.
    * Unified-memory GPUs (with ``shared_gpus``): what each process allocated
      through the driver comes out of system RAM but is charged to no cgroup. It
      is added in the GPU's own domain of the host pool, see
      :mod:`ballastd.probes.usage`.
    * Attributed reservations: the same figures for the reservation's cgroup, or
      anonymous plus GPU memory for a single process.
    """

    def __init__(
        self,
        topology: Topology,
        meminfo: MemInfoProbe,
        usage: WorkloadUsageProbe,
        gpus: GpuMemoryProbe | None = None,
        *,
        gpu_processes: GpuProcessProbe | None = None,
        cgroup_of: CgroupOf | None = None,
        shared_gpus: SharedGpuUsage | None = None,
        processes: ProcessUsageProbe | None = None,
    ) -> None:
        self._topology = topology
        self._meminfo = meminfo
        self._usage = usage
        self._gpus = gpus
        self._gpu_processes = gpu_processes
        self._cgroup_of = cgroup_of
        self._shared_gpus = shared_gpus
        self._processes = processes
        # Device usage is reported in one domain of its pool; the engine maps it
        # onto whichever domain of that physical pool the workload is charged in.
        self._device_domain: dict[PoolId, DomainId] = {}
        for pool in topology.pools:
            domains = sorted(d.id for d in topology.domains if d.pool == pool.id)
            if pool.kind is PoolKind.VRAM and domains:
                self._device_domain[pool.id] = domains[0]
        host_pools = [p.id for p in topology.pools if p.kind is not PoolKind.VRAM]
        self._host_pool: PoolId | None = host_pools[0] if host_pools else None

    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] = _NO_HOLDS,
    ) -> SweepReading:
        gpus = self._gpus.read_gpu_memory() if self._gpus is not None else ()
        mem_available = self._mem_available()
        available: dict[PoolId, int] = {}
        devices: dict[PoolId, GpuMemory] = {}
        for pool in self._topology.pools:
            if pool.kind is PoolKind.VRAM:
                devices[pool.id] = gpu = self._match(pool, gpus)
                free = gpu.vram_available
            else:
                free = mem_available
            available[pool.id] = min(free, pool.capacity_bytes)
        scopes = {w: p.cgroup_path for w, p in workloads.items() if p is not None}
        shared = SharedGpuReading()
        if self._shared_gpus is not None and self._host_pool is not None and (scopes or holds):
            shared = self._shared_gpus.read()
        usage: dict[str, dict[DomainId, int]] = {}
        for workload_id, process in workloads.items():
            usage[workload_id] = {}
            if process is None:
                continue
            try:
                reading = self._usage.read_workload_usage(workload_id, process.cgroup_path)
            except ScopeGone:
                continue
            usage[workload_id].update(reading.usage)
            self._add_shared_usage(process.cgroup_path, shared, usage[workload_id])
        held = self._held(scopes, holds, devices, shared)
        self._add_device_usage(scopes, holds, devices, usage, held)
        if self._host_pool is not None:
            capacity = self._topology.pool(self._host_pool).capacity_bytes
            after = min(self._mem_available(), capacity)
            unused = max(0, capacity - self._used_by_workloads(usage))
            available[self._host_pool] = min(available[self._host_pool], after, unused)
        return SweepReading(available, usage, held)

    def _mem_available(self) -> int:
        return 0 if self._host_pool is None else self._meminfo.read_meminfo().mem_available

    def _used_by_workloads(self, usage: Mapping[str, Mapping[DomainId, int]]) -> int:
        domains = {d.id for d in self._topology.domains if d.pool == self._host_pool}
        return sum(n for used in usage.values() for d, n in used.items() if d in domains)

    def _shared_domain(self, gpu: GpuMemory) -> DomainId | None:
        """The host-pool domain a unified-memory GPU's allocations are reported in."""
        devices = [
            d
            for d in self._topology.domains
            if d.pool == self._host_pool and d.kind is DomainKind.DEVICE
        ]
        for domain in devices:
            if domain.device is not None and normalize_device(domain.device) in gpu.selectors():
                return domain.id
        if devices:
            return devices[0].id
        return next((d.id for d in self._topology.domains if d.pool == self._host_pool), None)

    def _add_shared_usage(
        self, scope: str, shared: SharedGpuReading, usage: dict[DomainId, int]
    ) -> None:
        for process in shared.in_scope(scope):
            domain = self._shared_domain(process.gpu)
            if domain is not None:
                usage[domain] = usage.get(domain, 0) + process.used_bytes

    def _held(
        self,
        scopes: Mapping[str, str],
        holds: Mapping[str, AttributedHold],
        devices: Mapping[PoolId, GpuMemory],
        shared: SharedGpuReading,
    ) -> dict[str, int]:
        """Usage of every attributed reservation that can be measured now.

        One in a VRAM pool starts at 0; its rows are added by ``_add_device_usage``.
        """
        cgroup_of = self._cgroup_of
        if not holds or cgroup_of is None:
            return {}
        held: dict[str, int] = {}
        for rid, hold in measurable(scopes.values(), holds, cgroup_of).items():
            target = hold.target
            gpu = devices.get(hold.pool_id)
            if gpu is not None and (
                self._gpu_processes is None or gpu.vendor is not GpuVendor.NVIDIA
            ):
                continue  # no per-process telemetry
            try:
                if gpu is not None:
                    if isinstance(target, PidTarget) and self._processes is not None:
                        # The PID in a device row must still be this very process.
                        self._processes.read_process_usage(target.pid, target.start_time_ticks)
                    held[rid] = 0
                elif isinstance(target, CgroupTarget):
                    reading = self._usage.read_workload_usage(rid, target.cgroup_path)
                    held[rid] = sum(reading.usage.values()) + shared.scope_bytes(target.cgroup_path)
                elif self._processes is not None:
                    used = self._processes.read_process_usage(target.pid, target.start_time_ticks)
                    held[rid] = used + shared.pid_bytes(target.pid)
            except ScopeGone:
                if gpu is None:
                    held[rid] = 0
            except ProbeError:
                continue
        return held

    @staticmethod
    def _match(pool: MemoryPool, gpus: tuple[GpuMemory, ...]) -> GpuMemory:
        assert pool.device is not None  # noqa: S101 - enforced by MemoryPool
        match = [g for g in gpus if g.matches(pool.device)]
        if len(match) != 1:
            raise ProbeError(f"pool {pool.id}: no unique GPU matches {pool.device!r}")
        if match[0].shared_memory:
            raise ProbeError(f"pool {pool.id}: {pool.device!r} has no dedicated VRAM")
        return match[0]

    def _add_device_usage(
        self,
        scopes: Mapping[str, str],
        holds: Mapping[str, AttributedHold],
        devices: Mapping[PoolId, GpuMemory],
        usage: dict[str, dict[DomainId, int]],
        held: dict[str, int],
    ) -> None:
        if self._gpu_processes is None or self._cgroup_of is None:
            return
        if not devices or not (scopes or held):
            return
        pool_of_device = {(g.vendor, g.index): pool for pool, g in devices.items()}
        if not any(g.vendor is GpuVendor.NVIDIA for g in devices.values()):
            return
        groups: dict[int, str | None] = {}
        for row in self._gpu_processes.read_gpu_process_memory():
            pool_id = pool_of_device.get((row.vendor, row.index))
            if pool_id is None or row.used_bytes == 0:
                continue
            if row.used_bytes is None:  # unknown is not zero
                raise ProbeError(f"pool {pool_id}: compute memory unavailable")
            if row.pid not in groups:
                groups[row.pid] = self._cgroup_of(row.pid)
            group = groups[row.pid]
            if group is None:
                continue
            owner = _owner(group, scopes)
            if owner is None:
                rid = _holder(row.pid, group, pool_id, holds, held)
                if rid is not None:
                    held[rid] += row.used_bytes
                continue  # otherwise not ours: already reflected in the pool's availability
            if pool_id not in self._device_domain:
                continue
            domain = self._device_domain[pool_id]
            usage[owner][domain] = usage[owner].get(domain, 0) + row.used_bytes
