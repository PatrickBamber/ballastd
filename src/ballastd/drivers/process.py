"""Direct exec in a delegated cgroup. No preexec_fn in the threaded daemon.

Each workload runs in ``<parent>/<workload_id>``. The daemon owns ``parent``
(it is delegated to it) and workload ids are unique and never reused, so the
scope path is known before launch and identifies the workload on its own:
after a crash, or once the main process has exited while workers remain, the
scope can still be signalled and reclaimed.
"""

import math
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from ballastd import hostos
from ballastd.drivers.common import Runtime, name, operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, LaunchRejected, ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.probes.protocol import ScopeState
from ballastd.workload import LaunchSpec

# A fixed helper moves itself before exec so even early forks inherit the group.
# The status descriptor closes on successful exec. No user text enters the script.
_ENTER = """
import os, sys
fd = int(sys.argv[1])
try:
    os.set_inheritable(fd, False)
    with open(sys.argv[2], 'w') as stream:
        stream.write(str(os.getpid()))
    env = {key.removeprefix("BALLASTD_"): value for key, value in os.environ.items()
           if key.startswith("BALLASTD_")}
    os.execvpe(sys.argv[3], sys.argv[3:], env)
except BaseException:
    os.write(fd, b'failed')
    os._exit(127)
"""


class ProcessDriver(Runtime):
    def __init__(
        self,
        *,
        parent: str = "/ballast",
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        **kwargs: Any,
    ):
        hostos.require_linux("the process driver")
        super().__init__(**kwargs)
        self.parent = parent
        self.popen = popen
        self.children: dict[ProcessIdentity, subprocess.Popen[bytes]] = {}
        self._lock = threading.Lock()

    def scope_for(self, workload_id: str) -> str:
        return f"{self.parent}/{name(workload_id)}"

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        group = self.scope_for(workload_id)
        with operation("direct launch"):
            try:
                self.probe.delegate_memory(self.parent)
                directory = self.probe.path(group)
                directory.mkdir(parents=True, exist_ok=False)
            except (OSError, ProbeError) as exc:
                # No child was started. Never reclaim a pre-existing scope.
                raise LaunchRejected(f"cannot create workload scope {group}: {exc}") from exc
            if self.probe.is_populated(group):
                raise LaunchRejected("scope already occupied")
            read_fd, write_fd = os.pipe()
            try:
                hostos.require_linux("the process driver")  # start_new_session, pass_fds
                try:
                    child = self.popen(
                        [
                            sys.executable,
                            "-I",
                            "-S",
                            "-c",
                            _ENTER,
                            str(write_fd),
                            str(self.probe.file(group, "cgroup.procs")),
                            *spec.argv,
                        ],
                        start_new_session=True,
                        pass_fds=(write_fd,),
                        cwd=spec.cwd,
                        env={
                            "BALLASTD_PATH": os.defpath,
                            **{f"BALLASTD_{key}": value for key, value in spec.env.items()},
                        },
                    )
                finally:
                    os.close(write_fd)
                try:
                    if not select.select([read_fd], [], [], self.timeout)[0] or os.read(read_fd, 1):
                        raise DriverError("scope entry or exec failed")
                    process = self.probe.identity(child.pid)
                    if process.cgroup_path != group:
                        raise DriverError("unexpected process containment")
                    with self._lock:
                        self.children[process] = child
                    return process
                except (DriverError, ProbeError, OSError, ValueError):
                    try:
                        child.kill()
                        child.wait(timeout=self.timeout)
                    finally:
                        # The exec may have forked before identity collection failed.
                        if self.probe.is_populated(group):
                            self.probe.file(group, "cgroup.kill").write_text("1")
                    raise
            finally:
                os.close(read_fd)

    def _verify(self, process: ProcessIdentity) -> None:
        group = process.cgroup_path
        if (
            group.rpartition("/")[0] != self.parent
            or self.probe.proc.read_boot_id() != process.boot_id
        ):
            raise DriverError("foreign scope")
        # A live leader must still be inside its scope. Once it has exited, the
        # scope itself is the ownership anchor (a direct child of the delegated
        # parent, named after a never-reused workload id, this boot), so workers
        # it left behind can be stopped even after a daemon restart.
        if self.is_alive(process) and self.probe.process_group_path(process.pid) != group:
            raise DriverError("process moved")

    def _child(self, process: ProcessIdentity) -> subprocess.Popen[bytes] | None:
        with self._lock:
            return self.children.get(process)

    def is_alive(self, process: ProcessIdentity) -> bool:
        # Reap our own exited child first, so it never lingers as a "live" zombie.
        child = self._child(process)
        if child is not None:
            with operation("reap process"):
                child.poll()
        return super().is_alive(process)

    def reclaim_scope(self, workload_id: str) -> bool:
        group = self.scope_for(workload_id)
        with operation("reclaim scope"):
            state = self.probe.scope_state(group)
            if state is ScopeState.REMOVED:
                return True
            if state is ScopeState.POPULATED:
                self.probe.file(group, "cgroup.kill").write_text("1")
                return False
            if state is ScopeState.PINNED:
                return False  # user pages outlive the processes: fail closed
            with self._lock:
                owned = [p for p in self.children if p.cgroup_path == group]
            for process in owned:
                self.finalize(process)
            # A helper still between fork and scope entry must not be able to
            # enter after recovery. Successful removal closes that race.
            self.probe.remove_scope(group)
            return True

    def finalize(self, process: ProcessIdentity) -> None:
        """Reap the child and remove its released scope; idempotent (removed is fine)."""
        with self._lock:
            child = self.children.pop(process, None)
        with operation("finalize scope"):
            if child is not None:
                child.wait(timeout=self.timeout)
            if process.cgroup_path.rpartition("/")[0] == self.parent:
                self.probe.remove_scope(process.cgroup_path)

    def request_stop(self, process: ProcessIdentity) -> None:
        with operation("terminate scope"):
            self._verify(process)
            group = process.cgroup_path
            # Pin each PID before checking membership to avoid signalling a recycled PID.
            for pid in self.probe.scope_pids(group):
                try:
                    fd = os.pidfd_open(pid)
                except ProcessLookupError:
                    continue
                try:
                    if pid in self.probe.scope_pids(group):
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                finally:
                    os.close(fd)

    def kill(self, process: ProcessIdentity) -> None:
        with operation("kill scope"):
            self._verify(process)
            self.probe.file(process.cgroup_path, "cgroup.kill").write_text("1")

    def stop(self, process: ProcessIdentity, grace: float = 5) -> None:
        if grace < 0 or not math.isfinite(grace):
            raise DriverError("invalid grace period")
        self.request_stop(process)
        deadline = time.monotonic() + grace
        while not self.is_drained(process):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.kill(process)
                break
            time.sleep(min(remaining, 0.05))
        child = self._child(process)
        if child is not None:
            with operation("reap process"):
                child.wait(timeout=self.timeout)
        self._remove_released_scope(process)

    def _remove_released_scope(self, process: ProcessIdentity) -> None:
        """Best effort: drop an empty scope so it never outlives its workload.

        Only a :attr:`~ScopeState.RELEASED` scope is removed; a pinned one stays
        for release verification to see. Failures are left to :meth:`finalize`.
        """
        group = process.cgroup_path
        if group.rpartition("/")[0] != self.parent:
            return
        with suppress(ProbeError, OSError):
            if self.probe.scope_state(group) is ScopeState.RELEASED:
                self.probe.remove_scope(group)

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        child = self._child(process)
        if child is None or (code := child.poll()) is None:
            return None
        return ExitStatus(signal=-code) if code < 0 else ExitStatus(returncode=code)
