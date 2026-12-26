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
from ballastd.ledger import CommitReading
from ballastd.orchestrator.attribution import (
    AttributedHold,
    group_of,
    is_current,
    measurable,
)
from ballastd.probes.protocol import (
    GpuMemory,
    GpuMemoryProbe,
    GpuProcessProbe,
    GpuVendor,
    MemInfo,
    MemInfoProbe,
    SwapCounters,
    SwapProbe,
    TargetProbe,
    TreeProbe,
    WorkloadUsage,
    WorkloadUsageProbe,
)
from ballastd.probes.usage import (
    AmdGpuReading,
    AmdGpuUsage,
    CgroupOf,
    SharedGpuReading,
    SharedGpuUsage,
    credited,
    in_scope,
)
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

__all__ = ["MemorySplit", "ProbeSweepSource", "SwapReading", "SweepReading", "SweepSource"]

_NO_HOLDS: Mapping[str, AttributedHold] = FrozenDict()


def _empty_usage() -> Mapping[str, Mapping[DomainId, int]]:
    return FrozenDict()


def _empty_held() -> Mapping[str, int]:
    return FrozenDict()


def _empty_split() -> Mapping[str, MemorySplit]:
    return FrozenDict()


def _empty_cache() -> Mapping[PoolId, int]:
    return FrozenDict()


@dataclass(frozen=True, slots=True)
class MemorySplit:
    """Where a workload's measured memory is, for people only (``None``: not known)."""

    gpu_bytes: int | None = None
    """What the GPU driver reports for its processes."""
    host_bytes: int | None = None
    """The working set of its cgroup."""
    mapped_file_bytes: int = 0
    """File pages it has mapped, which are not part of its usage."""
    swapped_bytes: int | None = None
    """Host memory of it that is in swap. Not in ``host_bytes``."""


@dataclass(frozen=True, slots=True)
class SwapReading:
    """Swap of the whole host. The counters only grow; ``None``: not known."""

    total_bytes: int
    used_bytes: int
    moved: SwapCounters | None = None


@dataclass(frozen=True, slots=True)
class SweepReading:
    available: Mapping[PoolId, int]
    usage: Mapping[str, Mapping[DomainId, int]] = field(default_factory=_empty_usage)
    held: Mapping[str, int] = field(default_factory=_empty_held)
    """Bytes each attributed reservation's target uses in the reservation's pool.
    One that could not be measured is absent (its reservation is held in full)."""
    split: Mapping[str, MemorySplit] = field(default_factory=_empty_split)
    """Per workload, for people only."""
    problem: str | None = None
    """Why unified-memory GPU usage may be missing from ``usage`` (``None``: complete)."""
    cache: Mapping[PoolId, int] = field(default_factory=_empty_cache)
    """File cache that is part of a pool's ``available``, for people only."""
    swap: SwapReading | None = None
    """For people only (``None``: this host has none, or it is not known)."""
    file_pages_in_usage: bool = False
    """``usage`` may include file pages that are available as well (macOS: ``ps`` cannot tell
    them apart), so it may not pay for what a workload that is loading still owes."""
    commit: CommitReading | None = None
    """The system's commit limit (Windows only), the lower of the two readings."""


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


def _commit_reading(before: MemInfo | None, after: MemInfo | None) -> CommitReading | None:
    if (
        before is None
        or after is None
        or before.commit_limit is None
        or before.commit_available is None
        or after.commit_limit is None
        or after.commit_available is None
    ):
        return None
    limit = min(before.commit_limit, after.commit_limit)
    return CommitReading(limit, min(before.commit_available, after.commit_available, limit))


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

    * RAM / unified pools: ``MemAvailable`` (capped at the pool's capacity).
      What workloads use is never reported as available as well, whatever
      ``MemAvailable`` says.
    * VRAM pools: the GPU whose ``vendor:index``, UUID or PCI bus id matches the
      pool's device selector; ``vram_total - reserved - used`` (capped).
    * Either is the lower of a reading before and one after usage was measured, so
      memory that moves meanwhile is never seen both as available and as used.
    * Usage: the workload's cgroup usage. A removed cgroup reports nothing; any
      other read failure fails the whole sweep (fail closed).
    * Device usage (with ``gpu_processes`` and ``cgroup_of``): each process's
      memory on a VRAM-pool GPU is attributed to the workload whose cgroup
      contains it, in that pool. Covers the vendors in ``process_vendors``: NVIDIA
      on Linux, every vendor on Windows. Others without per-process telemetry
      report no device usage; the charge then stays fully reserved.
    * AMD GPUs on Linux (with ``amd_gpus``): VRAM the same way, but memory that
      cannot be measured is left out (its charge stays held) instead of failing the
      sweep. GTT is system RAM and belongs to the host pool. It may include pinned
      process memory the cgroup is charged for as well, and nothing tells how much,
      so an owner's host usage is the larger of the two figures, never their sum.
      Figures that add up to more than the card has in use are not credited at all.
    * Unified-memory GPUs (with ``shared_gpus``): what each process allocated
      through the driver comes out of system RAM but is charged to no cgroup. It
      is added in the GPU's own domain of the host pool, as far as it was held
      both before and after the host memory was read
      (:meth:`~ballastd.probes.usage.SharedGpuUsage.around`).
    * Attributed reservations (with ``targets``): the same figures for the
      reservation's cgroup, or anonymous plus GPU memory for a single process. One
      whose path or PID leads to another instance by the end of the sweep is not
      measured.
    * With ``targets_share_pages`` (macOS), a process target's figure includes pages
      it may share with another target it was forked from. Adding up such figures
      could credit one page twice, so only the largest target is measured.
    * With ``trees`` (macOS), a process target is measured together with its descendants,
      by a probe that keeps targets and workloads apart itself. This replaces the rule above.
    * With ``commit_limited`` (Windows), the host's memory is read also without a host pool,
      as VRAM costs commit too.
    """

    def __init__(
        self,
        topology: Topology,
        meminfo: MemInfoProbe,
        usage: WorkloadUsageProbe,
        gpus: GpuMemoryProbe | None = None,
        *,
        gpu_processes: GpuProcessProbe | None = None,
        process_vendors: frozenset[GpuVendor] = frozenset({GpuVendor.NVIDIA}),
        cgroup_of: CgroupOf | None = None,
        shared_gpus: SharedGpuUsage | None = None,
        amd_gpus: AmdGpuUsage | None = None,
        targets: TargetProbe | None = None,
        targets_share_pages: bool = False,
        trees: TreeProbe | None = None,
        swap: SwapProbe | None = None,
        commit_limited: bool = False,
    ) -> None:
        self._topology = topology
        self._meminfo = meminfo
        self._usage = usage
        self._gpus = gpus
        self._gpu_processes = gpu_processes
        self._process_vendors = process_vendors
        self._cgroup_of = cgroup_of
        self._shared_gpus = shared_gpus
        self._amd_gpus = amd_gpus
        self._targets = targets
        self._targets_share_pages = targets_share_pages
        self._trees = trees
        self._swap = swap
        self._commit_limited = commit_limited
        # Device usage is reported in one domain of its pool; the engine maps it
        # onto whichever domain of that physical pool the workload is charged in.
        self._device_domain: dict[PoolId, DomainId] = {}
        for pool in topology.pools:
            domains = sorted(d.id for d in topology.domains if d.pool == pool.id)
            if pool.kind is PoolKind.VRAM and domains:
                self._device_domain[pool.id] = domains[0]
        host_pools = [p.id for p in topology.pools if p.kind is not PoolKind.VRAM]
        self._host_pool: PoolId | None = host_pools[0] if host_pools else None
        gtt = sorted(d.id for d in topology.domains if d.kind is DomainKind.GTT)
        self._has_gtt = bool(gtt)
        if self._host_pool is not None:
            hosts = [d.id for d in topology.domains if d.pool == self._host_pool]
            if hosts:
                self._device_domain[self._host_pool] = (gtt or hosts)[0]

    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] = _NO_HOLDS,
    ) -> SweepReading:
        before, devices, meminfo = self._observe()
        scopes = {w: p.cgroup_path for w, p in workloads.items() if p is not None}
        shared = SharedGpuReading()
        pages: dict[str, WorkloadUsage] = {}
        if self._shared_gpus is not None and self._host_pool is not None and (scopes or holds):
            shared, (usage, held) = self._shared_gpus.around(
                lambda: self._host_usage(workloads, holds, scopes, devices, pages)
            )
        else:
            usage, held = self._host_usage(workloads, holds, scopes, devices, pages)
        host = {w: sum(used.values()) for w, used in usage.items() if used}
        gpu = self._gpu_figures(scopes, shared, devices)
        self._add_shared_usage(scopes, holds, shared, usage, held, gpu=gpu)
        self._add_device_usage(scopes, holds, devices, usage, held, gpu=gpu)
        amd = self._read_amd(scopes, holds, devices, held)
        self._add_amd_split(amd, scopes, gpu)
        after, devices_after, meminfo_after = self._observe()
        available = {pool: min(free, after[pool]) for pool, free in before.items()}
        in_use = {
            pool: max(gpu.vram_used, devices_after[pool].vram_used)
            for pool, gpu in devices.items()
            if gpu.vendor is GpuVendor.AMD and self._amd_gpus is not None
        }
        cards = {devices[pool].index: pool for pool in in_use}
        self._add_amd_usage(amd, scopes, holds, usage, held, cards=cards, in_use=in_use)
        for pool in in_use if self._host_pool is None else (self._host_pool, *in_use):
            capacity = self._topology.pool(pool).capacity_bytes
            unused = max(0, capacity - self._used_by_workloads(usage, pool))
            available[pool] = min(available[pool], unused)
        confirmed = {rid: n for rid, n in held.items() if self._is_current(holds[rid])}
        cache = {}
        if self._host_pool is not None and meminfo is not None and meminfo_after is not None:
            cached, cached_after = meminfo.file_cache, meminfo_after.file_cache
            if cached is not None and cached_after is not None:
                cache[self._host_pool] = min(cached, cached_after, available[self._host_pool])
        split = {
            w: MemorySplit(gpu.get(w), host.get(w))
            if (seen := pages.get(w)) is None
            else MemorySplit(gpu.get(w), host.get(w), seen.mapped_file_bytes, seen.swapped_bytes)
            for w in workloads
        }
        return SweepReading(
            available,
            usage,
            confirmed,
            split,
            shared.problem,
            cache,
            self._swap_reading(meminfo_after),
            file_pages_in_usage=self._targets_share_pages,
            commit=_commit_reading(meminfo, meminfo_after),
        )

    def _swap_reading(self, meminfo: MemInfo | None) -> SwapReading | None:
        if self._swap is None or meminfo is None:
            return None
        if not meminfo.swap_total and not meminfo.swap_on_demand:
            return None
        try:
            moved: SwapCounters | None = self._swap.read_swap_counters()
        except ProbeError:
            moved = None
        return SwapReading(meminfo.swap_total, meminfo.swap_total - meminfo.swap_free, moved)

    def _observe(
        self,
    ) -> tuple[dict[PoolId, int], dict[PoolId, GpuMemory], MemInfo | None]:
        """What every pool has available now, the GPU behind each VRAM pool, and the
        figures of the host."""
        gpus = self._gpus.read_gpu_memory() if self._gpus is not None else ()
        needed = self._host_pool is not None or self._commit_limited
        meminfo = self._meminfo.read_meminfo() if needed else None
        host = 0 if meminfo is None else meminfo.mem_available
        available: dict[PoolId, int] = {}
        devices: dict[PoolId, GpuMemory] = {}
        for pool in self._topology.pools:
            free = host
            if pool.kind is PoolKind.VRAM:
                devices[pool.id] = gpu = self._match(pool, gpus)
                free = gpu.vram_available
            available[pool.id] = min(free, pool.capacity_bytes)
        return available, devices, meminfo

    def _gpu_figures(
        self,
        scopes: Mapping[str, str],
        shared: SharedGpuReading,
        devices: Mapping[PoolId, GpuMemory],
    ) -> dict[str, int]:
        """Zero for every bound workload, if its GPU memory can be told at all."""
        if shared.problem is not None:
            return {}
        told = (
            shared.present
            or (self._has_gtt and self._amd_gpus is not None)
            or any(self._has_process_telemetry(g.vendor) for g in devices.values())
        )
        return dict.fromkeys(scopes, 0) if told else {}

    def _host_usage(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold],
        scopes: Mapping[str, str],
        devices: Mapping[PoolId, GpuMemory],
        pages: dict[str, WorkloadUsage],
    ) -> tuple[dict[str, dict[DomainId, int]], dict[str, int]]:
        """Host memory of every workload and of every hold that can be measured now."""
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
            pages[workload_id] = reading
        return usage, self._held(scopes, holds, devices)

    def _is_current(self, hold: AttributedHold) -> bool:
        try:
            return self._targets is not None and is_current(hold.target, self._targets)
        except ProbeError:
            return False

    def _used_by_workloads(
        self, usage: Mapping[str, Mapping[DomainId, int]], pool_id: PoolId
    ) -> int:
        domains = {d.id for d in self._topology.domains if d.pool == pool_id}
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
        self,
        scopes: Mapping[str, str],
        holds: Mapping[str, AttributedHold],
        shared: SharedGpuReading,
        usage: dict[str, dict[DomainId, int]],
        held: dict[str, int],
        *,
        gpu: dict[str, int],
    ) -> None:
        """Give each process's unified-memory GPU use to one owner at most."""
        for process in shared.processes:
            owner = _owner(process.group, scopes)
            if owner is not None:
                if owner in gpu:
                    gpu[owner] += process.used_bytes
                domain = self._shared_domain(process.gpu)
                if domain is not None:
                    usage[owner][domain] = usage[owner].get(domain, 0) + process.used_bytes
            elif self._host_pool is not None:
                rid = _holder(process.pid, process.group, self._host_pool, holds, held)
                if rid is not None:
                    held[rid] += process.used_bytes

    def _has_process_telemetry(self, vendor: GpuVendor) -> bool:
        if vendor in self._process_vendors and self._gpu_processes is not None:
            return True
        return vendor is GpuVendor.AMD and self._amd_gpus is not None

    def _held(
        self,
        scopes: Mapping[str, str],
        holds: Mapping[str, AttributedHold],
        devices: Mapping[PoolId, GpuMemory],
    ) -> dict[str, int]:
        """Host memory of every attributed reservation that can be measured now.

        One in a VRAM pool starts at 0. GPU memory is added by ``_add_shared_usage``,
        ``_add_device_usage`` and ``_add_amd_usage``.
        """
        targets = self._targets
        if not holds or targets is None:
            return {}
        if self._trees is not None:
            processes = {r: h.target for r, h in holds.items() if isinstance(h.target, PidTarget)}
            try:
                return self._trees.read_trees(processes, tuple(scopes.values()))
            except ProbeError:
                return {}
        held: dict[str, int] = {}
        for rid, hold in measurable(scopes.values(), holds, lambda t: group_of(t, targets)).items():
            target = hold.target
            gpu = devices.get(hold.pool_id)
            if gpu is not None:
                if self._has_process_telemetry(gpu.vendor):
                    held[rid] = 0  # else there is no per-process telemetry
                continue
            try:
                if isinstance(target, CgroupTarget):
                    reading = self._usage.read_workload_usage(rid, target.cgroup_path)
                    held[rid] = sum(reading.usage.values())
                else:
                    held[rid] = targets.read_process_usage(target.pid, target.start_time_ticks)
            except ProbeError:  # it ended, or cannot be read
                continue
        if self._targets_share_pages and held:
            largest = max(held, key=lambda rid: (held[rid], rid))
            return {largest: held[largest]}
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
        *,
        gpu: dict[str, int],
    ) -> None:
        if self._gpu_processes is None or self._cgroup_of is None:
            return
        if not devices or not (scopes or held):
            return
        pool_of_device = {(g.vendor, g.index): pool for pool, g in devices.items()}
        if not any(g.vendor in self._process_vendors for g in devices.values()):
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
            if owner in gpu:
                gpu[owner] += row.used_bytes
            if pool_id not in self._device_domain:
                continue
            domain = self._device_domain[pool_id]
            usage[owner][domain] = usage[owner].get(domain, 0) + row.used_bytes

    def _read_amd(
        self,
        scopes: Mapping[str, str],
        holds: Mapping[str, AttributedHold],
        devices: Mapping[PoolId, GpuMemory],
        held: Mapping[str, int],
    ) -> AmdGpuReading:
        """AMD GPU memory of every workload and measured hold, if the topology has any."""
        has_amd = self._has_gtt or any(g.vendor is GpuVendor.AMD for g in devices.values())
        if self._amd_gpus is None or not has_amd:
            return AmdGpuReading()
        targets = [holds[rid].target for rid in held]
        return self._amd_gpus.read(
            [*scopes.values(), *(t.cgroup_path for t in targets if isinstance(t, CgroupTarget))],
            [t.pid for t in targets if isinstance(t, PidTarget)],
        )

    def _add_amd_split(
        self, reading: AmdGpuReading, scopes: Mapping[str, str], gpu: dict[str, int]
    ) -> None:
        """VRAM and GTT each owner provably holds; unknown if a process of it is."""
        figures: dict[str, tuple[list[tuple[int, bool]], list[tuple[int, bool]]]] = {}
        for process in reading.processes:
            owner = _owner(process.group, scopes)
            if owner is not None:
                vram, gtt = figures.setdefault(owner, ([], []))
                vram.append((process.vram_bytes, process.exact))
                gtt.append((process.gtt_bytes, process.exact))
        for owner, (vram, gtt) in figures.items():
            if owner in gpu:
                gpu[owner] += credited(vram) + credited(gtt)
        for group in reading.unmeasured.values():
            if (owner := _owner(group, scopes)) is not None:
                gpu.pop(owner, None)

    def _add_amd_usage(
        self,
        reading: AmdGpuReading,
        scopes: Mapping[str, str],
        holds: Mapping[str, AttributedHold],
        usage: dict[str, dict[DomainId, int]],
        held: dict[str, int],
        *,
        cards: Mapping[int, PoolId],
        in_use: Mapping[PoolId, int],
    ) -> None:
        """Give each process's VRAM and GTT on AMD GPUs to one owner at most.

        ``cards`` maps a card index to its pool, ``in_use`` a pool to its card's used VRAM.
        A reservation in a VRAM pool with a process that cannot be measured is
        itself not measured.
        """
        of_workload: dict[PoolId, dict[str, list[tuple[int, bool]]]] = {}
        of_hold: dict[str, list[tuple[int, bool]]] = {}
        for process in reading.processes:
            owner = _owner(process.group, scopes)
            for pool_id, used in (
                (cards.get(process.index), process.vram_bytes),
                (self._host_pool, process.gtt_bytes),
            ):
                if pool_id is None:
                    continue
                figure = (used, process.exact)
                if owner is not None:
                    of_workload.setdefault(pool_id, {}).setdefault(owner, []).append(figure)
                    continue
                rid = _holder(process.pid, process.group, pool_id, holds, held)
                if rid is not None:
                    of_hold.setdefault(rid, []).append(figure)
        for pool_id, owners in of_workload.items():
            limit = in_use.get(pool_id, self._topology.pool(pool_id).capacity_bytes)
            self._raise_usage(
                usage, pool_id, {o: credited(figures) for o, figures in owners.items()}, limit
            )
        for rid, figures in of_hold.items():
            held[rid] = max(held[rid], credited(figures))
        for pid, group in reading.unmeasured.items():
            for pool_id in in_use:
                rid = _holder(pid, group, pool_id, holds, held)
                if rid is not None:
                    del held[rid]

    def _raise_usage(
        self,
        usage: dict[str, dict[DomainId, int]],
        pool_id: PoolId,
        used: Mapping[str, int],
        limit: int,
    ) -> None:
        """Bring each workload's usage in one pool up to ``used``, where it is lower.

        If the pool's workloads would then use more than ``limit``, which is
        impossible, some memory was reported twice. Nothing tells which, so none of
        it is credited and the charges stay held.
        """
        if pool_id not in self._device_domain:
            return
        missing = {
            owner: max(0, amount - self._used_by_workloads({owner: usage[owner]}, pool_id))
            for owner, amount in used.items()
        }
        if self._used_by_workloads(usage, pool_id) + sum(missing.values()) > limit:
            return
        domain = self._device_domain[pool_id]
        for owner, amount in missing.items():
            if amount:
                usage[owner][domain] = usage[owner].get(domain, 0) + amount
