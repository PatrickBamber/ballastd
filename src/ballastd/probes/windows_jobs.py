"""Workload scopes on Windows: one named Job Object each, plus process identity.

A scope keeps the path form it has on Linux (``<parent>/<workload_id>``), so the
store, the ledger and release verification are unchanged; here it names a Job
Object. Every process a workload starts belongs to its job and cannot leave it,
and the job is created with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``: once the daemon,
which holds the only handle, exits for whatever reason, Windows ends them all. So a
restarted daemon finds no survivors to adopt, and a job name that no longer exists
is positive evidence that the scope is gone.

Usage of a scope is a lower bound of the physical memory its processes occupy::

    sum(private working set) + max(working set - private working set)

Working sets alone add up to more than exists, because each counts the pages it
shares (DLLs, mapped model files). Usage lowers what a workload still owes, so
counting a page twice would hand out memory that is taken.
"""

from __future__ import annotations

import hashlib
import importlib
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Final

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.probes.protocol import ScopeMemory, ScopeState, WorkloadUsage
from ballastd.win32 import ERROR_ACCESS_DENIED, Kernel32, ProcessMemory, Win32Error

__all__ = [
    "UNMANAGED_GROUP",
    "WindowsJobProbe",
    "derive_boot_id",
    "job_name",
    "read_boot_id",
    "scope_bytes",
]

UNMANAGED_GROUP: Final = "/unmanaged"
"""The "cgroup" of a process that is in none of our jobs."""

_BOOT_KEY: Final = (
    r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters"
)
_BOOT_NAMESPACE: Final = uuid.UUID("6f0b1d0a-6a5b-5d0e-9b57-0c7d6f0b2a11")


def job_name(scope: str) -> str:
    """The session-local kernel object name of a scope (object names allow no ``\\``)."""
    return "Local\\ballastd-" + hashlib.sha256(scope.encode()).hexdigest()[:40]


def scope_bytes(processes: Iterable[ProcessMemory]) -> int:
    """Physical memory a set of processes occupies at least; no page counts twice."""
    private = shared = 0
    for memory in processes:
        own = min(memory.private or 0, memory.working_set)
        private += own
        shared = max(shared, memory.working_set - own)
    return private + shared


def derive_boot_id(marker: str) -> str:
    return str(uuid.uuid5(_BOOT_NAMESPACE, marker))


def _registry_boot_counter() -> int | None:
    try:
        registry: Any = importlib.import_module("winreg")
        with registry.OpenKey(registry.HKEY_LOCAL_MACHINE, _BOOT_KEY) as key:
            value, _ = registry.QueryValueEx(key, "BootId")
    except (ImportError, OSError):
        return None
    return value if isinstance(value, int) else None


def read_boot_id(
    api: Kernel32 | None = None,
    *,
    counter: Callable[[], int | None] = _registry_boot_counter,
    now: Callable[[], float] = time.time,
) -> str:
    """A UUID that stays the same until Windows boots again.

    From the boot counter Windows keeps in the registry, else from the minute it
    booted. A clock change can alter the latter, which only makes a restarted daemon
    drop its reservations: no workload outlives the daemon here.
    """
    boots = counter()
    if boots is not None:
        return derive_boot_id(f"count:{boots}")
    try:
        uptime_s = (api or Kernel32()).uptime_ms() / 1000
    except OSError as exc:
        raise ProbeError(f"cannot tell when this host booted: {exc}") from exc
    return derive_boot_id(f"minute:{round((now() - uptime_s) / 60)}")


def _denied(exc: BaseException | None) -> bool:
    return isinstance(exc, Win32Error) and exc.code == ERROR_ACCESS_DENIED


@contextmanager
def _inspecting(what: str) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise ProbeError(f"cannot inspect {what}: {exc}") from exc


class WindowsJobProbe:
    """Owns the daemon's job handles and answers what is in them.

    Implements the cgroup, usage and reservation-target probe protocols. Closing a
    handle ends whatever is left in the job, so :meth:`remove` refuses one in use.
    """

    def __init__(self, api: Kernel32 | None = None, *, boot_id: str | None = None) -> None:
        self.api = api or Kernel32()
        self.boot_id = read_boot_id(self.api) if boot_id is None else boot_id
        self._jobs: dict[str, int] = {}
        self._lock = threading.RLock()

    def create(self, scope: str) -> None:
        """Create the scope's job. :class:`OSError` if it cannot be, or already exists."""
        with self._lock:
            if scope in self._jobs:
                raise FileExistsError(f"job object for {scope} already exists")
            self._jobs[scope] = self.api.create_job(job_name(scope))

    @contextmanager
    def _job(self, scope: str) -> Iterator[int | None]:
        """The scope's job handle, or ``None`` if no such job exists (any more)."""
        with self._lock:
            held = self._jobs.get(scope)
            if held is not None:
                yield held
                return
        opened = self.api.open_job(job_name(scope))
        try:
            yield opened
        finally:
            if opened is not None:
                self.api.close(opened)

    def adopt(self, scope: str, pid: int) -> ProcessIdentity:
        """Put a process that has not run yet into the scope's job and identify it."""
        with self._job(scope) as job, self.api.process(pid, manage=True) as process:
            if job is None or process is None:
                raise ProbeError(f"process {pid} or its job object is gone")
            self.api.assign(job, process)
            if not self.api.in_job(process, job):
                raise ProbeError(f"process {pid} did not enter its job object")
            return ProcessIdentity(
                boot_id=self.boot_id,
                pid=pid,
                start_time_ticks=self.api.created_at(process),
                cgroup_path=scope,
            )

    def terminate(self, scope: str) -> None:
        """End every process in the scope at once; nothing to do if it is gone."""
        with _inspecting(f"the job object of {scope}"), self._job(scope) as job:
            if job is not None:
                self.api.terminate_job(job)

    def remove(self, scope: str) -> None:
        """Close an empty scope's job; idempotent."""
        with self._lock:
            state = self.scope_state(scope)
            if not state.released:
                raise ProbeError(f"{scope} is {state.value}; refusing to remove it")
            job = self._jobs.pop(scope, None)
        if job is not None:
            with _inspecting(f"the job object of {scope}"):
                self.api.close(job)

    def scope_state(self, cgroup_path: str) -> ScopeState:
        with _inspecting(f"the job object of {cgroup_path}"), self._job(cgroup_path) as job:
            if job is None:
                return ScopeState.REMOVED
            active = self.api.job_active(job)
            return ScopeState.POPULATED if active else ScopeState.RELEASED

    def is_populated(self, cgroup_path: str) -> bool:
        return self.scope_state(cgroup_path) is ScopeState.POPULATED

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        with _inspecting(f"the job object of {cgroup_path}"), self._job(cgroup_path) as job:
            if job is None:
                raise ScopeGone(f"job object of {cgroup_path} no longer exists")
            used = scope_bytes(self._processes(job))
        return ScopeMemory(current_bytes=used)

    def _processes(self, job: int) -> Iterator[ProcessMemory]:
        for pid in self.api.job_pids(job):
            with self.api.process(pid) as process:
                if process is not None and self.api.in_job(process, job):
                    yield self.api.process_memory(process)

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        populated = self.is_populated(cgroup_path)
        used = self.read_scope_memory(cgroup_path).working_set
        return WorkloadUsage.model_validate(
            {
                "workload_id": workload_id,
                "cgroup_path": cgroup_path,
                "usage": {"host": used if populated else 0},
                "populated": populated,
            }
        )

    def group_of_pid(self, pid: int) -> str | None:
        """The scope ``pid`` is in, :data:`UNMANAGED_GROUP`, or ``None`` if it ended.

        Our own jobs are asked first: processes of other users and of the system,
        which also use the GPU, may not be opened.
        """
        with _inspecting(f"process {pid}"):
            with self._lock:
                for scope, job in self._jobs.items():
                    if pid in self.api.job_pids(job):
                        return scope
            try:
                with self.api.process(pid) as process:
                    alive = process is not None and self.api.running(process)
            except Win32Error as exc:
                if not _denied(exc):
                    raise
                alive = True
        return UNMANAGED_GROUP if alive else None

    def is_alive(self, process: ProcessIdentity) -> bool:
        """Is this exact workload process running?

        One that we may not open is somebody else's, which got the PID later: a
        process always lets the user who started it query it.
        """
        if process.boot_id != self.boot_id:
            return False
        try:
            return self.read_start_time(process.pid) == process.start_time_ticks
        except ScopeGone:
            return False
        except ProbeError as exc:
            if _denied(exc.__cause__):
                return False
            raise

    def read_cgroup_inode(self, cgroup_path: str) -> int:
        raise ProbeError("Windows has no cgroups; name a process instead")

    def read_start_time(self, pid: int) -> int:
        with self._instance(pid) as process:
            return self.api.created_at(process)

    @contextmanager
    def _instance(self, pid: int) -> Iterator[int]:
        with _inspecting(f"process {pid}"), self.api.process(pid) as process:
            if process is None or not self.api.running(process):
                raise ScopeGone(f"process {pid} no longer exists")
            yield process

    def read_process_usage(self, pid: int, start_time_ticks: int) -> int:
        """The private working set: shared pages may be another process's as well."""
        with self._instance(pid) as process:
            if self.api.created_at(process) != start_time_ticks:
                raise ScopeGone(f"process {pid} no longer exists")
            private = self.api.process_memory(process).private
        if private is None:
            raise ProbeError("this version of Windows does not report private working sets")
        return private
