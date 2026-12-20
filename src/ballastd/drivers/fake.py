"""Deterministic in-memory driver for tests. Never spawns anything."""

from __future__ import annotations

from dataclasses import dataclass, field

from ballastd.drivers.protocol import ExitStatus
from ballastd.lease import ProcessIdentity
from ballastd.workload import LaunchSpec

__all__ = ["FakeDriver"]

_SIGTERM = 15
_SIGKILL = 9


@dataclass
class FakeDriver:
    boot_id: str = "00000000-0000-4000-8000-000000000000"
    next_pid: int = 1000
    launched: list[tuple[ProcessIdentity, LaunchSpec]] = field(default_factory=list)
    stop_requests: list[ProcessIdentity] = field(default_factory=list)
    _exits: dict[tuple[str, int, int], ExitStatus] = field(default_factory=dict)
    _ticks: int = 0

    def launch(self, spec: LaunchSpec) -> ProcessIdentity:
        self._ticks += 1
        ident = ProcessIdentity(
            boot_id=self.boot_id,
            pid=self.next_pid,
            start_time_ticks=self._ticks,
            cgroup_path=f"/ballast.slice/fake-{self.next_pid}.scope",
        )
        self.next_pid += 1
        self.launched.append((ident, spec))
        return ident

    def request_stop(self, process: ProcessIdentity) -> None:
        self.stop_requests.append(process)

    def kill(self, process: ProcessIdentity) -> None:
        self.finish(process, ExitStatus(signal=_SIGKILL))

    def is_alive(self, process: ProcessIdentity) -> bool:
        known = any(p.same_process(process) for p, _ in self.launched)
        return known and self._key(process) not in self._exits

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        return self._exits.get(self._key(process))

    # -- test controls ---------------------------------------------------------------

    def finish(self, process: ProcessIdentity, status: ExitStatus | None = None) -> None:
        """Simulate the process exiting (default: clean exit after SIGTERM)."""
        self._exits.setdefault(self._key(process), status or ExitStatus(signal=_SIGTERM))

    @staticmethod
    def _key(process: ProcessIdentity) -> tuple[str, int, int]:
        return (process.boot_id, process.pid, process.start_time_ticks)
