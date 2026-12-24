"""``ballast service``: systemd unit / launchd plist rendering and install flows.

The service manager is always a recording fake (:class:`FakeRunner`): no test
runs ``systemctl``, ``launchctl`` or ``loginctl``, and every file goes under
``tmp_path`` (``HOME`` / ``XDG_CONFIG_HOME`` are redirected for CLI tests).
"""

from __future__ import annotations

import configparser
import json
import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ballastd import __version__, envfile
from ballastd import service as svc
from ballastd.cli import EXIT_FAILED, EXIT_INVALID, main
from ballastd.hostsetup import render_config
from ballastd.service import (
    LAUNCHD_LABEL,
    MARKER,
    CommandResult,
    ServiceError,
    ServiceSpec,
    render_launchd_plist,
    render_systemd_unit,
    systemd_quote,
)
from tests.helpers import UMA

EXE = Path("/opt/ballast/bin/ballast")
CONFIG = Path("/etc/ballastd/ballastd.toml")


GONE = ["launchctl", "print", "gui/501/dev.ballastd.daemon"]


class FakeRunner:
    def __init__(self, responses: dict[str, CommandResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.responses = responses or {}

    def __call__(self, argv: Sequence[str]) -> CommandResult:
        self.calls.append(list(argv))
        for key, result in self.responses.items():
            if key in " ".join(argv):
                return result
        return CommandResult(113 if argv[:2] == GONE[:2] else 0, "", "")


def spec(
    platform: svc.Platform = "systemd", scope: svc.Scope = "user", **kw: object
) -> ServiceSpec:
    values: dict[str, object] = {"executable": EXE, "config": CONFIG, **kw}
    return ServiceSpec(platform=platform, scope=scope, **values)  # type: ignore[arg-type]


# -- systemd quoting -------------------------------------------------------------------


def systemd_words(value: str) -> list[str]:
    """Reference parser for the ExecStart subset :func:`systemd_quote` emits.

    systemd resolves ``%`` specifiers on the whole line, then splits words
    (double quotes with C escapes), and expands ``$`` when executing, except
    in the executable path (``argv[0]``), which it never expands.
    """
    value = value.replace("%%", "%")
    words: list[str] = []
    i = 0
    while i < len(value):
        if value[i] == " ":
            i += 1
        elif value[i] == '"':
            i += 1
            buf: list[str] = []
            while value[i] != '"':
                if value[i] == "\\":
                    buf.append(value[i + 1])
                    i += 2
                else:
                    buf.append(value[i])
                    i += 1
            i += 1
            words.append("".join(buf))
        else:
            end = value.find(" ", i)
            end = len(value) if end == -1 else end
            words.append(value[i:end])
            i = end
    return [w if i == 0 else w.replace("$$", "$") for i, w in enumerate(words)]


@given(st.lists(st.text(st.characters(blacklist_categories=("Cc", "Cs"))), min_size=1))
def test_systemd_quote_round_trips(args: list[str]) -> None:
    assert systemd_words(svc.exec_start(args)) == args


def test_executable_dollar_is_not_doubled() -> None:
    """systemd never expands variables in argv[0], so ``$$`` there would stay literal."""
    assert systemd_quote("/opt/a$b/ballast", executable=True) == '"/opt/a$b/ballast"'
    assert systemd_quote("/opt/a$b/ballast") == '"/opt/a$$b/ballast"'
    line = svc.exec_start(["/opt/a$b/ballast", "--config", "/c/$x"])
    assert line == '"/opt/a$b/ballast" --config "/c/$$x"'
    assert systemd_words(line) == ["/opt/a$b/ballast", "--config", "/c/$x"]


@pytest.mark.parametrize(
    ("arg", "quoted"),
    [
        ("/usr/bin/ballast", "/usr/bin/ballast"),
        ("--config", "--config"),
        ("50%", "50%%"),
        ("a b", '"a b"'),
        ("$HOME", '"$$HOME"'),
        ('say "hi"\\', '"say \\"hi\\"\\\\"'),
        ("", '""'),
        (";", '";"'),
    ],
)
def test_systemd_quote_examples(arg: str, quoted: str) -> None:
    assert systemd_quote(arg) == quoted


@pytest.mark.parametrize("bad", ["a\nb", "tab\there", "nul\x00", "del\x7f"])
def test_control_characters_are_refused(bad: str) -> None:
    with pytest.raises(ServiceError) as exc:
        systemd_quote(bad)
    assert exc.value.invalid
    with pytest.raises(ServiceError):
        spec(config=Path("/etc") / bad)


# -- systemd unit ----------------------------------------------------------------------


def parse_unit(text: str) -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser(strict=True, comment_prefixes=("#",))
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(text)
    return parser


def test_user_unit_contents() -> None:
    text = render_systemd_unit(
        spec(env_file=Path("/home-less/x/ballastd.env"), host="127.0.0.1", port=7500)
    )
    assert text.startswith(f"{MARKER} (ballastd {__version__}).")
    unit = parse_unit(text)
    assert "After" not in unit["Unit"]  # the user manager has no network-online.target
    service = unit["Service"]
    assert service["Type"] == "simple"
    assert service["Delegate"] == "yes"
    assert service["DelegateSubgroup"] == "supervisor"
    assert service["KillMode"] == "process"
    assert service["Restart"] == "always"
    assert service["RestartSec"] == "3"
    assert service["EnvironmentFile"] == "-/home-less/x/ballastd.env"
    assert service["NoNewPrivileges"] == "yes"
    assert systemd_words(service["ExecStart"]) == [
        str(EXE), "serve", "--config", str(CONFIG), "--host", "127.0.0.1", "--port", "7500",
    ]  # fmt: skip
    assert unit["Install"]["WantedBy"] == "default.target"


def test_system_unit_and_environment() -> None:
    unit = parse_unit(render_systemd_unit(spec(scope="system", environment={"A_B": 'x "%y'})))
    assert unit["Install"]["WantedBy"] == "multi-user.target"
    assert unit["Unit"]["After"] == "network-online.target"
    assert "EnvironmentFile" not in unit["Service"]
    assert unit["Service"]["Delegate"] == "yes"
    assert unit["Service"]["Environment"] == '"A_B=x \\"%%y"'


def test_unit_quotes_hostile_paths() -> None:
    config = Path('/srv/my cfg/%h $USER "x".toml')
    text = render_systemd_unit(spec(config=config))
    exec_start = parse_unit(text)["Service"]["ExecStart"]
    assert systemd_words(exec_start) == [str(EXE), "serve", "--config", str(config)]


def test_spec_validation() -> None:
    for bad in (
        {"executable": Path("ballast")},
        {"config": Path("rel.toml")},
        {"host": "1.2.3.4; rm"},
        {"host": "a b"},
        {"port": 70000},
        {"environment": {"1BAD": "x"}},
        {"environment": {"OK": "a\nb"}},
    ):
        with pytest.raises(ServiceError) as exc:
            spec(**bad)
        assert exc.value.invalid
    with pytest.raises(ServiceError):
        render_systemd_unit(spec(env_file=Path("/etc/back\\slash.env")))


def _baseline_verify_ok(tmp: Path, exe: Path) -> bool:
    unit = tmp / "baseline.service"
    unit.write_text(f"[Service]\nType=oneshot\nExecStart={systemd_quote(str(exe))}\n")
    result = subprocess.run(  # noqa: S603 - fixed argv, offline analysis
        ["systemd-analyze", "verify", "--man=no", str(unit)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="needs systemd-analyze")
def test_systemd_analyze_accepts_unit(tmp_path: Path) -> None:
    """Offline ``systemd-analyze verify`` of the rendered file (loads nothing)."""
    exe = tmp_path / "bin $dir" / "ballast"  # verify fails if argv[0]'s $ were doubled
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    plain = tmp_path / "plain"
    plain.write_text("#!/bin/sh\n")
    plain.chmod(0o755)
    if not _baseline_verify_ok(tmp_path, plain):
        pytest.skip("systemd-analyze verify unusable in this environment")
    unit = tmp_path / "ballastd.service"
    unit.write_text(
        render_systemd_unit(
            spec(
                executable=exe,
                config=tmp_path / "c %h $x.toml",
                env_file=tmp_path / "ballastd.env",
            )
        )
    )
    result = subprocess.run(  # noqa: S603
        ["systemd-analyze", "verify", "--man=no", str(unit)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "ballastd.service" not in result.stderr, result.stderr


# -- launchd plist ---------------------------------------------------------------------


def test_launchd_plist_contents(tmp_path: Path) -> None:
    data = render_launchd_plist(spec("launchd", log_dir=tmp_path / "logs", port=7500))
    plist = plistlib.loads(data)
    assert plist["Label"] == LAUNCHD_LABEL == "dev.ballastd.daemon"
    assert plist["ProgramArguments"] == [
        str(EXE),
        "serve",
        "--config",
        str(CONFIG),
        "--port",
        "7500",
    ]
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] is True
    assert plist["AbandonProcessGroup"] is True
    assert svc.PLIST_MARKER in data
    assert plist["StandardOutPath"] == str(tmp_path / "logs/ballastd.out.log")
    assert plist["StandardErrorPath"] == str(tmp_path / "logs/ballastd.err.log")
    assert plist["EnvironmentVariables"]["PYTHONUNBUFFERED"] == "1"
    assert plist["EnvironmentVariables"]["PATH"].startswith("/opt/ballast/bin:")
    assert data.startswith(b"<?xml")


def test_launchd_plist_is_injection_safe() -> None:
    hostile = Path("/srv/</string><key>Label</key><string>evil&amp;</string>.toml")
    plist = plistlib.loads(render_launchd_plist(spec("launchd", config=hostile)))
    assert plist["Label"] == LAUNCHD_LABEL
    assert plist["ProgramArguments"][3] == str(hostile)
    assert set(plist) == {
        "Label", "ProgramArguments", "RunAtLoad", "KeepAlive", "ThrottleInterval",
        "AbandonProcessGroup",
        "ProcessType", "Umask", "StandardOutPath", "StandardErrorPath", "EnvironmentVariables",
    }  # fmt: skip


def test_launchd_disabled_does_not_run_at_load() -> None:
    plist = plistlib.loads(render_launchd_plist(spec("launchd", enable=False)))
    assert plist["RunAtLoad"] is False
    assert "KeepAlive" not in plist  # it would imply RunAtLoad


@given(st.text(st.characters(blacklist_categories=("Cc", "Cs")), min_size=1))
def test_launchd_round_trips_any_path(name: str) -> None:
    config = Path("/cfg") / name.replace("/", "_")
    plist = plistlib.loads(render_launchd_plist(spec("launchd", config=config)))
    assert plist["ProgramArguments"][3] == str(config)


# -- platform / paths ------------------------------------------------------------------


def test_resolve_platform() -> None:
    assert svc.resolve_platform("auto", "linux") == "systemd"
    assert svc.resolve_platform("auto", "darwin") == "launchd"
    assert svc.resolve_platform("launchd", "linux") == "launchd"
    assert svc.resolve_platform("auto", "win32") == "taskscheduler"
    assert svc.resolve_platform("taskscheduler", "linux") == "taskscheduler"
    with pytest.raises(ServiceError):
        svc.resolve_platform("auto", "freebsd14")
    with pytest.raises(ServiceError):
        svc.resolve_platform("upstart", "linux")
    assert svc.native_platform("freebsd14") is None


def test_service_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    user = svc.service_paths("systemd", "user", home=home, environ={})
    assert user.unit == home / ".config/systemd/user/ballastd.service"
    assert user.config == home / ".config/ballastd/ballastd.toml"
    assert user.env_file == home / ".config/ballastd/ballastd.env"
    xdg = svc.service_paths("systemd", "user", home=home, environ={"XDG_CONFIG_HOME": "/xdg"})
    assert xdg.unit == Path("/xdg/systemd/user/ballastd.service")
    relative = svc.service_paths("systemd", "user", home=home, environ={"XDG_CONFIG_HOME": "x"})
    assert relative.unit == user.unit
    assert svc.service_paths("systemd", "system").unit == Path(
        "/etc/systemd/system/ballastd.service"
    )
    agent = svc.service_paths("launchd", "user", home=home, environ={})
    assert agent.unit == home / "Library/LaunchAgents/dev.ballastd.daemon.plist"
    assert agent.log_dir == home / "Library/Logs/ballastd"
    daemon = svc.service_paths("launchd", "system", home=home, environ={})
    assert daemon.unit == Path("/Library/LaunchDaemons/dev.ballastd.daemon.plist")


def test_resolve_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert svc.resolve_executable(Path("/x/ballast")) == Path("/x/ballast")
    assert svc.resolve_executable(Path("rel/ballast")).is_absolute()
    found = svc.resolve_executable()
    assert found.is_absolute()
    assert found.name == "ballast"
    venv = tmp_path / "venv/bin"
    venv.mkdir(parents=True)
    real = venv / "ballast"
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "ballast").symlink_to(real)
    monkeypatch.setattr(sys, "executable", str(venv / "python"))
    monkeypatch.setenv("PATH", str(shims))
    assert svc.resolve_executable() == shims / "ballast"
    monkeypatch.setenv("PATH", str(tmp_path))
    assert svc.resolve_executable() == real
    monkeypatch.setattr(sys, "executable", str(tmp_path / "py"))
    monkeypatch.setenv("PATH", str(shims))
    assert svc.resolve_executable() == shims / "ballast"
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ServiceError, match="--executable"):
        svc.resolve_executable()


# -- atomic writes ---------------------------------------------------------------------


def test_write_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "deep/dir/unit.service"
    svc.write_atomic(target, b"one")
    assert target.read_bytes() == b"one"
    assert target.stat().st_mode & 0o777 == 0o644
    svc.write_atomic(target, b"two", mode=0o600)
    assert target.read_bytes() == b"two"
    assert target.stat().st_mode & 0o777 == 0o600

    def broken_replace(self: Path, other: Path) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        svc.write_atomic(target, b"three")
    assert target.read_bytes() == b"two"
    assert sorted(p.name for p in target.parent.iterdir()) == ["unit.service"]
    with pytest.raises(ServiceError):
        svc.write_atomic(tmp_path / "deep", b"x")


def test_is_generated(tmp_path: Path) -> None:
    unit = tmp_path / "u"
    unit.write_text(render_systemd_unit(spec()))
    assert svc.is_generated("systemd", unit)
    unit.write_text("[Service]\n")
    assert not svc.is_generated("systemd", unit)
    plist = tmp_path / "p"
    plist.write_bytes(render_launchd_plist(spec("launchd")))
    assert svc.is_generated("launchd", plist)
    plist.write_bytes(plistlib.dumps({"Label": "other"}))
    assert not svc.is_generated("launchd", plist)
    plist.write_bytes(b"not a plist")
    assert not svc.is_generated("launchd", plist)
    assert not svc.is_generated("launchd", tmp_path / "missing")


# -- install / uninstall / status (library) --------------------------------------------


def test_install_systemd_user(tmp_path: Path) -> None:
    unit = tmp_path / "systemd/user/ballastd.service"
    runner = FakeRunner({"show-user": CommandResult(0, "no\n")})
    report = svc.install(
        spec(env_file=tmp_path / "ballastd.env"),
        unit,
        runner=runner,
        euid=1000,
        uid=1000,
        system="linux",
        user_name="someone",
    )
    assert report.written
    assert unit.read_text() == render_systemd_unit(spec(env_file=tmp_path / "ballastd.env"))
    assert runner.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "ballastd.service"],
        ["systemctl", "--user", "restart", "ballastd.service"],
        ["loginctl", "show-user", "1000", "--property=Linger", "--value"],
    ]
    assert any("loginctl enable-linger someone" in n for n in report.notes)
    data = report.to_json()
    assert data["commands"] == runner.calls[:3]
    assert data["path"] == str(unit)


def test_install_linger_on_and_no_enable_start(tmp_path: Path) -> None:
    runner = FakeRunner({"show-user": CommandResult(0, "yes\n")})
    report = svc.install(
        spec(enable=False),
        tmp_path / "u.service",
        start=False,
        runner=runner,
        euid=1000,
        system="linux",
    )
    assert runner.calls[0] == ["systemctl", "--user", "daemon-reload"]
    assert len(runner.calls) == 2
    assert not any("linger" in n for n in report.notes)


def test_install_dry_run_touches_nothing(tmp_path: Path) -> None:
    runner = FakeRunner()
    unit = tmp_path / "u.service"
    report = svc.install(spec("launchd"), unit, dry_run=True, runner=runner, uid=501, euid=0)
    assert not unit.exists()
    assert runner.calls == []
    assert not report.written
    assert report.dry_run
    assert report.commands[-1] == ["launchctl", "bootstrap", "gui/501", str(unit)]


def test_install_refusals(tmp_path: Path) -> None:
    unit = tmp_path / "u.service"
    cases: list[tuple[ServiceSpec, dict[str, object], str]] = [
        (spec(), {"system": "darwin", "euid": 1000}, "not this host's service manager"),
        (spec(scope="system"), {"system": "linux", "euid": 1000}, "sudo"),
        (spec(), {"system": "linux", "euid": 0}, "--scope system"),
    ]
    for case, kwargs, match in cases:
        with pytest.raises(ServiceError, match=match) as exc:
            svc.install(case, unit, runner=FakeRunner(), **kwargs)  # type: ignore[arg-type]
        assert exc.value.invalid
    assert not unit.exists()


def test_install_never_clobbers_foreign_units(tmp_path: Path) -> None:
    unit = tmp_path / "u.service"
    unit.write_text("[Service]\nExecStart=/bin/true\n")
    with pytest.raises(ServiceError, match="--force") as exc:
        svc.install(spec(), unit, runner=FakeRunner(), euid=1000, system="linux")
    assert exc.value.invalid
    assert unit.read_text() == "[Service]\nExecStart=/bin/true\n"
    svc.install(spec(), unit, force=True, runner=FakeRunner(), euid=1000, system="linux")
    assert unit.read_text().startswith(MARKER)
    # A previously generated unit is replaced without --force.
    svc.install(spec(port=1), unit, runner=FakeRunner(), euid=1000, system="linux")
    assert "--port 1" in unit.read_text()


def test_install_reports_service_manager_failure(tmp_path: Path) -> None:
    runner = FakeRunner({"restart": CommandResult(1, "", "Job failed\n")})
    with pytest.raises(ServiceError, match="Job failed") as exc:
        svc.install(spec(), tmp_path / "u.service", runner=runner, euid=1000, system="linux")
    assert not exc.value.invalid


def test_install_system_scope_as_root(tmp_path: Path) -> None:
    runner = FakeRunner()
    unit = tmp_path / "ballastd.service"
    svc.install(spec(scope="system"), unit, runner=runner, euid=0, system="linux")
    assert runner.calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "ballastd.service"],
        ["systemctl", "restart", "ballastd.service"],
    ]
    assert "WantedBy=multi-user.target" in unit.read_text()


def test_install_launchd(tmp_path: Path) -> None:
    runner = FakeRunner({"bootout": CommandResult(3, "", "No such process")})
    plist = tmp_path / "LaunchAgents/dev.ballastd.daemon.plist"
    logs = tmp_path / "Logs/ballastd"
    report = svc.install(
        spec("launchd", log_dir=logs), plist, runner=runner, euid=501, uid=501, system="darwin"
    )
    assert plistlib.loads(plist.read_bytes())["Label"] == LAUNCHD_LABEL
    assert logs.is_dir()
    target = "gui/501/dev.ballastd.daemon"
    assert runner.calls == [
        ["launchctl", "enable", target],
        ["launchctl", "bootout", target],
        ["launchctl", "bootstrap", "gui/501", str(plist)],
    ]
    assert report.written
    quiet = FakeRunner()
    later = svc.install(
        spec("launchd"), plist, start=False, runner=quiet, euid=501, uid=501, system="darwin"
    )
    assert quiet.calls == [["launchctl", "enable", target]]
    assert any("launchctl bootstrap" in n for n in later.notes)


def test_uninstall_systemd(tmp_path: Path) -> None:
    unit = tmp_path / "u.service"
    unit.write_text(render_systemd_unit(spec()))
    runner = FakeRunner({"disable": CommandResult(5, "", "not loaded")})
    dry = svc.uninstall("systemd", "user", unit, dry_run=True, runner=runner)
    assert unit.exists()
    assert runner.calls == []
    assert dry.commands[0] == ["systemctl", "--user", "disable", "--now", "ballastd.service"]
    report = svc.uninstall("systemd", "user", unit, runner=runner, euid=1000, system="linux")
    assert report.removed
    assert not unit.exists()
    assert runner.calls[-1] == ["systemctl", "--user", "daemon-reload"]
    again = svc.uninstall("systemd", "user", unit, runner=runner, euid=1000, system="linux")
    assert not again.removed


def test_uninstall_refuses_foreign_and_launchd(tmp_path: Path) -> None:
    unit = tmp_path / "u.service"
    unit.write_text("[Service]\n")
    with pytest.raises(ServiceError, match="not generated"):
        svc.uninstall("systemd", "user", unit, runner=FakeRunner(), euid=1000, system="linux")
    assert unit.exists()
    plist = tmp_path / "p.plist"
    plist.write_bytes(render_launchd_plist(spec("launchd")))
    runner = FakeRunner()
    svc.uninstall("launchd", "system", plist, runner=runner, euid=0, system="darwin")
    target = "system/dev.ballastd.daemon"
    assert runner.calls == [["launchctl", "bootout", target], ["launchctl", "print", target]]
    assert not plist.exists()


def test_status_systemd(tmp_path: Path) -> None:
    unit = tmp_path / "u.service"
    unit.write_text(render_systemd_unit(spec()))
    shown = (
        "LoadState=loaded\nActiveState=active\nSubState=running\n"
        "UnitFileState=enabled\nMainPID=42\n"
    )
    report = svc.status(
        "systemd", "user", unit, runner=FakeRunner({"show": CommandResult(0, shown)})
    )
    assert report.state["running"] is True
    assert report.state["installed"] is True
    assert report.state["generated"] is True
    assert report.state["MainPID"] == "42"
    inactive = svc.status(
        "systemd",
        "user",
        tmp_path / "missing",
        runner=FakeRunner({"show": CommandResult(0, "ActiveState=inactive\n")}),
    )
    assert inactive.state["running"] is False
    assert inactive.state["installed"] is False


def test_status_launchd(tmp_path: Path) -> None:
    printed = (
        "gui/501/dev.ballastd.daemon = {\n\tstate = running\n\tpid = 77\n\tx = {\n\t\tstate = y\n"
    )
    report = svc.status(
        "launchd",
        "user",
        tmp_path / "p",
        runner=FakeRunner({"print": CommandResult(0, printed)}),
        uid=501,
    )
    assert report.commands == [["launchctl", "print", "gui/501/dev.ballastd.daemon"]]
    assert report.state["running"] is True
    assert report.state["pid"] == "77"
    missing = svc.status(
        "launchd", "user", tmp_path / "p", runner=FakeRunner({"print": CommandResult(113)}), uid=501
    )
    assert missing.state["running"] is False
    assert missing.state["loaded"] is False


def test_run_command_is_argv_only() -> None:
    ok = svc.run_command([sys.executable, "-c", "print('x $HOME')"])
    assert ok == CommandResult(0, "x $HOME\n", "")
    missing = svc.run_command(["/nonexistent/definitely-not-here"])
    assert missing.returncode == 127


# -- CLI -------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("BALLASTD_CONFIG", raising=False)
    return home


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    fake = FakeRunner({"show-user": CommandResult(0, "yes\n")})
    monkeypatch.setattr(svc, "run_command", fake)
    return fake


def _config(home: Path) -> Path:
    path = home / ".config/ballastd/ballastd.toml"
    path.parent.mkdir(parents=True)
    path.write_text(render_config(UMA, state_dir="state", cgroup_parent="auto"))
    return path


def test_cli_service_print(home: Path) -> None:
    unit = CliRunner().invoke(
        main, ["service", "print", "--platform", "systemd", "--executable", str(EXE)]
    )
    assert unit.exit_code == 0, unit.output
    parsed = parse_unit(unit.output)
    assert systemd_words(parsed["Service"]["ExecStart"]) == [
        str(EXE), "serve", "--config", str(home / ".config/ballastd/ballastd.toml"),
    ]  # fmt: skip
    assert parsed["Service"]["EnvironmentFile"] == f"-{home}/.config/ballastd/ballastd.env"
    plist = CliRunner().invoke(
        main,
        ["service", "print", "--platform", "launchd", "--executable", str(EXE), "--port", "9"],
    )
    assert plist.exit_code == 0, plist.output
    loaded = plistlib.loads(plist.output.encode())
    assert loaded["ProgramArguments"][-2:] == ["--port", "9"]
    assert loaded["StandardOutPath"].startswith(str(home / "Library/Logs/ballastd"))
    bad = CliRunner().invoke(main, ["service", "print", "--host", "a;b", "--executable", str(EXE)])
    assert bad.exit_code == EXIT_INVALID
    assert not (home / ".config/systemd").exists()


def test_cli_service_install_dry_run_json(home: Path, runner: FakeRunner) -> None:
    result = CliRunner().invoke(
        main,
        ["service", "install", "--dry-run", "--json", "--platform", "launchd",
         "--executable", str(EXE)],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["dry_run"] is True
    assert data["written"] is False
    assert data["path"] == str(home / "Library/LaunchAgents/dev.ballastd.daemon.plist")
    assert any("ballast init --detect" in n for n in data["notes"])
    assert runner.calls == []
    assert not (home / "Library").exists()


def test_cli_service_install_writes_and_registers(home: Path, runner: FakeRunner) -> None:
    config = _config(home)
    result = CliRunner().invoke(
        main,
        ["service", "install", "--platform", "systemd", "--executable", str(EXE), "--json"],
    )
    if sys.platform != "linux":  # pragma: no cover - CI and development are Linux
        assert result.exit_code == EXIT_INVALID
        return
    if os.geteuid() == 0:  # pragma: no cover
        assert result.exit_code == EXIT_INVALID
        return
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    unit = home / ".config/systemd/user/ballastd.service"
    assert data["written"] is True
    assert data["path"] == str(unit)
    assert f"--config {config}" in unit.read_text()
    assert ["systemctl", "--user", "restart", "ballastd.service"] in runner.calls

    status = CliRunner().invoke(main, ["service", "status", "--platform", "systemd", "--json"])
    assert status.exit_code == EXIT_FAILED  # the fake reports no ActiveState
    assert json.loads(status.output)["state"]["installed"] is True

    removed = CliRunner().invoke(main, ["service", "uninstall", "--platform", "systemd"])
    assert removed.exit_code == 0, removed.output
    assert "removed" in removed.output
    assert not unit.exists()


@pytest.mark.usefixtures("simulated_linux")
def test_install_can_make_the_tokens_without_showing_them(home: Path, runner: FakeRunner) -> None:
    _config(home)
    path = home / ".config/ballastd/ballastd.env"
    install = ["service", "install", "--platform", "systemd", "--executable", str(EXE),
               "--create-tokens", "--json"]  # fmt: skip
    planned = CliRunner().invoke(main, [*install, "--dry-run"])
    assert planned.exit_code == 0, planned.output
    assert f"would make {path}" in planned.output
    assert not path.exists()

    first = CliRunner().invoke(main, install)
    assert first.exit_code == 0, first.output
    made = envfile.read_env_file(path, envfile.TOKEN_ENV_DEFAULTS)
    assert set(made) == envfile.TOKEN_ENV_DEFAULTS
    assert len({*made.values()}) == 2
    assert all(len(token) == 64 for token in made.values())
    assert not any(token in first.output for token in made.values())
    unit = home / ".config/systemd/user/ballastd.service"
    assert parse_unit(unit.read_text())["Service"]["EnvironmentFile"] == str(path)
    assert not any(token in unit.read_text() for token in made.values())

    again = CliRunner().invoke(main, install)
    assert again.exit_code == 0, again.output
    assert "kept the token file" in again.output
    assert envfile.read_env_file(path, envfile.TOKEN_ENV_DEFAULTS) == made


@pytest.mark.usefixtures("simulated_linux")
def test_a_token_file_without_tokens_is_not_taken_for_one(home: Path, runner: FakeRunner) -> None:
    _config(home)
    path = home / ".config/ballastd/ballastd.env"
    path.write_text("# nothing here\n")
    path.chmod(0o600)
    result = CliRunner().invoke(
        main,
        ["service", "install", "--platform", "systemd", "--executable", str(EXE),
         "--create-tokens"],
    )  # fmt: skip
    assert result.exit_code == EXIT_FAILED
    assert "holds no token" in result.output
    assert runner.calls == []


def test_a_failed_write_leaves_no_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    path = tmp_path / "ballastd.env"
    with pytest.raises(OSError, match="No space"):
        envfile.create_env_file(path)
    assert not path.exists()


def test_a_token_file_is_never_made_through_a_link(tmp_path: Path) -> None:
    elsewhere, path = tmp_path / "elsewhere", tmp_path / "ballastd.env"
    path.symlink_to(elsewhere)
    assert not envfile.create_env_file(path)
    assert not elsewhere.exists()


@pytest.mark.usefixtures("simulated_linux")
def test_cli_service_install_errors(
    home: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = CliRunner().invoke(
        main, ["service", "install", "--platform", "systemd", "--executable", str(EXE), "--json"]
    )
    assert missing.exit_code == EXIT_INVALID
    assert json.loads(missing.stdout)["error"]["code"] == "config_missing"
    bad = home / "bad.toml"
    bad.write_text("state_dir = 3\n")
    invalid = CliRunner().invoke(
        main, ["service", "install", "--config", str(bad), "--executable", str(EXE)]
    )
    assert invalid.exit_code == EXIT_INVALID
    _config(home)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    system = CliRunner().invoke(
        main,
        ["service", "install", "--scope", "system", "--platform", "systemd", "--executable",
         str(EXE), "--config", str(home / ".config/ballastd/ballastd.toml")],
    )  # fmt: skip
    assert system.exit_code == EXIT_INVALID
    assert "sudo" in system.output
    assert "--scope user" in system.output
    other = "systemd" if sys.platform == "darwin" else "launchd"
    foreign = CliRunner().invoke(
        main, ["service", "install", "--platform", other, "--executable", str(EXE)]
    )
    assert foreign.exit_code == EXIT_INVALID
    assert "service print" in foreign.output
    assert runner.calls == []


def test_cli_service_failure_exit_code(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(home)
    failing = FakeRunner({"daemon-reload": CommandResult(1, "", "Failed to connect to bus")})
    monkeypatch.setattr(svc, "run_command", failing)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sys, "platform", "linux")
    result = CliRunner().invoke(
        main, ["service", "install", "--platform", "systemd", "--executable", str(EXE), "--json"]
    )
    assert result.exit_code == EXIT_FAILED
    assert json.loads(result.stdout)["error"]["code"] == "service_failed"
    assert "Failed to connect to bus" in result.output


def test_cli_service_uninstall_dry_run_and_status_launchd(home: Path, runner: FakeRunner) -> None:
    nothing = CliRunner().invoke(
        main, ["service", "uninstall", "--dry-run", "--platform", "launchd", "--json"]
    )
    assert nothing.exit_code == 0, nothing.output
    assert json.loads(nothing.output)["commands"] == []  # never boot out a label we don't own
    plist = home / "Library/LaunchAgents/dev.ballastd.daemon.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(render_launchd_plist(spec("launchd")))
    dry = CliRunner().invoke(main, ["service", "uninstall", "--dry-run", "--platform", "launchd"])
    assert dry.exit_code == 0, dry.output
    assert "would remove" in dry.output
    assert "would write" not in dry.output
    assert "would run: launchctl bootout" in dry.output
    assert plist.exists()
    assert runner.calls == []
    status = CliRunner().invoke(main, ["service", "status", "--platform", "launchd"])
    assert status.exit_code == EXIT_FAILED
    assert "running: False" in status.output


def test_cli_env_file_is_absolute(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(home)
    unit = CliRunner().invoke(
        main,
        ["service", "print", "--platform", "systemd", "--executable", str(EXE),
         "--env-file", "tokens.env"],
    )  # fmt: skip
    assert unit.exit_code == 0, unit.output
    assert parse_unit(unit.output)["Service"]["EnvironmentFile"] == f"{home}/tokens.env"
    tilde = CliRunner().invoke(
        main,
        ["service", "print", "--platform", "systemd", "--executable", str(EXE),
         "--env-file", "~/t.env"],
    )  # fmt: skip
    assert parse_unit(tilde.output)["Service"]["EnvironmentFile"] == f"{home}/t.env"
    launchd = CliRunner().invoke(
        main,
        ["service", "print", "--platform", "launchd", "--executable", str(EXE),
         "--env-file", "x.env"],
    )  # fmt: skip
    assert launchd.exit_code == 0, launchd.output
    arguments = plistlib.loads(launchd.output.encode())["ProgramArguments"]
    assert arguments[-2:] == ["--env-file", f"{home}/x.env"]


def test_launchd_uses_the_default_token_file_once_it_exists(home: Path) -> None:
    """Installing again without naming it must not turn token auth off."""
    command = ["service", "print", "--platform", "launchd", "--executable", str(EXE)]

    def arguments() -> list[str]:
        printed = CliRunner().invoke(main, command)
        assert printed.exit_code == 0, printed.output
        words: list[str] = plistlib.loads(printed.output.encode())["ProgramArguments"]
        return words

    assert "--env-file" not in arguments()
    tokens = home / ".config/ballastd/ballastd.env"
    tokens.parent.mkdir(parents=True)
    tokens.symlink_to(home / "missing")
    assert arguments()[-2:] == ["--env-file", str(tokens)]


@pytest.mark.parametrize("platform", ["systemd", "launchd"])
def test_an_installed_service_keeps_its_token_file(home: Path, platform: svc.Platform) -> None:
    """Whether the default one exists or not. Only naming another one changes it."""
    paths = svc.service_paths(platform, "user")
    command = ["service", "print", "--platform", platform, "--executable", str(EXE)]

    def install(*options: str) -> svc.TokenFile | None:
        printed = CliRunner().invoke(main, [*command, *options])
        assert printed.exit_code == 0, printed.output
        svc.write_atomic(paths.unit, printed.output.encode())
        return svc.installed_env_file(platform, paths.unit)

    custom = home / "100% mine\u2028.env"
    assert svc.installed_env_file(platform, paths.unit) is None
    assert install("--env-file", str(custom)) == (custom, True)
    assert install() == (custom, True)
    paths.env_file.parent.mkdir(parents=True)
    paths.env_file.touch()
    assert install() == (custom, True)
    assert install("--env-file", str(paths.env_file)) == (paths.env_file, True)
    assert install() == (paths.env_file, True)


@pytest.mark.parametrize("platform", ["systemd", "launchd"])
def test_an_installed_service_that_cannot_be_read_is_not_replaced(
    home: Path, monkeypatch: pytest.MonkeyPatch, platform: svc.Platform
) -> None:
    unit = svc.service_paths(platform, "user").unit
    read = Path.read_bytes

    def refuse(path: Path) -> bytes:
        if path == unit:
            raise OSError(5, "Input/output error")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    command = ["service", "print", "--platform", platform, "--executable", str(EXE)]
    refused = CliRunner().invoke(main, command)
    assert refused.exit_code != 0
    assert "Input/output error" in refused.output
    named = CliRunner().invoke(main, [*command, "--env-file", str(home / "x.env")])
    assert named.exit_code == 0, named.output


@pytest.mark.parametrize("required", [True, False])
def test_reinstalling_keeps_whether_the_token_file_is_required(home: Path, required: bool) -> None:
    """Also if somebody edited that. Without a required one the daemon may not start."""
    unit = svc.service_paths("systemd", "user").unit
    rendered = svc.render(spec("systemd", env_file=Path("/x.env")))
    assert rendered.count(b"EnvironmentFile=-/x.env\n") == 1
    edited = rendered.replace(b"EnvironmentFile=-", b"EnvironmentFile=") if required else rendered
    svc.write_atomic(unit, edited)
    assert svc.installed_env_file("systemd", unit) == (Path("/x.env"), required)
    printed = CliRunner().invoke(
        main, ["service", "print", "--platform", "systemd", "--executable", str(EXE)]
    )
    assert printed.exit_code == 0, printed.output
    named = parse_unit(printed.output)["Service"]["EnvironmentFile"]
    assert named == ("/x.env" if required else "-/x.env")


SYSTEMD_EDITS = (
    "EnvironmentFile=/second.env",
    "EnvironmentFile = /second.env",
    " EnvironmentFile=/second.env",
    "EnvironmentFile=/second.env ",
    "EnvironmentFile=%h/second.env",
    "EnvironmentFile=/run/%u.env",
    "EnvironmentFile=/a\\\nb.env",
    "Environment=BALLASTD_MUTATE_TOKEN=placeholder",
    'Environment="A=b" "BALLASTD_READ_TOKEN=placeholder"',
    r'Environment="BALLASTD_MUTATE_\x54OKEN=placeholder"',
    r"Environment=BALLASTD_MUTATE_\124OKEN=placeholder",
    r"Environment=BALLASTD_READ_\u0054OKEN=placeholder",
    "Environment=BALLASTD_'READ'_TOKEN=placeholder",
    r"ExecStart=/x/ballast serve --env\x2dfile /second.env",
    "PassEnvironment=MINE",
    "ExecStart=/x/ballast serve --env-file /second.env",
    "ExecStart=/x/ballast serve --mutate-token-env MINE",
)


@pytest.mark.parametrize("edit", SYSTEMD_EDITS)
@pytest.mark.parametrize("first", [Path("/x.env"), None])
def test_a_unit_with_other_token_settings_is_not_replaced(
    home: Path, edit: str, first: Path | None
) -> None:
    """Whatever ``install`` does not write itself would be lost, and with it the tokens."""
    unit = svc.service_paths("systemd", "user").unit
    rendered = svc.render(spec("systemd", env_file=first))
    svc.write_atomic(unit, rendered.replace(b"UMask=", f"{edit}\nUMask=".encode()))
    if first is None and edit == SYSTEMD_EDITS[0]:
        assert svc.installed_env_file("systemd", unit) == (Path("/second.env"), True)
        return
    command = ["service", "print", "--platform", "systemd", "--executable", str(EXE)]
    refused = CliRunner().invoke(main, command)
    assert refused.exit_code == EXIT_INVALID
    assert "placeholder" not in refused.output
    assert "name it with --env-file" in refused.output
    chosen = CliRunner().invoke(main, [*command, "--env-file", "/second.env"])
    assert parse_unit(chosen.output)["Service"]["EnvironmentFile"] == "/second.env"


@pytest.mark.parametrize(
    ("words", "environment"),
    [
        (["--env-file=/x.env"], {}),
        (["--env-file"], {}),
        (["--env-file", "/x.env", "--env-file", "/second.env"], {}),
        (["--read-token-env", "MINE"], {}),
        ([], {"BALLASTD_READ_TOKEN": "placeholder"}),
    ],
)
def test_a_plist_with_other_token_settings_is_not_replaced(
    home: Path, words: list[str], environment: dict[str, str]
) -> None:
    unit = svc.service_paths("launchd", "user").unit
    rendered = svc.render(spec("launchd", env_file=None))
    plist = plistlib.loads(rendered)
    plist["ProgramArguments"] += words
    plist["EnvironmentVariables"].update(environment)
    edited = plistlib.dumps(plist)
    start = b"<dict>"
    svc.write_atomic(unit, rendered[: rendered.index(start)] + edited[edited.index(start) :])
    assert svc.is_generated("launchd", unit)
    command = ["service", "print", "--platform", "launchd", "--executable", str(EXE)]
    refused = CliRunner().invoke(main, command)
    assert refused.exit_code == EXIT_INVALID
    assert "placeholder" not in refused.output
    chosen = CliRunner().invoke(main, [*command, "--env-file", "/second.env"])
    assert chosen.exit_code == 0, chosen.output


def test_a_commented_out_token_setting_does_not_count(tmp_path: Path) -> None:
    unit = tmp_path / "unit"
    rendered = svc.render(spec("systemd", env_file=Path("/x.env")))
    unit.write_bytes(rendered.replace(b"UMask=", b"# EnvironmentFile=/a\n ;--env-file\nUMask="))
    assert svc.installed_env_file("systemd", unit) == (Path("/x.env"), False)


@pytest.mark.parametrize("platform", ["systemd", "launchd"])
@pytest.mark.parametrize("name", ["plain", "a b", "$HOME", "100%", 'q"uo\\te', "\u2028", "'x'"])
@pytest.mark.parametrize(("host", "port"), [(None, None), ("::1", None), ("0.0.0.0", 8144)])
def test_where_an_installed_daemon_listens_is_read_back(
    tmp_path: Path, platform: svc.Platform, name: str, host: str | None, port: int | None
) -> None:
    unit = tmp_path / "unit"
    config = tmp_path / name / "ballastd.toml"
    made = spec(platform, config=config, host=host, port=port, executable=tmp_path / name)
    unit.write_bytes(svc.render(made))
    assert svc.installed_daemon(platform, unit) == (config, host, port)


@pytest.mark.parametrize("platform", ["systemd", "launchd"])
@pytest.mark.parametrize(
    "content", [b"", b"ExecStart=\n", b"ExecStart=/x\n", b"ExecStart=/x serve"]
)
def test_a_command_that_install_did_not_write_is_not_guessed_at(
    tmp_path: Path, platform: svc.Platform, content: bytes
) -> None:
    unit = tmp_path / "unit"
    with pytest.raises(svc.ServiceError, match="No such file"):
        svc.installed_daemon(platform, unit)
    if platform == "launchd":
        content = plistlib.dumps({"ProgramArguments": content.decode().split()})
    unit.write_bytes(content)
    with pytest.raises(svc.ServiceError, match="edited"):
        svc.installed_daemon(platform, unit)


@pytest.mark.parametrize("platform", ["systemd", "launchd"])
def test_a_service_without_a_token_file_or_written_by_others_names_none(
    tmp_path: Path, platform: svc.Platform
) -> None:
    unit = tmp_path / "unit"
    unit.write_bytes(svc.render(spec(platform, env_file=None)))
    assert svc.is_generated(platform, unit)
    assert svc.installed_env_file(platform, unit) is None
    unit.write_text("EnvironmentFile=-/x.env\n")
    assert svc.installed_env_file(platform, unit) is None


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_launchd_is_told_of_a_token_file_that_cannot_be_looked_for(
    home: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    """The daemon then refuses to start instead of running without tokens."""
    tokens = home / ".config/ballastd/ballastd.env"
    lstat = Path.lstat

    def refuse(path: Path) -> os.stat_result:
        if path == tokens:
            raise error("no")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", refuse)
    printed = CliRunner().invoke(
        main, ["service", "print", "--platform", "launchd", "--executable", str(EXE)]
    )
    assert printed.exit_code == 0, printed.output
    words = plistlib.loads(printed.output.encode())["ProgramArguments"]
    assert words[-2:] == ["--env-file", str(tokens)]


@pytest.mark.usefixtures("simulated_linux")
def test_cli_preflight_before_config_missing(
    home: Path, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrong privileges or platform are reported before a missing config."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    system = CliRunner().invoke(
        main,
        ["service", "install", "--scope", "system", "--platform", "systemd",
         "--executable", str(EXE), "--json"],
    )  # fmt: skip
    assert system.exit_code == EXIT_INVALID
    assert "sudo" in json.loads(system.stdout)["error"]["message"]
    other = "systemd" if sys.platform == "darwin" else "launchd"
    foreign = CliRunner().invoke(
        main, ["service", "install", "--platform", other, "--executable", str(EXE), "--json"]
    )
    assert foreign.exit_code == EXIT_INVALID
    assert "service manager" in json.loads(foreign.stdout)["error"]["message"]
    assert runner.calls == []


# -- regression: interrogate review of the first service implementation ------------------


def test_spec_requires_absolute_env_file_and_log_dir() -> None:
    for field_name in ("env_file", "log_dir"):
        with pytest.raises(ServiceError, match="absolute") as exc:
            spec("systemd", "user", **{field_name: Path("relative")})
        assert exc.value.invalid
    for platform in ("systemd", "launchd"):
        with pytest.raises(ServiceError, match="absolute"):
            spec(platform, env_file=Path("x.env"))


@pytest.mark.parametrize("bad", ["", "."])
def test_resolve_executable_rejects_empty(bad: str, tmp_path: Path) -> None:
    with pytest.raises(ServiceError, match="--executable") as exc:
        svc.resolve_executable(Path(bad))
    assert exc.value.invalid
    with pytest.raises(ServiceError):
        svc.resolve_executable(tmp_path)


def test_hand_written_plist_with_our_label_is_foreign(tmp_path: Path) -> None:
    plist = tmp_path / "dev.ballastd.daemon.plist"
    hand = plistlib.dumps({"Label": LAUNCHD_LABEL, "ProgramArguments": ["/bin/true"]})
    plist.write_bytes(hand)
    assert not svc.is_generated("launchd", plist)
    with pytest.raises(ServiceError, match="--force"):
        svc.install(spec("launchd"), plist, runner=FakeRunner(), euid=501, system="darwin")
    with pytest.raises(ServiceError, match="not generated"):
        svc.uninstall("launchd", "user", plist, runner=FakeRunner(), euid=501, system="darwin")
    assert plist.read_bytes() == hand


def test_uninstall_never_deletes_foreign_broken_symlink(tmp_path: Path) -> None:
    link = tmp_path / "ballastd.service"
    link.symlink_to(tmp_path / "elsewhere.service")
    runner = FakeRunner()
    with pytest.raises(ServiceError, match="not generated"):
        svc.uninstall("systemd", "user", link, runner=runner, euid=1000, system="linux")
    assert link.is_symlink()
    assert runner.calls == []


def test_uninstall_without_unit_stops_nothing(tmp_path: Path) -> None:
    runner = FakeRunner()
    for platform in ("systemd", "launchd"):
        report = svc.uninstall(
            platform,
            "user",
            tmp_path / "absent",
            runner=runner,
            euid=1000,
            system="linux" if platform == "systemd" else "darwin",
        )
        assert not report.removed
        assert report.commands == []
        assert any("not installed" in n for n in report.notes)
    assert runner.calls == []


@pytest.mark.parametrize(
    ("platform", "system", "key", "code"),
    [("systemd", "linux", "disable", 1), ("launchd", "darwin", "bootout", 5)],
)
def test_uninstall_keeps_unit_when_deregistration_fails(
    tmp_path: Path, platform: svc.Platform, system: str, key: str, code: int
) -> None:
    unit = tmp_path / "unit"
    unit.write_bytes(svc.render(spec(platform)))
    runner = FakeRunner({key: CommandResult(code, "", "Access denied")})
    with pytest.raises(ServiceError, match="Access denied") as exc:
        svc.uninstall(platform, "user", unit, runner=runner, euid=501, uid=501, system=system)
    assert not exc.value.invalid
    assert unit.exists()


@pytest.mark.parametrize(
    ("platform", "system", "key", "code"),
    [("systemd", "linux", "disable", 5), ("launchd", "darwin", "bootout", 3),
     ("launchd", "darwin", "bootout", 113)],
)  # fmt: skip
def test_uninstall_accepts_not_loaded(
    tmp_path: Path, platform: svc.Platform, system: str, key: str, code: int
) -> None:
    unit = tmp_path / "unit"
    unit.write_bytes(svc.render(spec(platform)))
    runner = FakeRunner({key: CommandResult(code, "", "not loaded")})
    report = svc.uninstall(platform, "user", unit, runner=runner, euid=501, uid=501, system=system)
    assert report.removed
    assert not unit.exists()
    assert ("KillMode" in report.notes[-1]) == (platform == "systemd")
    assert ("AbandonProcessGroup" in report.notes[-1]) == (platform == "launchd")


def test_install_launchd_bootout_failure_and_disabled_start(tmp_path: Path) -> None:
    plist = tmp_path / "p.plist"
    failing = FakeRunner({"bootout": CommandResult(1, "", "Operation not permitted")})
    with pytest.raises(ServiceError, match="not permitted"):
        svc.install(spec("launchd"), plist, runner=failing, euid=501, uid=501, system="darwin")
    runner = FakeRunner()
    svc.install(
        spec("launchd", enable=False), plist, runner=runner, euid=501, uid=501, system="darwin"
    )
    target = "gui/501/dev.ballastd.daemon"
    assert runner.calls == [
        ["launchctl", "bootout", target],
        GONE,
        ["launchctl", "bootstrap", "gui/501", str(plist)],
        ["launchctl", "kickstart", target],
    ]
    assert plistlib.loads(plist.read_bytes())["RunAtLoad"] is False


def test_status_surfaces_service_manager_errors(tmp_path: Path) -> None:
    failed = svc.status(
        "systemd",
        "user",
        tmp_path / "u",
        runner=FakeRunner({"show": CommandResult(1, "", "Failed to connect to bus")}),
    )
    assert failed.state["error"] == "Failed to connect to bus"
    assert failed.state["running"] is False
    absent = svc.status(
        "launchd", "user", tmp_path / "p", runner=FakeRunner({"print": CommandResult(113)}), uid=1
    )
    assert "error" not in absent.state
    odd = svc.status(
        "launchd",
        "user",
        tmp_path / "p",
        runner=FakeRunner({"print": CommandResult(1, "", "boom")}),
    )
    assert odd.state["error"] == "boom"


@pytest.mark.parametrize(
    ("platform", "started", "stopped"),
    [
        (
            "systemd",
            [["systemctl", "--user", "start", "ballastd.service"]],
            [["systemctl", "--user", "stop", "ballastd.service"]],
        ),
        (
            "launchd",
            [["launchctl", "kickstart", "gui/501/dev.ballastd.daemon"]],
            [["launchctl", "bootout", "gui/501/dev.ballastd.daemon"], GONE],
        ),
    ],
)
def test_start_and_stop(
    tmp_path: Path, platform: svc.Platform, started: list[list[str]], stopped: list[list[str]]
) -> None:
    unit = tmp_path / "unit"
    for switch in (svc.start, svc.stop):
        with pytest.raises(ServiceError, match="service install"):
            switch(platform, "user", unit, runner=FakeRunner(), uid=501)
    unit.write_bytes(svc.render(spec(platform)))
    for switch, expected in ((svc.start, started), (svc.stop, stopped)):
        runner = FakeRunner()
        switch(platform, "user", unit, runner=runner, uid=501)
        assert runner.calls == expected


def test_an_update_waits_until_launchd_has_let_the_old_job_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc, "_BOOTOUT_POLL_S", 0.001)
    calls: list[str] = []

    def lingering(argv: Sequence[str]) -> CommandResult:
        calls.append(argv[1])
        gone = argv[1] == "print" and calls.count("print") > 3
        return CommandResult(113 if gone else 0)

    plist = tmp_path / "p.plist"
    svc.install(spec("launchd"), plist, runner=lingering, euid=501, uid=501, system="darwin")
    assert calls == ["enable", "bootout", *["print"] * 4, "bootstrap"]
    monkeypatch.setattr(svc, "_BOOTOUT_S", 0.0)
    calls.clear()
    stuck = FakeRunner({"print": CommandResult(0)})
    with pytest.raises(ServiceError, match="still stopping"):
        svc.install(spec("launchd"), plist, runner=stuck, euid=501, uid=501, system="darwin")
    assert "bootstrap" not in [argv[1] for argv in stuck.calls]


def test_start_loads_a_stopped_launchd_job_again(tmp_path: Path) -> None:
    unit = tmp_path / "unit"
    unit.write_bytes(svc.render(spec("launchd")))
    calls: list[list[str]] = []

    def not_loaded_at_first(argv: Sequence[str]) -> CommandResult:
        calls.append(list(argv))
        return CommandResult(113 if len(calls) == 1 else 0)

    svc.start("launchd", "user", unit, runner=not_loaded_at_first, uid=501)
    assert [c[1] for c in calls] == ["kickstart", "bootstrap", "kickstart"]
    assert calls[1][2:] == ["gui/501", str(unit)]
