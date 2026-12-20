"""One named container per driver. New containers take image then command in argv."""

import json
from typing import Any

from ballastd.drivers.common import Runtime, name, operation, validate_argv
from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError
from ballastd.lease import ProcessIdentity
from ballastd.strict import StrictModel
from ballastd.workload import LaunchSpec


class ContainerState(StrictModel):
    pid: int
    oom_killed: bool
    exit_code: int
    status: str


class DockerDriver(Runtime):
    def __init__(self, container: str, *, existing: bool = False, **kwargs: Any):
        super().__init__(**kwargs)
        self.container = name(container)
        self.existing = existing

    def inspect(self) -> ContainerState:
        with operation("container inspection"):
            data = json.loads(
                self.run(
                    "docker",
                    "inspect",
                    "--type=container",
                    "--format",
                    "{{json .State}}",
                    self.container,
                )
            )
            state = ContainerState(
                pid=data["Pid"],
                oom_killed=data["OOMKilled"],
                exit_code=data["ExitCode"],
                status=data["Status"],
            )
            if state.pid < 0 or not state.status or not 0 <= state.exit_code <= 255:
                raise DriverError("invalid container state")
            return state

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        if self.existing:
            self.run("docker", "start", self.container)
        else:
            options = []
            for key, value in spec.env.items():
                options.extend(["--env", f"{key}={value}"])
            if spec.cwd:
                options.extend(["--workdir", spec.cwd])
            self.run(
                "docker", "run", "--detach", "--name", self.container, *options, "--", *spec.argv
            )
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
        self._verify(process)
        self.run("docker", "stop", self.container)

    def kill(self, process: ProcessIdentity) -> None:
        self._verify(process)
        self.run("docker", "kill", self.container)

    def remove(self, process: ProcessIdentity) -> None:
        if not self.is_drained(process):
            raise DriverError("container still populated")
        self.run("docker", "rm", self.container)

    def is_drained(self, process: ProcessIdentity) -> bool:
        state = self.inspect()
        return (
            state.status in ("dead", "exited")
            and state.pid == 0
            and self._terminal_drained(process)
        )

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        state = self.inspect()
        return ExitStatus(returncode=state.exit_code) if state.status == "exited" else None
