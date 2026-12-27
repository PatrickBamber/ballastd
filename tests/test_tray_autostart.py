"""Starting the tray at login. Files live under ``tmp_path``; ``winreg`` is a fake."""

from __future__ import annotations

import json
import os
import plistlib
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from hypothesis import given, settings
from hypothesis import strategies as st

from ballastd import hostos
from ballastd.cli import EXIT_INVALID, main
from ballastd.service import ServiceError
from ballastd.tray import autostart as module
from ballastd.tray import desktop
from ballastd.tray.autostart import DesktopEntry, LaunchAgent, RunKey

SECRET = "env-token-" + "t" * 20
ADDRESS = "http://daemon.invalid:1234"
COMMAND = ("/opt/app/bin/ballast", "tray")
MARKER = b"ballast tray autostart enable"
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX paths and symlinks")


class Key:
    def __enter__(self) -> Key:
        return self

    def __exit__(self, *_: object) -> None:
        return None


class Registry(ModuleType):
    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self) -> None:
        super().__init__("winreg")
        self.keys: set[str] = set()
        self.values: dict[str, tuple[int, str]] = {}

    def CreateKeyEx(self, root: str, path: str, *_: int) -> Key:  # noqa: N802
        assert (root, path) == ("HKCU", module.RUN_KEY)
        self.keys.add(path)
        return Key()

    def OpenKey(self, root: str, path: str, *_: int) -> Key:  # noqa: N802
        if path not in self.keys:
            raise FileNotFoundError(path)
        return Key()

    def SetValueEx(self, key: Key, name: str, reserved: int, kind: int, value: str) -> None:  # noqa: N802
        self.values[name] = (kind, value)

    def QueryValueEx(self, key: Key, name: str) -> tuple[str, int]:  # noqa: N802
        if name not in self.values:
            raise FileNotFoundError(name)
        kind, value = self.values[name]
        return value, kind

    def DeleteValue(self, key: Key, name: str) -> None:  # noqa: N802
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
    fake = Registry()
    monkeypatch.setitem(sys.modules, "winreg", fake)
    return fake


def exec_arguments(data: bytes) -> list[str]:
    """Read ``Exec`` as the Desktop Entry specification says."""
    lines = data.decode().split("\n")
    assert lines[0] == "[Desktop Entry]"
    (raw,) = [line.removeprefix("Exec=") for line in lines if line.startswith("Exec=")]
    value, index = "", 0
    escapes = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}
    while index < len(raw):
        if raw[index] == "\\":
            value += escapes[raw[index + 1]]
            index += 2
        else:
            value += raw[index]
            index += 1
    arguments: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == " ":
            index += 1
            continue
        argument = ""
        if value[index] == '"':
            index += 1
            while value[index] != '"':
                if value[index] == "\\":
                    index += 1
                    assert value[index] in '"`$\\'
                else:
                    assert value[index] not in "`$"
                argument += value[index]
                index += 1
            index += 1
            assert index == len(value) or value[index] == " "
        else:
            while index < len(value) and value[index] != " ":
                assert value[index] not in "\t\n\"'\\><~|&;$*?#()`"
                argument += value[index]
                index += 1
        assert "%" not in argument.replace("%%", "")
        arguments.append(argument.replace("%%", "%"))
    return arguments


@pytest.mark.parametrize(
    "path",
    [
        "/plain/ballast",
        "/with space/ballast",
        "/100%/%f/ballast",
        "/a$HOME/`x`/ballast",
        "/back\\slash/b\\s/ballast",
        '/say "hi"/it\'s/ballast',
        "/a;b&c|d<e>f~g*h?i#j(k)/ballast",
        "/\u00fcn\u00efcode/ballast",
    ],
)
def test_desktop_entry_keeps_every_path_as_one_argument(tmp_path: Path, path: str) -> None:
    entry = DesktopEntry(tmp_path / "autostart" / "t.desktop")
    entry.enable((path, "tray"))
    data = entry.path.read_bytes()
    assert exec_arguments(data) == [path, "tray"]
    text = data.decode()
    assert "Type=Application\n" in text
    assert "Terminal=false\n" in text


@settings(max_examples=100)
@given(st.lists(st.text(min_size=1).filter(str.isprintable), min_size=1, max_size=3))
def test_any_printable_command_survives_the_desktop_entry(
    tmp_path_factory: pytest.TempPathFactory, command: list[str]
) -> None:
    entry = DesktopEntry(tmp_path_factory.mktemp("entry") / "t.desktop")
    entry.enable(command)
    assert exec_arguments(entry.path.read_bytes()) == command


@pytest.mark.parametrize("path", ["/a\nExec=evil", "/a\tb", "/a\x00"])
def test_desktop_entry_refuses_control_characters(tmp_path: Path, path: str) -> None:
    entry = DesktopEntry(tmp_path / "t.desktop")
    with pytest.raises(ServiceError) as raised:
        entry.enable((path,))
    assert raised.value.invalid
    assert not entry.path.exists()


def test_launch_agent_is_a_plist_for_the_graphical_session(tmp_path: Path) -> None:
    agent = LaunchAgent(tmp_path / "LaunchAgents" / "a.plist")
    command = ("/Apps/a <b> & c/ballast", "tray")
    agent.enable(command)
    assert plistlib.loads(agent.path.read_bytes()) == {
        "Label": "dev.ballastd.tray",
        "ProgramArguments": list(command),
        "RunAtLoad": True,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
    }
    assert MARKER in agent.path.read_bytes()


GENERATED = [DesktopEntry, LaunchAgent]


@pytest.mark.parametrize("kind", GENERATED)
def test_enable_twice_updates_and_disable_is_repeatable(
    tmp_path: Path, kind: type[DesktopEntry] | type[LaunchAgent]
) -> None:
    entry = kind(tmp_path / "dir" / "entry")
    assert not entry.is_enabled()
    assert entry.disable() is False
    entry.enable(("/old/ballast", "tray"))
    entry.enable(("/new/ballast", "tray"))
    assert b"/new/ballast" in entry.path.read_bytes()
    assert b"/old/ballast" not in entry.path.read_bytes()
    assert entry.is_enabled()
    assert os.listdir(entry.path.parent) == ["entry"]  # noqa: PTH208
    assert entry.disable() is True
    assert entry.disable() is False
    assert not entry.is_enabled()


@posix_only
@pytest.mark.parametrize("kind", GENERATED)
@pytest.mark.parametrize("what", ["foreign", "link", "link-to-ours", "dangling"])
def test_foreign_files_and_links_are_left_alone(
    tmp_path: Path, kind: type[DesktopEntry] | type[LaunchAgent], what: str
) -> None:
    entry = kind(tmp_path / "entry")
    target = tmp_path / "target"
    if what == "foreign":
        entry.path.write_bytes(b"mine")
    else:
        if what == "link":
            target.write_bytes(b"mine")
        elif what == "link-to-ours":
            kind(target).enable(COMMAND)
        entry.path.symlink_to(target)
    before = target.read_bytes() if target.exists() else None
    for change in (lambda: entry.enable(COMMAND), entry.disable):
        with pytest.raises(ServiceError, match="left alone") as raised:
            change()
        assert raised.value.invalid
    assert entry.path.is_symlink() is (what != "foreign")
    if what == "foreign":
        assert entry.path.read_bytes() == b"mine"
    assert (target.read_bytes() if target.exists() else None) == before


def test_run_key_round_trip(registry: Registry) -> None:
    key = RunKey()
    assert not key.is_enabled()
    assert key.disable() is False
    key.enable((r"C:\Program Files\Py\pythonw.exe", "-m", "ballastd", "tray"))
    assert registry.values == {
        "ballastd-tray": (1, '"C:\\Program Files\\Py\\pythonw.exe" -m ballastd tray')
    }
    assert key.is_enabled()
    key.enable(("x", "tray"))
    assert registry.values["ballastd-tray"] == (1, "x tray")
    assert key.disable() is True
    assert key.disable() is False
    assert not key.is_enabled()
    assert key.location.endswith(r"CurrentVersion\Run\ballastd-tray")


def test_run_key_holds_at_most_260_characters(registry: Registry) -> None:
    key = RunKey()
    with pytest.raises(ServiceError, match="260") as raised:
        key.enable(("x" * 261,))
    assert raised.value.invalid
    assert registry.values == {}
    key.enable(("x" * 260,))
    assert key.is_enabled()


def on_system(monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    monkeypatch.setattr(hostos, "is_windows", lambda: system == "windows")
    monkeypatch.setattr(hostos, "is_macos", lambda: system == "macos")
    monkeypatch.setattr(hostos, "is_linux", lambda: system == "linux")


def test_windows_starts_pythonw_without_a_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_system(monkeypatch, "windows")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    with pytest.raises(ServiceError, match=r"pythonw\.exe"):
        module.tray_command()
    (tmp_path / "pythonw.exe").touch()
    assert module.tray_command() == (
        str(tmp_path / "pythonw.exe"),
        "-P",
        "-m",
        "ballastd",
        "tray",
    )


def test_elsewhere_the_installed_entry_point_is_started(monkeypatch: pytest.MonkeyPatch) -> None:
    on_system(monkeypatch, "linux")
    monkeypatch.setattr(module, "resolve_executable", lambda: Path(COMMAND[0]))
    assert module.tray_command() == (str(Path(COMMAND[0])), "tray")


@pytest.fixture(params=["linux", "macos", "windows"])
def host(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry: Registry,
) -> tuple[str, str, Any]:
    system: str = request.param
    on_system(monkeypatch, system)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for name in ("BALLAST_TOKEN", "BALLASTD_MUTATE_TOKEN"):
        monkeypatch.setenv(name, SECRET)
    monkeypatch.setenv("BALLAST_URL", ADDRESS)
    python = tmp_path / "python.exe"
    (tmp_path / "pythonw.exe").touch()
    if system == "windows":
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setattr(RunKey, "enable", _unlimited_path(tmp_path, RunKey.enable))
    monkeypatch.setattr(module, "resolve_executable", lambda: Path(COMMAND[0]))
    monkeypatch.setattr(module, "missing_modules", list)
    monkeypatch.setattr(desktop, "require_backend", lambda: None, raising=False)
    files = {
        "linux": tmp_path / "xdg" / "autostart" / "ballastd-tray.desktop",
        "macos": tmp_path / "home" / "Library" / "LaunchAgents" / "dev.ballastd.tray.plist",
    }
    location = str(files[system]) if system in files else module.RunKey().location

    def content() -> bytes:
        if system in files:
            return files[system].read_bytes()
        return registry.values["ballastd-tray"][1].encode()

    return system, location, content


def _unlimited_path(tmp_path: Path, enable: Any) -> Any:
    def shortened(self: RunKey, command: Sequence[str]) -> None:
        enable(self, [part.replace(str(tmp_path), "T") for part in command])

    return shortened


def test_cli_enable_status_disable(host: tuple[str, str, Any]) -> None:
    _, location, content = host
    runner = CliRunner()

    def run(*args: str) -> str:
        done = runner.invoke(main, ["tray", "autostart", *args])
        assert done.exit_code == 0, done.output
        return done.stdout

    assert run("status") == f"start at login: disabled ({location})\n"
    assert run("enable") == f"start at login: enabled ({location})\n"
    written = content()
    assert b"tray" in written
    assert b"--from-menu" in written
    for secret in (SECRET, ADDRESS, "daemon.invalid", "--token", "--url"):
        assert secret.encode() not in written
    enabled = {"enabled": True, "location": location, "program_found": False}
    assert json.loads(run("enable", "--json")) == enabled
    assert json.loads(run("status", "--json")) == enabled
    assert run("disable") == f"start at login: disabled ({location})\n"
    disabled = {"enabled": False, "location": location, "program_found": None}
    assert json.loads(run("disable", "--json")) == disabled


@pytest.mark.parametrize("args", [["enable"], ["disable"]])
def test_cli_reports_a_foreign_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    on_system(monkeypatch, "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(module, "resolve_executable", lambda: Path(COMMAND[0]))
    monkeypatch.setattr(module, "missing_modules", list)
    monkeypatch.setattr(desktop, "require_backend", lambda: None, raising=False)
    path = tmp_path / "autostart" / "ballastd-tray.desktop"
    path.parent.mkdir()
    path.write_bytes(b"mine")
    done = CliRunner().invoke(main, ["tray", "autostart", *args, "--json"])
    assert done.exit_code == EXIT_INVALID
    assert json.loads(done.stdout)["error"]["code"] == "autostart_failed"
    assert path.read_bytes() == b"mine"


@pytest.mark.parametrize(
    "option",
    [
        ["--url", ADDRESS],
        ["--uds", "/x.sock"],
        ["--token", SECRET],
        ["--timeout", "5"],
        ["--interval", "5"],
    ],
)
@pytest.mark.parametrize("command", ["enable", "disable", "status"])
def test_connection_options_before_autostart_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: list[str], command: str
) -> None:
    on_system(monkeypatch, "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    done = CliRunner().invoke(main, ["tray", *option, "autostart", command])
    assert done.exit_code == EXIT_INVALID
    assert f"{option[0]} is not remembered" in done.stderr
    assert SECRET not in done.output
    assert list(tmp_path.iterdir()) == []


DAMAGED = [
    *(plistlib.dumps({"ProgramArguments": value}) for value in (42, {"a": "b"}, "/x", [], [1])),
    b"<plist><date>junk</date></plist>",
]
ODD = "/a b/100%/c\\d/ballast"


@pytest.mark.parametrize("kind", ["linux", "macos", "windows"])
@pytest.mark.parametrize("program", ["/plain/ballast", ODD])
def test_an_entry_names_the_program_it_starts(
    tmp_path: Path, registry: Registry, kind: str, program: str
) -> None:
    makers: dict[str, Callable[[], module.Autostart]] = {
        "linux": lambda: DesktopEntry(tmp_path / "t.desktop"),
        "macos": lambda: LaunchAgent(tmp_path / "a.plist"),
        "windows": RunKey,
    }
    entry = makers[kind]()
    assert entry.program() is None
    entry.enable((program, "tray"))
    assert entry.program() == program


@pytest.mark.parametrize(
    "content", [b"", b"junk", b"<plist/>", b"<plist><array/></plist>", *DAMAGED]
)
def test_an_unreadable_entry_names_no_program(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "entry"
    path.write_bytes(content)
    entries: list[module.Autostart] = [DesktopEntry(path), LaunchAgent(path)]
    assert [entry.program() for entry in entries] == [None, None]


def test_status_says_when_the_program_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: tuple[str, str, Any]
) -> None:
    system, _, _ = host
    if system == "windows":
        pytest.skip("this fixture shortens the path that the registry gets")
    program = tmp_path / "ballast"
    program.touch()
    monkeypatch.setattr(module, "resolve_executable", lambda: program)
    runner = CliRunner()
    assert runner.invoke(main, ["tray", "autostart", "enable"]).stderr == ""
    program.unlink()
    done = runner.invoke(main, ["tray", "autostart", "status"])
    assert done.exit_code == 0
    assert "enabled" in done.stdout
    assert f"the entry starts {program}, which is not there" in done.stderr


def test_enable_refuses_what_could_not_start(
    monkeypatch: pytest.MonkeyPatch, host: tuple[str, str, Any]
) -> None:
    monkeypatch.setattr(module, "missing_modules", lambda: ["pystray"])
    done = CliRunner().invoke(main, ["tray", "autostart", "enable", "--json"])
    assert done.exit_code == EXIT_INVALID
    assert "ballastd[tray]" in json.loads(done.stdout)["error"]["message"]
    assert "disabled" in CliRunner().invoke(main, ["tray", "autostart", "status"]).stdout


def test_status_says_that_a_file_is_not_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_system(monkeypatch, "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "autostart" / "ballastd-tray.desktop"
    path.parent.mkdir()
    path.write_bytes(b"mine")
    done = CliRunner().invoke(main, ["tray", "autostart", "status"])
    assert "was not made by ballast" in done.stderr
    assert "autostart enable" not in done.stderr


@pytest.mark.parametrize("length", [100, 206, 207, 218])
def test_a_long_path_on_windows_still_starts_at_login(
    monkeypatch: pytest.MonkeyPatch, registry: Registry, length: int
) -> None:
    """``pythonw`` has no error stream, so the tray also shows the reason without the flag."""
    on_system(monkeypatch, "windows")
    program = "x" * length
    monkeypatch.setattr(module, "missing_modules", list)
    monkeypatch.setattr(module, "resolve_windowless_python", lambda: program)
    done = CliRunner().invoke(main, ["tray", "autostart", "enable"])
    assert done.exit_code == 0, done.output
    _, line = registry.values["ballastd-tray"]
    assert len(line) <= 260
    full = f"{program} -P -m ballastd tray --from-menu"
    assert line == (full if len(full) <= 260 else full.removesuffix(" --from-menu"))


@pytest.mark.parametrize("command", [["autostart", "enable"], ["shortcut", "install"]])
@pytest.mark.parametrize("display", ["", ":0"])
@pytest.mark.parametrize("backend", ["none", "without menus", "good"])
def test_linux_makes_no_entry_for_a_tray_without_a_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    display: str,
    backend: str,
) -> None:
    on_system(monkeypatch, "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(module, "missing_modules", list)
    monkeypatch.setattr(module, "resolve_executable", lambda: Path(COMMAND[0]))
    gi, pystray = ModuleType("gi"), ModuleType("pystray")

    def require_version(name: str, version: str) -> None:
        if backend != "good":
            raise ValueError(f"Namespace {name} {version} not available")

    vars(gi)["require_version"] = require_version
    vars(pystray)["Icon"] = SimpleNamespace(HAS_MENU=backend == "good")
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "pystray", None if backend == "none" else pystray)
    done = CliRunner().invoke(main, ["tray", *command, "--json"])
    made = [path for path in tmp_path.rglob("*") if path.is_file()]
    if backend == "good":
        assert done.exit_code == 0, done.output
        assert len(made) == 1
        return
    assert done.exit_code == EXIT_INVALID
    error = json.loads(done.stdout)["error"]
    assert error["code"] == "tray_unavailable"
    if not (backend == "none" and display):
        assert "no tray support" in error["message"]
    assert made == []
