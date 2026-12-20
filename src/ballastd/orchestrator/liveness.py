"""Process liveness for orphan detection (PID + start time + boot id + cgroup).

A lease's bound process is identified by ``(boot_id, pid, start_time_ticks)``
and its cgroup. It is an *orphan* if the host rebooted since it was bound, the
PID is gone or a zombie (it exited; only its exit status remains), the PID now
belongs to a different process (recycled: different start time), or the
process left its cgroup.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from ballastd.drivers.protocol import Driver
from ballastd.errors import BallastError
from ballastd.lease import ProcessIdentity

__all__ = [
    "DriverLiveness",
    "ProcessLiveness",
    "ProcessStatus",
    "ProcfsLiveness",
    "read_boot_id",
]


#: ``/proc/<pid>/stat`` states of a process that has already exited.
_EXITED = frozenset({"Z", "X", "x"})


class ProcessStatus(StrEnum):
    ALIVE = "alive"
    DEAD = "dead"
    RECYCLED = "recycled"
    """The PID exists but belongs to a different process instance."""
    PREVIOUS_BOOT = "previous_boot"
    ESCAPED = "escaped"
    """The process is alive but no longer in its workload cgroup."""
    UNKNOWN = "unknown"


@runtime_checkable
class ProcessLiveness(Protocol):
    def status(self, process: ProcessIdentity) -> ProcessStatus:
        """Synchronous; called off the event loop."""
        ...


def read_boot_id(proc_root: Path = Path("/proc")) -> str:
    return (proc_root / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()


class ProcfsLiveness:
    """Reads ``/proc`` (or a test root): ``<pid>/stat`` field 22 and ``<pid>/cgroup``."""

    def __init__(self, proc_root: Path = Path("/proc"), *, boot_id: str | None = None) -> None:
        self._root = proc_root
        self._boot_id = boot_id

    def _current_boot(self) -> str:
        return self._boot_id if self._boot_id is not None else read_boot_id(self._root)

    def status(self, process: ProcessIdentity) -> ProcessStatus:  # noqa: PLR0911
        try:
            if process.boot_id != self._current_boot():
                return ProcessStatus.PREVIOUS_BOOT
        except OSError:
            return ProcessStatus.UNKNOWN
        base = self._root / str(process.pid)
        try:
            stat = (base / "stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ProcessStatus.DEAD
        except OSError:
            return ProcessStatus.UNKNOWN
        # comm (field 2) may contain spaces and parentheses: split after the last ')'.
        rest = stat[stat.rfind(")") + 2 :].split()
        try:
            start_ticks = int(rest[19])  # field 22 overall; rest starts at field 3
        except (IndexError, ValueError):
            return ProcessStatus.UNKNOWN
        if start_ticks != process.start_time_ticks:
            return ProcessStatus.RECYCLED
        if rest[0] in _EXITED:
            return ProcessStatus.DEAD  # zombie: exited, awaiting reaping
        try:
            cgroup_lines = (base / "cgroup").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return ProcessStatus.DEAD
        except OSError:
            return ProcessStatus.UNKNOWN
        unified = [line[3:] for line in cgroup_lines if line.startswith("0::")]
        if unified and unified[0] != process.cgroup_path:
            return ProcessStatus.ESCAPED
        return ProcessStatus.ALIVE


class DriverLiveness:
    """Liveness from the driver's view of the exact process instance."""

    def __init__(self, driver: Driver, boot_id: str) -> None:
        self._driver = driver
        self._boot_id = boot_id

    def status(self, process: ProcessIdentity) -> ProcessStatus:
        if process.boot_id != self._boot_id:
            return ProcessStatus.PREVIOUS_BOOT
        try:
            return ProcessStatus.ALIVE if self._driver.is_alive(process) else ProcessStatus.DEAD
        except BallastError:
            return ProcessStatus.UNKNOWN
