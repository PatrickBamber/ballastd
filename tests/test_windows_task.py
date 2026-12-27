"""The Windows task and the ``taskscheduler`` side of ``ballast service``.

``schtasks`` is always a recording fake.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from xml.etree import ElementTree

import pytest
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ballastd import service as svc
from ballastd import supervisor, windows_task
from ballastd.cli import EXIT_FAILED, EXIT_INVALID, main
from ballastd.hostsetup import render_config
from ballastd.service import CommandResult, ServiceError, ServiceSpec
from tests.helpers import UMA
from tests.test_service import FakeRunner

TOKEN = "windows-task-token-" + "t" * 16
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def task_spec(tmp_path: Path, **values: object) -> ServiceSpec:
    fields: dict[str, object] = {
        "executable": tmp_path / "Python Ünï/pythonw.exe",
        "config": tmp_path / "my config/ballastd.toml",
        "log_dir": tmp_path / "logs",
        **values,
    }
    return ServiceSpec(platform="taskscheduler", scope="user", **fields)  # type: ignore[arg-type]


def schtasks(*verbs: str) -> list[list[str]]:
    return [["schtasks", f"/{verb}", "/TN", "ballastd"] for verb in verbs]


def heads(runner: FakeRunner) -> list[list[str]]:
    return [call[:4] for call in runner.calls]


def no_task() -> FakeRunner:
    return FakeRunner({"/Query": CommandResult(1, "", "not found")})


def token_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"BALLASTD_MUTATE_TOKEN={TOKEN}\n")
    path.chmod(0o600)
    return path


def install(spec: ServiceSpec, path: Path, runner: FakeRunner, **kw: object) -> svc.ServiceReport:
    return svc.install(spec, path, runner=runner, system="win32", **kw)  # type: ignore[arg-type]


# -- the definition --------------------------------------------------------------------


def test_the_task_starts_the_supervisor_for_one_user_and_keeps_it_running(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / "ballastd.env"
    data = svc.render(task_spec(tmp_path, env_file=env_file))
    task = ElementTree.fromstring(data)  # noqa: S314

    def text(path: str) -> str | None:
        return task.findtext("/".join(f"t:{part}" for part in path.split("/")), namespaces=NS)

    assert text("Triggers/LogonTrigger/UserId") == text("Principals/Principal/UserId")
    assert text("Triggers/TimeTrigger/Repetition/Interval") == "PT1M"
    assert text("Principals/Principal/RunLevel") == "LeastPrivilege"
    assert text("Settings/MultipleInstancesPolicy") == "IgnoreNew"
    assert text("Settings/ExecutionTimeLimit") == "PT0S"
    words = windows_task.command_of(data)
    assert words[1:5] == ["-P", "-m", "ballastd", "supervise"]
    assert words[-2:] == ["--env-file", str(env_file)]
    assert windows_task.is_task(data)


def test_a_disabled_task_has_no_trigger(tmp_path: Path) -> None:
    task = ElementTree.fromstring(svc.render(task_spec(tmp_path, enable=False)))  # noqa: S314
    triggers = task.find("t:Triggers", NS)
    assert triggers is not None
    assert len(triggers) == 0


@pytest.mark.parametrize("data", [b"", b"<Task/>", b"not xml"])
def test_what_is_no_task_of_ours_is_not_taken_for_one(data: bytes) -> None:
    assert not windows_task.is_task(data)
    with pytest.raises(ValueError, match=r"task|one of them"):
        windows_task.command_of(data)


def test_an_edited_command_is_not_guessed_at(tmp_path: Path) -> None:
    text = svc.render(task_spec(tmp_path)).decode("utf-16")
    edited = text.replace("-P -m", '-P  "-m"').encode("utf-16")
    with pytest.raises(ValueError, match="another way"):
        windows_task.command_of(edited)


_PATH_PART = st.text(
    st.characters(
        exclude_categories=("Cc", "Cs", "Cn", "Zs", "Zl", "Zp"),
        exclude_characters='"',
        include_characters=" ",
    ),
    min_size=1,
    max_size=20,
)


@given(st.lists(_PATH_PART, min_size=1, max_size=4))
def test_the_command_is_read_back_as_written(parts: list[str]) -> None:
    path = "C:\\" + "\\".join(parts) + "x"
    argv = [path, "--config", path]
    data = windows_task.render_task(argv, "S-1-5-21-1", enable=True)
    assert windows_task.command_of(data) == argv


@pytest.mark.parametrize("space", ["\xa0", "\u3000"])
def test_a_path_with_another_kind_of_space_is_read_back(space: str) -> None:
    argv = ["pythonw.exe", "--config", "C:" + f"\\Users\\a{space}b\\ballastd.toml"]
    data = windows_task.render_task(argv, "S-1-5-21-1", enable=True)
    assert windows_task.command_of(data) == argv


# -- what the service refuses ----------------------------------------------------------


@pytest.mark.parametrize("values", [{"host": "127.0.0.1"}, {"port": 7500}])
def test_host_and_port_belong_in_the_configuration(
    tmp_path: Path, values: dict[str, object]
) -> None:
    with pytest.raises(ServiceError, match=r"under \[api\]") as refused:
        svc.render(task_spec(tmp_path, **values))
    assert refused.value.invalid


def test_there_is_no_system_scope(tmp_path: Path) -> None:
    with pytest.raises(ServiceError, match="one user") as refused:
        svc.service_paths("taskscheduler", "system", home=tmp_path, environ={})
    assert refused.value.invalid


def test_the_files_are_in_the_profile(tmp_path: Path) -> None:
    paths = svc.service_paths("taskscheduler", "user", home=tmp_path, environ={})
    assert paths.unit == tmp_path / ".config/ballastd/ballastd.task.xml"
    assert paths.env_file == tmp_path / ".config/ballastd/ballastd.env"
    assert paths.log_dir == tmp_path / "AppData/Local/ballastd"


# -- install, start, stop, status, uninstall -------------------------------------------


def test_install_registers_and_starts_without_writing_the_token(tmp_path: Path) -> None:
    spec = task_spec(tmp_path, env_file=token_file(tmp_path / "ballastd.env"))
    definition, runner = tmp_path / "ballastd.task.xml", no_task()
    report = install(spec, definition, runner)
    assert report.written
    assert heads(runner) == schtasks("Query", "End", "Create", "Run")
    assert runner.calls[2][4:] == ["/XML", str(definition), "/F"]
    assert TOKEN not in definition.read_bytes().decode("utf-16")
    assert TOKEN not in json.dumps([report.to_json(), runner.calls])


def test_install_without_start_and_dry_run(tmp_path: Path) -> None:
    definition, runner = tmp_path / "ballastd.task.xml", no_task()
    report = install(task_spec(tmp_path), definition, runner, dry_run=True)
    assert runner.calls == []
    assert not definition.exists()
    assert [c[1] for c in report.commands] == ["/End", "/Create", "/Run"]
    report = install(task_spec(tmp_path), definition, runner, start=False)
    assert heads(runner) == schtasks("Query", "End", "Create", "Change")
    assert runner.calls[-1][4:] == ["/DISABLE"]
    assert "off until" in report.notes[0]


def test_a_task_of_somebody_else_is_replaced_only_by_force(tmp_path: Path) -> None:
    definition, runner = tmp_path / "ballastd.task.xml", FakeRunner()
    with pytest.raises(ServiceError, match="--force") as refused:
        install(task_spec(tmp_path), definition, runner)
    assert refused.value.invalid
    assert heads(runner) == schtasks("Query")
    assert not definition.exists()
    install(task_spec(tmp_path), definition, runner, force=True)
    install(task_spec(tmp_path), definition, FakeRunner())


def test_a_definition_that_ballast_did_not_write_is_left_alone(tmp_path: Path) -> None:
    definition = tmp_path / "ballastd.task.xml"
    definition.write_text("<Task/>")
    runner = no_task()
    with pytest.raises(ServiceError, match="--force"):
        install(task_spec(tmp_path), definition, runner)
    with pytest.raises(ServiceError, match="not generated"):
        svc.uninstall("taskscheduler", "user", definition, runner=runner, system="win32")
    assert runner.calls == []
    assert definition.read_text() == "<Task/>"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_install_refuses_a_token_file_that_others_can_read(tmp_path: Path) -> None:
    env_file = token_file(tmp_path / "ballastd.env")
    env_file.chmod(0o644)
    runner = no_task()
    with pytest.raises(ServiceError):
        install(task_spec(tmp_path, env_file=env_file), tmp_path / "t.xml", runner)
    assert runner.calls == []


def test_install_refuses_an_open_address_without_tokens(tmp_path: Path) -> None:
    runner = no_task()
    with pytest.raises(ServiceError, match="refusing to bind"):
        install(task_spec(tmp_path), tmp_path / "t.xml", runner, bind_host="0.0.0.0")
    assert runner.calls == []


def test_start_and_stop_last_beyond_the_next_logon(tmp_path: Path) -> None:
    definition = tmp_path / "ballastd.task.xml"
    install(task_spec(tmp_path), definition, no_task())
    runner = FakeRunner()
    stopped = svc.stop("taskscheduler", "user", definition, runner=runner)
    assert [c[1:2] + c[4:] for c in runner.calls] == [["/Change", "/DISABLE"], ["/End"]]
    assert "next logon" in stopped.notes[0]
    runner.calls.clear()
    svc.start("taskscheduler", "user", definition, runner=runner)
    assert [c[1:2] + c[4:] for c in runner.calls] == [["/Change", "/ENABLE"], ["/Run"]]


def test_uninstall_ends_and_deletes_the_task(tmp_path: Path) -> None:
    definition = tmp_path / "ballastd.task.xml"
    install(task_spec(tmp_path), definition, no_task())
    runner = FakeRunner()
    report = svc.uninstall("taskscheduler", "user", definition, runner=runner, system="win32")
    assert heads(runner) == schtasks("End", "Delete")
    assert report.removed
    assert report.notes == []
    assert not definition.exists()


def test_uninstall_succeeds_if_the_task_is_gone_already(tmp_path: Path) -> None:
    definition = tmp_path / "ballastd.task.xml"
    install(task_spec(tmp_path), definition, no_task())
    gone = CommandResult(1, "", "the system cannot find the file specified")
    runner = FakeRunner({"/Delete": gone, "/Query": gone})
    report = svc.uninstall("taskscheduler", "user", definition, runner=runner, system="win32")
    assert heads(runner) == schtasks("End", "Delete", "Query")
    assert report.removed
    assert not definition.exists()


def test_a_task_that_cannot_be_deleted_keeps_its_definition(tmp_path: Path) -> None:
    definition = tmp_path / "ballastd.task.xml"
    install(task_spec(tmp_path), definition, no_task())
    before = definition.read_bytes()
    runner = FakeRunner({"/Delete": CommandResult(1, "", "Access is denied.")})
    with pytest.raises(ServiceError, match="Access is denied"):
        svc.uninstall("taskscheduler", "user", definition, runner=runner, system="win32")
    assert definition.read_bytes() == before


def test_status_tells_registered_from_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(tmp_path))
    definition = tmp_path / "ballastd.task.xml"
    absent = svc.status("taskscheduler", "user", definition, runner=no_task())
    assert absent.state == {
        "installed": False,
        "generated": False,
        "registered": False,
        "running": False,
    }
    install(task_spec(tmp_path), definition, no_task())
    log_dir = svc.service_paths("taskscheduler", "user").log_dir
    assert log_dir is not None
    log_dir.mkdir(parents=True)
    with supervisor._only_one(log_dir):
        running = svc.status("taskscheduler", "user", definition, runner=FakeRunner())
    assert running.state == dict.fromkeys(running.state, True)


# -- CLI -------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    config = tmp_path / ".config/ballastd/ballastd.toml"
    config.parent.mkdir(parents=True)
    config.write_text(render_config(UMA, state_dir=str(tmp_path / "state"), driver="fake"))
    return tmp_path


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = no_task()
    monkeypatch.setattr(svc, "run_command", fake)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(
        svc, "resolve_windowless_python", lambda explicit: Path.cwd() / "pythonw.exe"
    )
    monkeypatch.setattr(svc, "_windows_user", lambda: "S-1-5-21-1")
    monkeypatch.setattr(svc, "_check_auth", lambda *args: None)
    return fake


def cli(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(main, ["service", *args, "--platform", "taskscheduler"])
    return result.exit_code, result.output


def test_print_shows_the_task_as_text_without_a_token(home: Path, runner: FakeRunner) -> None:
    token_file(home / ".config/ballastd/ballastd.env")
    code, output = cli("print")
    assert code == 0, output
    assert "<?xml" in output
    assert "supervise" in output
    assert "--env-file" in output
    assert TOKEN not in output
    assert runner.calls == []


@pytest.mark.parametrize("extra", [["--scope", "system"], ["--host", "127.0.0.2"], ["--port", "9"]])
def test_the_command_refuses_what_a_task_cannot_do(
    home: Path, runner: FakeRunner, extra: list[str]
) -> None:
    code, output = cli("print", *extra)
    assert code == EXIT_INVALID, output
    assert runner.calls == []


def test_reinstalling_keeps_the_token_file(home: Path, runner: FakeRunner) -> None:
    elsewhere = token_file(home / "secret place/tokens.env")
    definition = home / ".config/ballastd/ballastd.task.xml"
    code, output = cli("install", "--env-file", str(elsewhere))
    assert code == 0, output
    code, output = cli("install")
    assert code == 0, output
    assert svc.installed_env_file("taskscheduler", definition) == (elsewhere, True)
    code, output = cli("status", "--json")
    assert code == EXIT_FAILED, output
    assert json.loads(output)["state"]["generated"] is True


def test_start_and_stop_need_an_installed_service(home: Path, runner: FakeRunner) -> None:
    for verb in ("start", "stop"):
        code, output = cli(verb)
        assert code == EXIT_INVALID
        assert "service install" in output
    assert runner.calls == []


def test_uninstall_does_not_drain(home: Path, runner: FakeRunner) -> None:
    assert cli("install")[0] == 0
    runner.calls.clear()
    code, output = cli("uninstall", "--drain")
    assert code == EXIT_INVALID, output
    assert "ballast drain --close" in output
    assert runner.calls == []
