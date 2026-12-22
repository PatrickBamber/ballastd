"""Native Windows workloads: argv-only processes, each in a Job Object of its own.

The main process is created suspended, put into the job and only then started. Before
that it is already in the daemon's guard job, so it dies with the daemon even if that
ends between the two steps. Stopping asks politely first (Ctrl+Break to
the workload's own console process group, which most runtimes turn into an orderly
exit) and ends the whole tree with ``TerminateJobObject`` after the grace period, or
at once if there is no console to deliver the request through.

A daemon on the Microsoft Store's Python cannot contain what it starts, so it is refused
every launch, whoever calls the driver.

Workloads do not survive the daemon (see :mod:`ballastd.probes.windows_jobs`).

There is no shell mode, and none by accident: Windows runs ``.bat`` and ``.cmd`` files
through ``cmd.exe``, which would interpret the arguments, so those are refused.
"""

from __future__ import annotations

import math
import os
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Final

from ballastd.drivers.common import name, operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, LaunchRejected, ProbeError
from ballastd.hostos import PACKAGED_PYTHON_PROBLEM, is_packaged_windows_python
from ballastd.lease import ProcessIdentity
from ballastd.probes.protocol import ScopeState
from ballastd.probes.windows_jobs import WindowsJobProbe
from ballastd.win32 import CREATE_NEW_PROCESS_GROUP, CREATE_SUSPENDED, Win32Error
from ballastd.workload import LaunchSpec

__all__ = ["WindowsProcessDriver", "base_environment", "is_batch_file", "launch_environment"]

_BASE_ENV: Final = frozenset(
    {
        "ALLUSERSPROFILE",
        "APPDATA",
        "COMMONPROGRAMFILES",
        "COMPUTERNAME",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
    }
)
"""What Windows programs need to find the system and the user's profile. Everything
else, the daemon's tokens above all, is not passed on."""
_MAX_RETURNCODE: Final = 255


@contextmanager
def _step(action: str) -> Iterator[None]:
    """:func:`operation` that says why: probe and Win32 errors name only PIDs and scopes."""
    try:
        with operation(action):
            yield
    except DriverError as exc:
        cause = exc.__cause__
        if isinstance(cause, ProbeError | Win32Error):
            raise DriverError(f"{action} failed: {cause}") from cause
        raise


def is_batch_file(program: str) -> bool:
    """Would ``CreateProcess`` hand this to ``cmd.exe``? (It ignores trailing dots and spaces.)"""
    return program.rstrip(" .\"'").lower().endswith((".bat", ".cmd"))


def base_environment(environ: Mapping[str, str]) -> dict[str, str]:
    return {key.upper(): value for key, value in environ.items() if key.upper() in _BASE_ENV}


def launch_environment(environ: Mapping[str, str], extra: Mapping[str, str]) -> dict[str, str]:
    """The base environment with the workload's variables.

    Names ignore case on Windows, so of several spellings only the last one is kept.
    """
    merged = {key: (key, value) for key, value in base_environment(environ).items()}
    merged.update((key.upper(), (key, value)) for key, value in extra.items())
    return dict(merged.values())


class WindowsProcessDriver:
    def __init__(
        self,
        jobs: WindowsJobProbe,
        *,
        parent: str = "/ballast",
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        environ: Mapping[str, str] = os.environ,
        timeout: float = 10,
        packaged: Callable[[], bool] = is_packaged_windows_python,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise DriverError("invalid timeout")
        self.jobs = jobs
        self.parent = parent
        self.popen = popen
        self.timeout = timeout
        self._environ = environ
        self._packaged = packaged
        self._children: dict[str, subprocess.Popen[bytes]] = {}
        self._lock = threading.Lock()

    def scope_for(self, workload_id: str) -> str:
        return f"{self.parent}/{name(workload_id)}"

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        if spec.driver != "process":
            raise LaunchRejected(f"the {spec.driver} workload driver needs a Linux host")
        if is_batch_file(spec.argv[0]):
            raise LaunchRejected("batch files run in a shell; launch the program itself")
        if self._packaged():
            raise LaunchRejected(PACKAGED_PYTHON_PROBLEM)
        scope = self.scope_for(workload_id)
        try:
            self.jobs.guard()
            self.jobs.create(scope)
        except OSError as exc:
            raise LaunchRejected(f"cannot create a job object for {scope}: {exc}") from exc
        try:
            child = self.popen(
                list(spec.argv),
                cwd=spec.cwd,
                env=launch_environment(self._environ, spec.env),
                creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            with _step("remove job object"):
                self.jobs.remove(scope)
            raise LaunchRejected(f"cannot start {spec.argv[0]!r}: {exc}") from exc
        with self._lock:
            self._children[scope] = child
        started = False
        try:
            with _step("job object launch"):
                process = self.jobs.adopt(scope, child.pid)
                self.jobs.api.resume(child.pid)
            started = True
            return process
        finally:
            if not started:
                self._abort(scope, child)

    def _abort(self, scope: str, child: subprocess.Popen[bytes]) -> None:
        """End a launch that failed half-way; the child may not be in its job yet."""
        with _step("abort launch"):
            child.kill()
            child.wait(timeout=self.timeout)
            self.jobs.terminate(scope)

    def _child(self, scope: str) -> subprocess.Popen[bytes] | None:
        with self._lock:
            return self._children.get(scope)

    def _verify(self, process: ProcessIdentity) -> str:
        scope = process.cgroup_path
        if scope.rpartition("/")[0] != self.parent or process.boot_id != self.jobs.boot_id:
            raise DriverError("foreign scope")
        return scope

    def is_alive(self, process: ProcessIdentity) -> bool:
        child = self._child(process.cgroup_path)
        with _step("process inspection"):
            if child is not None and child.pid == process.pid:
                return child.poll() is None
            return self.jobs.is_alive(process)

    def is_drained(self, process: ProcessIdentity) -> bool:
        with _step("release verification"):
            return not self.jobs.is_populated(process.cgroup_path)

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        """Exit codes above 255 (``NTSTATUS`` values, i.e. crashes) are reported as 255."""
        child = self._child(process.cgroup_path)
        if child is None or (code := child.poll()) is None:
            return None
        return ExitStatus(returncode=code if 0 <= code <= _MAX_RETURNCODE else _MAX_RETURNCODE)

    def request_stop(self, process: ProcessIdentity) -> None:
        """Ctrl+Break, or termination if that cannot reach the workload.

        It is only sent while we hold a live leader: a process group is named by its
        leader's PID, and one that no longer exists must never address another group.
        """
        with _step("stop workload"):
            scope = self._verify(process)
            child = self._child(scope)
            if child is not None and child.poll() is None:
                try:
                    self.jobs.api.ctrl_break(child.pid)
                except OSError:
                    pass
                else:
                    return
            self.jobs.terminate(scope)

    def kill(self, process: ProcessIdentity) -> None:
        with _step("kill workload"):
            self.jobs.terminate(self._verify(process))

    def finalize(self, process: ProcessIdentity) -> None:
        """Reap the child and close its empty job; idempotent."""
        if process.cgroup_path.rpartition("/")[0] == self.parent:
            self._discard(process.cgroup_path)

    def _discard(self, scope: str) -> None:
        child = self._child(scope)
        with _step("finalize job object"):
            if child is not None:
                child.wait(timeout=self.timeout)
            self.jobs.remove(scope)
        with self._lock:
            self._children.pop(scope, None)

    def reclaim_scope(self, workload_id: str) -> bool:
        scope = self.scope_for(workload_id)
        child = self._child(scope)
        with _step("reclaim job object"):
            if child is not None and child.poll() is None:
                child.kill()
                self.jobs.terminate(scope)
                return False
            if self.jobs.scope_state(scope) is ScopeState.POPULATED:
                self.jobs.terminate(scope)
                return False
        self._discard(scope)
        return True
