"""Deterministic in-memory driver for tests. Never spawns anything."""

from __future__ import annotations

from dataclasses import dataclass, field

from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError
from ballastd.lease import ProcessIdentity
from ballastd.workload import LaunchSpec

__all__ = ["FakeDriver"]

_SIGTERM = 15
_SIGKILL = 9
_Key = tuple[str, int, int]


@dataclass
class FakeDriver:
    boot_id: str = "00000000-0000-4000-8000-000000000000"
    next_pid: int = 1000
    exit_on_stop: bool = False
    """Simulate a well-behaved workload: a stop request ends the main process."""
    unknown_is_gone: bool = False
    """Treat a process this instance never launched as gone. The fake driver spawns
    nothing real, so after a (simulated) daemon restart that is a positive answer,
    not an unknown one; tests that model real hosts leave it off."""
    launched: list[tuple[str, ProcessIdentity, LaunchSpec]] = field(default_factory=list)
    stop_requests: list[ProcessIdentity] = field(default_factory=list)
    _exits: dict[_Key, ExitStatus] = field(default_factory=dict)
    _children: dict[_Key, int] = field(default_factory=dict)
    _ticks: int = 0

    def scope_for(self, workload_id: str) -> str:
        return f"/ballast.slice/{workload_id}.scope"

    def reclaim_scope(self, workload_id: str) -> bool:
        for wid, process, _ in self.launched:
            if wid == workload_id:
                self.kill(process)
        return True

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        self._ticks += 1
        ident = ProcessIdentity(
            boot_id=self.boot_id,
            pid=self.next_pid,
            start_time_ticks=self._ticks,
            cgroup_path=self.scope_for(workload_id),
        )
        self.next_pid += 1
        self.launched.append((workload_id, ident, spec))
        return ident

    def request_stop(self, process: ProcessIdentity) -> None:
        if self.unknown_is_gone and not self._known(process):
            return
        self._require_known(process)
        self.stop_requests.append(process)
        if self.exit_on_stop:
            self.finish(process)

    def kill(self, process: ProcessIdentity) -> None:
        if self.unknown_is_gone and not self._known(process):
            return
        self.finish(process, ExitStatus(signal=_SIGKILL))
        self._children[self._key(process)] = 0

    def is_alive(self, process: ProcessIdentity) -> bool:
        return self._known(process) and self._key(process) not in self._exits

    def is_drained(self, process: ProcessIdentity) -> bool:
        if self.unknown_is_gone and not self._known(process):
            return True
        self._require_known(process)
        return not self.is_alive(process) and self._children.get(self._key(process), 0) == 0

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        return self._exits.get(self._key(process))

    # -- test controls ---------------------------------------------------------------

    def finish(self, process: ProcessIdentity, status: ExitStatus | None = None) -> None:
        """Simulate the main process exiting (default: clean exit after SIGTERM)."""
        self._require_known(process)
        self._exits.setdefault(self._key(process), status or ExitStatus(signal=_SIGTERM))

    def set_children(self, process: ProcessIdentity, count: int) -> None:
        """Simulate worker children remaining in the workload's cgroup."""
        self._require_known(process)
        self._children[self._key(process)] = count

    def _known(self, process: ProcessIdentity) -> bool:
        return any(p.same_containment(process) for _, p, _ in self.launched)

    def _require_known(self, process: ProcessIdentity) -> None:
        if not self._known(process):
            raise DriverError(f"unknown process {process.pid}")

    @staticmethod
    def _key(process: ProcessIdentity) -> _Key:
        return (process.boot_id, process.pid, process.start_time_ticks)
