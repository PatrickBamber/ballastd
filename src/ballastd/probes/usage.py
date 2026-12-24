"""Unified-memory GPU usage: system RAM that no cgroup is charged for.

On a unified-memory GPU (e.g. the GB10 of DGX Spark) ``cudaMalloc`` takes pages
from system RAM, so ``MemAvailable`` falls, but the kernel charges them to no
cgroup: ``memory.current`` of the allocating scope does not move. NVML does
report them per process. The two figures are disjoint, so what a scope really
uses is their sum::

    usage(scope) = max(0, memory.current - inactive_file - active_file)
                 + sum(NVML used memory of every process in the scope)

:class:`SharedGpuUsage` supplies the second term for workloads, reservations and
``ballast calibrate`` alike. It counts only GPUs the driver reports *without*
dedicated memory: VRAM of a discrete GPU is not system RAM and never belongs to
a unified or RAM pool.

Unlike the VRAM path of a sweep it never fails. No GPU, no driver, or ``[N/A]``
for a process just means that memory goes unattributed. That is the safe side:
usage only ever *lowers* what a workload or reservation still owes, so missing
usage keeps more of the charge held.

:class:`AmdGpuUsage` does the same for the VRAM and GTT of AMD GPUs, from DRM
fdinfo (:mod:`ballastd.probes.drm_fdinfo`) with ``amd-smi`` as a fallback.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TypeVar

from ballastd.errors import ProbeError
from ballastd.probes.amd_smi import AmdSmi
from ballastd.probes.drm_fdinfo import DrmFdinfoProbe
from ballastd.probes.protocol import GpuMemory, GpuMemoryProbe, GpuProcessProbe

__all__ = [
    "AmdGpuProcess",
    "AmdGpuReading",
    "AmdGpuUsage",
    "CgroupOf",
    "ScopePids",
    "SharedGpuProcess",
    "SharedGpuReading",
    "SharedGpuUsage",
    "credited",
    "in_scope",
]

log = logging.getLogger("ballastd")

_RETRY_WITHIN_S = 2.0
"""A driver that failed is asked once more, if the first try failed within this time.
One that timed out is not: a second wait would make the sweep too old."""

#: ``pid -> cgroup path`` of a live process, or ``None`` if it no longer exists.
CgroupOf = Callable[[int], str | None]
ScopePids = Callable[[str], Iterable[int]]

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
    present: bool = False
    """This host has a unified-memory GPU whose processes were asked for."""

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
            tuple(p for p in kept if p.used_bytes),
            self.problem or other.problem,
            self.present or other.present,
        )


class SharedGpuUsage:
    def __init__(
        self,
        gpus: GpuMemoryProbe,
        processes: GpuProcessProbe,
        cgroup_of: CgroupOf,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._gpus = gpus
        self._processes = processes
        self._cgroup_of = cgroup_of
        self._clock = clock
        self._inventory: tuple[GpuMemory, ...] | None = None
        self._last_problem: str | None = None

    def read(self) -> SharedGpuReading:
        """Every live process on a unified-memory GPU, with its cgroup. Never raises."""
        started = self._clock()
        try:
            try:
                reading = self._read()
            except ProbeError:
                if self._clock() - started > _RETRY_WITHIN_S:
                    raise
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
        return SharedGpuReading(tuple(rows), problem, present=True)


@dataclass(frozen=True, slots=True)
class AmdGpuProcess:
    """What one process holds on one AMD GPU."""

    pid: int
    group: str
    index: int
    vram_bytes: int
    gtt_bytes: int
    exact: bool = True
    """From fdinfo, with every DRM client counted once. ``amd-smi`` figures are not
    exact: they may contain duplicates, also of what another process reports."""


def _no_groups() -> Mapping[int, str]:
    return {}


@dataclass(frozen=True, slots=True)
class AmdGpuReading:
    processes: tuple[AmdGpuProcess, ...] = ()
    unmeasured: Mapping[int, str] = field(default_factory=_no_groups)
    """``pid -> cgroup path`` of the processes whose memory (or part of it) is unknown."""


def credited(figures: Iterable[tuple[int, bool]]) -> int:
    """What the ``(bytes, exact)`` figures of one owner prove it holds in one pool.

    Exact figures are disjoint and add up. The others may repeat each other or an
    exact one, so only the largest counts, and only beyond the exact sum.
    """
    exact = largest = 0
    for used, is_exact in figures:
        if is_exact:
            exact += used
        else:
            largest = max(largest, used)
    return max(exact, largest)


class AmdGpuUsage:
    """VRAM and GTT of the processes in given scopes, on every AMD GPU.

    Only the processes asked about are inspected. A DRM client that several of them
    hold (a descriptor inherited across ``fork``) is counted for the first alone.
    """

    def __init__(
        self,
        cards: GpuMemoryProbe,
        fdinfo: DrmFdinfoProbe,
        smi: AmdSmi | None,
        *,
        cgroup_of: CgroupOf,
        scope_pids: ScopePids,
    ) -> None:
        self._cards = cards
        self._fdinfo = fdinfo
        self._smi = smi
        self._cgroup_of = cgroup_of
        self._scope_pids = scope_pids
        self._incomplete = False

    def read(self, scopes: Iterable[str], pids: Iterable[int] = ()) -> AmdGpuReading:
        """GPU memory of every process in ``scopes`` and of ``pids``. Never raises.

        The cgroup of a process is looked up after its memory was read, so a PID
        that passed to a process elsewhere is not credited to the scope.
        """
        wanted = set(pids)
        for scope in scopes:
            try:
                wanted.update(self._scope_pids(scope))
            except ProbeError:
                continue
        found, unknown = self._measure(sorted(wanted))
        groups = {pid: self._group(pid) for pid in {p.pid for p in found} | unknown}
        processes = tuple(
            replace(p, group=group) for p in found if (group := groups[p.pid]) is not None
        )
        unmeasured = {pid: group for pid in unknown if (group := groups[pid]) is not None}
        if bool(unmeasured) != self._incomplete:
            self._incomplete = bool(unmeasured)
            if unmeasured:
                log.warning(
                    "AMD GPU usage is incomplete (cannot measure %d process(es), e.g. %d; "
                    "DRM fdinfo needs ptrace access); the memory it misses stays charged in full",
                    len(unmeasured),
                    min(unmeasured),
                )
        return AmdGpuReading(processes, unmeasured)

    def _group(self, pid: int) -> str | None:
        try:
            return self._cgroup_of(pid)
        except ProbeError:
            return None

    def _measure(self, pids: list[int]) -> tuple[list[AmdGpuProcess], set[int]]:
        """What each process holds (its cgroup left empty), and which are unknown."""
        if not pids:
            return [], set()
        try:
            cards = {
                card.pci_bus_id.lower(): card
                for card in self._cards.read_gpu_memory()
                if card.pci_bus_id is not None
            }
        except ProbeError:
            return [], set(pids)
        found: list[AmdGpuProcess] = []
        unknown: set[int] = set()
        counted: set[tuple[str, int]] = set()
        for pid in pids:
            clients = self._fdinfo.read_clients(pid)
            if clients is None:
                unknown.add(pid)
                continue
            for client in clients:
                card = cards.get(client.pdev)
                if card is None:
                    unknown.add(pid)
                elif client.key not in counted:
                    counted.add(client.key)
                    found.append(
                        AmdGpuProcess(pid, "", card.index, client.vram_bytes, client.gtt_bytes)
                    )
        fallback = self._from_smi(unknown, cards, found)
        return found + fallback, unknown - {p.pid for p in fallback}

    def _from_smi(
        self, pids: set[int], cards: Mapping[str, GpuMemory], exact: list[AmdGpuProcess]
    ) -> list[AmdGpuProcess]:
        """``amd-smi`` figures, each at most what its card has in use beyond ``exact``."""
        rows = self._smi.read_processes(pids) if self._smi is not None else None
        found: list[AmdGpuProcess] = []
        for row in rows or ():
            card = cards.get(row.pdev)
            if card is None:
                continue
            others = [p for p in exact if p.index == card.index]
            vram = max(0, card.vram_used - sum(p.vram_bytes for p in others))
            gtt = max(0, (card.gtt_used or 0) - sum(p.gtt_bytes for p in others))
            found.append(
                AmdGpuProcess(
                    row.pid,
                    "",
                    card.index,
                    min(row.vram_bytes, vram),
                    min(row.gtt_bytes, gtt),
                    exact=False,
                )
            )
        return found
