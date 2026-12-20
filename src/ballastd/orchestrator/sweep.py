"""Building complete :class:`~ballastd.ledger.ProbeSweep` readings from probes.

A :class:`SweepSource` is synchronous (it may read ``/proc``, sysfs or NVML)
and is always called off the event loop. It reports availability for every
pool and usage for every workload it is asked about, from one pass.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ballastd.errors import ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.probes.protocol import (
    GpuMemory,
    GpuMemoryProbe,
    MemInfoProbe,
    WorkloadUsageProbe,
)
from ballastd.strict import FrozenDict
from ballastd.topology import DomainId, PoolId, PoolKind, Topology, normalize_device

__all__ = ["ProbeSweepSource", "SweepReading", "SweepSource"]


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

        A workload whose process is ``None`` (not yet bound) or whose cgroup no
        longer exists reports no usage.
        """
        ...


def _gpu_selectors(gpu: GpuMemory) -> set[str]:
    selectors = {normalize_device(f"{gpu.vendor.value}:{gpu.index}")}
    if gpu.uuid is not None:
        selectors.add(normalize_device(gpu.uuid))
    if gpu.pci_bus_id is not None:
        selectors.add(normalize_device(gpu.pci_bus_id))
    return selectors


class ProbeSweepSource:
    """Default sweep source over the M1 probe protocols.

    * RAM / unified pools: ``MemAvailable`` (capped at the pool's capacity).
    * VRAM pools: the GPU whose ``vendor:index``, UUID or PCI bus id matches the
      pool's device selector; ``vram_total - reserved - used`` (capped).
    * Usage: the workload's cgroup usage. A missing cgroup reports nothing.
    """

    def __init__(
        self,
        topology: Topology,
        meminfo: MemInfoProbe,
        usage: WorkloadUsageProbe,
        gpus: GpuMemoryProbe | None = None,
    ) -> None:
        self._topology = topology
        self._meminfo = meminfo
        self._usage = usage
        self._gpus = gpus

    def read(self, workloads: Mapping[str, ProcessIdentity | None]) -> SweepReading:
        gpus = self._gpus.read_gpu_memory() if self._gpus is not None else ()
        need_meminfo = any(p.kind is not PoolKind.VRAM for p in self._topology.pools)
        mem_available = self._meminfo.read_meminfo().mem_available if need_meminfo else 0
        available: dict[PoolId, int] = {}
        for pool in self._topology.pools:
            if pool.kind is PoolKind.VRAM:
                assert pool.device is not None  # noqa: S101 - enforced by MemoryPool
                wanted = normalize_device(pool.device)
                match = [g for g in gpus if wanted in _gpu_selectors(g)]
                if len(match) != 1:
                    raise ProbeError(f"pool {pool.id}: no unique GPU matches {pool.device!r}")
                free = match[0].vram_available
            else:
                free = mem_available
            available[pool.id] = min(free, pool.capacity_bytes)
        usage: dict[str, Mapping[DomainId, int]] = {}
        for workload_id, process in workloads.items():
            if process is None:
                usage[workload_id] = {}
                continue
            try:
                reading = self._usage.read_workload_usage(workload_id, process.cgroup_path)
            except ProbeError:
                usage[workload_id] = {}
            else:
                usage[workload_id] = dict(reading.usage)
        return SweepReading(available, usage)
