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
_SIGNAL_RE = re.compile(r"(?:SIG)?[A-Z][A-Z0-9+-]*|[0-9]{1,2}", re.IGNORECASE)
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{64}")
_DOCKER_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_RUNNING = ("running", "paused", "restarting")
_ABSENT = ("no such object", "no such container")
# ``index`` yields null for keys docker omits (``StopSignal`` when the image sets none).
_INFO_FORMAT = (
    '{"id":{{json .Id}},"name":{{json .Name}},'
    '"labels":{{json (index .Config "Labels")}},'
    '"stop_signal":{{json (index .Config "StopSignal")}},'
    '"auto_remove":{{json (index .HostConfig "AutoRemove")}},'
    '"restart":{{json (index .HostConfig "RestartPolicy")}}}'
)


def container_name(workload_id: str) -> str:
    """The container a ``docker`` workload runs as (workload ids are never reused).

    Injective: docker names forbid ``:``, so ``_`` is escaped as ``__`` and
    ``:`` as ``_.`` (every ``_`` in the result starts one such pair).
    """
    escaped = _NAME_PREFIX + name(workload_id).replace("_", "__").replace(":", "_.")
    if not _DOCKER_NAME_RE.fullmatch(escaped):
        raise DriverError("workload id cannot name a container")
    return escaped


def container_scopes(container_id: str) -> tuple[str, ...]:
    """Where docker puts a container's cgroup (systemd and cgroupfs cgroup drivers)."""
    return (f"/system.slice/docker-{container_id}.scope", f"/docker/{container_id}")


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
    auto_remove: bool
    restart: str
    """Restart policy name (``"no"`` or empty: never restarted by docker)."""


_LINES_KEPT = 400


class DockerDriver(Runtime):
    def __init__(
        self,
        container: str,
        *,
        existing: bool = False,
        launch_timeout: float = 900,
        **kwargs: Any,
    ):
        """``container`` is a name or full id; prefer the immutable id once known.

        ``launch_timeout`` bounds ``docker run``, which includes pulling a missing image.
        """
        super().__init__(**kwargs)
        if not math.isfinite(launch_timeout) or launch_timeout <= 0:
            raise DriverError("invalid launch timeout")
        self.container = name(container)
        self.existing = existing
        self.launch_timeout = launch_timeout
        self._scope: str | None = None
        """The container's cgroup, once seen (it outlives the init PID's exit)."""

    # -- inspection -----------------------------------------------------------------

    def _inspect(self, fmt: str, ref: str | None = None) -> Any | None:
        """Decoded ``docker inspect`` output; ``None`` iff docker reports no such container."""
        target = self.container if ref is None else ref
        result = self.call("docker", "inspect", "--type=container", "--format", fmt, target)
        if result.returncode != 0:
            if any(text in (result.stderr or "").lower() for text in _ABSENT):
                return None
            raise DriverError(f"docker exited with {result.returncode}")
        with operation("container inspection"):
            return json.loads(result.stdout)

    def reservation_scope(self, *, before_launch: bool = False) -> str | None:
        """Verify a newly named container against its local init process."""
        data = self._inspect('{"id":{{json .Id}},"pid":{{json .State.Pid}},"name":{{json .Name}}}')
        if data is None:
            return None
        if before_launch:
            raise DriverError("choose an unused Docker container name")
        with operation("container attribution"):
            if not _CONTAINER_ID_RE.fullmatch(data["id"]) or (
                data["id"] != self.container and data["name"] != "/" + self.container
            ):
                raise DriverError("unexpected Docker container identity")
            pid = data["pid"]
            if type(pid) is not int or pid < 0:
                raise DriverError("invalid Docker container PID")
            if not pid:
                return None
            group = self.probe.process_group_path(pid)
            if container_id_of(group) != data["id"]:
                raise DriverError("container does not match its local cgroup")
            return group

    def state(self, ref: str | None = None) -> ContainerState | None:
        """The container's state, or ``None`` once it is confirmed not to exist."""
        data = self._inspect("{{json .State}}", ref)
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

    def inspect(self, ref: str | None = None) -> ContainerState:
        state = self.state(ref)
        if state is None:
            raise DriverError(f"no such container {ref or self.container}")
        return state

    def info(self, ref: str | None = None) -> ContainerInfo | None:
        """Identity and ownership of the container, or ``None`` if it does not exist."""
        data = self._inspect(_INFO_FORMAT, ref)
        if data is None:
            return None
        with operation("container inspection"):
            labels = data["labels"] or {}
            info = ContainerInfo(
                id=data["id"],
                name=data["name"].removeprefix("/"),
                workload_id=labels.get(WORKLOAD_LABEL),
                stop_signal=(data["stop_signal"] or "SIGTERM").upper(),
                auto_remove=data["auto_remove"],
                restart=data["restart"]["Name"],
            )
            if not _SIGNAL_RE.fullmatch(info.stop_signal):
                raise DriverError("invalid container stop signal")
            if not _CONTAINER_ID_RE.fullmatch(info.id):
                raise DriverError("invalid container id")
            return info

    # -- lifecycle ------------------------------------------------------------------

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        ref = None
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
            # ballastd's own options come first: a stray positional in docker_args
            # (read by docker as the image) can then never turn them into the
            # container's command. Duplicates are rejected above and the result
            # is verified below.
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
                if f'container name "/{self.container}" is already in use' in (result.stderr or ""):
                    # Someone else's container holds the name: nothing of ours exists.
                    raise LaunchRejected(f"container name {self.container} is already in use")
                # Anything else (a port already bound, a missing GPU) may have left
                # a created container: the engine reclaims it by name.
                raise DriverError(f"docker run exited with {result.returncode}")
            # Inspect what docker actually created, by the id it printed.
            ref = result.stdout.strip()
            if not _CONTAINER_ID_RE.fullmatch(ref):
                raise DriverError("docker run printed no container id")
        state = self.inspect(ref)
        if state.status != "running" or not state.pid:
            raise DriverError("container did not start")
        with operation("container identity"):
            process = self.probe.identity(state.pid)
        if ref is not None:
            self._check_launched(workload_id, ref, process)
        self._scope = process.cgroup_path
        return process

    def _check_launched(self, workload_id: str, ref: str, process: ProcessIdentity) -> None:
        """The container docker created is the one ballastd asked for, or it is removed."""
        info = self.info(ref)
        problem = None
        if info is None:
            problem = "container vanished after launch"
        elif info.id != ref or info.name != self.container or info.workload_id != workload_id:
            problem = "container name or label differs from the requested ones"
        elif container_id_of(process.cgroup_path) != info.id:
            problem = f"container cgroup {process.cgroup_path} is not its own docker scope"
        elif info.auto_remove or info.restart not in ("", "no"):
            problem = "container would be removed or restarted by docker"
        if problem is None:
            return
        if info is not None:
            self.call("docker", "rm", "--force", info.id)  # the engine verifies by reclaim
        raise DriverError(problem)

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

    def output(self, _: ProcessIdentity) -> str | None:
        """The end of the container's log. ``docker rm`` deletes it for good."""
        result = self.call(
            "docker", "logs", "--tail", str(_LINES_KEPT), self.container, errors="replace"
        )
        return result.stdout + result.stderr if result.returncode == 0 else None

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
        """Stop this workload's container; ``True`` iff it and its cgroup are gone.

        Idempotent and polled. The container object stays in docker, as the
        anchor for the next poll, until it has exited *and* its cgroup is
        verifiably released (or removed); only then is it removed. Everything
        after the ownership check targets the immutable container id. Only a
        container labelled for ``workload_id`` is ever touched: anything else
        under the name is foreign and fails closed.
        """
        info = self.info()
        if info is None:
            return True
        if info.workload_id != workload_id:
            raise DriverError(f"container {self.container} is not owned by {workload_id}")
        container = DockerDriver(
            info.id, probe=self.probe, runner=self.runner, timeout=self.timeout
        )
        state = container.inspect()
        scopes = set(container_scopes(info.id))
        if self._scope is not None:
            scopes.add(self._scope)
        if state.pid:
            with operation("container cgroup"):
                group = self.probe.group_of_pid(state.pid)
            if group is not None:
                self._scope = group
                scopes.add(group)
        if state.status in _RUNNING or state.pid:
            container.call("docker", "kill", info.id)  # verified on this or the next poll
            state = container.inspect()
            if state.status in _RUNNING or state.pid:
                return False
        with operation("container cgroup"):
            if not all(self.probe.scope_state(scope).released for scope in scopes):
                return False  # keep the container: it anchors the next poll
        container.call("docker", "rm", info.id)  # verified, not trusted
        return container.state() is None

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
