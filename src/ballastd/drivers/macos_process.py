"""Native workloads on macOS: one session and process group per workload.

macOS has no cgroups, so a workload is contained by its process group (see
:mod:`ballastd.probes.process_group` for what that does and does not cover).
Teardown is verified: SIGTERM to the group, poll until no member is left,
SIGKILL after the grace period, and success only once nothing survives.

A process that left the group (an *escapee*, recorded by the probe) is part of the
workload: the scope is not drained while it runs, the leader is not reaped, and it is
signalled by its PID, only after its start time was confirmed. The probe stores these
records next to the launch records. A process that leaves the group and whose parents up
to the workload end between two looks is missed, and one that launchd or another service
starts is never tracked.

A cgroup scope can be found from the workload id alone; a process group cannot.
The driver therefore writes a *launch record* (``<records>/<workload id>.json``)
before any user code runs. The child is a fixed helper that waits for one byte
from the daemon and only then replaces itself with the workload's argv:

1. start the helper in a new session and read its identity;
2. store the record atomically;
3. release the helper, which calls ``execvpe(argv)`` with the same PID.

If the daemon dies before step 3, the helper reads end-of-file and exits. So
without a record nothing was ever started, and with one
:meth:`MacosProcessDriver.reclaim_scope` finds the group after a crash.

macOS has no pidfd, and the id of an empty group can be reused. The driver
therefore reaps its child only after the group and its escapees are gone: until then the id
cannot be reused, even if the leader exited long ago. A group adopted after a
restart has no such anchor. It is signalled only while the probe can prove that
it is the workload's, checked right before the signal.
"""

from __future__ import annotations

import logging
import math
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import FileIO
from pathlib import Path

from ballastd import hostos
from ballastd.drivers.common import name, operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, LaunchRejected, ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.probes.process_group import (
    SCOPE_ROOT,
    GroupUnproven,
    ProcessGroupProbe,
    ScopeProcesses,
    group_scope,
)
from ballastd.workload import LaunchSpec

__all__ = ["MacosProcessDriver"]

log = logging.getLogger("ballastd")

_FEATURE = "the process-group driver"
_POLL_S = 0.05

_HELPER = """
import os, signal, sys
gate, status = int(sys.argv[1]), int(sys.argv[2])
try:
    os.set_inheritable(status, False)
    if os.read(gate, 1) != b"1":
        os._exit(0)
    os.close(gate)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    env = {key.removeprefix("BALLASTD_"): value for key, value in os.environ.items()
           if key.startswith("BALLASTD_")}
    os.execvpe(sys.argv[3], sys.argv[3:], env)
except BaseException:
    os.write(status, b"failed")
    os._exit(127)
"""


@contextmanager
def _pipe() -> Iterator[tuple[FileIO, FileIO]]:
    """Both ends of a pipe, closed on exit whatever happens (closing twice is fine)."""
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", 0) as reader, os.fdopen(write_fd, "wb", 0) as writer:
        yield reader, writer


class MacosProcessDriver:
    """Launches argv in its own process group. Runs on any POSIX host (for tests)."""

    parent = SCOPE_ROOT

    def __init__(
        self,
        records: Path,
        *,
        probe: ProcessGroupProbe | None = None,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        timeout: float = 10,
    ) -> None:
        hostos.require_posix(_FEATURE)
        if not math.isfinite(timeout) or timeout <= 0:
            raise DriverError("invalid timeout")
        self.probe = probe or ProcessGroupProbe()
        self.probe.keep_escapees(records)
        self.timeout = timeout
        self._records = records
        self._popen = popen
        self._children: dict[ProcessIdentity, subprocess.Popen[bytes]] = {}
        self._lock = threading.Lock()
        self._reaping = threading.Lock()

    def scope_for(self, workload_id: str) -> str:
        """Names the launch record; the bound identity carries the group's own scope."""
        return f"{SCOPE_ROOT}/{name(workload_id)}"

    def _record(self, workload_id: str) -> Path:
        return self._records / f"{name(workload_id)}.json"

    def _write_record(self, record: Path, process: ProcessIdentity) -> None:
        partial = record.with_suffix(".tmp")
        partial.write_text(process.model_dump_json(), encoding="utf-8")
        partial.replace(record)

    def _drop_records(self, process: ProcessIdentity) -> None:
        """Remove the record of ``process``, and any that an earlier boot left behind."""
        for record in self._records.glob("*.json"):
            try:
                found = self._read_record(record)
            except ValueError:
                continue
            if found is not None and (found == process or found.boot_id != process.boot_id):
                record.unlink(missing_ok=True)

    @staticmethod
    def _read_record(record: Path) -> ProcessIdentity | None:
        try:
            return ProcessIdentity.model_validate_json(record.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        record = self._record(workload_id)
        try:
            self._records.mkdir(mode=0o700, parents=True, exist_ok=True)
            if record.exists():
                raise LaunchRejected(f"{workload_id} already has a launch record")
        except OSError as exc:
            raise LaunchRejected(f"cannot create launch records: {exc}") from exc
        with (
            operation("direct launch"),
            _pipe() as (gate_read, gate_write),
            _pipe() as (status_read, status_write),
        ):
            child = self._spawn(spec, gate_read.fileno(), status_write.fileno())
            gate_read.close()
            status_write.close()
            try:
                process = self.probe.identity(child.pid)
                self._write_record(record, process)
                gate_write.write(b"1")
                ready = select.select([status_read], [], [], self.timeout)[0]
                if not ready or status_read.read(1):
                    raise DriverError(f"cannot execute {spec.argv[0]!r}")
            except BaseException:
                self._abandon(child)
                raise
        self.probe.anchor(process.cgroup_path)
        with self._lock:
            self._children[process] = child
        return process

    def _spawn(self, spec: LaunchSpec, gate: int, status: int) -> subprocess.Popen[bytes]:
        argv = [sys.executable, "-I", "-S", "-c", _HELPER, str(gate), str(status), *spec.argv]
        env = {"PATH": os.defpath, **spec.env}
        try:
            return self._popen(
                argv,
                start_new_session=True,
                pass_fds=(gate, status),
                cwd=spec.cwd,
                env={f"BALLASTD_{key}": value for key, value in env.items()},
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise LaunchRejected(f"cannot start a process: {exc}") from exc

    def _abandon(self, child: subprocess.Popen[bytes]) -> None:
        """Kill a failed launch. Its record, if any, stays for :meth:`reclaim_scope`."""
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            child.kill()
        child.wait(timeout=self.timeout)

    def _child(self, process: ProcessIdentity) -> subprocess.Popen[bytes] | None:
        with self._lock:
            return self._children.get(process)

    def _find(self, process: ProcessIdentity) -> ScopeProcesses | None:
        """What still runs of this workload, or ``None`` if nothing does.

        Reaps the leader, but only once the group and its escapees are gone: see the
        module docstring.
        """
        if process.cgroup_path != group_scope(process.pid, process.start_time_ticks):
            raise DriverError(f"foreign scope {process.cgroup_path}")
        if process.boot_id != self.probe.host.read_boot_id():
            return None
        child = self._child(process)
        if child is not None and child.returncode is not None:
            return None
        found = self.probe.look(process.cgroup_path)
        if found.group or found.escaped:
            return found
        if child is not None:
            with self._reaping:
                self.probe.release_anchor(process.cgroup_path)
                child.poll()
        return None

    def _survives(self, process: ProcessIdentity) -> bool:
        return self._find(process) is not None

    def _signal(self, process: ProcessIdentity, signum: signal.Signals) -> None:
        if process.pid == os.getpgrp():
            raise DriverError("refusing to signal the daemon's own process group")
        try:
            found = self._find(process)
        except GroupUnproven:
            self._signal_escapees(process, signum)
            raise
        if found is None:
            return
        try:
            if found.group:
                self._signal_group(process, signum)
        finally:
            self._signal_escapees(process, signum)

    def _signal_group(self, process: ProcessIdentity, signum: signal.Signals) -> None:
        child = self._child(process)
        try:
            with self._reaping:
                if child is None or child.returncode is None:
                    os.killpg(process.pid, signum)
        except ProcessLookupError:
            return
        except PermissionError:
            again = self._find(process)
            if again is not None and again.group:
                raise

    def _signal_escapees(self, process: ProcessIdentity, signum: signal.Signals) -> None:
        """Signal each recorded escapee by its PID, if that is still the same process.

        One that cannot be confirmed or signalled is left: it keeps the scope populated.
        """
        for pid, started in sorted(self.probe.escapees(process.cgroup_path)):
            try:
                row = self.probe.process(pid)
                if row is None or row.started != started:
                    continue
                if pid <= 1 or pid == os.getpid() or row.pgid == os.getpgrp():
                    continue
                os.kill(pid, signum)
            except ProcessLookupError:
                continue
            except (ProbeError, PermissionError) as exc:
                log.warning("cannot signal process %d, which left its group: %s", pid, exc)

    def request_stop(self, process: ProcessIdentity) -> None:
        with operation("terminate process group"):
            self._signal(process, signal.SIGTERM)

    def kill(self, process: ProcessIdentity) -> None:
        hostos.require_posix(_FEATURE)
        with operation("kill process group"):
            self._signal(process, signal.SIGKILL)

    def is_alive(self, process: ProcessIdentity) -> bool:
        with operation("process inspection"):
            return self.probe.is_alive(process)

    def is_drained(self, process: ProcessIdentity) -> bool:
        with operation("release verification"):
            return not self._survives(process)

    def stop(self, process: ProcessIdentity, grace: float = 5) -> None:
        """Terminate the group and its escapees; returns only once none is left."""
        if grace < 0 or not math.isfinite(grace):
            raise DriverError("invalid grace period")
        self.request_stop(process)
        if not self._drains_within(process, grace):
            deadline = time.monotonic() + self.timeout
            while True:
                self.kill(process)
                if self._drains_within(process, _POLL_S):
                    break
                if time.monotonic() >= deadline:
                    raise DriverError(f"process group {process.pid} survived SIGKILL")
        self.finalize(process)

    def _drains_within(self, process: ProcessIdentity, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not self.is_drained(process):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, _POLL_S))
        return True

    def finalize(self, process: ProcessIdentity) -> None:
        """Reap the child and drop the records of a released scope; idempotent."""
        with operation("finalize process group"):
            if self._survives(process):
                raise ProbeError(f"process group {process.pid} is still populated")
            child = self._child(process)
            if child is not None:
                child.wait(timeout=self.timeout)
            self.probe.forget(process.cgroup_path)
            self._drop_records(process)
        with self._lock:
            self._children.pop(process, None)

    def reclaim_scope(self, workload_id: str) -> bool:
        with operation("reclaim process group"):
            process = self._read_record(self._record(workload_id))
            if process is None:
                self._record(workload_id).with_suffix(".tmp").unlink(missing_ok=True)
                return True
        if not self.is_drained(process):
            self.kill(process)
            return False
        self.finalize(process)
        return True

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        """Known once the group and its escapees are gone; the leader is not reaped before."""
        child = self._child(process)
        if child is None or self._survives(process) or (code := child.returncode) is None:
            return None
        return ExitStatus(signal=-code) if code < 0 else ExitStatus(returncode=code)
