"""Direct exec in a delegated cgroup. No preexec_fn in the threaded daemon."""

import math
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ballastd.drivers.common import Runtime, name, operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, ProbeError
from ballastd.lease import ProcessIdentity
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
        super().__init__(**kwargs)
        self.parent = parent
        self.popen = popen
        self.children: dict[ProcessIdentity, subprocess.Popen[bytes]] = {}

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        group = f"{self.parent}/{name(workload_id)}-{uuid4().hex}"
        with operation("direct launch"):
            directory = self.probe.path(group)
            directory.mkdir(parents=True, exist_ok=False)
            if self.probe.is_populated(group):
                raise DriverError("scope already occupied")
            read_fd, write_fd = os.pipe()
            try:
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
        if self.is_alive(process):
            if self.probe.process_group_path(process.pid) != group:
                raise DriverError("process moved")
        elif process not in self.children:
            raise DriverError("cannot verify former scope owner")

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
        child = self.children.get(process)
        if child is not None:
            with operation("reap process"):
                child.wait(timeout=self.timeout)

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        child = self.children.get(process)
        if child is None or (code := child.poll()) is None:
            return None
        return ExitStatus(signal=-code) if code < 0 else ExitStatus(returncode=code)
