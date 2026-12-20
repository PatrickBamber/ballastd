"""Building complete :class:`~ballastd.ledger.ProbeSweep` readings from probes.

A :class:`SweepSource` is synchronous (it may read ``/proc``, sysfs or NVML)
and is always called off the event loop. It reports availability for every
pool and usage for every workload it is asked about, from one pass.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.probes.protocol import (
    GpuMemory,
    GpuMemoryProbe,
    GpuProcessProbe,
    GpuVendor,
    MemInfoProbe,
    WorkloadUsageProbe,
)
from ballastd.strict import FrozenDict
from ballastd.topology import DomainId, MemoryPool, PoolId, PoolKind, Topology

__all__ = ["ProbeSweepSource", "SweepReading", "SweepSource"]

#: ``pid -> cgroup path`` of a live process, or ``None`` if it no longer exists.
CgroupOf = Callable[[int], str | None]


def _empty_usage() -> Mapping[str, Mapping[DomainId, int]]:
    return FrozenDict()


@dataclass(frozen=True, slots=True)
class SweepReading:
    available: Mapping[PoolId, int]
    usage: Mapping[str, Mapping[DomainId, int]] = field(default_factory=_empty_usage)


@runtime_checkable
class SweepSource(Protocol):
    def read(self, workloads: Mapping[str, ProcessIdentity | None]) -> SweepReading:
        """Availability of every pool and usage of each listed workload, in one pass.

        Every listed workload must appear in ``usage``. A workload whose process
        is ``None`` (not yet bound) or whose cgroup verifiably no longer exists
        reports no usage; a usage that cannot be observed raises
        :class:`~ballastd.errors.ProbeError` (it is never reported as zero).
        """
        ...


def _owner(group: str, scopes: Mapping[str, str]) -> str | None:
    """The workload whose scope contains ``group`` (scopes may have sub-groups)."""
    for workload_id, scope in scopes.items():
        if group == scope or group.startswith(scope + "/"):
            return workload_id
    return None


class ProbeSweepSource:
    """Default sweep source over the M1 probe protocols.

    * RAM / unified pools: ``MemAvailable`` (capped at the pool's capacity).
    * VRAM pools: the GPU whose ``vendor:index``, UUID or PCI bus id matches the
      pool's device selector; ``vram_total - reserved - used`` (capped).
    * Usage: the workload's cgroup usage. A removed cgroup reports nothing; any
      other read failure fails the whole sweep (fail closed).
    * Device usage (with ``gpu_processes`` and ``cgroup_of``): each process's
      memory on a VRAM-pool GPU is attributed to the workload whose cgroup
      contains it, in that pool. Platforms without per-process telemetry
      (AMD) report no device usage; the charge then stays fully reserved.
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
    ) -> None:
        self._topology = topology
        self._meminfo = meminfo
        self._usage = usage
        self._gpus = gpus
        self._gpu_processes = gpu_processes
        self._cgroup_of = cgroup_of
        # Device usage is reported in one domain of its pool; the engine maps it
        # onto whichever domain of that physical pool the workload is charged in.
        self._device_domain: dict[PoolId, DomainId] = {}
        for pool in topology.pools:
            domains = sorted(d.id for d in topology.domains if d.pool == pool.id)
            if pool.kind is PoolKind.VRAM and domains:
                self._device_domain[pool.id] = domains[0]

    def read(self, workloads: Mapping[str, ProcessIdentity | None]) -> SweepReading:
        gpus = self._gpus.read_gpu_memory() if self._gpus is not None else ()
        need_meminfo = any(p.kind is not PoolKind.VRAM for p in self._topology.pools)
        mem_available = self._meminfo.read_meminfo().mem_available if need_meminfo else 0
        available: dict[PoolId, int] = {}
        devices: dict[PoolId, GpuMemory] = {}
        for pool in self._topology.pools:
            if pool.kind is PoolKind.VRAM:
                devices[pool.id] = gpu = self._match(pool, gpus)
                free = gpu.vram_available
            else:
                free = mem_available
            available[pool.id] = min(free, pool.capacity_bytes)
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
        self._add_device_usage(workloads, devices, usage)
        return SweepReading(available, usage)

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
        workloads: Mapping[str, ProcessIdentity | None],
        devices: Mapping[PoolId, GpuMemory],
        usage: dict[str, dict[DomainId, int]],
    ) -> None:
        scopes = {w: p.cgroup_path for w, p in workloads.items() if p is not None}
        if not devices or not scopes or self._gpu_processes is None or self._cgroup_of is None:
            return
        pool_of_device = {(g.vendor, g.index): pool for pool, g in devices.items()}
        if not any(g.vendor is GpuVendor.NVIDIA for g in devices.values()):
            return
        groups: dict[int, str | None] = {}
        for row in self._gpu_processes.read_gpu_process_memory():
            pool_id = pool_of_device.get((row.vendor, row.index))
            if pool_id is None or pool_id not in self._device_domain or not row.used_bytes:
                continue
            if row.pid not in groups:
                groups[row.pid] = self._cgroup_of(row.pid)
            group = groups[row.pid]
            owner = None if group is None else _owner(group, scopes)
            if owner is None:
                continue  # not ours: already reflected in the pool's availability
            domain = self._device_domain[pool_id]
            usage[owner][domain] = usage[owner].get(domain, 0) + row.used_bytes
