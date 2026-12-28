"""Tokens without a terminal: the tray makes the token file, or says why it does not.

The service manager and ``ballast service install`` are fakes; only the token file is made.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd import hostos, service, windows_task
from ballastd.cli import main
from ballastd.clientconf import Connection
from ballastd.envfile import create_env_file
from ballastd.tray import local as local_module
from ballastd.tray.app import TrayApp
from ballastd.tray.command import Refusal
from ballastd.tray.local import LocalDaemon, find_local
from ballastd.tray.model import LinkRequest, Local
from ballastd.tray.session import ActionFailed, Session, session_for
from ballastd.tray.setup import NewComputer
from ballastd.tray.tokens import TokenFile, token_file
from ballastd.tray.view import InstallLocal, ProtectLocal, StartLocal, confirmation
from tests.ports import free_port
from tests.test_tray import FakeDesktop, FakeSession, answering, finish, flatten
from tests.test_tray_local import actions, menu

NOWHERE = "http://127.0.0.1:1"
PLATFORMS: list[service.Platform] = ["systemd", "launchd", "taskscheduler"]
READ_LINE = "BALLASTD_READ_TOKEN=" + "r" * 32 + "\n"


def only_mine(directory: Path) -> None:
    """A temporary folder of Windows may let other accounts in; the one of ballastd does not."""
    me = f"{os.environ.get('USERDOMAIN', '.')}\\{os.environ['USERNAME']}"
    grants = [f"{who}:(OI)(CI)F" for who in (me, "*S-1-5-18")]
    subprocess.run(  # noqa: S603
        ["icacls", str(directory), "/inheritance:r", "/grant:r", *grants],  # noqa: S607
        check=True,
        capture_output=True,
    )


@pytest.fixture(autouse=True)
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> service.ServicePaths:
    """Nothing of this computer: its configuration, token file and service are elsewhere."""
    for name in [n for n in os.environ if n.startswith("BALLAST")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    directory = tmp_path / "ballastd"
    directory.mkdir()
    if hostos.is_windows():
        only_mine(directory)
    (directory / "ballastd.toml").write_text(f"[api]\nport = {free_port()}\n", "utf-8")
    found = service.ServicePaths(
        unit=tmp_path / "unit",
        config=directory / "ballastd.toml",
        env_file=directory / "ballastd.env",
        log_dir=tmp_path / "logs",
    )
    monkeypatch.setattr(service, "service_paths", lambda *_, **__: found)
    return found


@dataclass
class Manager:
    """The service manager, and ``ballast service install`` that only makes the token file."""

    env: Path
    running: bool = True
    refusal: Refusal | None = None
    ran: list[tuple[str, ...]] = field(default_factory=list)
    started: list[Path] = field(default_factory=list)

    def run(self, arguments: Sequence[str]) -> Refusal | None:
        self.ran.append(tuple(arguments))
        if self.refusal is None:
            create_env_file(self.env)
        return self.refusal


@pytest.fixture
def manager(paths: service.ServicePaths, monkeypatch: pytest.MonkeyPatch) -> Manager:
    found = Manager(paths.env_file)

    def start(_: str, __: str, unit: Path, **___: Any) -> None:
        found.started.append(unit)

    def status(platform: str, scope: str, unit: Path, **_: Any) -> Any:
        return service.ServiceReport(
            "systemd", "user", unit, action="status", state={"running": found.running}
        )

    monkeypatch.setattr(service, "start", start)
    monkeypatch.setattr(service, "status", status)
    return found


def write_unit(
    platform: service.Platform,
    paths: service.ServicePaths,
    env_file: Path | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> None:
    spec = service.ServiceSpec(
        platform=platform,
        scope="user",
        executable=paths.config.parent / "ballast",
        config=paths.config,
        env_file=env_file,
        log_dir=paths.log_dir,
        host=host,
        port=port,
    )
    if platform == "taskscheduler":
        data = windows_task.render_task(spec.argv(), "USER", enable=True)
    else:
        data = service.render(spec)
    paths.unit.write_bytes(data)


def connection(url: str, token: str | None) -> Connection:
    return Connection(url, None, token, "--url", None)


def session(url: str = NOWHERE, read: str | None = None, mutate: str | None = None) -> Session:
    return session_for(connection(url, read), connection(url, mutate), timeout=5)


def here(
    paths: service.ServicePaths,
    manager: Manager,
    platform: service.Platform | None = "systemd",
    at: Session | None = None,
) -> LocalDaemon:
    installed = None if platform is None else (platform, paths)
    return LocalDaemon(at or session(), installed, directory=paths.config.parent, run=manager.run)


def reinstall(paths: service.ServicePaths, *more: str) -> tuple[str, ...]:
    return ("service", "install", "--create-tokens", "--config", str(paths.config), *more)


def private(path: Path) -> bool:
    if hostos.is_windows():
        return hostos.windows_access_problem(path, "test") is None
    return stat.S_IMODE(path.stat().st_mode) == 0o600


def spoil(path: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    create_env_file(path)
    content = {"broken": "not a line\n", "read only": READ_LINE, "empty": ""}.get(kind)
    if content is not None:
        path.write_text(content, "utf-8")
    elif kind == "shared":
        if hostos.is_windows():
            monkeypatch.setattr(hostos, "windows_access_problem", lambda *_: "is shared")
        else:
            path.chmod(0o644)


@pytest.mark.parametrize(
    ("kind", "found"),
    [
        ("good", TokenFile.CONTROL),
        ("broken", TokenFile.BROKEN),
        ("shared", TokenFile.SHARED),
        ("read only", TokenFile.NO_CONTROL),
        ("empty", TokenFile.NO_CONTROL),
    ],
)
def test_what_a_token_file_is_worth(
    kind: str, found: TokenFile, paths: service.ServicePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert token_file(paths.env_file) is TokenFile.ABSENT
    spoil(paths.env_file, kind, monkeypatch)
    assert token_file(paths.env_file) is found


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_service_without_a_token_file_is_installed_again_as_it_was(
    platform: service.Platform, paths: service.ServicePaths, manager: Manager
) -> None:
    port = free_port()
    address = {} if platform == "taskscheduler" else {"host": "0.0.0.0", "port": port}
    write_unit(platform, paths, **address)  # type: ignore[arg-type]
    said = here(paths, manager, platform).start()
    kept = () if platform == "taskscheduler" else ("--host", "0.0.0.0", "--port", str(port))
    assert manager.ran == [reinstall(paths, *kept)]
    assert manager.started == []
    assert "starting" in said
    assert private(paths.env_file)
    checked = CliRunner().invoke(main, [*manager.ran[0], "--dry-run"])
    assert "No such option" not in checked.output


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("has", ["a control token", "another token file"])
def test_otherwise_start_only_starts(
    platform: service.Platform, has: str, paths: service.ServicePaths, manager: Manager
) -> None:
    other = None
    if has == "another token file":
        if platform == "systemd" and hostos.is_windows():
            pytest.skip("a unit of systemd cannot name a Windows path")
        other = paths.config.parent / "other.env"
    write_unit(platform, paths, other)
    at = session(mutate="m" * 32) if other is None else session()
    here(paths, manager, platform, at).start()
    assert manager.started == [paths.unit]
    assert manager.ran == []
    assert not paths.env_file.exists()


@pytest.mark.parametrize("platform", PLATFORMS)
def test_an_edited_command_is_left_alone(
    platform: service.Platform, paths: service.ServicePaths, manager: Manager
) -> None:
    write_unit(platform, paths)
    encoding = "utf-16" if platform == "taskscheduler" else "utf-8"
    text = paths.unit.read_bytes().decode(encoding)
    edited = text.replace("--config", "--verbose --config")
    paths.unit.write_bytes(edited.encode(encoding))
    with pytest.raises(ActionFailed, match="changes nothing"):
        here(paths, manager, platform).start()
    assert (manager.ran, manager.started) == ([], [])
    assert not paths.env_file.exists()


@pytest.mark.parametrize("kind", ["broken", "shared", "read only", "empty"])
def test_a_file_that_is_there_is_never_replaced(
    kind: str,
    paths: service.ServicePaths,
    manager: Manager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_unit("launchd", paths)
    spoil(paths.env_file, kind, monkeypatch)
    before = paths.env_file.read_bytes()
    daemon = here(paths, manager, "launchd")
    problem = daemon.look(None).token_problem
    assert problem is not None
    assert "r" * 32 not in problem
    assert problem in [entry.text for entry in menu(daemon.look(None))]
    if kind in ("broken", "shared"):
        with pytest.raises(ActionFailed) as failed:
            daemon.start()
        assert str(failed.value) == problem
        assert manager.started == []
    else:
        assert problem in daemon.start()
        assert manager.started == [paths.unit]
    assert manager.ran == []
    assert paths.env_file.read_bytes() == before


def test_without_a_service_the_tray_installs_one_after_a_yes(
    paths: service.ServicePaths, manager: Manager
) -> None:
    daemon = here(paths, manager, None)
    found = daemon.look(None)
    assert found == Local(running=False, startable=False, installable=True)
    assert InstallLocal() in actions(menu(found))
    assert InstallLocal() not in actions(menu(found, busy=True))
    assert not any("ballast " in entry.text for entry in flatten(menu(found)))
    assert not paths.env_file.exists()
    for yes in (False, True):
        desktop = FakeDesktop(yes)
        tray = TrayApp(desktop, FakeSession, find_local=lambda: daemon)
        tray.refresh()
        desktop.click(InstallLocal())
        finish()
        assert desktop.asked == [confirmation(InstallLocal())]
        assert manager.ran == ([reinstall(paths)] if yes else [])
    assert private(paths.env_file)


@pytest.mark.parametrize("meanwhile", ["a service", "a daemon", "a broken file"])
def test_the_install_looks_again(
    meanwhile: str, paths: service.ServicePaths, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    with answering(lambda *_: (200, b"{}")) as url:
        daemon = here(paths, manager, None, session(url if meanwhile == "a daemon" else NOWHERE))
        if meanwhile == "a service":
            paths.unit.write_text("mine", "utf-8")
        elif meanwhile == "a broken file":
            spoil(paths.env_file, "broken", monkeypatch)
        with pytest.raises(ActionFailed):
            daemon.install()
    assert manager.ran == []


@pytest.mark.parametrize(
    ("code", "platform", "said"),
    [
        ("env_file_invalid", "systemd", "token file"),
        ("service_failed", "systemd", "system log"),
        ("service_failed", "launchd", "ballastd.err.log"),
        ("", "taskscheduler", "ballastd.log"),
    ],
)
def test_a_refusal_is_said_in_plain_words(
    code: str,
    platform: service.Platform,
    said: str,
    paths: service.ServicePaths,
    manager: Manager,
) -> None:
    write_unit(platform, paths)
    manager.refusal = Refusal(code, "secret " + "s" * 32)
    with pytest.raises(ActionFailed, match=said) as failed:
        here(paths, manager, platform).start()
    assert "s" * 32 not in str(failed.value)


def test_nothing_is_installable_with_a_foreign_service_or_another_daemon(
    paths: service.ServicePaths, manager: Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths.unit.write_text("mine", "utf-8")
    foreign = find_local()
    assert foreign is not None
    assert not foreign.look(None).installable
    paths.unit.unlink()
    monkeypatch.setattr(local_module, "installed_service", lambda: None)
    monkeypatch.setenv("BALLAST_URL", "http://elsewhere.example:1")
    elsewhere = find_local()
    assert elsewhere is not None
    assert elsewhere.directory is None
    with pytest.raises(ActionFailed):
        elsewhere.install()


def open_daemon(about: int) -> Any:
    def respond(method: str, path: str, sent: str) -> tuple[int, bytes]:
        return (about if path == "/about" else 200), b'{"enabled": false}'

    return answering(respond)


@pytest.mark.parametrize(
    ("about", "read", "words"),
    [(401, None, "does not have"), (401, "r" * 32, "can only read"), (500, None, None)],
)
def test_a_daemon_that_wants_a_token_gets_no_new_one(
    about: int,
    read: str | None,
    words: str | None,
    paths: service.ServicePaths,
    manager: Manager,
) -> None:
    write_unit("launchd", paths)
    with open_daemon(about) as url:
        daemon = here(paths, manager, "launchd", session(url, read=read))
        found = daemon.look(None)
        with pytest.raises(ActionFailed):
            daemon.protect()
    assert not found.protectable
    assert (found.token_problem is None) == (words is None)
    assert words is None or words in str(found.token_problem)
    assert manager.ran == []
    assert not paths.env_file.exists()


def test_an_open_daemon_is_protected_only_after_a_yes(
    paths: service.ServicePaths,
    manager: Manager,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    port = free_port()
    write_unit("launchd", paths, host="127.0.0.1", port=port)
    with open_daemon(200) as url:
        daemon = here(paths, manager, "launchd", session(url))
        found = daemon.look(None)
        assert found.protectable
        assert ProtectLocal() in actions(menu(found))
        assert ProtectLocal() not in actions(menu(found, busy=True))
        assert StartLocal() not in actions(menu(found))
        assert not paths.env_file.exists()
        assert manager.ran == []
        desktop = FakeDesktop(False)
        tray = TrayApp(desktop, FakeSession, find_local=lambda: daemon)
        tray.refresh()
        desktop.click(ProtectLocal())
        finish()
        assert manager.ran == []
        desktop.answer = True
        desktop.click(ProtectLocal())
        finish()
    (question, _) = desktop.asked
    assert "Windows" in question.text
    assert "stops the models" in question.text
    assert manager.ran == [reinstall(paths, "--host", "127.0.0.1", "--port", str(port))]
    assert private(paths.env_file)
    tokens = [line.split("=")[1] for line in paths.env_file.read_text("utf-8").splitlines()]
    out = capsys.readouterr()
    shown = [e.text for _, _, entries, _ in desktop.shown for e in flatten(entries)]
    seen = "\n".join([caplog.text, out.out, out.err, *desktop.notices, *shown])
    assert not any(token in seen for token in tokens)


def test_a_daemon_that_another_program_started_is_not_protected(
    paths: service.ServicePaths, manager: Manager
) -> None:
    write_unit("launchd", paths)
    manager.running = False
    with open_daemon(200) as url, pytest.raises(ActionFailed, match="another program"):
        here(paths, manager, "launchd", session(url)).protect()
    assert manager.ran == []
    assert not paths.env_file.exists()


def test_the_way_to_unlock_a_link_is_named_only_if_it_is_there() -> None:
    request = LinkRequest("ab" * 32, "Laptop", allowable=False)
    for protectable in (True, False):
        found = Local(running=True, startable=False, requests=(request,), protectable=protectable)
        texts = [entry.text for entry in flatten(menu(found))]
        assert any("in this menu" in text for text in texts) is protectable


@pytest.mark.parametrize("where", ["the tray's address", "--port", "--config"])
def test_a_daemon_that_runs_by_now_is_not_installed_again(
    where: str, paths: service.ServicePaths, manager: Manager
) -> None:
    with answering(lambda *_: (500, b"{}")) as url:
        port = int(url.rpartition(":")[2])
        if where == "--config":
            paths.config.write_text(f"[api]\nport = {port}\n", "utf-8")
        write_unit("launchd", paths, port=port if where == "--port" else None)
        at = session(url if where == "the tray's address" else NOWHERE)
        with pytest.raises(ActionFailed, match="running by now"):
            here(paths, manager, "launchd", at).start()
    assert (manager.ran, manager.started) == ([], [])


@pytest.mark.usefixtures("manager")
@pytest.mark.parametrize("new", [False, True])
@pytest.mark.parametrize(
    ("kind", "said"),
    [
        ("empty", r"ballastd\.env holds no control token"),
        ("shared", r"Only you may be able to open ballastd\.env\. Another user can"),
    ],
)
def test_a_refusal_over_a_bad_token_file_names_the_file(
    kind: str,
    said: str,
    new: bool,
    paths: service.ServicePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(arguments: Sequence[str]) -> Refusal | None:
        if arguments[0] == "init":
            spoil(paths.env_file, kind, monkeypatch)
            return None
        return Refusal("service_failed", "no token")

    if new:
        paths.config.unlink()
        start = NewComputer(paths.config, run).start
    else:
        spoil(paths.env_file, kind, monkeypatch)
        start = LocalDaemon(session(), None, directory=paths.config.parent, run=run).install
    with pytest.raises(ActionFailed, match=said):
        start()


def test_a_file_with_a_read_token_does_not_stop_an_install(
    paths: service.ServicePaths, manager: Manager
) -> None:
    create_env_file(paths.env_file)
    paths.env_file.write_text(READ_LINE, "utf-8")
    here(paths, manager, None).install()
    assert manager.ran == [reinstall(paths)]
    assert paths.env_file.read_text("utf-8") == READ_LINE


@pytest.mark.parametrize("platform", ["launchd", "taskscheduler"])
def test_a_good_token_file_that_the_service_does_not_name_is_put_to_use(
    platform: service.Platform, paths: service.ServicePaths, manager: Manager
) -> None:
    write_unit(platform, paths)
    create_env_file(paths.env_file)
    before = paths.env_file.read_bytes()
    here(paths, manager, platform, session(mutate="m" * 32)).start()
    with open_daemon(200) as url:
        daemon = here(paths, manager, platform, session(url, mutate="m" * 32))
        assert daemon.look(None).protectable
        assert "restarting" in daemon.protect()
    with open_daemon(401) as url:
        daemon = here(paths, manager, platform, session(url, mutate="m" * 32))
        assert not daemon.look(None).protectable
        with pytest.raises(ActionFailed):
            daemon.protect()
    assert manager.ran == [reinstall(paths)] * 2
    assert manager.started == []
    assert paths.env_file.read_bytes() == before


def test_a_new_token_file_is_private_in_a_folder_that_is_open_to_others(tmp_path: Path) -> None:
    folder = tmp_path / "open"
    folder.mkdir()
    if hostos.is_windows():
        subprocess.run(  # noqa: S603
            ["icacls", str(folder), "/grant", "*S-1-1-0:(OI)(CI)F"],  # noqa: S607
            check=True,
            capture_output=True,
        )
        (folder / "other").touch()
        assert not private(folder / "other")
    else:
        folder.chmod(0o777)
    path = folder / "ballastd.env"
    assert create_env_file(path)
    assert private(path)
    assert token_file(path) is TokenFile.CONTROL
    before = path.read_bytes()
    assert not create_env_file(path)
    assert path.read_bytes() == before
