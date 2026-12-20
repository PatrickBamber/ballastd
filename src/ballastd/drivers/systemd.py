"""One driver per preconfigured unit. The unit owns its ExecStart."""

from dataclasses import dataclass
from typing import Any

from ballastd.drivers.common import Runtime, name, operation, validate_argv
from ballastd.errors import DriverError
from ballastd.lease import ProcessIdentity, validate_cgroup_path
from ballastd.workload import LaunchSpec


@dataclass(frozen=True)
class UnitState:
    main_pid: int
    control_group: str
    sub_state: str
    start_timestamp: str
    active_state: str


class SystemdDriver(Runtime):
    def __init__(self, unit: str, *, user: bool = True, **kwargs: Any):
        super().__init__(**kwargs)
        self.unit = name(unit)
        self.prefix = ("systemctl", "--user") if user else ("systemctl",)

    def _ctl(self, *args: str) -> str:
        return self.run(*self.prefix, *args, "--", self.unit)

    def inspect(self) -> UnitState:
        with operation("unit inspection"):
            raw = self._ctl(
                "show",
                "--all",
                "--property=MainPID,ControlGroup,SubState,ExecMainStartTimestamp,ActiveState,LoadState",
            )
            values = dict(line.split("=", 1) for line in raw.splitlines())
            if (
                values["LoadState"] != "loaded"
                or not values["ActiveState"]
                or not values["SubState"]
            ):
                raise DriverError("unit unavailable")
            group = values["ControlGroup"]
            if group:
                validate_cgroup_path(group)
            pid = int(values["MainPID"])
            if pid < 0 or (pid and not group):
                raise DriverError("invalid unit identity")
            return UnitState(
                pid,
                group,
                values["SubState"],
                values["ExecMainStartTimestamp"],
                values["ActiveState"],
            )

    def is_active(self) -> bool:
        state = self._ctl("is-active")
        if state not in ("active", "reloading", "refreshing"):
            raise DriverError("unexpected is-active response")
        return True

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        validate_argv(spec.argv)
        self._ctl("start")
        state = self.inspect()
        with operation("unit identity"):
            process = self.probe.identity(state.main_pid)
            if state.control_group != process.cgroup_path or not self.is_active():
                raise DriverError("unit containment mismatch")
            return process

    def _verify(self, process: ProcessIdentity) -> None:
        state = self.inspect()
        if (
            state.control_group != process.cgroup_path
            or state.main_pid not in (0, process.pid)
            or (state.main_pid and not self.is_alive(process))
        ):
            raise DriverError("unit identity changed")
        with operation("verify unit containment"):
            if self.probe.proc.read_boot_id() != process.boot_id or (
                state.main_pid and self.probe.process_group_path(process.pid) != process.cgroup_path
            ):
                raise DriverError("unit containment changed")

    def request_stop(self, process: ProcessIdentity) -> None:
        self._verify(process)
        self._ctl("stop", "--no-block")

    def kill(self, process: ProcessIdentity) -> None:
        self._verify(process)
        self._ctl("kill", "--kill-whom=all", "--signal=SIGKILL")

    def is_drained(self, process: ProcessIdentity) -> bool:
        state = self.inspect()
        return (
            state.active_state in ("inactive", "failed")
            and not state.main_pid
            and self._terminal_drained(process)
        )
