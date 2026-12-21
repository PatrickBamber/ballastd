"""One named container per driver. New containers take image then command in argv.

A container managed for a workload (:func:`container_name`) is labelled
``ballastd.workload_id=<workload_id>`` and runs in the container runtime's own
cgroup (``/system.slice/docker-<id>.scope`` or ``/docker/<id>``), not in the
daemon's delegated subtree. The :class:`~ballastd.lease.ProcessIdentity` of
the container's init process therefore names that cgroup, and the probe sweep
reads the container's real memory from it.

A container that no longer exists (``docker inspect`` reports *no such
object*) is a positive terminal state: release then rests on the cgroup alone.
Any other inspection failure is unknown and fails closed.
"""

import json
import math
import re
from typing import Any

from ballastd.drivers.common import Runtime, name, operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, LaunchRejected
from ballastd.lease import ProcessIdentity
from ballastd.strict import StrictModel
from ballastd.workload import LaunchSpec, validate_docker_args

__all__ = [
    "WORKLOAD_LABEL",
    "ContainerInfo",
    "ContainerState",
    "DockerDriver",
    "container_id_of",
    "container_name",
]

#: Label carrying the owning workload id; only containers bearing it are ever removed.
WORKLOAD_LABEL = "ballastd.workload_id"
_NAME_PREFIX = "ballastd-"
# ``.../docker-<id>.scope`` (systemd cgroup driver) or ``.../docker/<id>`` (cgroupfs).
_CONTAINER_SCOPE_RE = re.compile(r"/(?:docker-([0-9a-f]{64})\.scope|docker/([0-9a-f]{64}))$")
_SIGNAL_RE = re.compile(r"(?:SIG)?[A-Z][A-Z0-9+-]*|[0-9]{1,2}")
_ABSENT = ("no such object", "no such container")
# ``index`` yields null for keys docker omits (``StopSignal`` when the image sets none).
_INFO_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},'
    '"labels":{{json (index .Config "Labels")}},'
    '"stop_signal":{{json (index .Config "StopSignal")}}}'
)


def container_name(workload_id: str) -> str:
    """The container a ``docker`` workload runs as (workload ids are never reused)."""
    # Workload ids are ``[a-z0-9._:-]``; docker names forbid ``:`` but ids never hold ``_``.
    return name(_NAME_PREFIX + workload_id.replace(":", "_"))


def container_id_of(cgroup_path: str) -> str | None:
    """The full container id a docker cgroup path names, or ``None`` if it names none."""
    match = _CONTAINER_SCOPE_RE.search(cgroup_path)
    return None if match is None else match.group(1) or match.group(2)


class ContainerState(StrictModel):
    pid: int
    oom_killed: bool
    exit_code: int
    status: str


class ContainerInfo(StrictModel):
    id: str
    name: str
    workload_id: str | None
    """The ``ballastd.workload_id`` label (``None``: not a ballastd container)."""
    stop_signal: str
    """Signal for a graceful stop (the image's ``STOPSIGNAL``, default ``SIGTERM``)."""


class DockerDriver(Runtime):
    def __init__(
        self,
        container: str,
        *,
        existing: bool = False,
        launch_timeout: float = 900,
        **kwargs: Any,
    ):
        """``launch_timeout`` bounds ``docker run``, which includes pulling a missing image."""
        super().__init__(**kwargs)
        if not math.isfinite(launch_timeout) or launch_timeout <= 0:
            raise DriverError("invalid launch timeout")
        self.container = name(container)
        self.existing = existing
        self.launch_timeout = launch_timeout

    # -- inspection -----------------------------------------------------------------

    def _inspect(self, fmt: str) -> Any | None:
        """Decoded ``docker inspect`` output; ``None`` iff docker reports no such container."""
        result = self.call("docker", "inspect", "--type=container", "--format", fmt, self.container)
        if result.returncode != 0:
            if any(text in (result.stderr or "").lower() for text in _ABSENT):
                return None
            raise DriverError(f"docker exited with {result.returncode}")
        with operation("container inspection"):
            return json.loads(result.stdout)

    def state(self) -> ContainerState | None:
        """The container's state, or ``None`` once it is confirmed not to exist."""
        data = self._inspect("{{json .State}}")
        if data is None:
            return None
        with operation("container inspection"):
            state = ContainerState(
                pid=data["Pid"],
                oom_killed=data["OOMKilled"],
                exit_code=data["ExitCode"],
                status=data["Status"],
            )
            if state.pid < 0 or not state.status or not 0 <= state.exit_code <= 255:
                raise DriverError("invalid container state")
            return state

    def inspect(self) -> ContainerState:
        state = self.state()
        if state is None:
            raise DriverError(f"no such container {self.container}")
        return state

    def info(self) -> ContainerInfo | None:
        """Identity and ownership of the container, or ``None`` if it does not exist."""
        data = self._inspect(_INFO_FORMAT)
        if data is None:
            return None
        with operation("container inspection"):
            labels = data["labels"] or {}
            info = ContainerInfo(
                id=data["id"],
                name=data["name"].removeprefix("/"),
                workload_id=labels.get(WORKLOAD_LABEL),
                stop_signal=data["stop_signal"] or "SIGTERM",
            )
            if not _SIGNAL_RE.fullmatch(info.stop_signal):
                raise DriverError("invalid container stop signal")
            return info

    # -- lifecycle ------------------------------------------------------------------

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        if self.existing:
            self.run("docker", "start", self.container)
        else:
            try:
                validate_docker_args(spec.docker_args)
            except ValueError as exc:
                raise LaunchRejected(str(exc)) from exc
            options = ["--label", f"{WORKLOAD_LABEL}={name(workload_id)}"]
            for key, value in spec.env.items():
                options.extend(["--env", f"{key}={value}"])
            if spec.cwd:
                options.extend(["--workdir", spec.cwd])
            result = self.call(
                "docker",
                "run",
                "--detach",
                "--name",
                self.container,
                *options,
                *spec.docker_args,
                "--",
                *spec.argv,
                timeout=self.launch_timeout,
            )
            if result.returncode != 0:
                if "already in use" in (result.stderr or ""):
                    # Someone else's container: nothing of ours was created.
                    raise LaunchRejected(f"container name {self.container} is already in use")
                raise DriverError(f"docker run exited with {result.returncode}")
        state = self.inspect()
        if state.status != "running" or not state.pid:
            raise DriverError("container did not start")
        with operation("container identity"):
            return self.probe.identity(state.pid)

    def _verify(self, process: ProcessIdentity) -> None:
        with operation("container verification"):
            if self.inspect().pid != process.pid or not self.probe.identity(
                process.pid
            ).same_containment(process):
                raise DriverError("container identity changed")

    def request_stop(self, process: ProcessIdentity) -> None:
        """Send the container's stop signal without waiting (the engine owns the grace)."""
        self._verify(process)
        info = self.info()
        if info is None:
            return
        self.run("docker", "kill", f"--signal={info.stop_signal}", self.container)

    def kill(self, process: ProcessIdentity) -> None:
        self._verify(process)
        self.run("docker", "kill", self.container)

    def stop(self, process: ProcessIdentity, grace: float = 5) -> None:
        """``docker stop`` with ``grace`` seconds before docker kills the container."""
        if grace < 0 or not math.isfinite(grace):
            raise DriverError("invalid grace period")
        self._verify(process)
        seconds = max(1, math.ceil(grace))
        timeout = seconds + self.timeout
        self.run("docker", "stop", "-t", str(seconds), self.container, timeout=timeout)

    def remove(self, process: ProcessIdentity) -> None:
        if not self.is_drained(process):
            raise DriverError("container still populated")
        self.run("docker", "rm", self.container)

    def finalize(self, process: ProcessIdentity) -> None:
        """Remove the drained container; idempotent (an absent container is fine)."""
        if self.state() is None:
            return
        try:
            self.remove(process)
        except DriverError:
            if self.state() is not None:
                raise

    def reclaim_scope(self, workload_id: str) -> bool:
        """Force-remove this workload's container; ``True`` iff it and its cgroup are gone.

        Only a container labelled for ``workload_id`` is ever touched: anything
        else under the name is foreign and fails closed.
        """
        info = self.info()
        if info is None:
            return True
        if info.workload_id != workload_id:
            raise DriverError(f"container {self.container} is not owned by {workload_id}")
        state = self.inspect()
        group = None
        if state.pid:
            with operation("container cgroup"):
                group = self.probe.group_of_pid(state.pid)
        self.call("docker", "rm", "--force", self.container)  # verified below, not trusted
        if self.state() is not None:
            return False
        if group is None:
            return True
        with operation("container cgroup"):
            return self.probe.scope_state(group).released

    # -- observation ----------------------------------------------------------------

    def is_drained(self, process: ProcessIdentity) -> bool:
        state = self.state()
        if state is None:
            return self._terminal_drained(process)
        return (
            state.status in ("dead", "exited")
            and state.pid == 0
            and self._terminal_drained(process)
        )

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        state = self.state()
        if state is None or state.status != "exited":
            return None
        return ExitStatus(returncode=state.exit_code)
