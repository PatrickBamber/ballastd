#!/usr/bin/env python3
"""Show the memory guard at work on this machine, without risk to anything that runs on it.

It starts a daemon of its own with a temporary state directory, a free loopback port and
random tokens, and runs tiny generated test projects under ``ballast guard``. That daemon may
pause only what it was asked to run: undeclared processes and declared workloads are set to
``observe``. No memory pressure is made. To show a pause, the thresholds are moved until the
present state of the host counts as short of memory, and are moved back afterwards.

It needs ``pytest`` and ``pytest-xdist`` for the Python that runs the tests (``--python``),
and on Windows a Python that is not from the Microsoft Store for the daemon. The tests
allocate 30 MiB in each of at most four workers.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ballastd import hostos
from ballastd.client import BallastClient, DaemonUnreachable

LIMIT_S = 90.0
CLEANUP_S = 5.0
INSTALL = "python -m pip install pytest pytest-xdist"

TESTS = """\
import os
import time
from pathlib import Path

import pytest


@pytest.mark.parametrize("number", range(2))
def test_work(number):
    held = bytearray(b"x") * (30 * 2**20)
    ticks = Path(os.environ["DEMO_TICKS"]) / os.environ.get("PYTEST_XDIST_WORKER", "main")
    stop = Path(os.environ["DEMO_STOP"])
    end = time.monotonic() + 60
    while not stop.exists() and time.monotonic() < end:
        with ticks.open("a") as file:
            file.write(".")
        time.sleep(0.1)
    assert held
"""

CONFIG = """\
state_dir = "state"

[api]
host = "127.0.0.1"
port = {port}

[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = 8589934592
floor_bytes = 0

[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"

[guard]
unmanaged_action = "observe"
declared_action = "observe"
guarded_action = "pause"
max_guarded = 1
max_workers = 2
max_workers_total = 4
worker_bytes = 33554432
min_tree_bytes = 0
interval_s = 0.5
action_gap_s = 1.0
clear_s = 1.0
warning_available_percent = 1.0
critical_available_percent = 0.0
warning_swap_percent = 1000.0
critical_swap_percent = 1000.0
warning_compressor_percent = 100.0
critical_compressor_percent = 100.0
warning_commit_percent = 0.0
critical_commit_percent = 0.0
warning_psi_percent = 100.0
critical_psi_percent = 100.0
warning_swap_disk_bytes = 0
critical_swap_disk_bytes = 0
kernel_level = false
"""


class Failed(Exception):
    pass


class Run:
    """One ``ballast guard`` command that runs beside the demo."""

    def __init__(self, demo: Demo, name: str, options: Sequence[str]) -> None:
        self.name = name
        self.ticks = demo.work / f"ticks-{name}"
        self.ticks.mkdir()
        self.stop = demo.work / f"stop-{name}"
        self.output = demo.work / f"output-{name}.txt"
        arguments = [*options, "--", demo.python, "-m", "pytest", "-n", "8", "-q", "test_demo.py"]
        demo.command(arguments, note=f"  (run {name}, in the background)")
        with self.output.open("wb") as file:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "ballastd", "guard", *arguments],
                cwd=demo.project,
                env={**demo.env, "DEMO_TICKS": str(self.ticks), "DEMO_STOP": str(self.stop)},
                stdout=file,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=not hostos.is_windows(),
            )

    def progress(self) -> int:
        return sum(each.stat().st_size for each in self.ticks.iterdir())

    def said(self) -> str:
        return self.output.read_text(encoding="utf-8", errors="replace")

    def kill(self) -> None:
        if self.process.poll() is not None:
            return
        if hostos.is_windows():
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(self.process.pid)],
                capture_output=True,
                check=False,
            )
        else:
            with contextlib.suppress(ProcessLookupError):
                getattr(os, "killpg")(self.process.pid, getattr(signal, "SIGKILL"))
        self.process.wait(timeout=10)


class Demo:
    def __init__(self, work: Path, python: str, started_at: float) -> None:
        self.work = work
        self.python = python
        self.project = work / "project"
        self.started_at = started_at
        self.runs: list[Run] = []
        self.daemon: subprocess.Popen[bytes] | None = None
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.tokens = (secrets.token_hex(24), secrets.token_hex(24))
        dropped = ("BALLAST_", "BALLASTD_", "PYTEST_", "DEMO_")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(dropped)}
        self.env.update(
            BALLASTD_READ_TOKEN=self.tokens[0],
            BALLASTD_MUTATE_TOKEN=self.tokens[1],
            BALLAST_URL=self.url,
            BALLAST_TOKEN=self.tokens[1],
            XDG_CONFIG_HOME=str(work / "no-config"),
            PYTHONPATH=str(ROOT / "src"),
            PYTHONUNBUFFERED="1",
        )
        self.client = BallastClient(self.url, token=self.tokens[1])

    def hidden(self, text: str) -> str:
        replaced = [
            *((token, "<token>") for token in self.tokens),
            (str(self.work.resolve()), "<tmp>"),
            (str(self.work), "<tmp>"),
            (self.python, "python"),
            (sys.executable, "python"),
            (str(ROOT), "<repo>"),
            (str(Path.home()), "~"),
        ]
        for found, shown in replaced:
            for form in (found, found.replace("\\", "/")):
                text = text.replace(form, shown)
        return text

    def say(self, text: str) -> None:
        print(self.hidden(text), flush=True)

    def title(self, text: str) -> None:
        self.say(f"\n[{time.monotonic() - self.started_at:5.1f} s] {text}")

    def command(self, arguments: Sequence[str], *, note: str = "") -> None:
        self.say(f"$ ballast guard {' '.join(arguments)}{note}")

    def guard(
        self, *arguments: str, expect: int = 0, last: int | None = None, only: str | None = None
    ) -> str:
        self.command(arguments)
        done = subprocess.run(
            [sys.executable, "-m", "ballastd", "guard", *arguments],
            cwd=self.project,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=self.left(),
            check=False,
        )
        output = (done.stdout + done.stderr).rstrip()
        lines = [line for line in output.splitlines() if only is None or only in line]
        self.say("\n".join(lines if last is None else lines[-last:]))
        self.check(done.returncode == expect, f"exit code {done.returncode}, expected {expect}")
        return output

    def check(self, held: bool, what: str) -> None:
        if not held:
            raise Failed(what)

    def left(self) -> float:
        left = LIMIT_S - CLEANUP_S - (time.monotonic() - self.started_at)
        if left <= 0:
            raise Failed(f"the demo took more than {LIMIT_S:g} s")
        return left

    def until(self, what: str, found: Callable[[], bool], seconds: float = 40.0) -> None:
        end = time.monotonic() + min(seconds, self.left())
        while not found():
            if time.monotonic() >= end:
                raise Failed(f"waited in vain until {what}")
            time.sleep(0.2)

    def status(self) -> dict[str, Any]:
        response = self.client.request("GET", "/guard", timeout=5.0)
        self.check(response.status == 200, f"GET /guard answered {response.status}")
        data: dict[str, Any] = response.data
        return data

    def answers(self) -> bool:
        self.check(self.daemon is not None and self.daemon.poll() is None, "the daemon has ended")
        try:
            return self.client.request("GET", "/health", timeout=2.0).status == 200
        except DaemonUnreachable:
            return False

    def paused(self) -> bool:
        return any(each["effect"] == "paused" for each in self.status()["held"])

    def start(self, name: str, *options: str) -> Run:
        run = Run(self, name, ("--require-daemon", *options))
        self.runs.append(run)
        return run

    def finish(self, run: Run) -> None:
        run.stop.touch()
        try:
            code = run.process.wait(timeout=min(30.0, self.left()))
        except subprocess.TimeoutExpired:
            raise Failed(f"run {run.name} did not end") from None
        self.say(f"-- output of run {run.name} (exit code {code}) --\n{run.said().rstrip()}")
        self.check(code == 0, f"run {run.name} ended with {code}")

    def run(self) -> None:
        self.project.mkdir()
        (self.project / "test_demo.py").write_text(TESTS, encoding="utf-8")
        (self.project / "pytest.ini").write_text(
            "[pytest]\naddopts = -p no:cacheprovider\n", encoding="utf-8"
        )
        config = self.work / "ballastd.toml"
        config.write_text(CONFIG.format(port=self.port), encoding="utf-8")

        self.title("A daemon of its own, which may only pause what it was asked to run")
        self.say(f"$ ballast serve --config {config} --driver process")
        with (self.work / "daemon.log").open("wb") as log:
            self.daemon = subprocess.Popen(
                [sys.executable, "-m", "ballastd", "serve", "--config", str(config)],
                env=self.env,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        self.until("the daemon answers", self.answers, 45.0)

        self.title("A test run asks for 8 workers, one guarded command runs at a time")
        first = self.start("A")
        self.until("run A has its place", lambda: len(self.status()["tickets"]) == 1)
        second = self.start("B", "--wait", "60")
        self.until("run B says that it waits", lambda: "waiting:" in second.said())
        self.say(second.said().rstrip())
        self.check(second.progress() == 0, "run B started although it has to wait")

        self.title("Another one with --wait 0 is refused")
        refused = ["--require-daemon", "--wait", "0", "--", self.python, "-m", "pytest", "-n", "8"]
        self.guard(*refused, expect=4)

        self.title("Room for a second one: run B starts beside run A, each with 2 workers")
        self.guard("set", "max_guarded=2", only="max_guarded")
        for run in (first, second):
            self.until(f"two workers of run {run.name} work", partial(self.has_two_workers, run))
            workers = sorted(each.name for each in run.ticks.iterdir())
            self.say(f"workers of run {run.name}: {', '.join(workers)}")
            self.check("gets 2 workers" in run.said(), f"run {run.name} was not told its workers")

        problem = self.status()["pause_problem"]
        if problem:
            self.say(f"This system cannot pause, so the pause is not shown: {problem}")
        else:
            self.title("Thresholds under which this host counts as short of memory")
            self.pause_and_resume(first, second)
        self.title("Both runs finish")
        self.finish(first)
        self.finish(second)

        self.title("What the guard saw and decided (the last lines)")
        self.guard("log", last=20)

    def has_two_workers(self, run: Run) -> bool:
        return len(list(run.ticks.iterdir())) == 2

    def stopped(self, run: Run) -> bool:
        before = run.progress()
        time.sleep(1.0)
        return run.progress() == before

    def pause_and_resume(self, older: Run, newer: Run) -> None:
        reading = self.status()["reading"]
        share = 100 * reading["available_bytes"] / reading["total_bytes"]
        self.say(f"available RAM now: {share:.0f}% of all")
        self.check(share < 88, "too much RAM is free to show a pause with a threshold")
        warning, critical = min(90, int(share) + 15), min(90, int(share) + 8)
        self.guard(
            "set",
            f"warning_available_percent={warning}",
            f"critical_available_percent={critical}",
            only="_available_percent",
        )
        self.until("a tree is paused", self.paused)
        self.until(f"run {newer.name}, the newer one, stops", lambda: self.stopped(newer))
        before = older.progress(), newer.progress()
        time.sleep(1.5)
        after = older.progress(), newer.progress()
        self.say(
            f"progress in 1.5 s: run {older.name} +{after[0] - before[0]}, "
            f"run {newer.name} +{after[1] - before[1]}"
        )
        self.check(after[1] == before[1], f"run {newer.name}, the newer one, did not stop")
        self.check(after[0] > before[0], f"run {older.name}, the older one, did not go on")
        for held in self.status()["held"]:
            self.say(f"held: {held['name']} {held['effect']}: {held['reason']}")

        self.title("Thresholds back: the paused tree runs again")
        self.guard(
            "reset",
            "warning_available_percent",
            "critical_available_percent",
            only="_available_percent",
        )
        stopped_at = newer.progress()
        self.until(f"run {newer.name} goes on", lambda: newer.progress() > stopped_at)
        self.say(f"run {newer.name} goes on")

    def clean_up(self) -> None:
        for run in self.runs:
            run.stop.touch()
        for run in self.runs:
            with contextlib.suppress(subprocess.TimeoutExpired):
                run.process.wait(timeout=8)
        if self.daemon is not None and self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait(timeout=10)
        for run in self.runs:
            run.kill()

    def explain_failure(self) -> None:
        for run in self.runs:
            self.say(f"-- output of run {run.name} --\n{run.said().rstrip()}")
        log = self.work / "daemon.log"
        if log.is_file():
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
            self.say("-- end of the daemon's log --\n" + "\n".join(lines[-25:]))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--python", default=sys.executable, help="the Python that runs the tests")
    args = parser.parse_args(argv)
    started_at = time.monotonic()
    if hostos.is_windows() and hostos.is_packaged_windows_python():
        print(f"guard_demo: {hostos.PACKAGED_PYTHON_PROBLEM}", file=sys.stderr)
        return 2
    python = shutil.which(args.python) or args.python
    try:
        found = subprocess.run(
            [python, "-c", "import pytest, xdist"], capture_output=True, check=False, timeout=30
        ).returncode
    except OSError:
        found = 1
    if found != 0:
        print(
            "guard_demo: the Python for the tests has no pytest with pytest-xdist. Install "
            f"them with `{INSTALL}`, or name a Python that has them with --python.",
            file=sys.stderr,
        )
        return 2
    work = Path(tempfile.mkdtemp(prefix="guard-demo-"))
    demo = Demo(work, python, started_at)
    code = 0
    try:
        demo.run()
        demo.title("Every expectation held")
    except (Failed, DaemonUnreachable, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        demo.say(f"\nguard_demo FAILED: {exc or type(exc).__name__}")
        demo.explain_failure()
        code = 1
    finally:
        demo.clean_up()
        shutil.rmtree(work, ignore_errors=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
