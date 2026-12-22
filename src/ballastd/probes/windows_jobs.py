"""Workload scopes on Windows: one named Job Object each, plus process identity.

A scope keeps the path form it has on Linux (``<parent>/<workload_id>``), so the
store, the ledger and release verification are unchanged; here it names a Job
Object. What a workload starts belongs to its job, and the job is created with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``: once the daemon, which holds the only handle,
exits for whatever reason, Windows ends them all. So a restarted daemon finds no
survivors to adopt, and a job name that no longer exists is positive evidence that the
scope is gone.

Two gaps in that are closed here:

* A process is created before it can be put into its job. The daemon therefore first
  joins a *guard* job of its own, which new processes inherit from their creation on.
* The children of a packaged program (such as the Python of the Microsoft Store, also
  behind a virtual environment) are created outside every job; Windows calls this the
  desktop app breakaway. A daemon that is one itself launches nothing. For workloads,
  descendants missing from the job are looked up by their parent whenever a scope is
  inspected or ended, and put into it. Windows may refuse that (error 5); the scope is
  then breached and counts as populated until the daemon ends, even if that process
  has ended. The handle held on every known process keeps its PID from being reused, so
  a parent PID names that process. A child whose parent came and went between two looks
  stays unseen.

Usage of a scope is a lower bound of the physical memory its processes occupy::

    sum(private working set) + max(working set - private working set)

Working sets alone add up to more than exists, because each counts the pages it
shares (DLLs, mapped model files). Usage lowers what a workload still owes, so
counting a page twice would hand out memory that is taken.
"""

from __future__ import annotations

import hashlib
import importlib
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Final

from ballastd.errors import ProbeError, ScopeGone
from ballastd.hostos import PACKAGED_PYTHON_PROBLEM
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
_MACHINE_KEY: Final = r"SOFTWARE\Microsoft\Cryptography"
_BOOT_NAMESPACE: Final = uuid.UUID("6f0b1d0a-6a5b-5d0e-9b57-0c7d6f0b2a11")
_CAPTURE_ROUNDS: Final = 16

_log = logging.getLogger("ballastd")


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


def derive_boot_id(machine: str, marker: str) -> str:
    return str(uuid.uuid5(_BOOT_NAMESPACE, f"{machine.strip().lower()}/{marker}"))


def _registry_value(path: str, name: str) -> object:
    """A value below HKLM as 64-bit programs see it, or ``None`` if there is none."""
    try:
        registry: Any = importlib.import_module("winreg")
        access = registry.KEY_READ | registry.KEY_WOW64_64KEY
        with registry.OpenKey(registry.HKEY_LOCAL_MACHINE, path, 0, access) as key:
            value: object = registry.QueryValueEx(key, name)[0]
    except (ImportError, OSError):
        return None
    return value


def _registry_boot_counter() -> int | None:
    value = _registry_value(_BOOT_KEY, "BootId")
    return value if isinstance(value, int) else None


def _registry_machine() -> str | None:
    value = _registry_value(_MACHINE_KEY, "MachineGuid")
    return value if isinstance(value, str) else None


def read_boot_id(
    api: Kernel32 | None = None,
    *,
    machine: Callable[[], str | None] = _registry_machine,
    counter: Callable[[], int | None] = _registry_boot_counter,
    now: Callable[[], float] = time.time,
) -> str:
    """A UUID of this host that stays the same until Windows boots again.

    From the installation's ``MachineGuid`` (hashed, so it is not disclosed) and the
    boot counter Windows keeps in the registry, else the minute it booted. A clock
    change can alter the latter, which only makes a restarted daemon drop its
    reservations: no workload outlives the daemon here. Without a machine identity
    there is no fallback, because two hosts must never share a boot id: a PID on one
    would be taken for a process of the other.
    """
    host = machine()
    if host is None or not host.strip():
        raise ProbeError("cannot tell this host from others: the registry has no MachineGuid")
    boots = counter()
    if boots is not None:
        return derive_boot_id(host, f"count:{boots}")
    try:
        uptime_s = (api or Kernel32()).uptime_ms() / 1000
    except OSError as exc:
        raise ProbeError(f"cannot tell when this host booted: {exc}") from exc
    return derive_boot_id(host, f"minute:{round((now() - uptime_s) / 60)}")


def _denied(exc: BaseException | None) -> bool:
    return isinstance(exc, Win32Error) and exc.code == ERROR_ACCESS_DENIED


@contextmanager
def _inspecting(what: str) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise ProbeError(f"cannot inspect {what}: {exc}") from exc


class _Stray(Enum):
    """What became of a child of a known process that was not known itself."""

    FOREIGN = auto()
    """Not ours, or it may not even be opened."""
    INSIDE = auto()
    """It was in the job already."""
    OUTSIDE = auto()
    """It was not, and has been put into it or breached the scope."""
    GONE = auto()
    """It ended before that could be told."""


@dataclass(slots=True)
class _Scope:
    """A job we own and an open handle to every process known to belong to it.

    ``since`` is when the first one was created: nothing older belongs to the scope.
    ``breach`` says which one could not be put into the job; it is never cleared.
    """

    path: str
    job: int
    members: dict[int, int] = field(default_factory=dict)
    since: int = 0
    breach: str | None = None


class WindowsJobProbe:
    """Owns the daemon's job handles and answers what is in them.

    Implements the cgroup, usage and reservation-target probe protocols. Closing a
    handle ends whatever is left in the job, so :meth:`remove` refuses one in use.
    """

    def __init__(self, api: Kernel32 | None = None, *, boot_id: str | None = None) -> None:
        self.api = api or Kernel32()
        self.boot_id = read_boot_id(self.api) if boot_id is None else boot_id
        self._scopes: dict[str, _Scope] = {}
        self._guard: int | None = None
        self._lock = threading.RLock()

    def guard(self) -> None:
        """Make processes this one creates die with it from their first moment on.

        This process joins a job whose only handle it holds and never closes, so the
        job ends exactly when this process does. Idempotent.
        """
        with self._lock:
            if self._guard is not None:
                return
            job = self.api.create_job()
            try:
                self.api.assign(job, self.api.current_process())
            except OSError:
                self.api.close(job)
                raise
            self._guard = job

    def create(self, scope: str) -> None:
        """Create the scope's job. :class:`OSError` if it cannot be, or already exists."""
        with self._lock:
            if scope in self._scopes:
                raise FileExistsError(f"job object for {scope} already exists")
            self._scopes[scope] = _Scope(scope, self.api.create_job(job_name(scope)))

    @contextmanager
    def _job(self, scope: str) -> Iterator[int | None]:
        """The scope's job handle, or ``None`` if no such job exists (any more)."""
        with self._lock:
            held = self._scopes.get(scope)
            if held is not None:
                yield held.job
                return
        opened = self.api.open_job(job_name(scope))
        try:
            yield opened
        finally:
            if opened is not None:
                self.api.close(opened)

    def adopt(self, scope: str, pid: int) -> ProcessIdentity:
        """Put a process that has not run yet into the scope's job and identify it."""
        with self._lock:
            held = self._scopes.get(scope)
            process = None if held is None else self.api.open_process(pid, manage=True)
            if held is None or process is None:
                raise ProbeError(f"process {pid} or its job object is gone")
            held.members[pid] = process
            self._check_guard(process)
            self.api.assign(held.job, process)
            if not self.api.in_job(process, held.job):
                raise ProbeError(f"process {pid} did not enter its job object")
            held.since = self.api.created_at(process)
            return ProcessIdentity(
                boot_id=self.boot_id,
                pid=pid,
                start_time_ticks=held.since,
                cgroup_path=scope,
            )

    def _check_guard(self, process: int) -> None:
        """Refuse a child that escaped the guard: so would everything it starts."""
        if self._guard is not None and not self.api.in_job(process, self._guard):
            raise ProbeError(f"a new process is not in the daemon's job; {PACKAGED_PYTHON_PROBLEM}")

    def _capture(self, scope: _Scope) -> bool:
        """Put descendants that were created outside the job into it; were there any?

        Members that have ended are forgotten only after a look at the process list
        that is later than their end: they cannot have had children since. One that
        cannot be put into the job breaches the scope for good, and it is still
        followed like a member, to contain at least what it starts, and tried again.

        A child can also end before it is opened. Its own children are then looked up by
        its PID in the next round. Whether it had escaped is told by the job's count of
        all processes ever: those that joined since the listing are the only ones in the
        process list that could be in the job without being known. Any more than that
        were outside it, which is a breach.
        """
        if scope.breach is not None:
            for pid, handle in scope.members.items():
                self._contain(scope, pid, handle)
        found = False
        gone: list[int] = []
        for _ in range(_CAPTURE_ROUNDS):
            total = self.api.job_total(scope.job)
            unknown = [pid for pid in self.api.job_pids(scope.job) if pid not in scope.members]
            ghosts = {*gone, *(pid for pid in unknown if not self._track(scope, pid))}
            ended = [pid for pid, handle in scope.members.items() if not self.api.running(handle)]
            parents = self.api.process_parents()
            started = self.api.job_total(scope.job) - total
            strays = [
                (pid, self._follow(scope, pid, parent))
                for pid, parent in list(parents.items())
                if pid not in scope.members and (parent in scope.members or parent in ghosts)
            ]
            gone = [pid for pid, stray in strays if stray is _Stray.GONE]
            started -= sum(stray is _Stray.INSIDE for _, stray in strays)
            if len(gone) > started:
                self._breach(scope, gone[0], "it ended first")
            for pid in ended:
                self.api.close(scope.members.pop(pid))
            joined = any(stray in (_Stray.INSIDE, _Stray.OUTSIDE) for _, stray in strays)
            if not joined and not gone:
                return found
            found = found or joined
        raise ProbeError(f"{scope.path} keeps starting processes outside its job object")

    def _track(self, scope: _Scope, pid: int) -> bool:
        """Follow a process listed in the job; ``False`` if it has ended meanwhile."""
        handle = self.api.open_process(pid)
        if handle is None:
            return False
        with self._closing_unless_member(scope, pid, handle):
            if self.api.in_job(handle, scope.job):
                scope.members[pid] = handle
        return True

    @contextmanager
    def _closing_unless_member(self, scope: _Scope, pid: int, handle: int) -> Iterator[None]:
        try:
            yield
        finally:
            if scope.members.get(pid) != handle:
                self.api.close(handle)

    def _follow(self, scope: _Scope, pid: int, parent: int) -> _Stray:
        """Follow a child of a known process and put it into the job if it is not there."""
        try:
            handle = self.api.open_process(pid)
        except Win32Error as exc:
            self._breach(scope, pid, exc)
            return _Stray.FOREIGN
        if handle is None:
            return _Stray.GONE
        with self._closing_unless_member(scope, pid, handle):
            known = scope.members.get(parent)
            since = scope.since if known is None else self.api.created_at(known)
            if self.api.created_at(handle) < since:
                return _Stray.FOREIGN
            scope.members[pid] = handle
        return self._contain(scope, pid, handle)

    def _contain(self, scope: _Scope, pid: int, handle: int) -> _Stray:
        try:
            if self.api.in_job(handle, scope.job):
                return _Stray.INSIDE
            with self.api.process(pid, manage=True) as managed:
                if managed is None:
                    return _Stray.GONE
                self.api.assign(scope.job, managed)
        except Win32Error as exc:
            if not self.api.running(handle):
                return _Stray.GONE
            self._breach(scope, pid, exc)
        return _Stray.OUTSIDE

    @staticmethod
    def _breach(scope: _Scope, pid: int, why: Win32Error | str) -> None:
        """Remember for good that something of this scope runs outside its job.

        That it has ended later proves nothing: what it started, and that in turn, can
        have come and gone between two looks and left a process we never saw.
        """
        if scope.breach is None:
            scope.breach = (
                f"process {pid} escaped the job object of {scope.path} and cannot be put into "
                f"it ({why}); the workload counts as running until ballastd is restarted"
            )
            _log.error("%s", scope.breach)

    def terminate(self, scope: str) -> None:
        """End every process in the scope at once; nothing to do if it is gone.

        A breach does not keep the processes in the job alive, but it is reported,
        whatever else goes wrong.
        """
        with _inspecting(f"the job object of {scope}"), self._lock, self._job(scope) as job:
            if job is None:
                return
            held = self._scopes.get(scope)
            if held is None:
                self.api.terminate_job(job)
                return
            try:
                self._end(held)
            except (OSError, ProbeError) as exc:
                if held.breach is None:
                    raise
                raise ProbeError(held.breach) from exc
            if held.breach is not None:
                raise ProbeError(held.breach)

    def _end(self, scope: _Scope) -> None:
        try:
            self._capture(scope)
        finally:
            self.api.terminate_job(scope.job)
        while self._capture(scope):
            self.api.terminate_job(scope.job)

    def remove(self, scope: str) -> None:
        """Close an empty scope's job; idempotent. A breached one is never removed."""
        with self._lock:
            state = self.scope_state(scope)
            held = self._scopes.get(scope)
            if held is not None and held.breach is not None:
                raise ProbeError(held.breach)
            if not state.released:
                raise ProbeError(f"{scope} is {state.value}; refusing to remove it")
            self._scopes.pop(scope, None)
        if held is not None:
            with _inspecting(f"the job object of {scope}"):
                for handle in (*held.members.values(), held.job):
                    self.api.close(handle)

    def scope_state(self, cgroup_path: str) -> ScopeState:
        """A breached scope stays populated: whether it is empty cannot be known.

        That holds this workload's charge without failing the sweep for all others. What
        the escaped processes use is missing from its usage, so it only owes more.
        """
        with (
            _inspecting(f"the job object of {cgroup_path}"),
            self._lock,
            self._job(cgroup_path) as job,
        ):
            if job is None:
                return ScopeState.REMOVED
            held = self._scopes.get(cgroup_path)
            if held is not None:
                self._capture(held)
                if held.breach is not None:
                    return ScopeState.POPULATED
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
                for scope, held in self._scopes.items():
                    if pid in self.api.job_pids(held.job):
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
