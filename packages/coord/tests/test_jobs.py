"""Submitted jobs, with real processes, a home directory of their own and stand-ins for others."""

from __future__ import annotations

import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from ballastd_coord import jobs, notify, supervisor
from ballastd_coord.config import ConfigError, parse
from ballastd_coord.jobs import Jobs, Output, Record

BCOORD = [sys.executable, "-m", "ballastd_coord"]
THREAD = "mcp:launch:0a1b%3A2c"
POOLS = json.dumps(
    {"pools": [{"pool": "u", "kind": "unified", "headroom_bytes": 99999999999, "floor_bytes": 0}]}
)


class Home:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        keep = ("PATH", "LANG", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
        self.env = {key: os.environ[key] for key in keep if key in os.environ}
        self.env |= {"HOME": str(root), "PATH": f"{self.bin}:{self.env['PATH']}"}
        self.script("ballast", "exit 3")
        self.store = Jobs(root / ".local" / "state" / "bcoord")

    def script(self, name: str, text: str) -> Path:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{text}\n")
        path.chmod(0o755)
        return path

    def run(self, *arguments: str, **more: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*BCOORD, *arguments],
            env=self.env | more,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def submit(self, *arguments: str, **more: str) -> str:
        done = self.run("submit", *arguments, **more)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def record(self, job: str) -> dict[str, Any]:
        found = json.loads(self.run("status", job, "--json").stdout)
        assert isinstance(found, dict)
        return found

    def finished(self, job: str) -> dict[str, Any]:
        self.run("wait", job, "--timeout", "30")
        self.unwatched(job)
        return self.record(job)

    def unwatched(self, job: str) -> None:
        until(lambda: not self.store.alive(job))


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    made = Home(tmp_path)
    assert made.run("enable").returncode == 0
    yield made
    for each in json.loads(made.run("jobs", "--json").stdout):
        made.run("cancel", each["id"], "--force")
        made.unwatched(each["id"])


def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def settle(store: Jobs, job: str) -> None:
    until(lambda: store.settled(job).finished)


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout
    return not state.strip() or state.startswith("Z")


def supervisors(home: Home, job: str) -> list[int]:
    """The supervisor and its watchdog, in this order."""
    text = subprocess.run(
        ["ps", "-A", "-ww", "-o", "pid=", "-o", "ppid=", "-o", "command="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rows = [line.split(None, 2) for line in text.splitlines()]
    mine = {int(row[0]): int(row[1]) for row in rows if "_supervise" in row[2] and job in row[2]}
    mine = {pid: above for pid, above in mine.items() if not _is_scope(pid)}
    return sorted(mine, key=lambda pid: mine[pid] in mine)


def _is_scope(pid: int) -> bool:
    name = subprocess.run(
        ["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout
    return "systemd-run" in name


def writes_pid(path: Path, then: str = "sleep 60") -> tuple[str, ...]:
    return ("--", "sh", "-c", f'echo $$ > "{path}.new"; mv "{path}.new" "{path}"; {then}')


def test_submit_returns_at_once_and_the_result_is_kept(home: Home) -> None:
    began = time.monotonic()
    job = home.submit(
        "--label", "slow", "--", "sh", "-c", "sleep 3; echo out; echo err >&2; exit 7"
    )
    assert time.monotonic() - began < 3
    assert home.record(job)["state"] in {"queued", "running"}
    late = home.run("wait", job, "--timeout", "0.3")
    assert late.returncode == 124
    assert "goes on" in late.stderr
    assert home.run("wait", job).returncode == 7
    found = home.finished(job)
    assert (found["state"], found["exit_code"], found["name"]) == ("failed", 7, "slow")
    assert found["submitted_at"] <= found["started_at"] <= found["finished_at"]
    assert home.run("output", job).stdout == "out\nerr\n"
    assert home.run("output", job, "--bytes", "4").stdout == "err\n"


def test_the_id_cannot_be_guessed_and_no_argument_or_hook_is_written_down(home: Home) -> None:
    private = "hunter2hunter2"
    job = home.submit(
        "--key",
        f"key-{private}",
        "--notify",
        f"true {private}",
        "--",
        "true",
        f"--password={private}",
    )
    home.finished(job)
    assert len(job) == 32
    for path in home.store.root.rglob("*"):
        assert path.stat().st_mode & 0o077 == 0 or path.name == "command.pid"
        if path.is_file():
            assert private not in path.read_text()
    assert home.store.root.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("name", ["../jobs", "x" * 32, "", "0" * 32])
def test_an_id_that_is_none(home: Home, name: str) -> None:
    done = home.run("status", name, "--json") if name else home.run("wait", name)
    assert done.returncode == 2
    assert "job" in done.stderr


def test_a_job_outlives_the_group_that_submitted_it(home: Home, tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    shell = subprocess.Popen(
        ["sh", "-c", '"$@"; sleep 60', "sh", *BCOORD, "submit", *writes_pid(pid, "sleep 2")],
        env=home.env,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert shell.stdout is not None
    job = shell.stdout.readline().strip()
    os.killpg(shell.pid, signal.SIGKILL)
    shell.wait()
    assert shell.stdout.read() == ""
    shell.stdout.close()
    assert home.finished(job)["state"] == "succeeded"


def test_cancel_ends_all_that_the_command_started(home: Home, tmp_path: Path) -> None:
    pid, child = tmp_path / "pid", tmp_path / "child"
    job = home.submit(*writes_pid(pid, f'sleep 61 & echo $! > "{child}"; wait'))
    until(lambda: child.exists() and child.read_text().strip() != "")
    assert home.run("cancel", job).returncode == 0
    assert home.finished(job)["state"] == "cancelled"
    until(lambda: gone(int(pid.read_text())) and gone(int(child.read_text())))


def test_cancel_forces_a_command_that_ignores_the_request(home: Home, tmp_path: Path) -> None:
    home.run("config", "set", "jobs.grace_s", "0.5")
    pid = tmp_path / "pid"
    job = home.submit(*writes_pid(pid, "trap '' TERM; while :; do sleep 0.1; done"))
    until(pid.exists)
    time.sleep(0.3)
    home.run("cancel", job)
    found = home.finished(job)
    assert (found["state"], found["exit_code"]) == ("cancelled", 137)
    assert gone(int(pid.read_text()))


def test_a_job_that_waits_can_be_cancelled_and_says_why_it_waits(home: Home) -> None:
    job = home.submit("--mem", "900T", "--", "echo", "ran")
    until(lambda: "it needs" in home.record(job)["why"])
    assert home.record(job)["state"] == "queued"
    home.run("cancel", job)
    found = home.finished(job)
    assert (found["state"], found["started_at"]) == ("cancelled", None)
    assert "ran" not in home.run("output", job).stdout


def test_a_job_that_gave_up_never_began(home: Home) -> None:
    job = home.submit("--mem", "900T", "--max-wait", "0.5", "--", "echo", "ran")
    found = home.finished(job)
    assert (found["state"], found["exit_code"], found["started_at"]) == ("gave_up", 75, None)
    began = home.submit("--", "sh", "-c", "exit 75")
    assert home.finished(began)["state"] == "failed"


def test_a_cancel_that_races_the_end_never_changes_what_happened(home: Home) -> None:
    for delay in (0.0, 0.05, 0.1, 0.2):
        job = home.submit("--", "sh", "-c", "sleep 0.1; echo whole")
        time.sleep(delay)
        home.run("cancel", job)
        found = home.finished(job)
        assert found["state"] in {"cancelled", "succeeded"}
        if found["state"] == "succeeded":
            assert (found["exit_code"], home.run("output", job).stdout) == (0, "whole\n")
    done = home.run("cancel", job)
    assert done.returncode == 0
    assert home.record(job)["state"] == found["state"]


def test_a_cancel_after_the_command_ended_does_not_undo_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, _: sent.append(pid))
    monkeypatch.setattr(jobs, "command_pid", lambda _: 7)
    monkeypatch.setattr(jobs, "began", lambda _: "now")
    around = {5: (1, 5), 6: (5, 5)}
    for processes in ({}, around, around | {7: (1, 7)}):
        monkeypatch.setattr(jobs, "_processes", lambda found=processes: found)
        late = supervisor._Ending(tmp_path, 5, 30)
        late.step()
        assert (late.begun, late.reached, sent) == (True, False, [])
    monkeypatch.setattr(jobs, "_processes", lambda: around | {7: (6, 5)})
    early = supervisor._Ending(tmp_path, 5, 30)
    early.step()
    assert (early.reached, sent) == (True, [7])


def test_a_command_that_ends_while_it_is_looked_for_is_not_cancelled(
    home: Home, tmp_path: Path
) -> None:
    ready, go, released = tmp_path / "ready", tmp_path / "go", tmp_path / "released"
    home.script(
        "ballast",
        f"""if [ "$1" = status ]; then echo '{POOLS}'; exit 0; fi\n"""
        'while [ "$1" != -- ]; do shift; done; shift; "$@"; code=$?\n'
        f': > "{tmp_path}/ended"; sleep 1.5; : > "{released}"; exit $code',
    )
    home.script(
        "ps",
        f'if [ "$1" = -A ] && [ -f "{home.store.root}"/*/cancel ] && [ ! -f "{go}" ]; then\n'
        f': > "{go}"\n'
        f'while [ ! -f "{tmp_path}/ended" ]; do sleep 0.02; done; fi\nexec /bin/ps "$@"',
    )
    home.run("config", "set", "jobs.grace_s", "0.2")
    script = f': > "{ready}"; while [ ! -f "{go}" ]; do sleep 0.02; done'
    job = home.submit("--mem", "1G", "--", "sh", "-c", script)
    until(ready.exists)
    home.run("cancel", job)
    found = home.finished(job)
    assert (found["state"], found["exit_code"], released.exists()) == ("succeeded", 0, True)


def test_a_cancel_leaves_time_to_give_the_memory_back(home: Home, tmp_path: Path) -> None:
    home.script(
        "ballast",
        f"""if [ "$1" = status ]; then echo '{POOLS}'; exit 0; fi\n"""
        'while [ "$1" != -- ]; do shift; done; shift; "$@"; code=$?\n'
        f': > "{tmp_path}/ended"; sleep 1.5; : > "{tmp_path}/released"; exit $code',
    )
    home.run("config", "set", "jobs.grace_s", "0.2")
    job = home.submit("--mem", "1G", "--", "true")
    until((tmp_path / "ended").exists)
    home.run("cancel", job)
    found = home.finished(job)
    assert (found["state"], found["exit_code"]) == ("succeeded", 0)
    assert (tmp_path / "released").exists()


def test_a_cancelled_job_never_looks_like_a_success(home: Home, tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    script = f'trap "exit 0" TERM; : > "{ready}"; while :; do sleep 0.1; done'
    job = home.submit("--", "sh", "-c", script)
    until(ready.exists)
    home.run("cancel", job)
    assert home.finished(job)["state"] == "cancelled"
    assert home.run("wait", job).returncode == 1


def test_a_job_goes_on_if_its_submitter_is_killed(home: Home) -> None:
    for delay in (0.1, 0.15, 0.2, 0.25):
        caller = subprocess.Popen([*BCOORD, "submit", "--", "true"], env=home.env)
        time.sleep(delay)
        caller.kill()
        caller.wait()
    found = json.loads(home.run("jobs", "--json").stdout)
    for each in found:
        if each["state"] != "lost" or home.store.read(each["id"]).runner:
            assert home.finished(each["id"])["state"] == "succeeded"


def test_the_same_key_starts_one_job(home: Home, tmp_path: Path) -> None:
    count = tmp_path / "count"
    command = ("--key", "build-1", "--", "sh", "-c", f'echo x >> "{count}"; sleep 0.5')
    with ThreadPoolExecutor(6) as pool:
        found = set(pool.map(lambda _: home.submit(*command), range(6)))
    assert len(found) == 1
    job = found.pop()
    home.finished(job)
    again = home.run("submit", "--json", *command)
    assert (json.loads(again.stdout)["id"], json.loads(again.stdout)["existing"]) == (job, True)
    assert count.read_text() == "x\n"
    other = home.run("submit", "--key", "build-1", "--", "true")
    assert (other.returncode, other.stdout) == (2, "")
    assert "another command" in other.stderr
    elsewhere = subprocess.run(
        [*BCOORD, "submit", *command], env=home.env, cwd=tmp_path, capture_output=True, check=False
    )
    assert (elsewhere.returncode, elsewhere.stdout) == (2, b"")


def test_a_killed_supervisor_ends_its_job_and_still_tells(home: Home, tmp_path: Path) -> None:
    pid, told = tmp_path / "pid", tmp_path / "told"
    hook = home.script("hook", f'echo "$BCOORD_JOB_STATE" > "{told}"')
    job = home.submit("--notify", str(hook), *writes_pid(pid))
    until(pid.exists)
    os.kill(supervisors(home, job)[0], signal.SIGKILL)
    until(lambda: not home.store.alive(job))
    found = home.record(job)
    assert found["state"] == "lost"
    assert "supervisor" in found["reason"]
    assert told.read_text() == "lost\n"
    assert found["notifications"][0]["delivered"]
    until(lambda: gone(int(pid.read_text())))
    assert home.run("wait", job).returncode == 1


def test_what_a_command_leaves_running_ends_with_the_job(home: Home, tmp_path: Path) -> None:
    pid = tmp_path / "left"
    script = f'(trap "" TERM; exec sleep 60) & echo $! > "{pid}"'
    home.run("config", "set", "jobs.grace_s", "0.5")
    assert home.finished(home.submit("--", "sh", "-c", script))["state"] == "succeeded"
    assert gone(int(pid.read_text()))
    home.run("config", "set", "jobs.end_leftovers", "false")
    pid.unlink()
    script = f'sleep 60 >/dev/null 2>&1 & echo $! > "{pid}"'
    assert home.finished(home.submit("--", "sh", "-c", script))["state"] == "succeeded"
    left = int(pid.read_text())
    assert not gone(left)
    os.kill(left, signal.SIGKILL)


@pytest.mark.parametrize(("moment", "grace_s"), [("signal", 0.3), ("list", 0.3), ("signal", 0.0)])
def test_a_leftover_that_starts_another_one_as_it_ends_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str, grace_s: float
) -> None:
    child = tmp_path / "child"
    script = f'trap "" TERM; read go; sleep 60 & echo $! > "{child}"'
    runner = subprocess.Popen(
        [
            *(sys.executable, "-c"),
            "import subprocess, sys; subprocess.run(['sh', '-c', sys.argv[1]])",
            script,
        ],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    until(lambda: len(jobs.members(runner.pid)) > 1)
    os.kill(runner.pid, signal.SIGKILL)
    runner.wait()
    (leftover,) = jobs.members(runner.pid)
    real, listed, asked = jobs._signal, jobs._ps, []

    def go() -> None:
        if not child.exists():
            assert runner.stdin
            runner.stdin.write(b"go\n")
            runner.stdin.close()
            until(lambda: gone(leftover))

    def send(chosen: set[int], number: signal.Signals) -> set[int]:
        if moment == "signal":
            go()
        asked.append(number)
        return real(chosen, number)

    def look(*arguments: str) -> str:
        text = listed(*arguments)
        if moment == "list" and asked:
            go()
        return text

    monkeypatch.setattr(jobs, "_signal", send)
    monkeypatch.setattr(jobs, "_ps", look)
    if grace_s:
        supervisor._clear(runner.pid, grace_s)
    else:
        supervisor._Ending(tmp_path, runner.pid, 1).rest()
    assert gone(int(child.read_text()))


def test_a_lost_job_whose_command_had_begun_counts_as_started(tmp_path: Path) -> None:
    store = Jobs(tmp_path)
    for began in (False, True):
        record, lock = store.create(Record(id=""))
        os.close(lock)
        if began:
            (store.directory(record.id) / "command.pid").write_text("999999999")
        found = store.settled(record.id)
        assert (found.state, found.started_at is not None) == ("lost", began)


def test_a_command_never_begins_if_its_supervisor_dies_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Jobs(tmp_path)
    ran = tmp_path / "ran"
    record, lock = store.create(Record(id=""))
    os.close(lock)
    spec = {
        "command": ["sh", "-c", f': > "{ran}"'],
        "options": [],
        "plan": asdict(notify.Plan()),
        "grace_s": 0.5,
        "end_leftovers": True,
        "output_bytes": 1000,
    }
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(supervisor._Watchdog, "say", lambda *_: os._exit(88))
    if (child := os.fork()) == 0:
        try:
            supervisor._Supervisor(store, record.id, spec).run()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 88
    until(lambda: store.read(record.id).finished and not store.alive(record.id))
    time.sleep(1)
    assert not ran.exists()
    assert store.read(record.id).started_at is None


def test_what_ends_a_job_works_without_a_path_and_in_other_groups(
    home: Home, tmp_path: Path
) -> None:
    pid = tmp_path / "left"
    code = (
        "import subprocess, sys; p = subprocess.Popen(['/bin/sleep', '60'], process_group=0);"
        f"open({str(pid)!r}, 'w').write(str(p.pid))"
    )
    job = home.submit("--", sys.executable, "-c", code, PATH="/nonexistent")
    assert home.finished(job)["state"] == "succeeded"
    assert gone(int(pid.read_text()))


def test_an_inherited_variable_names_no_file_to_write(home: Home, tmp_path: Path) -> None:
    kept = tmp_path / "kept"
    kept.write_text("original")
    assert home.run("run", "--", "true", BCOORD_COMMAND_PID=str(kept)).returncode == 0
    assert kept.read_text() == "original"


def test_a_process_that_nobody_reaped_has_ended() -> None:
    child = subprocess.Popen(["sleep", "60"])
    assert jobs.began(child.pid)
    child.kill()
    until(lambda: jobs.began(child.pid) == "")
    assert child.returncode is None
    child.wait()


def test_a_killed_watchdog_changes_nothing(home: Home) -> None:
    job = home.submit("--", "sleep", "1")
    os.kill(supervisors(home, job)[1], signal.SIGKILL)
    assert home.finished(job)["state"] == "succeeded"


def test_if_both_are_killed_the_next_command_cleans_up(home: Home, tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    job = home.submit("--key", "k", *writes_pid(pid))
    until(pid.exists)
    until(lambda: home.record(job)["state"] == "running")
    first, second = supervisors(home, job)
    os.kill(second, signal.SIGSTOP)
    os.kill(first, signal.SIGKILL)
    os.kill(second, signal.SIGKILL)
    until(lambda: not home.store.alive(job))
    found = home.finished(job)
    assert (found["state"], found["notifications"]) == ("lost", [])
    assert gone(int(pid.read_text()))
    assert home.submit("--key", "k", *writes_pid(pid)) == job


def test_a_job_that_nobody_watches_is_not_lost_before_it_has_ended(tmp_path: Path) -> None:
    store = Jobs(tmp_path, 0.3)
    ready = tmp_path / "ready"
    child = subprocess.Popen(
        ["sh", "-c", f'trap "" TERM; : > "{ready}"; while :; do sleep 0.1; done'],
        start_new_session=True,
    )
    until(ready.exists)
    record, lock = store.create(Record(id=""))
    os.close(lock)
    store.write(replace(record, runner=child.pid, runner_began=jobs.began(child.pid)))
    first = store.settled(record.id)
    assert not first.finished
    assert "being ended" in first.reason
    assert child.poll() is None
    until(lambda: store.settled(record.id).finished)
    assert child.wait(5) == -signal.SIGKILL
    assert store.settled(record.id).state == "lost"


@pytest.mark.parametrize("state", ["running", "succeeded"])
def test_the_watchdog_never_ends_a_later_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    store = Jobs(tmp_path)
    record, lock = store.create(Record(id=""))
    os.close(lock)
    store.write(replace(record, state=state))
    other = subprocess.Popen(["sleep", "60"], start_new_session=True)
    seen = iter(["a later process"] * 50)
    monkeypatch.setattr(jobs, "began", lambda _: next(seen))
    spec = {"grace_s": 0.1, "end_leftovers": True}
    watchdog = supervisor._Watchdog(store, record.id, notify.Notifier(notify.Plan()), spec)
    watchdog.say(f"{other.pid} the job")
    os.close(watchdog._writer)
    os.waitpid(watchdog.pid, 0)
    assert other.poll() is None
    assert store.read(record.id).state == ("lost" if state == "running" else state)
    other.kill()
    other.wait()


def test_what_is_left_without_its_runner_is_ended_only_if_it_is_of_the_job(tmp_path: Path) -> None:
    store = Jobs(tmp_path, 0.2)
    for ours in (True, False):
        record, lock = store.create(Record(id=""))
        os.close(lock)
        env = {**os.environ, "BCOORD_ASYNC_JOB": record.id if ours else "another"}
        runner = subprocess.Popen(
            ["sh", "-c", '(trap "" TERM; exec sleep 60) & echo $!; read x'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        assert runner.stdin
        assert runner.stdout
        left = int(runner.stdout.readline())
        store.write(replace(record, runner=runner.pid, runner_began=jobs.began(runner.pid)))
        runner.stdin.close()
        runner.wait()
        assert store.settled(record.id).finished is not ours
        settle(store, record.id)
        assert gone(left) is ours
        if not ours:
            os.kill(left, signal.SIGKILL)
        runner.stdout.close()


def test_a_name_is_looked_up_once_and_a_late_request_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, asked = socket.getaddrinfo, []

    def slow(*given: Any, **more: Any) -> Any:
        asked.append(given)
        time.sleep(0.3)
        return real("127.0.0.1", *given[1:], **more)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(5)
        plan = notify.Plan(
            webhook=f"http://localhost:{server.getsockname()[1]}/", attempts=1, timeout_s=0.1
        )
        (told,) = notify.Notifier(plan).tell(Record(id="x"))
        assert not told["delivered"]
        connection, _ = server.accept()
        with connection:
            assert connection.recv(100) == b""
    assert len(asked) == 1


def test_a_slow_name_lookup_counts_towards_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*_: object, **__: object) -> list[object]:
        time.sleep(1.5)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    plan = notify.Plan(webhook="http://localhost:9/", attempts=1, timeout_s=0.1)
    began = time.monotonic()
    (told,) = notify.Notifier(plan).tell(Record(id="x"))
    assert time.monotonic() - began < 1
    assert "took longer" in str(told["problem"])


def test_a_webhook_on_localhost_may_listen_on_ipv6_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        server = socket.create_server(("::1", 0), family=socket.AF_INET6)
    except OSError:
        pytest.skip("no IPv6 here")
    real = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *rest, **more: real("::1" if host == "localhost" else host, *rest, **more),
    )

    def answer() -> None:
        connection, _ = server.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")

    with server:
        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        plan = notify.Plan(webhook=f"http://localhost:{server.getsockname()[1]}/", attempts=1)
        (told,) = notify.Notifier(plan).tell(Record(id="x"))
        assert told["delivered"], told


def test_the_memory_is_given_back_when_a_job_is_cancelled(home: Home, tmp_path: Path) -> None:
    log, pid = tmp_path / "log", tmp_path / "pid"
    home.script(
        "ballast",
        f"""if [ "$1" = status ]; then echo '{POOLS}'; exit 0; fi
held="thread=$BALLAST_OWNER_THREAD job=$BCOORD_ASYNC_JOB"
echo "held $held program=$BALLAST_OWNER_COMMAND" >> "{log}"
while [ "$1" != -- ]; do shift; done; shift
trap 'kill -TERM $child' TERM
"$@" & child=$!
wait $child; code=$?
echo released >> "{log}"; exit $code""",
    )
    job = home.submit("--mem", "1G", "--thread", THREAD, *writes_pid(pid))
    until(pid.exists)
    home.run("cancel", job, "--force")
    assert home.finished(job)["state"] == "cancelled"
    assert log.read_text() == f"held thread={THREAD} job={job} program=sh\nreleased\n"


def test_a_job_belongs_to_the_thread_that_submitted_it(home: Home) -> None:
    mine = home.submit("--", "sleep", "30", T3CODE_THREAD_ID=THREAD)
    named = home.submit(
        "--thread", "other", "--run-id", "r1", "--", "true", T3CODE_THREAD_ID=THREAD
    )
    wrong = home.submit("--", "true", T3CODE_THREAD_ID="not an identifier")
    assert home.record(mine)["thread"] == THREAD
    assert (home.record(named)["thread"], home.record(named)["run_id"]) == ("other", "r1")
    assert home.record(wrong)["thread"] == ""
    listed = json.loads(home.run("jobs", "--mine", "--json", T3CODE_THREAD_ID=THREAD).stdout)
    assert [each["id"] for each in listed] == [mine]
    until(lambda: THREAD in home.run("status").stdout)
    refused = home.run("cancel", mine, T3CODE_THREAD_ID="other")
    assert refused.returncode == 2
    assert "--force" in refused.stderr
    assert home.run("cancel", mine, T3CODE_THREAD_ID=THREAD).returncode == 0


def test_waking_a_thread_uses_the_command_of_the_settings(home: Home, tmp_path: Path) -> None:
    said = tmp_path / "said"
    home.script("t3", f'for each in "$@"; do echo "$each"; done > "{said}"')
    job = home.submit("--wake", "--label", "tests", "--", "false", T3CODE_THREAD_ID=THREAD)
    found = home.finished(job)
    assert found["notifications"][0] | {"at": 0} == {
        "way": "wake",
        "delivered": True,
        "attempts": 1,
        "problem": "",
        "at": 0,
    }
    lines = said.read_text().splitlines()
    assert lines[:3] == ["thread", "send", THREAD]
    assert f"bcoord job {job} (tests) ended: failed, exit code 1" in lines[3]
    without = home.run("submit", "--wake", "--", "true")
    assert (without.returncode, without.stdout) == (2, "")


def test_a_failed_notification_is_tried_again_and_does_not_change_the_job(home: Home) -> None:
    home.run("config", "set", "jobs.notify_pause_s", "0")
    job = home.submit("--notify", "false", "--", "true")
    found = home.finished(job)
    assert found["state"] == "succeeded"
    told = found["notifications"][0]
    assert (told["delivered"], told["attempts"]) == (False, 3)
    assert told["problem"] == "ended with exit code 1"
    assert "FAILED" in home.run("status", job).stdout


class _Hook(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, dict[str, Any]]]

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, body))
        self.send_response(302 if self.path == "/moved" else 204)
        self.send_header("Location", "/elsewhere")
        self.end_headers()

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture
def hook() -> Iterator[tuple[str, list[tuple[str, dict[str, Any]]]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    handler = type("Hook", (_Hook,), {"seen": seen})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    thread.join()
    server.server_close()


def test_a_webhook_gets_the_record_and_a_redirect_is_not_followed(
    home: Home, hook: tuple[str, list[tuple[str, dict[str, Any]]]]
) -> None:
    address, seen = hook
    job = home.submit("--webhook", f"{address}/done?token=t", "--", "true")
    assert home.finished(job)["notifications"][0]["delivered"]
    assert [(path, body["id"], body["state"]) for path, body in seen] == [
        ("/done?token=t", job, "succeeded")
    ]
    home.run("config", "set", "jobs.notify_attempts", "1")
    moved = home.finished(home.submit("--webhook", f"{address}/moved", "--", "true"))
    assert "redirect" in moved["notifications"][0]["problem"]
    assert [path for path, _ in seen] == ["/done?token=t", "/moved"]


def test_a_webhook_that_answers_drop_by_drop_is_given_up() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:

        def drip() -> None:
            connection, _ = server.accept()
            with connection, suppress(OSError):
                for _ in range(100):
                    connection.sendall(b"H")
                    time.sleep(0.05)

        thread = threading.Thread(target=drip)
        thread.start()
        address = f"http://127.0.0.1:{server.getsockname()[1]}/"
        plan = notify.Plan(webhook=address, attempts=1, timeout_s=0.3)
        began = time.monotonic()
        (told,) = notify.Notifier(plan).tell(Record(id="x"))
        assert time.monotonic() - began < 2
        assert not told["delivered"]
        thread.join()


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/x",
        "https://example.org/x",
        "http://127.0.0.1.example.org/",
        "http://user" + ":pass@127.0.0.1/",
        "file:///etc/passwd",
        "http://127.0.0.1:99999/",
        "http://127.0.0.1/a b",
        "http://127.0.0.1/\r\nX: y",
        "http://127.0.0.1/#x",
        "http:///x",
    ],
)
def test_a_webhook_that_leaves_this_computer_or_is_no_url_is_refused(url: str) -> None:
    with pytest.raises(ConfigError):
        notify.check_webhook(url, remote=False)


def test_a_webhook_on_another_computer_needs_the_setting_and_tls() -> None:
    notify.check_webhook("https://example.org/x", remote=True)
    with pytest.raises(ConfigError, match="https"):
        notify.check_webhook("http://example.org/x", remote=True)
    for url in ("http://localhost:1/x", "http://[::1]:1/", "http://127.0.0.9/"):
        notify.check_webhook(url, remote=False)


def test_only_the_last_output_is_kept(tmp_path: Path) -> None:
    store = Jobs(tmp_path)
    record, lock = store.create(Record(id=""))
    os.close(lock)
    kept = Output(store.directory(record.id), 100)
    for number in range(100):
        kept.add(f"{number:09}\n".encode())
    kept.close()
    tail = store.tail(record.id, 1000)
    assert 50 <= len(tail) <= 100
    assert tail.endswith(b"000000099\n")
    assert (kept.total, kept.dropped) == (1000, 1000 - len(tail))
    assert store.tail(record.id, 60) == tail[-60:]


def test_old_records_expire_and_active_ones_never(tmp_path: Path) -> None:
    store = Jobs(tmp_path)
    made = []
    for age in (10, 20, 5000):
        record, lock = store.create(Record(id=""))
        os.close(lock)
        ended = time.time() - age
        store.write(replace(record, state="succeeded", submitted_at=ended, finished_at=ended))
        made.append(record.id)
    active, lock = store.create(Record(id=""))
    left = store.expire(store.all(), keep_s=1000, keep=1)
    assert {each.id for each in left} == {active.id, made[0]}
    assert {path.name for path in store.root.iterdir()} == {active.id, made[0]}
    os.close(lock)


def test_too_many_active_jobs_are_refused(home: Home) -> None:
    home.run("config", "set", "jobs.active", "1")
    home.submit("--", "sleep", "30")
    refused = home.run("submit", "--", "true")
    assert (refused.returncode, refused.stdout) == (2, "")
    assert "jobs.active" in refused.stderr


def test_who_is_ended_and_who_is_left_to_clean_up() -> None:
    processes = {
        10: (1, 10),
        11: (10, 10),
        12: (11, 10),
        13: (12, 10),
        14: (12, 14),
        15: (1, 10),
        99: (1, 99),
    }
    assert jobs.targets(processes, 10, 12) == {12, 13, 14, 15}
    assert jobs.targets(processes, 10, 0) == {10}
    assert jobs.targets(processes, 10, 99) == set()
    assert jobs.targets(processes, 10, 10) == {10, 11, 12, 13, 14, 15}
    assert jobs.targets({}, 10, 12) == set()


@pytest.mark.parametrize(
    "line",
    [
        "keep_s = 1",
        "active = 0",
        "active = 1.5",
        "active = true",
        'thread_env = "BALLAST_TOKEN"',
        'output = "many"',
        'shown = "0"',
        "wake = 1",
        'thread_env = "A B"',
        "webhook = 1",
        "unknown = 1",
    ],
)
def test_wrong_job_settings_are_refused(line: str) -> None:
    with pytest.raises(ConfigError, match="jobs"):
        parse(f"[jobs]\n{line}\n")


def test_a_configuration_without_the_new_settings_still_works() -> None:
    assert parse("[wait]\nlongest_s = 5\n").jobs.active == 32
    found = parse('[jobs]\nthread_env = "MY_ID, T3CODE_THREAD_ID"\noutput = "1M"\n').jobs
    assert (found.thread_env, found.output_bytes) == (("MY_ID", "T3CODE_THREAD_ID"), 2**20)


def flaky_ps(directory: Path, only: str = "") -> Path:
    """A ``ps`` in ``directory`` that fails while the file that is returned is there, with
    ``only`` for calls with that argument."""
    flag = directory / "ps-fails"
    matches = f'case " $* " in *" {only} "*) ;; *) false ;; esac && ' if only else ""
    path = directory / "ps"
    path.write_text(
        f'#!/bin/sh\nif {matches}[ -e "{flag}" ]; then echo broken >&2; exit 2; fi\n'
        'exec /bin/ps "$@"\n'
    )
    path.chmod(0o755)
    return flag


def test_a_cancel_while_ps_fails_ends_the_command_or_says_why_not(
    home: Home, tmp_path: Path
) -> None:
    flag, pid = flaky_ps(home.bin), tmp_path / "pid"
    job = home.submit(*writes_pid(pid))
    until(pid.exists)
    until(lambda: home.record(job)["state"] == "running")
    flag.touch()
    try:
        assert home.run("cancel", job).returncode == 0
        until(lambda: home.record(job)["reason"] == "ps_unavailable")
        assert home.record(job)["state"] == "running"
        assert not gone(int(pid.read_text()))
        refused = home.run("submit", "--", "true")
        assert (refused.returncode, "Traceback" in refused.stderr) == (2, False)
    finally:
        flag.unlink()
    found = home.finished(job)
    assert (found["state"], found["reason"]) == ("cancelled", "")
    assert gone(int(pid.read_text()))


def test_leftovers_and_the_exit_code_wait_until_ps_answers(home: Home, tmp_path: Path) -> None:
    flag, pid, go = flaky_ps(home.bin), tmp_path / "left", tmp_path / "go"
    home.run("config", "set", "jobs.grace_s", "0.5")
    script = (
        f'(trap "" TERM; exec sleep 60) & echo $! > "{pid}.new"; mv "{pid}.new" "{pid}"; '
        f'while [ ! -e "{go}" ]; do sleep 0.02; done; exit 7'
    )
    job = home.submit("--", "sh", "-c", script)
    until(pid.exists)
    flag.touch()
    try:
        go.touch()
        until(lambda: (found := home.record(job))["reason"] != "" or found["finished_at"])
        time.sleep(1)
        found = home.record(job)
        assert (found["finished_at"], found["reason"]) == (None, "ps_unavailable")
        assert home.store.alive(job)
        assert not gone(int(pid.read_text()))
    finally:
        flag.unlink()
    found = home.finished(job)
    assert (found["state"], found["exit_code"], found["reason"]) == ("failed", 7, "")
    assert gone(int(pid.read_text()))


def test_a_watchdog_with_a_failing_ps_does_not_call_the_job_lost(
    home: Home, tmp_path: Path
) -> None:
    flag, pid = flaky_ps(home.bin), tmp_path / "pid"
    job = home.submit(*writes_pid(pid))
    until(pid.exists)
    first = supervisors(home, job)[0]
    flag.touch()
    try:
        os.kill(first, signal.SIGKILL)
        until(lambda: (found := home.record(job))["reason"] != "" or found["finished_at"])
        time.sleep(0.5)
        found = home.record(job)
        assert (found["finished_at"], found["reason"]) == (None, "ps_unavailable")
        assert not gone(int(pid.read_text()))
    finally:
        flag.unlink()
    until(lambda: not home.store.alive(job))
    assert home.record(job)["state"] == "lost"
    until(lambda: gone(int(pid.read_text())))


@contextmanager
def orphan(store: Jobs) -> Iterator[tuple[str, int]]:
    """A job whose supervisor and runner are gone, and one process that they left behind."""
    record, lock = store.create(Record(id=""))
    os.close(lock)
    runner = subprocess.Popen(
        ["sh", "-c", '(trap "" TERM; exec sleep 60) >/dev/null & echo $!; read x'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "BCOORD_ASYNC_JOB": record.id},
        start_new_session=True,
    )
    assert runner.stdin
    assert runner.stdout
    left = int(runner.stdout.readline())
    store.write(replace(record, runner=runner.pid, runner_began=jobs.began(runner.pid)))
    runner.stdin.close()
    runner.wait()
    runner.stdout.close()
    try:
        yield record.id, left
    finally:
        with suppress(ProcessLookupError):
            os.kill(left, signal.SIGKILL)


def test_an_orphan_is_not_lost_while_ps_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Jobs(tmp_path, 0.2)
    flag = flaky_ps(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with orphan(store) as (job, left):
        flag.touch()
        found = store.settled(job)
        assert (found.finished, found.reason) == (False, "ps_unavailable")
        flag.unlink()
        assert not gone(left)
        settle(store, job)
        assert store.read(job).state == "lost"
        until(lambda: gone(left))


def test_an_orphan_is_not_lost_while_an_environment_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Jobs(tmp_path, 0.2)
    flag = flaky_ps(tmp_path, only="-E")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with orphan(store) as (job, left):
        real, denied = Path.read_bytes, [True]

        def content(self: Path) -> bytes:
            if denied and str(self) == f"/proc/{left}/environ":
                raise PermissionError(self)
            return real(self)

        monkeypatch.setattr(Path, "read_bytes", content)
        flag.touch()
        for _ in range(3):
            found = store.settled(job)
            assert (found.finished, found.reason) == (False, "environment_unreadable")
            time.sleep(0.3)
        assert not gone(left)
        denied.clear()
        flag.unlink()
        settle(store, job)
        assert store.read(job).state == "lost"
        until(lambda: gone(left))
