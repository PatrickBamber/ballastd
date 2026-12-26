"""The entry in the menu of programs. Everything lives under ``tmp_path``."""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from ballastd import hostos
from ballastd.cli import EXIT_INVALID, main
from ballastd.service import ServiceError
from ballastd.tray import autostart, desktop
from ballastd.tray import shortcut as module
from ballastd.tray.shortcut import AppBundle, MenuEntry, Shortcut, StartMenu, shortcut

pytest.importorskip("PIL")

COMMAND = ("/opt/my apps/bin/ballast", "tray", "--from-menu")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs the shell of Windows")


def made(kind: str, tmp_path: Path) -> Shortcut:
    if kind == "bundle":
        return AppBundle(tmp_path / "Applications/ballastd.app")
    if kind == "menu":
        return MenuEntry(tmp_path / "applications/ballastd.desktop")
    return StartMenu(tmp_path / "Programs/ballastd.lnk", tmp_path / "local/ballastd.ico")


KINDS = ["bundle", "menu", pytest.param("start", marks=windows_only)]


def files_in(path: Path) -> list[Path]:
    return [each for each in path.rglob("*") if each.is_file()]


@pytest.mark.parametrize("kind", KINDS)
def test_it_is_made_twice_read_and_removed_as_a_whole(kind: str, tmp_path: Path) -> None:
    entry = made(kind, tmp_path)
    assert entry.is_ours()
    assert not entry.is_enabled()
    assert entry.program() is None
    program = Path(sys.executable)
    entry.enable((str(program.with_name("old")), "tray"))
    entry.enable((str(program), "tray", "--from-menu"))
    assert entry.is_enabled()
    assert entry.is_ours()
    assert Path(entry.program() or "") == program
    assert entry.disable()
    assert files_in(tmp_path) == []
    assert not entry.disable()


@pytest.mark.parametrize("kind", KINDS)
def test_one_that_somebody_else_made_is_left_alone(kind: str, tmp_path: Path) -> None:
    entry = made(kind, tmp_path)
    path = Path(entry.location)
    mine = path / "Contents/Info.plist" if kind == "bundle" else path
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"mine")
    for change in (lambda: entry.enable(COMMAND), entry.disable):
        with pytest.raises(ServiceError, match="was not made by ballast"):
            change()
    assert mine.read_bytes() == b"mine"
    assert files_in(tmp_path) == [mine]


@windows_only
def test_an_icon_that_somebody_else_made_is_left_alone(tmp_path: Path) -> None:
    entry = made("start", tmp_path)
    icon = tmp_path / "local/ballastd.ico"
    icon.parent.mkdir()
    icon.write_bytes(b"mine")
    assert not entry.disable()
    with pytest.raises(ServiceError, match="was not made by ballast"):
        entry.enable(COMMAND)
    assert files_in(tmp_path) == [icon]
    assert icon.read_bytes() == b"mine"


@windows_only
def test_a_windows_shortcut_works_from_a_folder_in_any_script(tmp_path: Path) -> None:
    entry = StartMenu(tmp_path / "Программы ü/ballastd.lnk", tmp_path / "图标/ballastd.ico")
    entry.enable((sys.executable, "-m", "ballastd", "tray"))
    assert Path(entry.program() or "") == Path(sys.executable)
    assert (tmp_path / "图标/ballastd.ico").read_bytes()[:4] == b"\0\0\1\0"


def test_a_bundle_is_a_hidden_application_that_runs_the_command(tmp_path: Path) -> None:
    entry = made("bundle", tmp_path)
    entry.enable(COMMAND)
    contents = Path(entry.location) / "Contents"
    plist = plistlib.loads((contents / "Info.plist").read_bytes())
    assert plist["LSUIElement"] is True
    script = contents / "MacOS" / plist["CFBundleExecutable"]
    assert shlex.split(script.read_text("utf-8").splitlines()[1]) == ["exec", *COMMAND]
    assert (contents / "Resources" / plist["CFBundleIconFile"]).read_bytes()[:4] == b"icns"
    if os.name == "posix":
        assert os.access(script, os.X_OK)


@pytest.mark.skipif(os.name != "posix", reason="runs a POSIX script")
def test_the_script_of_a_bundle_passes_every_character(tmp_path: Path) -> None:
    program = tmp_path / "it's $HOME `x`/show"
    program.parent.mkdir()
    program.write_text('#!/bin/sh\nprintf "%s|" "$0" "$@"\n', "utf-8")
    program.chmod(0o755)
    entry = AppBundle(tmp_path / "ballastd.app")
    entry.enable((str(program), "tray", "a b"))
    script = tmp_path / "ballastd.app/Contents/MacOS/ballastd"
    done = subprocess.run([script], capture_output=True, text=True, check=True)  # noqa: S603
    assert done.stdout == f"{program}|tray|a b|"


def test_a_bundle_with_a_file_of_the_user_keeps_that_file(tmp_path: Path) -> None:
    entry = made("bundle", tmp_path)
    entry.enable(COMMAND)
    note = Path(entry.location) / "Contents/note.txt"
    note.write_text("mine", "utf-8")
    with pytest.raises(OSError, match=r"."):
        entry.disable()
    assert files_in(tmp_path) == [note]


def test_the_menu_entry_has_an_icon_and_its_own_mark(tmp_path: Path) -> None:
    entry = made("menu", tmp_path)
    entry.enable(COMMAND)
    lines = Path(entry.location).read_text("utf-8").splitlines()
    (icon,) = [line.removeprefix("Icon=") for line in lines if line.startswith("Icon=")]
    assert Path(icon).is_file()
    assert "Name=ballastd" in lines
    assert f"Comment={module.MARKER}" in lines
    assert not autostart.DesktopEntry(Path(entry.location)).is_ours()


@pytest.mark.parametrize(
    ("system", "variable", "place"),
    [
        ("windows", "APPDATA", "Microsoft/Windows/Start Menu/Programs/ballastd.lnk"),
        ("macos", None, "Applications/ballastd.app"),
        ("linux", "XDG_DATA_HOME", "applications/ballastd.desktop"),
    ],
)
def test_each_system_has_its_place(
    system: str, variable: str | None, place: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hostos, "is_windows", lambda: system == "windows")
    monkeypatch.setattr(hostos, "is_macos", lambda: system == "macos")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    environ = {variable: str(tmp_path)} if variable else {}
    assert Path(shortcut(environ).location) == tmp_path / place
    if system == "linux":
        assert Path(shortcut({variable or "": "relative"}).location).is_relative_to(tmp_path)


def test_the_command_line_installs_reports_and_removes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = made("menu", tmp_path)
    monkeypatch.setattr(module, "shortcut", lambda: entry)
    monkeypatch.setattr(module, "tray_command", lambda: ("/gone/ballast", "tray"))
    monkeypatch.setattr(desktop, "require_backend", lambda: None, raising=False)

    def run(*args: str) -> tuple[str, str]:
        done = CliRunner().invoke(main, ["tray", "shortcut", *args])
        assert done.exit_code == 0, done.output
        return done.stdout, done.stderr

    assert run("status")[0] == f"in the menu of programs: no ({entry.location})\n"
    said, warned = run("install")
    assert said == f"in the menu of programs: yes ({entry.location})\n"
    assert "run `ballast tray shortcut install` again" in warned
    assert b"--from-menu" in Path(entry.location).read_bytes()
    assert json.loads(run("remove", "--json")[0])["enabled"] is False


def test_no_shortcut_to_a_tray_that_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(autostart, "missing_modules", lambda: ["pystray"])
    done = CliRunner().invoke(main, ["tray", "shortcut", "install"])
    assert done.exit_code == EXIT_INVALID
    assert "install `ballastd[tray]`" in done.stderr
