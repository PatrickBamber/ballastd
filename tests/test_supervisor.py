"""``ballastd.supervisor``: the daemon comes back however it ended."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from urllib.request import urlopen

import pytest

from ballastd import hostos, supervisor
from ballastd.hostsetup import render_config
from ballastd.supervisor import LOG_NAME, Log, is_running, serve_command, supervise
from tests.helpers import UMA

pytestmark = pytest.mark.skipif(os.name != "posix", reason="simulates the supervisor on POSIX")


class Enough(Exception):
    pass


class Machine:
    """A clock, a daemon that runs for the given times, and the pauses between."""

    def __init__(self, *lasted: float, outcome: Callable[[int], int] = lambda _: 0) -> None:
        self.lasted = list(lasted)
        self.outcome = outcome
        self.now = 0.0
        self.starts = 0
        self.pauses: list[float] = []
        self.environ: Mapping[str, str] = {}

    def run(self, command: Sequence[str], log: Log, environ: Mapping[str, str]) -> int:
        self.environ = environ
        self.starts += 1
        self.now += self.lasted[self.starts - 1]
        return self.outcome(self.starts)

    def sleep(self, delay: float) -> None:
        self.pauses.append(delay)
        if self.starts == len(self.lasted):
            raise Enough

    def supervise(self, directory: Path) -> None:
        with pytest.raises(Enough):
            supervise(["daemon"], directory, run=self.run, sleep=self.sleep, clock=lambda: self.now)


def test_a_daemon_comes_back_after_a_clean_exit_and_ever_more_slowly(tmp_path: Path) -> None:
    machine = Machine(*[1.0] * 8)
    machine.supervise(tmp_path)
    assert machine.starts == 8
    assert machine.pauses == [2, 4, 8, 16, 32, 60, 60, 60]
    assert (tmp_path / LOG_NAME).read_text().count("ballastd ended with 0") == 8


def test_a_long_run_starts_the_back_off_anew(tmp_path: Path) -> None:
    machine = Machine(1, 1, 1, supervisor.STEADY_S, 1)
    machine.supervise(tmp_path)
    assert machine.pauses == [2, 4, 8, 2, 4]


def test_a_start_that_fails_is_tried_again(tmp_path: Path) -> None:
    def fail_first(start: int) -> int:
        if start == 1:
            raise FileNotFoundError(2, "No such file or directory")
        return -9

    machine = Machine(0, 0, outcome=fail_first)
    machine.supervise(tmp_path)
    log = (tmp_path / LOG_NAME).read_text()
    assert "did not start (No such file or directory), again in 2 s" in log
    assert "ended with -9, again in 4 s" in log


def test_only_one_supervisor_runs_in_a_directory(tmp_path: Path) -> None:
    seen: list[bool] = []

    def while_running(_: int) -> int:
        seen.append(is_running(tmp_path))
        second = Machine()
        supervise(["daemon"], tmp_path, run=second.run, sleep=second.sleep)
        assert second.starts == 0
        return 0

    assert not is_running(tmp_path)
    Machine(1, outcome=while_running).supervise(tmp_path)
    assert seen == [True]
    assert not is_running(tmp_path)


def test_what_is_meant_for_clients_is_not_passed_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("BALLAST_URL", "BALLAST_UDS", "BALLAST_TOKEN", "BALLASTD_TOKEN")
    for name in names:
        monkeypatch.setenv(name, "elsewhere")
    monkeypatch.setenv("BALLASTD_MUTATE_TOKEN", "m" * 24)
    machine = Machine(1)
    machine.supervise(tmp_path)
    assert not set(names) & set(machine.environ)
    assert machine.environ["BALLASTD_MUTATE_TOKEN"] == "m" * 24


def test_a_log_that_grew_large_is_set_aside_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "MAX_LOG", 100)
    log, old = tmp_path / LOG_NAME, tmp_path / f"{LOG_NAME}.1"
    old.write_bytes(b"older still")
    log.write_bytes(b"x" * 101)
    Machine(1).supervise(tmp_path)
    assert old.read_bytes() == b"x" * 101
    assert log.read_text().startswith("20")
    Machine(1).supervise(tmp_path)
    assert old.read_bytes() == b"x" * 101


def test_the_log_is_rotated_while_the_daemon_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(supervisor, "MAX_LOG", 100)
    path = tmp_path / LOG_NAME
    child = "import sys; sys.stdout.write('x' * 300_000)"
    code = supervisor._run(
        [sys.executable, "-c", child], supervisor._RotatingLog(path), dict(os.environ)
    )
    assert code == 0
    older = tmp_path / f"{LOG_NAME}.1"
    assert older.stat().st_size > 100
    assert path.stat().st_size <= 65536


def test_the_daemon_is_started_with_this_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    command = serve_command(Path("/c/ballastd.toml"), None)
    assert command == (sys.executable, "-P", "-m", "ballastd", "serve", "--config", command[-1])
    assert command[-1] == str(Path("/c/ballastd.toml"))
    monkeypatch.setattr(hostos, "is_windows", lambda: True)
    windows = serve_command(Path("/c/ballastd.toml"), Path("/c/ballastd.env"))
    assert Path(windows[0]).name == "python.exe"
    assert windows[-2:] == ("--env-file", str(Path("/c/ballastd.env")))


# -- real processes --------------------------------------------------------------------


def _wait_for(found: Callable[[], int | None]) -> int:
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        with suppress(OSError, ValueError):
            if (value := found()) is not None:
                return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def _daemon_pid(supervisor_pid: int, port: int, before: int | None = None) -> int:
    def answering() -> int | None:
        children = Path(f"/proc/{supervisor_pid}/task/{supervisor_pid}/children").read_text()
        for pid in map(int, children.split()):
            url = f"http://127.0.0.1:{port}/health?pid={pid}"
            with urlopen(url, timeout=1) as reply:
                if pid != before and json.load(reply).get("pid_matches"):
                    return pid
        return None

    return _wait_for(answering)


@pytest.mark.skipif(not Path("/proc/self/task").is_dir(), reason="needs Linux /proc")
def test_a_killed_daemon_is_replaced_by_one_that_answers(tmp_path: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    config = tmp_path / "ballastd.toml"
    text = render_config(UMA, state_dir=str(tmp_path / "state"), driver="fake")
    assert "port = 7433" in text
    config.write_text(text.replace("port = 7433", f"port = {port}"), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("BALLAST")}
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    logs = tmp_path / "logs"
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "ballastd", "supervise", "--config", str(config), "--log-dir", logs],
        env=env,
        cwd=tmp_path,
        start_new_session=True,
    )
    try:
        first = _daemon_pid(process.pid, port)
        assert is_running(logs)
        os.kill(first, signal.SIGKILL)
        assert _daemon_pid(process.pid, port, before=first) != first
        assert "ended with -9" in (logs / LOG_NAME).read_text()
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
    assert not is_running(logs)
