"""Unified-memory GPU usage: system RAM that no cgroup is charged for.

On a unified-memory GPU (e.g. the GB10 of DGX Spark) ``cudaMalloc`` takes pages
from system RAM, so ``MemAvailable`` falls, but the kernel charges them to no
cgroup: ``memory.current`` of the allocating scope does not move. NVML does
report them per process. The two figures are disjoint, so what a scope really
uses is their sum::

    usage(scope) = max(0, memory.current - inactive_file)
                 + sum(NVML used memory of every process in the scope)

:class:`SharedGpuUsage` supplies the second term for workloads, reservations and
``ballast calibrate`` alike. It counts only GPUs the driver reports *without*
dedicated memory: VRAM of a discrete GPU is not system RAM and never belongs to
a unified or RAM pool.

Unlike the VRAM path of a sweep it never fails. No GPU, no driver, or ``[N/A]``
for a process just means that memory goes unattributed. That is the safe side:
usage only ever *lowers* what a workload or reservation still owes, so missing
usage keeps more of the charge held.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TypeVar

from ballastd.errors import ProbeError
from ballastd.probes.protocol import GpuMemory, GpuMemoryProbe, GpuProcessProbe

__all__ = ["CgroupOf", "SharedGpuProcess", "SharedGpuReading", "SharedGpuUsage", "in_scope"]

log = logging.getLogger("ballastd")

#: ``pid -> cgroup path`` of a live process, or ``None`` if it no longer exists.
CgroupOf = Callable[[int], str | None]

_T = TypeVar("_T")


def in_scope(group: str, scope: str) -> bool:
    """Is cgroup ``group`` the scope itself or one of its descendants?"""
    return group == scope or group.startswith(scope + "/")


@dataclass(frozen=True, slots=True)
class SharedGpuProcess:
    """System RAM one process holds through one unified-memory GPU."""

    pid: int
    group: str
    gpu: GpuMemory
    used_bytes: int


@dataclass(frozen=True, slots=True)
class SharedGpuReading:
    processes: tuple[SharedGpuProcess, ...] = ()
    problem: str | None = None
    """Why some memory may be missing (``None``: every process was accounted for)."""

    def in_scope(self, scope: str) -> tuple[SharedGpuProcess, ...]:
        return tuple(p for p in self.processes if in_scope(p.group, scope))

    def scope_bytes(self, scope: str) -> int:
        return sum(p.used_bytes for p in self.in_scope(scope))

    def lower_of(self, other: SharedGpuReading) -> SharedGpuReading:
        """What every process held in *both* readings (in the same cgroup)."""
        then = {(p.pid, p.group, p.gpu.index): p.used_bytes for p in other.processes}
        kept = (
            replace(p, used_bytes=min(p.used_bytes, then.get((p.pid, p.group, p.gpu.index), 0)))
            for p in self.processes
        )
        return SharedGpuReading(
            tuple(p for p in kept if p.used_bytes), self.problem or other.problem
        )


class SharedGpuUsage:
    def __init__(
        self, gpus: GpuMemoryProbe, processes: GpuProcessProbe, cgroup_of: CgroupOf
    ) -> None:
        self._gpus = gpus
        self._processes = processes
        self._cgroup_of = cgroup_of
        self._inventory: tuple[GpuMemory, ...] | None = None
        self._last_problem: str | None = None

    def read(self) -> SharedGpuReading:
        """Every live process on a unified-memory GPU, with its cgroup. Never raises."""
        try:
            reading = self._read()
        except ProbeError as exc:
            reading = SharedGpuReading(problem=str(exc))
        if reading.problem != self._last_problem:
            self._last_problem = reading.problem
            if reading.problem is not None:
                log.warning(
                    "unified-memory GPU usage is incomplete (%s); "
                    "the memory it misses stays charged in full",
                    reading.problem,
                )
        return reading

    def around(self, read_host: Callable[[], _T]) -> tuple[SharedGpuReading, _T]:
        """GPU memory held both before and after ``read_host()``, and its result.

        A job can free GPU memory and allocate host memory between two reads.
        Added up, a single GPU reading and a later host reading would then report
        memory that never existed at one time, and so create headroom. What was
        held on both sides of the host reading was there during it.
        """
        before = self.read()
        host = read_host()
        return (before.lower_of(self.read()) if before.processes else before), host

    def _shared(self) -> dict[tuple[str, int], GpuMemory]:
        if self._inventory is None:
            found = self._gpus.read_gpu_memory()
            if found:  # the kind of a GPU never changes; "no GPU" may (driver still loading)
                self._inventory = found
        return {(g.vendor.value, g.index): g for g in self._inventory or () if g.shared_memory}

    def _read(self) -> SharedGpuReading:
        shared = self._shared()
        if not shared:
            return SharedGpuReading()
        rows: list[SharedGpuProcess] = []
        problem: str | None = None
        for row in self._processes.read_gpu_process_memory():
            gpu = shared.get((row.vendor.value, row.index))
            if gpu is None or row.used_bytes == 0:
                continue
            if row.used_bytes is None:
                problem = "the driver reports no memory figure for some processes"
                continue
            try:
                group = self._cgroup_of(row.pid)
            except ProbeError as exc:
                problem = str(exc)
                continue
            if group is not None:
                rows.append(SharedGpuProcess(row.pid, group, gpu, row.used_bytes))
        return SharedGpuReading(tuple(rows), problem)
