"""Memory that was promised stays promised, and a job that was lost never starts.

The tests of the supervisor need POSIX; those of the memory run everywhere."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ballastd_coord import host, rules, runner, supervisor
from ballastd_coord.config import Config
from ballastd_coord.jobs import Jobs, Record
from ballastd_coord.platforms import Memory
from ballastd_coord.registry import Job, Registry

GIB = 2**30
POSIX = pytest.mark.skipif(sys.platform == "win32", reason="submitted jobs need POSIX")
STOP_THE_SUPERVISOR = """\
import os, signal, sys

if "_supervise" in sys.orig_argv:
    with open(os.environ["STOPPED_SUPERVISOR"] + ".new", "w") as file:
        file.write(str(os.getpid()))
    os.replace(file.name, os.environ["STOPPED_SUPERVISOR"])
    os.kill(os.getpid(), signal.SIGSTOP)
"""


def test_memory_promised_to_a_job_that_ballastd_holds_is_not_free() -> None:
    mine = Job(id="mine", name="mine", kind="batch", memory_bytes=4 * GIB)
    held = Job(
        id="held",
        name="held",
        kind="batch",
        state="running",
        memory_bytes=6 * GIB,
        held_by_ballastd=True,
    )
    reason = rules.memory_reason([mine, held], mine, 10 * GIB, 2 * GIB, lambda _: GIB)
    assert reason is not None
    assert "5.0 GiB promised to other jobs" in reason
    assert rules.memory_reason([mine, held], mine, 7 * GIB, 2 * GIB, lambda _: 9 * GIB) is None


def test_a_job_keeps_its_memory_while_ballastd_does_not_answer_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(enabled=True)
    registry = Registry(tmp_path / "state")
    monkeypatch.setattr(runner, "load", lambda: config)
    monkeypatch.setattr(host, "used_below", lambda _: 0)
    request = runner.Request(kind="batch", command=("fake",), memory_bytes=30 * GIB)
    first, second = (runner._Run(request, config, registry) for _ in range(2))
    for each in (first, second):
        each.platform = SimpleNamespace(memory=lambda: Memory(available=45 * GIB))
    pool = {"kind": "ram", "pool": "ram", "headroom_bytes": 45 * GIB, "floor_bytes": 0}
    monkeypatch.setattr(first, "ballast", SimpleNamespace(status=lambda: {"pools": [pool]}))
    monkeypatch.setattr(second, "ballast", SimpleNamespace(status=lambda: None))
    with registry.locked():
        a = registry.add(Job(id="", name="a", kind="batch", memory_bytes=30 * GIB))
        b = registry.add(Job(id="", name="b", kind="batch", memory_bytes=30 * GIB))
    try:
        assert first._reason(a) == (None, "ram")
        reason, _ = second._reason(b)
        assert reason is not None
        assert "30.0 GiB promised to other jobs" in reason
    finally:
        a.close()
        b.close()


def test_memory_promised_while_ballastd_did_not_answer_still_counts_when_it_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(enabled=True)
    registry = Registry(tmp_path / "state")
    monkeypatch.setattr(runner, "load", lambda: config)
    monkeypatch.setattr(host, "used_below", lambda _: 10 * GIB)
    pool = {"kind": "ram", "pool": "ram", "headroom_bytes": 45 * GIB, "floor_bytes": 0}

    def second(memory_bytes: int) -> str | None:
        request = runner.Request(kind="batch", command=("fake",), memory_bytes=memory_bytes)
        run = runner._Run(request, config, registry)
        run.platform = SimpleNamespace(memory=lambda: Memory(available=45 * GIB))
        monkeypatch.setattr(run, "ballast", SimpleNamespace(status=lambda: {"pools": [pool]}))
        with registry.locked():
            entry = registry.add(Job(id="", name="b", kind="batch", memory_bytes=memory_bytes))
        try:
            return run._reason(entry)[0]
        finally:
            entry.close()

    with registry.locked():
        alone = Job(id="", name="a", kind="batch", state="running", memory_bytes=30 * GIB)
        first = registry.add(alone)
    try:
        assert second(30 * GIB) is not None
        assert second(20 * GIB) is None
    finally:
        first.close()


def test_memory_that_cannot_be_read_starts_nothing_with_mem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(enabled=True)
    registry = Registry(tmp_path / "state")
    monkeypatch.setattr(runner, "load", lambda: config)

    def asked(memory_bytes: int, memory: Memory) -> str | None:
        request = runner.Request(kind="batch", command=("fake",), memory_bytes=memory_bytes)
        run = runner._Run(request, config, registry)
        run.platform = SimpleNamespace(memory=lambda: memory)
        monkeypatch.setattr(run, "ballast", SimpleNamespace(status=lambda: None))
        with registry.locked():
            entry = registry.add(Job(id="", name="a", kind="batch", memory_bytes=memory_bytes))
        try:
            return run._reason(entry)[0]
        finally:
            entry.close()

    assert "cannot be read" in str(asked(GIB, Memory()))
    assert asked(0, Memory()) is None
    assert asked(GIB, Memory(available=400 * GIB)) is None


def _abandoned(tmp_path: Path) -> tuple[Registry, Jobs, str, dict[str, Any]]:
    """A job as its submitter leaves it if it is killed before the supervisor has its lock."""
    registry = Registry(tmp_path / "state")
    store = Jobs(registry.directory)
    with registry.locked():
        record, lock = store.create(Record(id=""))
    os.close(lock)
    spec = {
        "command": ["true"],
        "options": [],
        "plan": {"wake": [], "command": []},
        "grace_s": 0.0,
        "end_leftovers": True,
        "output_bytes": 1024,
    }
    return registry, store, record.id, spec


def _nothing_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    def started(*_: object, **__: object) -> None:
        pytest.fail("something was started for a job that had ended")

    monkeypatch.setattr(supervisor, "_Watchdog", started)
    monkeypatch.setattr(subprocess, "Popen", started)
    monkeypatch.setattr(signal, "signal", lambda *_: None)


@POSIX
def test_a_supervisor_that_comes_after_its_job_was_lost_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, store, job, spec = _abandoned(tmp_path)
    late = supervisor._Supervisor(store, job, spec)
    with registry.locked():
        lost = store.settled(job)
    assert lost.state == "lost"
    _nothing_starts(monkeypatch)
    late.run()
    assert store.read(job) == lost
    assert not store.alive(job)


@POSIX
def test_a_supervisor_whose_job_has_expired_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, store, job, spec = _abandoned(tmp_path)
    late = supervisor._Supervisor(store, job, spec)
    with registry.locked():
        assert store.expire(store.all(), keep_s=0.0, keep=0) == []
    _nothing_starts(monkeypatch)
    late.run()
    assert not store.directory(job).exists()


def _until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def _there(pid: int) -> bool:
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


@POSIX
def test_a_key_starts_its_command_once_if_the_first_submitter_was_killed(tmp_path: Path) -> None:
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    ballast = bin_directory / "ballast"
    ballast.write_text("#!/bin/sh\nexit 3\n")
    ballast.chmod(0o755)
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(STOP_THE_SUPERVISOR)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_directory}{os.pathsep}{os.environ['PATH']}"}
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    bcoord = [sys.executable, "-m", "ballastd_coord"]

    def run(*arguments: str) -> str:
        done = subprocess.run(
            [*bcoord, *arguments], env=env, capture_output=True, text=True, timeout=60, check=False
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def states() -> dict[str, str]:
        return {each["id"]: each["state"] for each in json.loads(run("jobs", "--json"))}

    run("enable")
    ran, stopped = tmp_path / "ran", tmp_path / "stopped"
    asked = ("submit", "--key", "once", "--", "sh", "-c", f'echo started >> "{ran}"')
    paths = [str(hook), *filter(None, [env.get("PYTHONPATH")])]
    first = subprocess.Popen(
        [*bcoord, *asked],
        env=env | {"PYTHONPATH": os.pathsep.join(paths), "STOPPED_SUPERVISOR": str(stopped)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    late = 0
    try:
        _until(stopped.exists)
        late = int(stopped.read_text())
        time.sleep(0.5)
        first.kill()
        first.wait()
        ((lost, state),) = states().items()
        assert state == "lost"
        second = run(*asked)
        assert second != lost
        os.kill(late, signal.SIGCONT)
        _until(lambda: not _there(late))
        run("wait", second, "--timeout", "30")
        _until(lambda: not Jobs(tmp_path / ".local" / "state" / "bcoord").alive(lost))
        assert ran.read_text().splitlines() == ["started"]
        assert states() == {lost: "lost", second: "succeeded"}
    finally:
        first.kill()
        first.wait()
        if late and _there(late):
            os.kill(late, signal.SIGKILL)
