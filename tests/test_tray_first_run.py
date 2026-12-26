"""The tray on a computer without ballastd, without a terminal, and started twice."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from ballastd import service
from ballastd.cli import EXIT_INVALID, main
from ballastd.tray import alert as alert_module
from ballastd.tray import desktop as desktop_module
from ballastd.tray.app import TrayApp
from ballastd.tray.model import Health, Local
from ballastd.tray.session import ActionFailed
from ballastd.tray.setup import NewComputer, find_new
from ballastd.tray.single import AlreadyRunning, only_one
from ballastd.tray.view import SetUpLocal, StartLocal
from tests.test_tray import FakeDesktop, FakeSession, finish
from tests.test_tray_local import FakeLocal, actions, menu


@pytest.fixture(autouse=True)
def unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The service of this user would be here, whatever this computer has."""
    paths = service.service_paths(service.resolve_platform("auto"), "user")
    place = replace(paths, unit=tmp_path / "service/unit")
    monkeypatch.setattr(service, "service_paths", lambda *_: place)
    return place.unit


NEW = Local(running=False, startable=False, new=True)


def test_a_new_computer_is_welcomed_once_and_set_up_only_after_a_yes() -> None:
    for agreed in (False, True):
        desktop, here = FakeDesktop(), FakeLocal(NEW, "ballastd is set up")
        desktop.answer = agreed
        tray = TrayApp(desktop, FakeSession, find_local=lambda here=here: here)  # type: ignore[misc]
        tray.refresh()
        tray.refresh()
        health, title, _, _ = desktop.shown[-1]
        assert (health, title) == (Health.LOW, "ballastd is not set up on this computer yet")
        assert len(desktop.notices) == 1
        desktop.click(SetUpLocal())
        finish()
        (question,) = desktop.asked
        assert "every login" in question.text
        assert here.starts == int(agreed)


def test_the_menu_offers_the_set_up_only_on_a_new_computer() -> None:
    assert SetUpLocal() in actions(menu(NEW))
    assert SetUpLocal() not in actions(menu(NEW, busy=True))
    assert StartLocal() not in actions(menu(NEW))
    assert SetUpLocal() not in actions(menu(Local(running=False, startable=True)))


def test_it_is_new_only_without_a_configuration_and_another_address(tmp_path: Path) -> None:
    found = find_new(tmp_path, {})
    assert found is not None
    assert found.look(None) == NEW
    for name in ("BALLAST_URL", "BALLAST_UDS"):
        assert find_new(tmp_path, {name: "x"}) is None
    (tmp_path / "ballastd.toml").write_text("", "utf-8")
    assert find_new(tmp_path, {}) is None


def test_a_service_with_another_configuration_is_never_replaced(tmp_path: Path, unit: Path) -> None:
    ran: list[Sequence[str]] = []

    def run(arguments: Sequence[str]) -> bool:
        ran.append(arguments)
        return True

    computer = NewComputer(tmp_path / "ballastd.toml", run)
    unit.parent.mkdir()
    unit.write_text("mine", "utf-8")
    assert find_new(tmp_path, {}) is None
    with pytest.raises(ActionFailed, match="already"):
        computer.start()
    assert ran == []


def test_the_set_up_runs_two_commands_and_stops_at_the_first_failure(tmp_path: Path) -> None:
    config = tmp_path / "ballastd.toml"
    for good, wanted in ((2, None), (1, "did not start"), (0, "could not be read")):
        ran: list[Sequence[str]] = []

        def run(arguments: Sequence[str], good: int = good, ran: list[Sequence[str]] = ran) -> bool:
            ran.append(arguments)
            return len(ran) <= good

        computer = NewComputer(config, run)
        if wanted is None:
            assert "set up" in computer.start()
        else:
            with pytest.raises(ActionFailed, match=wanted):
                computer.start()
        first = ("init", "--detect", "--output", str(config))
        second = ("service", "install", "--create-tokens", "--config", str(config))
        assert ran == [first, second][: good + 1]


def test_the_commands_of_the_set_up_are_known_to_the_command_line(tmp_path: Path) -> None:
    config = tmp_path / "deep/ballastd.toml"
    done = CliRunner().invoke(main, ["init", "--detect", "--output", str(config)])
    assert done.exit_code == 0, done.output
    assert CliRunner().invoke(main, ["config", "check", str(config)]).exit_code == 0
    install = ["service", "install", "--create-tokens", "--config", str(config), "--dry-run"]
    assert "No such option" not in CliRunner().invoke(main, install).output


def test_the_lock_is_one_for_each_daemon_and_the_file_stays(tmp_path: Path) -> None:
    with only_one(tmp_path, ""), only_one(tmp_path, "http://other"):
        with pytest.raises(AlreadyRunning), only_one(tmp_path, ""):
            pass
        assert len(list(tmp_path.iterdir())) == 2
    with only_one(tmp_path, ""):
        pass
    assert len(list(tmp_path.iterdir())) == 2


def test_a_lock_of_another_process_counts_and_ends_with_it(tmp_path: Path) -> None:
    code = (
        "import os, sys, pathlib\nfrom ballastd.tray.single import only_one\n"
        "with only_one(pathlib.Path(sys.argv[1]), ''):\n"
        "    print('held', flush=True); input(); os._exit(1)"
    )
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        with pytest.raises(AlreadyRunning), only_one(tmp_path, ""):
            pass
        holder.communicate("\n", timeout=30)
    with only_one(tmp_path, ""):
        pass


def test_a_folder_that_cannot_be_used_does_not_stop_the_tray(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("", "utf-8")
    with only_one(tmp_path / "file", ""):
        pass


@pytest.mark.parametrize("unseen", [True, False])
def test_without_a_terminal_the_reason_is_shown(
    unseen: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said: list[str] = []
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(alert_module, "alert", said.append)

    def refuse(_: object) -> None:
        raise desktop_module.DesktopUnavailable("install `ballastd[tray]`")

    monkeypatch.setattr(desktop_module, "open_desktop", refuse)
    done = CliRunner().invoke(main, ["tray", *["--from-menu"][: int(unseen)]])
    assert done.exit_code == EXIT_INVALID
    assert said == ["install `ballastd[tray]`"] * int(unseen)
    monkeypatch.setattr(desktop_module, "open_desktop", lambda _: FakeDesktop())
    for name in ("BALLAST_URL", "BALLAST_UDS"):
        monkeypatch.delenv(name, raising=False)
    said.clear()
    with only_one(tmp_path / "ballastd", ""):
        done = CliRunner().invoke(main, ["tray", *["--from-menu"][: int(unseen)]])
    assert done.exit_code == 0
    assert "running already" in done.stdout
    assert len(said) == int(unseen)
