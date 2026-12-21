"""Demo driver: real argv child processes without cgroup containment.

For development and end-to-end verification only. Workloads are spawned with
``execve(argv)`` (no shell) in their own session, but no cgroup scope is
created, so release verification covers the *main process only*; use the
``process`` driver in production.

The identity's ``cgroup_path`` is a synthetic, never-mounted path that encodes
the process instance (``/ballast-demo/<workload>/<pid>-<start ticks>``), so
:class:`SyntheticHost` can answer "is this scope populated?" statelessly, even
after a daemon restart when the process is no longer our child.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

from ballastd import hostos
from ballastd.drivers.common import operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.orchestrator.attribution import AttributedHold
from ballastd.orchestrator.sweep import SweepReading
from ballastd.probes.protocol import ScopeState
from ballastd.strict import FrozenDict
from ballastd.topology import Topology
from ballastd.workload import LaunchSpec

__all__ = ["DEMO_CGROUP_ROOT", "DemoDriver", "SyntheticHost", "demo_cgroup", "parse_demo_cgroup"]

DEMO_CGROUP_ROOT = "/ballast-demo"
_NO_HOLDS: Mapping[str, AttributedHold] = FrozenDict()
_DEMO_RE = re.compile(
    r"/ballast-demo/[a-z0-9][a-z0-9._:-]{0,62}/(?P<pid>[1-9][0-9]*)-(?P<t>[0-9]+)"
)


def demo_cgroup(workload_id: str, pid: int, start_ticks: int) -> str:
    return f"{DEMO_CGROUP_ROOT}/{workload_id}/{pid}-{start_ticks}"


def parse_demo_cgroup(path: str) -> tuple[int, int]:
    match = _DEMO_RE.fullmatch(path)
    if match is None:
        raise ProbeError(f"not a demo scope: {path!r}")
    return int(match["pid"]), int(match["t"])


def _read_stat(proc_root: Path, pid: int) -> tuple[str, int] | None:
    """``(state, start ticks)`` of ``pid``, or ``None`` if it does not exist."""
    try:
        raw = (proc_root / str(pid) / "stat").read_bytes()
    except FileNotFoundError:
        return None
    _, sep, tail = raw.rpartition(b") ")
    fields = tail.decode("ascii", "replace").split()
    if not sep or len(fields) < 20:
        raise ProbeError(f"unparseable stat for pid {pid}")
    return fields[0], int(fields[19])


class DemoDriver:
    """Spawns real argv processes; verifies identity via ``/proc`` (pid + start ticks + boot)."""

    def __init__(self, proc_root: Path = Path("/proc")) -> None:
        hostos.require_linux("the demo driver")  # sessions, pidfd signals, /proc identity
        self._proc = proc_root
        self._children: dict[int, subprocess.Popen[bytes]] = {}
        self._lock = threading.Lock()

    @property
    def boot_id(self) -> str:
        return (self._proc / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        hostos.require_linux("the demo driver")  # start_new_session
        with operation("demo launch"):
            child = subprocess.Popen(  # noqa: S603 - argv only, validated, no shell
                list(spec.argv),
                env={"PATH": os.defpath, **spec.env},
                cwd=spec.cwd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            try:
                stat = _read_stat(self._proc, child.pid)
                if stat is None:
                    raise DriverError("process vanished during launch")
                ident = ProcessIdentity(
                    boot_id=self.boot_id,
                    pid=child.pid,
                    start_time_ticks=stat[1],
                    cgroup_path=demo_cgroup(workload_id, child.pid, stat[1]),
                )
            except BaseException:
                child.kill()
                child.wait()
                raise
        with self._lock:
            self._children[child.pid] = child
        return ident

    def _reap(self, pid: int) -> None:
        with self._lock:
            child = self._children.get(pid)
        if child is not None:
            child.poll()

    def is_alive(self, process: ProcessIdentity) -> bool:
        with operation("demo liveness"):
            if process.boot_id != self.boot_id:
                return False
            self._reap(process.pid)
            stat = _read_stat(self._proc, process.pid)
        if stat is None:
            return False
        state, ticks = stat
        return ticks == process.start_time_ticks and state not in ("Z", "X", "x")

    def is_drained(self, process: ProcessIdentity) -> bool:
        return not self.is_alive(process)

    def _signal(self, process: ProcessIdentity, sig: signal.Signals) -> None:
        hostos.require_linux("the demo driver")  # pidfd_send_signal
        with operation("demo signal"):
            if not self.is_alive(process):
                return
            try:
                fd = os.pidfd_open(process.pid)
            except ProcessLookupError:
                return
            try:
                # Re-check after pinning the PID so a recycled PID is never signalled.
                if self.is_alive(process):
                    signal.pidfd_send_signal(fd, sig)
            finally:
                os.close(fd)

    def request_stop(self, process: ProcessIdentity) -> None:
        self._signal(process, signal.SIGTERM)

    def kill(self, process: ProcessIdentity) -> None:
        hostos.require_linux("the demo driver")  # signal.SIGKILL does not exist on Windows
        self._signal(process, signal.SIGKILL)

    def finalize(self, process: ProcessIdentity) -> None:
        """Forget a reaped child after verified release (keeps the table bounded)."""
        with self._lock:
            child = self._children.get(process.pid)
            if child is not None and child.poll() is not None:
                del self._children[process.pid]

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        with self._lock:
            child = self._children.get(process.pid)
        if child is None or (code := child.poll()) is None:
            return None
        return ExitStatus(signal=-code) if code < 0 else ExitStatus(returncode=code)


class SyntheticHost:
    """Cgroup probe + sweep source with constant, fully-free pools.

    Every pool always reports its full capacity as available and no workload
    reports usage, so headroom is exactly ``capacity - Σ charges``: fully
    deterministic. ``alive`` answers whether a (synthetic) scope is populated.
    """

    def __init__(
        self, topology: Topology, alive: Callable[[ProcessIdentity], bool] | None = None
    ) -> None:
        self._topology = topology
        self._alive = alive
        self._boot_id: str | None = None

    def bind_boot(self, boot_id: str) -> None:
        self._boot_id = boot_id

    def is_populated(self, cgroup_path: str) -> bool:
        if self._alive is None:
            return False
        pid, ticks = parse_demo_cgroup(cgroup_path)
        if self._boot_id is None:
            raise ProbeError("synthetic host has no boot id")
        return self._alive(
            ProcessIdentity(
                boot_id=self._boot_id, pid=pid, start_time_ticks=ticks, cgroup_path=cgroup_path
            )
        )

    def scope_state(self, cgroup_path: str) -> ScopeState:
        """Synthetic scopes hold no memory of their own: populated or released."""
        return ScopeState.POPULATED if self.is_populated(cgroup_path) else ScopeState.RELEASED

    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] = _NO_HOLDS,
    ) -> SweepReading:
        # Nothing here is measured, so attributed reservations (refused anyway) stay held.
        available = {p.id: p.capacity_bytes for p in self._topology.pools}
        return SweepReading(available, {w: {} for w in workloads})
