"""Probe protocols and the data they return.

Each source of truth gets its own narrow protocol so implementations stay
independent and individually fakeable:

======================  ==============================================  =========
Protocol                Source                                          Impl.
======================  ==============================================  =========
``MemInfoProbe``        ``/proc/meminfo``                               M2
``PressureProbe``       ``/proc/pressure/memory`` (PSI)                 M2
``RefaultProbe``        ``/proc/vmstat`` workingset/major faults        M2
``GpuMemoryProbe``      NVML (NVIDIA) or AMD sysfs (``mem_info_*``)     M2
``WorkloadUsageProbe``  per-workload cgroup working set,                M2
                        ``memory.current - inactive_file - active_file``
``GpuProcessProbe``     NVML per-process device memory (dedicated       M2
                        VRAM, or unified memory outside the cgroup)
``CgroupProbe``         cgroup v2 ``cgroup.events`` ``populated``,      M2
                        ``memory.stat`` user pages, scope removal
======================  ==============================================  =========

On Windows ``GlobalMemoryStatusEx``, Job Objects and PDH counters stand in for
them (``windows_memory``, ``windows_jobs``, ``windows_gpu``).

A daemon sweep reads pool availability (meminfo/GPU) and every launched
workload's usage at one instant and hands the result to the ledger as one
:class:`ballastd.ledger.ProbeSweep`.

Release verification is **cgroup-scoped**: a workload's memory is released
only when its cgroup is no longer populated (no process left, including
orphaned worker children), not when its main PID exits, *and* the empty scope
no longer holds user pages (see :class:`ScopeState`).

All byte quantities are integer bytes; pressure averages are percentages.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from enum import StrEnum
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

from pydantic import BeforeValidator, Field, model_validator
from pydantic.types import Strict

from ballastd.lease import CgroupPath
from ballastd.reservation import PidTarget
from ballastd.strict import ByteCount, FrozenMap, Identifier, SafeText, StrictModel, enum_input
from ballastd.topology import normalize_device

__all__ = [
    "BreachReporter",
    "CgroupProbe",
    "GpuMemory",
    "GpuMemoryProbe",
    "GpuProcessMemory",
    "GpuProcessProbe",
    "GpuVendor",
    "HostPressure",
    "HostPressureProbe",
    "HostSignal",
    "MemInfo",
    "MemInfoProbe",
    "MemoryPressure",
    "PressureLevel",
    "PressureProbe",
    "PressureStall",
    "ProgramProbe",
    "ProgramUsage",
    "RefaultCounters",
    "RefaultProbe",
    "ScopeMemory",
    "ScopeState",
    "SwapCounters",
    "SwapProbe",
    "SystemPressure",
    "SystemPressureProbe",
    "TargetProbe",
    "TreeProbe",
    "WorkloadUsage",
    "WorkloadUsageProbe",
]

_Count = Annotated[int, Strict(), Field(ge=0)]
_WholePercent = Annotated[int, Strict(), Field(ge=0, le=100)]
_Percent = Annotated[float, Strict(), Field(ge=0, le=100)]


class MemInfo(StrictModel):
    mem_total: ByteCount
    mem_available: ByteCount
    swap_total: ByteCount
    swap_free: ByteCount
    swap_on_demand: Annotated[bool, Strict()] = False
    """The system makes swap files as it needs them (macOS), so a ``swap_total`` of 0 is a
    figure. Elsewhere it means that there is no swap."""
    file_cache: ByteCount | None = None
    """``Inactive(file)`` on Linux: file cache the kernel gives back first, already part
    of ``mem_available``. ``None`` elsewhere. For people only."""
    commit_limit: ByteCount | None = None
    """Windows: what may be committed at most (RAM plus page files). ``None`` elsewhere."""
    commit_available: ByteCount | None = None

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        if self.mem_available > self.mem_total:
            raise ValueError("mem_available exceeds mem_total")
        if self.swap_free > self.swap_total:
            raise ValueError("swap_free exceeds swap_total")
        if (self.commit_limit is None) != (self.commit_available is None):
            raise ValueError("commit_limit and commit_available go together")
        if (self.commit_available or 0) > (self.commit_limit or 0):
            raise ValueError("commit_available exceeds commit_limit")
        return self


class PressureStall(StrictModel):
    """One PSI line (``some`` or ``full``)."""

    avg10: _Percent
    avg60: _Percent
    avg300: _Percent
    total_us: _Count


class MemoryPressure(StrictModel):
    some: PressureStall
    full: PressureStall


PressureLevel = Literal["normal", "warning", "critical"]


class SystemPressure(StrictModel):
    """What the system itself says about its memory (macOS has no PSI)."""

    level: PressureLevel
    available_percent: _WholePercent


HostSignal = Literal["level", "segments", "swap", "swapfiles", "swapouts", "disk", "processes"]
"""What the guard of a host without PSI looks at."""


class HostPressure(StrictModel):
    """The state of the memory of a macOS host, in one reading.

    A figure that is ``None`` was not read. ``errors`` then says why, or the signal is in
    ``unsupported``: this version of the system does not offer it. Never zero instead."""

    level: PressureLevel | None = None
    available_percent: _WholePercent | None = None
    mem_total: ByteCount
    mem_available: ByteCount | None = None
    compressor_bytes: ByteCount | None = None
    """Physical memory that the compressor occupies."""
    segments_used: _Count | None = None
    segments_limit: _Count | None = None
    swap_total: ByteCount | None = None
    swap_used: ByteCount | None = None
    swapfiles: _Count | None = None
    swapped_out_bytes: ByteCount | None = None
    """Written to swap since the start. It only grows."""
    vm_free: ByteCount | None = None
    """Free space for this user on the volume that holds the swap files."""
    vm_total: ByteCount | None = None
    errors: FrozenMap[HostSignal, SafeText] = Field(default_factory=dict)
    unsupported: tuple[HostSignal, ...] = ()


class ProgramUsage(StrictModel):
    """All processes of one program name. ``rss_bytes`` is a sum and so an upper bound: forked
    processes share pages."""

    name: SafeText
    rss_bytes: ByteCount
    processes: _Count


class RefaultCounters(StrictModel):
    """Monotonic counters from ``/proc/vmstat``; callers diff successive samples."""

    workingset_refault_anon: _Count
    workingset_refault_file: _Count
    pgmajfault: _Count


class SwapCounters(StrictModel):
    """Monotonic, in bytes, since the host started."""

    in_bytes: ByteCount
    out_bytes: ByteCount


class GpuVendor(StrEnum):
    NVIDIA = "nvidia"
    AMD = "amd"
    APPLE = "apple"
    """The integrated GPU of Apple Silicon (always unified memory)."""
    INTEL = "intel"


class GpuMemory(StrictModel):
    vendor: Annotated[GpuVendor, Field(strict=False), BeforeValidator(enum_input)]
    index: _Count
    uuid: SafeText | None = None
    pci_bus_id: SafeText | None = None
    name: SafeText | None = None
    """Marketing name (e.g. ``NVIDIA GB10``), when the driver reports one."""
    shared_memory: bool = False
    """Unified-memory GPU (e.g. NVIDIA GB10): no dedicated VRAM, it allocates from
    system memory. Its ``vram_*`` counters are then all zero by definition."""
    integrated: bool = False
    """A GPU built into the processor, whose "dedicated" memory is system RAM (Intel on
    Windows). Detection makes no pool of it unless asked to; a configured one is served."""
    vram_total: ByteCount
    vram_used: ByteCount
    vram_reserved: ByteCount = 0
    """Driver-reserved VRAM (NVML ``reserved``); never available to workloads."""
    gtt_total: ByteCount | None = None
    """AMD only (``mem_info_gtt_total``)."""
    gtt_used: ByteCount | None = None
    """AMD only. May transiently exceed ``gtt_total`` under TTM overcommit; not an error."""

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        if self.vram_used + self.vram_reserved > self.vram_total:
            raise ValueError("vram_used + vram_reserved exceeds vram_total")
        if (self.gtt_total is None) != (self.gtt_used is None):
            raise ValueError("gtt_total and gtt_used must be given together")
        if self.gtt_total is not None and self.vendor is not GpuVendor.AMD:
            raise ValueError("gtt counters are AMD-only")
        if self.shared_memory and (self.vram_total or self.vram_used or self.vram_reserved):
            raise ValueError("a shared-memory GPU has no dedicated VRAM counters")
        return self

    @property
    def vram_available(self) -> int:
        """VRAM a new allocation could still obtain (excludes driver reservation)."""
        return self.vram_total - self.vram_reserved - self.vram_used

    @property
    def selector(self) -> str:
        """Canonical ``vendor:index`` device selector."""
        return f"{self.vendor.value}:{self.index}"

    def selectors(self) -> frozenset[str]:
        """Every normalised selector naming this device (``vendor:index``, UUID, PCI id)."""
        names = {normalize_device(self.selector)}
        if self.uuid is not None:
            names.add(normalize_device(self.uuid))
        if self.pci_bus_id is not None:
            names.add(normalize_device(self.pci_bus_id))
        return frozenset(names)

    def matches(self, selector: str) -> bool:
        return normalize_device(selector) in self.selectors()


class GpuProcessMemory(StrictModel):
    """Device memory one process holds on one GPU, at one instant."""

    vendor: Annotated[GpuVendor, Field(strict=False), BeforeValidator(enum_input)]
    index: _Count
    pid: Annotated[int, Strict(), Field(gt=0)]
    used_bytes: ByteCount | None
    """``None``: the driver would not say (``[N/A]``). Unknown is never zero, so every
    consumer must decide what it means: a VRAM pool's sweep fails, a unified pool
    leaves it out of the usage (the charge then stays owed)."""


class ScopeMemory(StrictModel):
    """Host memory one cgroup v2 scope is charged for, at one instant.

    ``memory.current`` also counts page cache, such as a model file that was read. The
    kernel reports it as ``inactive_file`` and ``active_file``, and ``MemAvailable``
    already counts both as available. They must be subtracted: a model that is loading would
    otherwise owe less for memory that is still offered to others. ``file`` is the wrong
    counter for that: it includes ``shmem`` (tmpfs, ``/dev/shm``, CUDA IPC segments), which
    cannot be dropped and is on neither of the two lists.
    """

    current_bytes: ByteCount
    page_cache_bytes: ByteCount | None = 0
    """``None`` when ``memory.stat`` does not say. What is in use is then not known: page
    cache may not pass for it."""
    mapped_file_bytes: ByteCount = 0
    """The part of the page cache that processes have mapped, such as the weights of a model
    that runs from its file. It is available memory, but the workload is slow without it."""
    swapped_bytes: ByteCount | None = None
    """What was moved out to swap and has no copy in ``current_bytes``. ``None``: not known.
    It takes no memory now, but will again as soon as it is used."""

    @property
    def working_set(self) -> int:
        """``memory.current`` without page cache, never below 0 (the reads are not atomic)."""
        return max(0, self.current_bytes - (self.page_cache_bytes or 0))


class WorkloadUsage(StrictModel):
    """Memory attributed to one workload's cgroup, per memory domain, at one instant."""

    workload_id: Identifier
    cgroup_path: CgroupPath
    usage: FrozenMap[Identifier, ByteCount]
    """Without a figure for what could not be measured."""
    populated: bool
    """``cgroup.events`` ``populated``: any process (incl. orphaned children) remains."""
    mapped_file_bytes: ByteCount = 0
    """See :class:`ScopeMemory`. Not part of ``usage``."""
    swapped_bytes: ByteCount | None = None
    """See :class:`ScopeMemory`. Not part of ``usage``."""


@runtime_checkable
class MemInfoProbe(Protocol):
    def read_meminfo(self) -> MemInfo: ...


@runtime_checkable
class PressureProbe(Protocol):
    def read_memory_pressure(self) -> MemoryPressure: ...


@runtime_checkable
class SystemPressureProbe(Protocol):
    def read_system_pressure(self) -> SystemPressure: ...


@runtime_checkable
class HostPressureProbe(Protocol):
    def read_host_pressure(self, *, details: bool = True) -> HostPressure:
        """``details=False`` may leave out the figures that no signal rests on."""
        ...


@runtime_checkable
class ProgramProbe(Protocol):
    def read_programs(self, managed: Collection[int] = ()) -> tuple[ProgramUsage, ...]:
        """Largest first, without this daemon, the process groups and processes in ``managed``,
        and what those started. Names are safe to show (:mod:`ballastd.probes.programs`)."""
        ...


@runtime_checkable
class RefaultProbe(Protocol):
    def read_refaults(self) -> RefaultCounters: ...


@runtime_checkable
class SwapProbe(Protocol):
    def read_swap_counters(self) -> SwapCounters: ...


@runtime_checkable
class GpuMemoryProbe(Protocol):
    def read_gpu_memory(self) -> tuple[GpuMemory, ...]: ...


@runtime_checkable
class GpuProcessProbe(Protocol):
    def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
        """Per-device, per-process device memory (one row per process per GPU)."""
        ...


@runtime_checkable
class WorkloadUsageProbe(Protocol):
    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        """Usage of every process in the workload's cgroup, attributed to memory domains.

        Raises :class:`~ballastd.errors.ScopeGone` only when the cgroup verifiably
        no longer exists; any other failure is a :class:`~ballastd.errors.ProbeError`
        and must never be read as zero usage.
        """
        ...


@runtime_checkable
class TargetProbe(Protocol):
    """Identity and memory of what a reservation names: a cgroup or one process.

    Paths and PIDs are reused; a cgroup's inode and a process's start time tell
    the instance that was named from a later one.
    """

    def read_cgroup_inode(self, cgroup_path: str) -> int: ...

    def read_start_time(self, pid: int) -> int: ...

    def group_of_pid(self, pid: int) -> str | None:
        """The cgroup ``pid`` is in now, or ``None`` if there is no such process."""
        ...

    def read_process_usage(self, pid: int, start_time_ticks: int) -> int:
        """Host memory attributable to this process instance alone.

        Raises :class:`~ballastd.errors.ScopeGone` once that instance has ended,
        and :class:`~ballastd.errors.ProbeError` if its memory cannot be read.
        """
        ...


@runtime_checkable
class TreeProbe(Protocol):
    """For hosts without cgroups: a reservation's process with everything it started."""

    def read_trees(
        self, targets: Mapping[str, PidTarget], scopes: Collection[str]
    ) -> dict[str, int]:
        """Host memory per target, in figures that never count the same page twice, nor
        any of a workload's scope. A target that cannot be measured is absent."""
        ...


class ScopeState(StrEnum):
    """What a workload's cgroup scope still holds, for release verification.

    Only :attr:`RELEASED` and :attr:`REMOVED` let a release be credited. A
    probe that cannot establish one of these states raises instead (fail closed).
    """

    POPULATED = "populated"
    """A process (main, worker or orphaned child) remains in the scope."""
    PINNED = "pinned"
    """No process remains, but user pages that cannot simply be dropped are
    still charged to the scope: anonymous memory, tmpfs/shmem/memfd, ramfs or
    mlocked (unevictable) pages, more than 1 MiB of dirty or under-writeback page
    cache, swapped or zswap copies, hugetlb pages or device (``dmem``) memory. These can
    outlive every process (e.g. files left on a tmpfs) and still occupy the
    pool. No process is left to signal, so stopping cannot help either."""
    RELEASED = "released"
    """No process and no pinned user pages remain. ``memory.current`` may still
    show a kernel-only residual (slab objects such as dentries/inodes, per-CPU
    charge caches) and clean disk-backed page cache, or up to 1 MiB of it that is
    still being written, such as the last lines of a log. All belong to no process
    and are reclaimable (``MemAvailable`` already counts clean cache as
    available); the kernel reparents them when the empty scope is removed."""
    REMOVED = "removed"
    """The scope directory is confirmed absent in a mounted cgroup v2 hierarchy
    (``ENOENT`` *and* a successful listing of its ancestors): no process and no
    charge can remain in it. Permission, mount and I/O failures are never this."""

    @property
    def released(self) -> bool:
        return self in (ScopeState.RELEASED, ScopeState.REMOVED)


@runtime_checkable
class BreachReporter(Protocol):
    """A probe whose scopes a process can escape from for good."""

    def breached_scopes(self) -> frozenset[str]:
        """The scopes this happened to since the daemon started. Never waits."""
        ...


@runtime_checkable
class CgroupProbe(Protocol):
    def is_populated(self, cgroup_path: str) -> bool:
        """True while any process remains in the cgroup (or its descendants)."""
        ...

    def scope_state(self, cgroup_path: str) -> ScopeState:
        """Classify what the scope still holds; raises if it cannot tell."""
        ...
