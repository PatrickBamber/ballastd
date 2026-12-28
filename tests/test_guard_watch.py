"""``ballast-guard watch``: one for each state directory, and all is closed however it ends.
The host is made up, so no process of this computer is looked at or changed."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

from ballastd import hostos
from ballastd.guard import platforms, slots, watch
from ballastd.guard.engine import GuardEngine
from ballastd.guard.model import ProcessKey
from ballastd.guard.synthetic import SyntheticGuardHost
from tests.test_guard_cli import home, invoke, url
from tests.test_guard_slots import DRIVER, record
from tests.test_guard_wrapper import alone
from tests.test_optimise import MUTATE

__all__ = ["alone", "home", "url"]


class _Engine(GuardEngine):
    """Fails its first step, then asks itself to end."""

    made: ClassVar[list[_Engine]] = []
    steps = 0
    closed = False

    def step(self) -> None:
        if self not in self.made:
            self.made.append(self)
        self.steps += 1
        if self.steps == 1:
            raise RuntimeError("made up")
        signal.raise_signal(signal.SIGTERM)

    def close(self) -> None:
        self.closed = True
        super().close()


def test_one_look(alone: str, home: Path) -> None:
    result = invoke("watch", "--once", "--json", "--url", alone)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["supported"] is True
    assert (home / "guard-watch" / watch.LOCK_NAME).exists()


def test_a_second_one_is_refused(alone: str, home: Path) -> None:
    directory = home / "state"
    slots.prepare(directory)
    fd = hostos.open_private(directory / watch.LOCK_NAME, os.O_RDWR | os.O_CREAT, "a test")
    args = ("watch", "--once", "--state-dir", str(directory), "--url", alone)
    try:
        hostos.flock_exclusive(fd, "a test")
        result = invoke(*args)
    finally:
        os.close(fd)
    assert result.exit_code == 4
    assert "already runs" in result.stderr
    assert invoke(*args).exit_code == 0


def test_not_beside_a_daemon_that_guards(
    url: str, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SyntheticGuardHost().host
    monkeypatch.setattr(platforms, "host_for_this_system", lambda: host)
    monkeypatch.setattr(slots, "_windows_problem", lambda _: False)
    monkeypatch.setattr(slots, "default_directory", lambda: home / "slots")
    result = invoke("watch", "--once", "--url", url, "--token", MUTATE)
    assert result.exit_code == 4, result.output
    assert "guards this computer already" in result.stderr
    named = invoke(
        "watch", "--once", "--url", url, "--token", MUTATE, "--state-dir", str(home / "mine")
    )
    assert named.exit_code == 0, named.output


@pytest.mark.parametrize("change", ["colour=1", "max_guarded=0", "max_guarded"])
def test_wrong_settings(alone: str, change: str) -> None:
    assert invoke("watch", "--once", "--set", change, "--url", alone).exit_code == 2


def test_a_failed_step_goes_on_and_the_end_closes(
    alone: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Engine.made.clear()
    monkeypatch.setattr(watch, "GuardEngine", _Engine)
    before = signal.getsignal(signal.SIGTERM)
    result = invoke("watch", "--set", "interval_s=1", "--url", alone)
    (engine,) = _Engine.made
    assert result.exit_code == 128 + signal.SIGTERM, result.output
    assert (engine.steps, engine.closed) == (2, True)
    assert "a step failed (RuntimeError)" in result.stderr
    assert signal.getsignal(signal.SIGTERM) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot send SIGTERM")
def test_sigterm_ends_the_process_after_closing(alone: str, home: Path) -> None:
    directory = home / "state"
    argv = [sys.executable, "-c", DRIVER, str(home / "slots"), "watch", "--json"]
    argv += ["--state-dir", str(directory), "--url", alone]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as running:
        try:
            assert running.stdout is not None
            assert json.loads(running.stdout.readline())["supported"] is True
            running.send_signal(signal.SIGTERM)
            assert running.wait(timeout=30) == 128 + signal.SIGTERM
        finally:
            running.kill()
    logged = (directory / "guard-log.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(logged[-1])["kind"] == "stop"


def test_the_commands_of_wrappers_count_as_guarded(alone: str) -> None:
    held = slots.acquire(1)
    assert held is not None
    held.register(record(os.getpid(), running=False))
    assert watch.launches() == {}
    running = record(os.getpid())
    held.register(running)
    assert watch.launches() == {ProcessKey(os.getpid(), running.pid_start): running.ticket_id}
    held.close()
    assert watch.launches() == {}
