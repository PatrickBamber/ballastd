import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from ballastd.drivers import DockerDriver, Driver, ExitStatus, ProcessDriver
from ballastd.drivers.common import validate_argv
from ballastd.errors import DriverError, ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.probes import CgroupV2Probe
from ballastd.workload import LaunchSpec

PROCESS = ProcessIdentity(
    pid=20,
    start_time_ticks=88,
    boot_id="01234567-0123-0123-0123-0123456789ab",
    cgroup_path="/ballast/job-abc",
)
SPEC = LaunchSpec(argv=("image", "arg; echo hi"))
CONTAINER = '{"Pid":20,"Status":"running","ExitCode":0,"OOMKilled":false}'


@pytest.fixture
def probe() -> Mock:
    p = Mock(spec=CgroupV2Probe)
    p.identity.return_value = PROCESS
    p.is_alive.return_value = True
    p.scope_removed.return_value = False
    p.proc = Mock()
    p.proc.read_boot_id.return_value = PROCESS.boot_id
    p.process_group_path.return_value = PROCESS.cgroup_path
    p.is_drained.return_value = False
    return p


def result(output: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, output)


def info_result() -> subprocess.CompletedProcess[str]:
    return result(
        json.dumps(
            {
                "id": "c" * 64,
                "name": "/job",
                "labels": {"ballastd.workload_id": "job"},
                "stop_signal": None,
                "auto_remove": False,
                "restart": {"Name": "no"},
            }
        )
    )


@pytest.mark.parametrize("existing", [True, False])
def test_docker(probe: Mock, *, existing: bool) -> None:
    runner = Mock(return_value=result(CONTAINER))
    d = DockerDriver("job", probe=probe, runner=runner, existing=existing)
    assert isinstance(d, Driver)
    if existing:
        assert d.launch("job", SPEC) == PROCESS
    else:
        # A new container is verified after launch: its own docker scope, name and label.
        scoped = PROCESS.model_copy(update={"cgroup_path": f"/docker/{'c' * 64}"})
        probe.identity.return_value = scoped
        runner.side_effect = [result("c" * 64 + "\n"), result(CONTAINER), info_result()]
        assert d.launch("job", SPEC) == scoped
        runner.side_effect = None
        probe.identity.return_value = PROCESS
    args = runner.call_args_list[0].args[0]
    if existing:
        assert args == ["docker", "start", "job"]
    else:
        assert args[-3:] == ["--", *SPEC.argv]
    runner.side_effect = [result(CONTAINER), info_result(), result()]
    d.request_stop(PROCESS)
    # A non-blocking stop signal: the engine, not docker, owns the grace period.
    assert runner.call_args.args[0] == ["docker", "kill", "--signal=SIGTERM", "job"]
    runner.side_effect = None
    d.kill(PROCESS)
    runner.return_value = result('{"Pid":0,"Status":"exited","ExitCode":137,"OOMKilled":true}')
    assert d.inspect().oom_killed
    assert d.exit_status(PROCESS) == ExitStatus(returncode=137)
    with pytest.raises(DriverError):
        d.remove(PROCESS)
    probe.is_drained.return_value = True
    d.remove(PROCESS)
    assert runner.call_args.args[0] == ["docker", "rm", "job"]


@pytest.mark.parametrize(
    "fault",
    [
        subprocess.TimeoutExpired("inspect", 1),
        FileNotFoundError(),
        subprocess.CompletedProcess([], 1, ""),
        result("malformed"),
    ],
)
def test_unknown_never_drained(probe: Mock, fault: object) -> None:
    runner = Mock(side_effect=[fault])
    probe.is_drained.return_value = True
    d = DockerDriver("job", runner=runner, probe=probe)
    with pytest.raises(DriverError):
        d.is_drained(PROCESS)
    probe.is_drained.assert_not_called()


@pytest.mark.parametrize("bad", ["", "--help", "job;echo", "a\0b", "../job"])
def test_bad_targets(bad: str) -> None:
    with pytest.raises(DriverError):
        DockerDriver(bad)


@pytest.mark.linux
def test_process(tmp_path: Path, probe: Mock) -> None:
    probe.path.return_value = tmp_path / "job"
    probe.file.side_effect = lambda group, name: tmp_path / name
    probe.is_populated.return_value = False
    probe.proc = Mock()
    probe.proc.read_boot_id.return_value = PROCESS.boot_id
    probe.process_group_path.return_value = PROCESS.cgroup_path
    probe.scope_pids.return_value = (20, 21)
    popen = Mock(return_value=Mock(pid=20))
    d = ProcessDriver(probe=probe, popen=popen)
    assert isinstance(d, Driver)
    assert d.launch("job-abc", SPEC) == PROCESS
    assert popen.call_args.kwargs["start_new_session"]
    assert popen.call_args.args[0][-2:] == list(SPEC.argv)
    popen.return_value.poll.return_value = -9
    with (
        patch("os.pidfd_open", return_value=123),
        patch("os.close"),
        patch("signal.pidfd_send_signal") as send,
    ):
        d.stop(PROCESS, grace=0)
        assert send.call_count == 2
    assert (tmp_path / "cgroup.kill").read_text() == "1"
    assert d.exit_status(PROCESS) == ExitStatus(signal=9)
    probe.process_group_path.return_value = "/other"
    with pytest.raises(DriverError):
        d.kill(PROCESS)


def test_reuse(probe: Mock) -> None:
    probe.identity.return_value = PROCESS.model_copy(update={"start_time_ticks": 89})
    runner = Mock(return_value=result(CONTAINER))
    with pytest.raises(DriverError):
        DockerDriver("job", runner=runner, probe=probe).kill(PROCESS)
    assert runner.call_count == 1


@pytest.mark.parametrize("argv", [(), ("",), ("x\0",), ("x", 1), ["x"]])
def test_invalid_argv_is_refused(argv: object) -> None:
    with pytest.raises(DriverError):
        validate_argv(argv)  # type: ignore[arg-type]


def test_unreadable_process_is_an_error_not_dead(probe: Mock) -> None:
    probe.is_alive.side_effect = ProbeError()
    with pytest.raises(DriverError):
        DockerDriver("job", probe=probe, runner=Mock()).is_alive(PROCESS)


def test_removed_scope_requires_terminal_state(probe: Mock) -> None:
    runner = Mock(return_value=result(CONTAINER))
    d = DockerDriver("job", probe=probe, runner=runner)
    probe.scope_removed.return_value = True
    assert not d.is_drained(PROCESS)
    runner.return_value = result('{"Pid":0,"Status":"exited","ExitCode":0,"OOMKilled":false}')
    assert d.is_drained(PROCESS)
    probe.scope_removed.side_effect = ProbeError("inspection failed")
    with pytest.raises(DriverError):
        d.is_drained(PROCESS)


@pytest.mark.linux
def test_clean_stop(probe: Mock) -> None:
    probe.is_drained.return_value = True
    probe.scope_pids.return_value = ()
    d = ProcessDriver(probe=probe)
    d.stop(PROCESS, grace=0)
    probe.file.assert_not_called()


@pytest.mark.linux
def test_failed_launch(tmp_path: Path, probe: Mock) -> None:
    probe.path.return_value = tmp_path / "scope"
    probe.is_populated.return_value = False
    probe.identity.side_effect = ProbeError()
    popen = Mock(return_value=Mock(pid=20))
    d = ProcessDriver(probe=probe, popen=popen)
    with pytest.raises(DriverError):
        d.launch("job", SPEC)
    popen.return_value.kill.assert_called_once()
    popen.return_value.wait.assert_called_once()


@pytest.mark.linux
def test_restarted_driver_can_reclaim_workers(tmp_path: Path, probe: Mock) -> None:
    probe.is_alive.return_value = False
    probe.file.return_value = tmp_path / "cgroup.kill"
    driver = ProcessDriver(probe=probe)
    driver.kill(PROCESS)
    assert probe.file.return_value.read_text() == "1"
    driver.finalize(PROCESS)
    probe.remove_scope.assert_called_once_with(PROCESS.cgroup_path)
