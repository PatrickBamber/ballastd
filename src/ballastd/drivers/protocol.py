"""Driver protocol.

A driver launches a workload from a validated :class:`~ballastd.workload.LaunchSpec`
(argv only, never a shell string) inside a dedicated cgroup v2 scope named
from the ``workload_id``, and returns the launched process's
:class:`~ballastd.lease.ProcessIdentity`.

Release verification is cgroup-scoped: :meth:`Driver.is_drained` is true only
once *no* process remains in the workload's cgroup. AI workloads routinely
spawn worker children (engine cores, DDP ranks, uvicorn workers) that can
outlive the main PID while still holding memory, so main-PID liveness
(:meth:`Driver.is_alive`) is never sufficient to credit released memory.

After a daemon restart, surviving workloads are no longer children of the
daemon and cannot be reaped: :meth:`Driver.exit_status` may then stay
``None`` forever. Callers must rely on :meth:`Driver.is_drained`, not on exit
status, to verify release.

Use LaunchRejected only for definitive pre-launch failures. Other errors
retain the charge until a ScopeOwner proves the scope empty.
"""

from __future__ import annotations

from typing import Annotated, Protocol, Self, runtime_checkable

from pydantic import Field, model_validator
from pydantic.types import Strict

from ballastd.lease import ProcessIdentity
from ballastd.strict import StrictModel
from ballastd.workload import LaunchSpec

__all__ = ["Driver", "ExitStatus", "Finalizer", "ScopeOwner"]


class ExitStatus(StrictModel):
    """How a process ended. Exactly one of ``returncode`` / ``signal`` is set."""

    returncode: Annotated[int, Strict(), Field(ge=0, le=255)] | None = None
    signal: Annotated[int, Strict(), Field(gt=0, lt=128)] | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.returncode is None) == (self.signal is None):
            raise ValueError("exactly one of returncode or signal must be set")
        return self


@runtime_checkable
class Driver(Protocol):
    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        """Start ``spec`` (``execve(argv)``, no shell) in a cgroup scope for ``workload_id``."""
        ...

    def request_stop(self, process: ProcessIdentity) -> None:
        """Ask the workload to exit gracefully (SIGTERM to every process in its cgroup)."""
        ...

    def kill(self, process: ProcessIdentity) -> None:
        """Forcefully terminate every process in the workload's cgroup."""
        ...

    def is_alive(self, process: ProcessIdentity) -> bool:
        """True iff *this* main process instance (pid + start time + boot id) still exists."""
        ...

    def is_drained(self, process: ProcessIdentity) -> bool:
        """True iff the workload's cgroup contains no process at all (release verified)."""
        ...

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        """The main process's exit status if this daemon reaped it; may stay ``None``."""
        ...


@runtime_checkable
class ScopeOwner(Protocol):
    """Optional capability: deterministic scopes the driver creates and owns.

    A workload's scope is a pure function of its workload id (which is never
    reused and is durably recorded *before* launch), so the engine can locate
    the scope even when no process identity was ever recorded: after a launch
    error, or a daemon crash between launch and bind.
    """

    def scope_for(self, workload_id: str) -> str:
        """The cgroup path :meth:`Driver.launch` uses for ``workload_id``."""
        ...

    def reclaim_scope(self, workload_id: str) -> bool:
        """Kill whatever remains in the scope; ``True`` iff it is verifiably empty or absent.

        Idempotent; callers poll it until it returns ``True`` or they give up.
        """
        ...


@runtime_checkable
class OutputReader(Protocol):
    """Optional capability: what a workload printed, while its resources still exist."""

    def output(self, process: ProcessIdentity) -> str | None:
        """The last lines, or ``None`` if this driver does not hold them."""
        ...


@runtime_checkable
class Finalizer(Protocol):
    """Optional capability: release per-workload driver resources after verified release."""

    def finalize(self, process: ProcessIdentity) -> None:
        """Reap the owned child handle and remove the empty scope. Idempotent."""
        ...
