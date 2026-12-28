"""``ballast-guard``: its command line against a real daemon on loopback."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from click.testing import CliRunner, Result

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.guard.cli import guard as group
from tests.test_dashboard_api import parse, workload
from tests.test_optimise import MUTATE, READ


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No configuration, token or slot of the person who runs the tests is used."""
    for name in (
        "BALLAST_URL",
        "BALLAST_UDS",
        "BALLAST_TOKEN",
        "BALLASTD_TOKEN",
        "BALLASTD_READ_TOKEN",
        "BALLASTD_MUTATE_TOKEN",
        "BALLAST_GUARD_TICKET",
        "BALLAST_GUARD_WORKERS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    return tmp_path


@pytest.fixture
def url(home: Path) -> Iterator[str]:
    port = free_port()
    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    config = parse(home, workload("one", 4))
    app = create_app(ServerSettings(config=config, driver="fake", auth=auth, port=port))
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(30)


def invoke(*args: str) -> Result:
    return CliRunner().invoke(group, list(args), prog_name="ballast-guard")


def guard(url: str, *args: str, token: str = MUTATE) -> Result:
    return invoke(*args, "--url", url, "--token", token)


def test_status_and_trees(url: str) -> None:
    status = guard(url, "status", token=READ)
    assert status.exit_code == 0, status.output
    assert "guard: on, memory level:" in status.stdout
    assert json.loads(guard(url, "status", "--json").stdout)["supported"] is True
    assert guard(url, "trees").stdout.strip() == "no heavy process trees"


def test_settings_are_shown_changed_and_reset(url: str) -> None:
    done = guard(
        url,
        "set",
        "max_guarded=3",
        "worker_bytes=512MiB",
        "renice=on",
        "protected_names=ollama,vllm",
        "--json",
    )
    assert done.exit_code == 0, done.output
    found = {each["name"]: each["value"] for each in json.loads(done.stdout)["settings"]}
    assert (found["max_guarded"], found["worker_bytes"]) == (3, 512 * 2**20)
    assert (found["renice"], found["protected_names"]) == (True, ["ollama", "vllm"])
    shown = guard(url, "show", token=READ)
    assert "512MiB" in shown.stdout
    assert "changed here" in shown.stdout
    reset = guard(url, "reset", "--all")
    assert reset.exit_code == 0
    assert "changed here" not in reset.stdout


@pytest.mark.parametrize(
    "args", [("set", "colour=1"), ("set", "max_guarded=0"), ("reset",), ("reset", "colour")]
)
def test_wrong_changes(url: str, args: tuple[str, ...]) -> None:
    assert guard(url, *args).exit_code == 2


def test_a_read_token_changes_nothing(url: str) -> None:
    assert guard(url, "set", "max_guarded=3", token=READ).exit_code == 5


def test_the_log(url: str) -> None:
    found = guard(url, "log", "--limit", "5", "--json")
    assert found.exit_code == 0, found.output
    assert len(json.loads(found.stdout)["entries"]) <= 5
    assert guard(url, "log").exit_code == 0
    assert guard(url, "log", "--limit", "0").exit_code == 2


@pytest.mark.parametrize(
    "args", [["pytest", "-n", "4"], ["--wait", "1", "pytest"], ["--"], ["--workers", "2"]]
)
def test_a_command_needs_two_dashes(home: Path, args: list[str]) -> None:
    result = invoke(*args)
    assert result.exit_code == 2
    assert "put -- before it" in result.stderr


def test_without_arguments_it_explains_itself(home: Path) -> None:
    result = invoke()
    assert result.exit_code == 2
    assert "ballast-guard -- pytest" in result.stdout


@pytest.mark.parametrize(
    "option", [["--url", "http://127.0.0.1:9"], ["--token", "x"], ["--workers", "2"]]
)
def test_options_before_a_subcommand_are_refused_and_not_dropped(
    home: Path, option: list[str]
) -> None:
    result = invoke(*option, "set", "max_guarded=3")
    assert result.exit_code == 2
    assert "after set" in result.stderr


def test_the_module_can_be_run(home: Path) -> None:
    argv = [sys.executable, "-m", "ballastd.guard", "--help"]
    done = subprocess.run(argv, capture_output=True, text=True, check=True)
    assert "ballast-guard" in done.stdout
    assert "watch" in done.stdout


def test_set_without_a_value_changes_nothing(url: str) -> None:
    before = guard(url, "show", "--json").stdout
    names = [each["name"] for each in json.loads(before)["settings"] if each["unit"] == "names"]
    result = guard(url, "set", names[0])
    assert result.exit_code == 2, result.output
    assert "NAME=VALUE" in result.output
    assert guard(url, "show", "--json").stdout == before
