"""Driver protocol.

A driver launches a workload from a validated :class:`~ballastd.workload.LaunchSpec`
(argv only, never a shell string), returns the launched process's
:class:`~ballastd.lease.ProcessIdentity`, and answers liveness questions about
that *exact* identity (so a recycled PID is never confused with the original).

Real drivers (plain process in a transient cgroup v2 scope, systemd-run) arrive
in Milestone 2.
"""

from __future__ import annotations

from typing import Annotated, Protocol, Self, runtime_checkable

from pydantic import Field, model_validator
from pydantic.types import Strict

from ballastd.lease import ProcessIdentity
from ballastd.strict import StrictModel
from ballastd.workload import LaunchSpec

__all__ = ["Driver", "ExitStatus"]


class ExitStatus(StrictModel):
    """How a process ended. Exactly one of ``returncode`` / ``signal`` is set."""

    returncode: Annotated[int, Strict()] | None = None
    signal: Annotated[int, Strict(), Field(gt=0, lt=128)] | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.returncode is None) == (self.signal is None):
            raise ValueError("exactly one of returncode or signal must be set")
        return self


@runtime_checkable
class Driver(Protocol):
    def launch(self, spec: LaunchSpec) -> ProcessIdentity:
        """Start the process described by ``spec`` (``execve(argv)``; no shell)."""
        ...

    def request_stop(self, process: ProcessIdentity) -> None:
        """Ask the process to exit gracefully (e.g. SIGTERM to its cgroup)."""
        ...

    def kill(self, process: ProcessIdentity) -> None:
        """Forcefully terminate the process and its cgroup."""
        ...

    def is_alive(self, process: ProcessIdentity) -> bool:
        """True iff *this* process instance (pid + start time + boot id) still exists."""
        ...

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        """The exit status once the process has been reaped, else ``None``."""
        ...
