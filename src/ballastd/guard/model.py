"""What the guard knows, decides and does. Types only; every part of the guard speaks these.

A process is named by :class:`ProcessKey`, never by a bare PID: whoever acts on one proves
its start time again right before. Memory of a tree is for ranking and for people; the
ledger never uses it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Final, Literal, Protocol

from ballastd.errors import BallastError
from ballastd.probes.protocol import PressureLevel

__all__ = [
    "ControlError",
    "Decision",
    "DecisionKind",
    "Effect",
    "GuardHost",
    "HostReading",
    "HostSampler",
    "Level",
    "ProcessControl",
    "ProcessGone",
    "ProcessKey",
    "ProcessRow",
    "ProcessTable",
    "Relief",
    "Signal",
    "Tree",
    "TreeKind",
]


_SECOND: Final = 1_000_000
"""Of a start time on macOS, the only system where one can be known to the second only."""


class ControlError(BallastError):
    """A process could not be changed. It is as it was, or its record stays in the journal."""

    code = "guard_control_failed"


class ProcessGone(ControlError):
    """There is no such process instance any more; its PID may belong to a later one."""

    code = "guard_process_gone"


class Level(IntEnum):
    NORMAL = 0
    WARNING = 1
    CRITICAL = 2


class TreeKind(StrEnum):
    TEST_RUNNER = "test_runner"
    MODEL_SERVER = "model_server"
    VM = "vm"
    NODE = "node"
    COMPILER = "compiler"
    OTHER = "other"
    """Only a guarded launch that matches nothing else."""


class Effect(StrEnum):
    """What is done to a tree, from the least to the most disruptive."""

    OBSERVE = "observe"
    DEPRIORITISE = "deprioritise"
    PAUSE = "pause"
    STOP = "stop"

    @property
    def rank(self) -> int:
        return tuple(Effect).index(self)

    def allows(self, other: Effect) -> bool:
        """Whether a policy that goes as far as this one may do ``other``."""
        return other.rank <= self.rank


Relief = Literal["idle"]
"""What the guard asks of declared workloads: stop one that is proven idle."""


@dataclass(frozen=True, slots=True, order=True)
class ProcessKey:
    pid: int
    started: int
    """In the unit of its :class:`ProcessTable`; only ever compared for equality or order."""
    exact: bool | None = field(default=None, compare=False)
    """macOS: whether ``started`` came from ``libproc``, to the microsecond, or from ``ps``,
    which tells whole seconds. ``None`` if nobody wrote that down. The number does not tell:
    an exact one can end in zeros too."""

    def _in_the_second_of(self, other: ProcessKey) -> bool:
        """Whether one of them is only known to the second, and the other started in it."""
        rough = self.exact is False or other.exact is False
        return rough and self.started // _SECOND == other.started // _SECOND

    def may_be(self, other: ProcessKey) -> bool:
        """Whether both name the same process, as far as their start times tell."""
        return self.pid == other.pid and (
            self.started == other.started or self._in_the_second_of(other)
        )

    def may_precede(self, child: ProcessKey) -> bool:
        """Whether this one can have started ``child``: a parent is never the younger one."""
        return self.started <= child.started or self._in_the_second_of(child)


@dataclass(frozen=True, slots=True)
class ProcessRow:
    key: ProcessKey
    parent: int
    name: str
    """The program's file name, without a path."""
    argv: tuple[str, ...]
    """For classification only: never logged, stored or part of an answer. May be empty."""
    memory: int
    """macOS: physical footprint, Windows: private working set, Linux: anonymous memory."""
    mine: bool
    """It belongs to the user of the daemon. Anything else is never touched."""
    paused: bool = False
    unsure: bool = False
    """It may be ours, but its exact start time could not be read just now: ``mine`` is false,
    and its key is not the one that it has in other lists."""


@dataclass(frozen=True, slots=True)
class HostReading:
    """One look at the host. ``None`` is not known, never zero."""

    at_ns: int
    total: int
    available: int
    swap_used: int | None = None
    swap_disk_free: int | None = None
    """Free space where swap files grow on demand (macOS)."""
    compressor_percent: float | None = None
    """Use of the compressor's segments, of their limit (macOS)."""
    commit_limit: int | None = None
    commit_available: int | None = None
    commit_of_process: bool = False
    """The commit figures may be those of a job limit on this process, not the system's."""
    psi_some: float | None = None
    psi_full: float | None = None
    kernel_level: PressureLevel | None = None
    problems: tuple[str, ...] = ()
    """What could not be read, for people."""


@dataclass(frozen=True, slots=True)
class Signal:
    metric: str
    value: float
    threshold: float
    level: Level


@dataclass(frozen=True, slots=True)
class Tree:
    """A matched process with its descendants. Each process is in one tree at most."""

    root: ProcessKey
    kind: TreeKind
    name: str
    members: tuple[ProcessRow, ...]
    """The root first, parents before their children."""
    ticket_id: str | None = None
    """It was started with ``ballast guard``."""
    protected: str | None = None
    """Why nothing is ever done to it, if so."""

    @property
    def memory(self) -> int:
        return sum(row.memory for row in self.members)

    @property
    def guarded(self) -> bool:
        return self.ticket_id is not None


class DecisionKind(StrEnum):
    DEPRIORITISE = "deprioritise"
    PAUSE = "pause"
    STOP = "stop"
    RESUME = "resume"
    RESTORE = "restore"


@dataclass(frozen=True, slots=True)
class Decision:
    kind: DecisionKind
    root: ProcessKey
    reason: str


class HostSampler(Protocol):
    def read_host(self) -> HostReading:
        """Raises :class:`~ballastd.errors.ProbeError` if RAM cannot be read."""
        ...


class ProcessTable(Protocol):
    def boot_id(self) -> str: ...

    def read(self, *, first: int | None = None) -> tuple[ProcessRow, ...]:
        """Every process of the host, from one list. ``first``: inspect this PID before all
        others, so that it is in the list also when there is no time for all."""
        ...

    def started(self, pid: int) -> int | None:
        """Start time of the live process ``pid``, as in :attr:`ProcessKey.started`.

        ``None`` only if there is none. Raises :class:`~ballastd.errors.ProbeError` if that
        cannot be told; nobody may then take the process for ended."""
        ...

    def key_of(self, pid: int) -> ProcessKey | None:
        """The live process ``pid``. ``None`` and errors as for :meth:`started`."""
        ...

    def recorded(self, pid: int, start_time_ticks: int, boot_id: str) -> ProcessKey | None:
        """The process that the ledger names so, in the unit of this table, alive or not.

        ``None`` if it was of an earlier boot. That is only asked where start times count from
        the boot; where they are dates, they tell a later process anyway. Raises
        :class:`~ballastd.errors.ProbeError` if the boot cannot be told."""
        ...

    def lives(self, key: ProcessKey) -> bool:
        """Whether that very process still lives.

        Raises :class:`~ballastd.errors.ProbeError` if that cannot be told, also if the start
        time can only be read less exactly than ``key`` has it and does not contradict it, or
        if nobody knows how exact that of ``key`` is and it depends on that."""
        ...


class ProcessControl(Protocol):
    """Changes one process instance. Each call proves the start time again and raises
    :class:`ProcessGone` if the PID is free or belongs to a later process. If that cannot be
    told it raises a plain :class:`ControlError`, so that the record of the process stays."""

    outlives_daemon: bool
    """A pause stays after the daemon is gone, so a watchdog has to end it. False where the
    system itself resumes the process (Windows)."""

    def pause_problem(self) -> str | None:
        """Why this host cannot pause safely, if it cannot."""
        ...

    def peek(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        """Exactly what :meth:`restore` would need if :meth:`lower` were called now.
        It changes nothing, so that the record is complete before anything changes."""
        ...

    def lower(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        """Lower its priority. What :meth:`restore` needs to undo that; ``nice`` also raises
        the niceness, which an ordinary user cannot undo on Linux and macOS."""
        ...

    def restore(self, key: ProcessKey, previous: Mapping[str, int]) -> None: ...

    def pause(self, key: ProcessKey) -> None: ...

    def resume(self, key: ProcessKey) -> None:
        """Harmless for one that is not paused."""
        ...

    def forget(self, key: ProcessKey) -> None:
        """The process has ended: let go of what is kept for it."""
        ...

    def terminate(self, key: ProcessKey) -> None:
        """Ask it to end (SIGTERM). Windows can only end it."""
        ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class GuardHost:
    """The host as the guard sees and changes it."""

    sampler: HostSampler
    table: ProcessTable
    control: ProcessControl
