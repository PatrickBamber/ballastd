"""``ballast-guard -- CMD``: with a daemon, without one, and nested. Every command is a small
Python program of these tests."""

from __future__ import annotations

import importlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result

from ballastd.client import ApiResponse, BallastClient, DaemonUnreachable
from ballastd.guard import platforms, slots, wrapper
from ballastd.guard.synthetic import SyntheticGuardHost
from tests.test_guard_cli import free_port, guard, home, invoke, url
from tests.test_optimise import MUTATE

__all__ = ["home", "url"]

CANARY = "hunter2-not-a-real-secret"
REPORT = (
    "import json, os, sys, time; time.sleep(0.3); "
    "json.dump({k: v for k, v in os.environ.items() if k.startswith(('BALLAST_GUARD', 'CARGO_'))},"
    " open(sys.argv[1], 'w')); sys.exit(int(sys.argv[2]))"
)


def command(out: Path, code: int = 0) -> list[str]:
    return ["--", sys.executable, "-c", REPORT, str(out), str(code), f"--password={CANARY}"]


def tickets(url: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = json.loads(guard(url, "status", "--json").stdout)["tickets"]
    return found


def said(result: Result) -> str:
    assert CANARY not in result.output
    return result.stderr


@pytest.fixture
def alone(home: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """No daemon, a calm made-up host, and slot files under the test's directory."""
    host = SyntheticGuardHost().host
    monkeypatch.setattr(platforms, "host_for_this_system", lambda: host)
    monkeypatch.setattr(slots, "_windows_problem", lambda _: False)
    monkeypatch.setattr(slots, "default_directory", lambda: home / "slots")
    monkeypatch.setattr(wrapper, "ASK_EVERY_S", 0.05)
    config = home / "home" / "ballastd"
    config.mkdir(parents=True)
    (config / "ballastd.toml").write_text("[guard]\nmax_guarded = 1\n", encoding="utf-8")
    return f"http://127.0.0.1:{free_port()}"


def test_a_command_runs_under_a_ticket(url: str, tmp_path: Path) -> None:
    out = tmp_path / "env.json"
    result = invoke("--url", url, "--token", MUTATE, "--workers", "2", *command(out, 7))
    assert result.exit_code == 7, result.output
    env = json.loads(out.read_text())
    assert env["BALLAST_GUARD_TICKET"].startswith("grd-")
    assert env["BALLAST_GUARD_WORKERS"] == env["CARGO_BUILD_JOBS"] in ("1", "2")
    said(result)
    assert tickets(url) == []


def test_a_command_that_cannot_start(url: str) -> None:
    missing = "/srv/no-such-place/tool"
    result = invoke("--url", url, "--token", MUTATE, "--", missing, CANARY)
    assert result.exit_code == 127
    assert "cannot run tool" in said(result)
    assert "no-such-place" not in result.output
    assert tickets(url) == []


@pytest.mark.parametrize("wait", ["0", "0.2"])
def test_it_gives_up_waiting(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    monkeypatch.setattr(wrapper, "ASK_EVERY_S", 0.1)
    client = BallastClient(url, token=MUTATE)
    for waiter in ("a" * 32, "b" * 32):
        assert client.call("POST", "/guard/tickets", {"waiter": waiter})["admitted"]
    out = tmp_path / "env.json"
    result = invoke("--url", url, "--token", MUTATE, "--wait", wait, *command(out))
    assert result.exit_code == 4
    assert "not started" in said(result)
    assert not out.exists()


def test_a_nested_guard_takes_no_ticket(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BALLAST_GUARD_TICKET", "grd-" + "0" * 16)
    monkeypatch.setenv("BALLAST_GUARD_WORKERS", "3")
    out = tmp_path / "env.json"
    nowhere = f"http://127.0.0.1:{free_port()}"
    result = invoke("--url", nowhere, *command(out, 2))
    assert result.exit_code == 2
    assert json.loads(out.read_text())["BALLAST_GUARD_WORKERS"] == "3"
    assert said(result) == ""


def test_a_daemon_that_is_required(home: Path, tmp_path: Path) -> None:
    out = tmp_path / "env.json"
    nowhere = f"http://127.0.0.1:{free_port()}"
    result = invoke("--url", nowhere, "--require-daemon", *command(out))
    assert result.exit_code == 3
    assert not out.exists()


def test_a_refused_token_that_needs_the_daemon(url: str, tmp_path: Path) -> None:
    result = invoke("--url", url, "--token", "x" * 24, "--require-daemon", *command(tmp_path / "e"))
    assert result.exit_code == 5


def test_without_a_daemon_it_works_alone(alone: str, tmp_path: Path) -> None:
    out = tmp_path / "env.json"
    result = invoke("--url", alone, *command(out, 3))
    assert result.exit_code == 3, result.output
    env = json.loads(out.read_text())
    assert env["BALLAST_GUARD_TICKET"] == "standalone"
    assert "working without it" in said(result)


def test_alone_one_slot_is_one_command(alone: str, tmp_path: Path) -> None:
    held = slots.acquire(1)
    assert held is not None
    args = ["--url", alone, "--wait", "0.2", *command(tmp_path / "env.json")]
    try:
        result = invoke(*args)
    finally:
        held.close()
    assert result.exit_code == 4
    assert "1 guarded launches are running" in said(result)
    assert invoke(*args).exit_code == 0


def test_alone_it_refuses_what_can_never_fit(alone: str, tmp_path: Path) -> None:
    result = invoke("--url", alone, "--memory", "1TiB", *command(tmp_path / "env.json"))
    assert result.exit_code == 4
    assert "more than" in said(result)


def test_another_process_cannot_take_a_held_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(slots, "_windows_problem", lambda _: False)
    script = (
        "import sys, pathlib; from ballastd.guard import slots; "
        "slots._windows_problem = lambda _: False; "
        "found = slots.acquire(1, pathlib.Path(sys.argv[1])); print(found is not None)"
    )

    def other() -> str:
        argv = [sys.executable, "-c", script, str(tmp_path / "slots")]
        done = subprocess.run(argv, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    held = slots.acquire(1, tmp_path / "slots")
    assert held is not None
    assert other() == "False"
    held.close()
    assert other() == "True"


@pytest.mark.parametrize(
    ("entry", "writable"),
    [
        ("(A;OICI;FA;;;ME)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", False),
        ("(A;ID;0x1200a9;;;BU)(A;ID;FR;;;WD)", False),
        ("(A;OICIIO;GA;;;WD)", True),
        ("(A;ID;FA;;;S-1-15-3-1024-1)", False),
        ("(A;OICIID;0x1301bf;;;S-1-5-21-1-2-3-1004)", True),
        ("(A;;FA;;;WD)", True),
        ("(A;;CCDC;;;BU)", True),
    ],
)
def test_who_may_change_a_slot_directory(entry: str, writable: bool) -> None:
    sddl = f"O:MEG:MED:{entry}".replace("ME)", "S-1-5-21-9)").replace("O:ME", "O:S-1-5-21-9")
    assert slots.writable_by_others(sddl, "S-1-5-21-9") is writable


class _Daemon(BallastClient):
    """Admits, then answers each later call with ``after`` (``None``: not at all)."""

    def __init__(self, after: int | None) -> None:
        super().__init__("http://127.0.0.1:9")
        self.after = after
        self.calls: list[tuple[str, str]] = []

    def request(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> ApiResponse:
        self.calls.append((method, path))
        if path == "/guard/tickets":
            ticket = {
                "ticket_id": "grd-" + "1" * 16,
                "program": None,
                "kind": "other",
                "workers": 1,
                "memory_bytes": 0,
                "used_bytes": None,
                "pid": None,
                "age_s": 0.0,
                "paused": False,
            }
            return ApiResponse(200, {"admitted": True, "ticket": ticket, "ttl_s": 0.3})
        if self.after is None:
            raise DaemonUnreachable("gone")
        return ApiResponse(self.after, {})


@pytest.mark.parametrize(
    ("after", "text"), [(None, "does not answer"), (404, "no longer holds this launch")]
)
def test_the_command_runs_on_without_its_ticket(
    home: Path, capfd: pytest.CaptureFixture[str], after: int | None, text: str
) -> None:
    client = _Daemon(after)
    started = time.monotonic()
    argv = (sys.executable, "-c", "import time; time.sleep(0.8); raise SystemExit(6)")
    assert wrapper.run(client, wrapper.GuardRun(argv)) == 6
    assert time.monotonic() - started >= 0.8
    err = capfd.readouterr().err
    assert err.count(text) == 1
    assert [method for method, path in client.calls if path == "/guard/tickets"] == ["POST"]
    assert client.calls[-1][0] == "DELETE"


def test_a_nested_guard_keeps_the_lower_number_of_its_command(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BALLAST_GUARD_TICKET", "grd-" + "0" * 16)
    monkeypatch.setenv("BALLAST_GUARD_WORKERS", "8")
    out = tmp_path / "env.json"
    (tmp_path / "pytest.py").write_text(
        "import json, os, sys\njson.dump(dict(os.environ), open(os.environ['OUT'], 'w'))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("OUT", str(out))
    nowhere = f"http://127.0.0.1:{free_port()}"
    result = invoke("--url", nowhere, "--", sys.executable, "-m", "pytest", "-n", "2")
    assert result.exit_code == 0, result.output
    env = json.loads(out.read_text())
    assert env["BALLAST_GUARD_WORKERS"] == env["CARGO_BUILD_JOBS"] == "2"


INTERRUPTED = """
import os, sys
os.close(os.open(sys.argv[2], os.O_RDONLY))
from ballastd.client import BallastClient
from ballastd.guard import wrapper

child = (
    "import signal, sys, time\\n"
    "seen = []\\n"
    "signal.signal(signal.SIGINT, lambda *_: seen.append(1))\\n"
    "signal.signal(signal.SIGTERM, lambda *_: seen.append(1))\\n"
    "open(sys.argv[1] + '.ready', 'w').close()\\n"
    "end = time.monotonic() + 2\\n"
    "while time.monotonic() < end: time.sleep(0.05)\\n"
    "open(sys.argv[1], 'w').write(str(len(seen)))\\n"
)
os.environ["BALLAST_GUARD_TICKET"] = "grd-" + "0" * 16
argv = (sys.executable, "-c", child, sys.argv[1])
sys.exit(wrapper.run(BallastClient("http://127.0.0.1:9"), wrapper.GuardRun(argv)))
"""


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a controlling terminal")
@pytest.mark.parametrize("how", ["terminal", "kill"])
def test_an_interrupt_reaches_the_command_once(home: Path, tmp_path: Path, how: str) -> None:
    pty: Any = importlib.import_module("pty")
    posix: Any = importlib.import_module("os")
    out = tmp_path / "count"
    terminal, other = pty.openpty()
    helper = subprocess.Popen(
        [sys.executable, "-c", INTERRUPTED, str(out), posix.ttyname(other)],
        start_new_session=True,
    )
    try:
        wait_for(out.with_name("count.ready"))
        if how == "terminal":
            os.write(terminal, b"\x03")
        else:
            helper.send_signal(signal.SIGTERM)
        wait_for(out)
        time.sleep(0.2)
        assert out.read_text() == "1"
    finally:
        helper.wait(timeout=20)
        os.close(terminal)
        os.close(other)
