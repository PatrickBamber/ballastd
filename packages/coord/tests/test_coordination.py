"""Tiers, dependencies and the critical path with real ``bcoord`` processes.

Those of ``bcoord run`` run on every platform, those of ``bcoord submit`` need POSIX.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

BCOORD = [sys.executable, "-P", "-m", "ballastd_coord"]
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="submitted jobs need POSIX")
WORK = """
import os, sys, time
log, name, gate, code = sys.argv[1:]
with open(log, "a") as file:
    file.write(name + "\\n")
while gate and not os.path.exists(gate):
    time.sleep(0.05)
raise SystemExit(int(code))
"""
OUTER = """
import os, subprocess, sys, time
nested, gate, stop, *work = sys.argv[1:]
bcoord = [sys.executable, "-P", "-m", "ballastd_coord"]
pauses = [sys.executable, "-c", "import os, subprocess, sys, time\\n"
    "while not os.path.exists(sys.argv[1]):\\n"
    "    subprocess.run([sys.executable, '-P', '-m', 'ballastd_coord', 'checkpoint'])\\n"
    "    time.sleep(0.05)", stop]
if nested == "nested":
    pauses = [*bcoord, "run", "--label", "mid", "--", *pauses]
pausing = subprocess.Popen(pauses)
while not os.path.exists(gate):
    time.sleep(0.05)
code = subprocess.call([*bcoord, "run", "--label", "child", *work])
open(stop, "w").close()
pausing.wait()
raise SystemExit(code)
"""
"""A batch job that pauses in the background, or has a job ``mid`` in it that does. As soon as
the file ``gate`` is there it runs a job ``child``."""


class Home:
    """``bcoord`` with a home of its own, switched on, that finds no ballastd."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.log = root / "log"
        mine = ("BALLAST", "BCOORD", "T3CODE")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(mine)}
        self.env |= {
            "HOME": str(root),
            "USERPROFILE": str(root),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "BALLAST_URL": "http://127.0.0.1:1",
        }
        self.started: list[subprocess.Popen[str]] = []
        self.gates: list[Path] = []
        config = root / "config" / "bcoord" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[memory]\nheadroom = "1M"\n[jobs]\ngrace_s = 1\n')

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*BCOORD, *arguments],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def work(self, name: str, *, gate: str = "", code: int = 0) -> list[str]:
        """A command that logs its name, waits for the file ``gate``, and ends with ``code``."""
        path = str(self.root / gate) if gate else ""
        if gate:
            self.gates.append(self.root / gate)
        return [sys.executable, "-c", WORK, str(self.log), name, path, str(code)]

    def start(
        self, name: str, *options: str, gate: str = "", code: int = 0
    ) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [
                *BCOORD,
                "run",
                "--label",
                name,
                *options,
                "--",
                *self.work(name, gate=gate, code=code),
            ],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.started.append(process)
        return process

    def outer(self, *, nested: bool) -> subprocess.Popen[str]:
        """A job of :data:`OUTER`, whose ``child`` begins to wait at the gate ``child-go``."""
        gate, stop = self.root / "child-go", self.root / "stop"
        self.gates += [gate, stop]
        how = "nested" if nested else "alone"
        command = [sys.executable, "-c", OUTER, how, str(gate), str(stop)]
        process = subprocess.Popen(
            [*BCOORD, "run", "--label", "outer", "--", *command, "--", *self.work("child")],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.started.append(process)
        return process

    def states(self) -> dict[str, str]:
        shown = self.queue()
        parts = ("running", "queued", "blocked")
        return {each["name"]: each["state"] for part in parts for each in shown[part]}

    def queue(self) -> dict[str, Any]:
        done = self.run("queue", "--json")
        assert done.returncode == 0, done.stderr
        found: dict[str, Any] = json.loads(done.stdout)
        return found

    def known(self, *names: str) -> dict[str, str]:
        """The ID of each of these jobs, as soon as all are on the list."""
        found: dict[str, str] = {}

        def all_there() -> bool:
            shown = self.queue()
            for part in ("running", "queued", "blocked"):
                found.update({each["name"]: each["id"] for each in shown[part]})
            return set(names) <= set(found)

        until(all_there)
        return found

    def open(self, gate: str) -> None:
        (self.root / gate).touch()

    def logged(self) -> list[str]:
        return self.log.read_text().split() if self.log.exists() else []


def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 40
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def ended(process: subprocess.Popen[str]) -> tuple[int, str]:
    _, said = process.communicate(timeout=40)
    return process.returncode, said


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    found = Home(tmp_path)
    try:
        yield found
    finally:
        for gate in found.gates:
            gate.touch()
        for process in found.started:
            try:
                process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def test_the_start_order_follows_the_critical_path(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    one_at_a_time = ("--class", "benchmark")
    home.start("background", *one_at_a_time, "--tier", "background")
    home.known("background")
    home.start("plain", *one_at_a_time)
    home.known("plain")
    home.start("high", *one_at_a_time, "--tier", "high")
    home.start("root", *one_at_a_time, gate="root-done")
    root = home.known("high", "root")["root"]
    home.start("leaf", *one_at_a_time, "--tier", "critical", "--depends-on", root)
    leaf = home.known("leaf")["leaf"]

    shown = home.queue()
    assert [each["name"] for each in shown["running"]] == ["gate"]
    names = [each["name"] for each in shown["queued"]]
    assert names == ["root", "high", "plain", "background"]
    scores = [each["score"] for each in shown["queued"]]
    assert scores == sorted(scores, reverse=True)
    assert [each["position"] for each in shown["queued"]] == [1, 2, 3, 4]
    assert shown["queued"][0]["effective_tier"] == "critical"
    assert [each["name"] for each in shown["blocked"]] == ["leaf"]
    assert shown["blocked"][0]["waiting_on"] == [{"id": root, "name": "root", "state": "waiting"}]
    path = shown["critical_path"]
    assert (path["current"], path["jobs"], path["in_force"]) == (root, [root, leaf], True)

    status = json.loads(home.run("status", "--json").stdout)
    assert {"enabled", "platform", "queue", "jobs", "headroom_bytes"} <= set(status)
    assert {"policy", "ageing_s", "backfill", "in_force"} <= set(status["queue"])
    assert [each["name"] for each in status["schedule"]["queued"]] == names
    assert status["schedule"]["critical_path"] == path
    text = home.run("queue").stdout
    assert f"critical path: root ({root}) -> leaf ({leaf}) (2 jobs)" in text

    home.open("go")
    until(lambda: home.logged() == ["gate", "root"])
    assert [each["name"] for each in home.queue()["blocked"]] == ["leaf"]
    home.open("root-done")
    assert [ended(each)[0] for each in home.started] == [0] * 6
    assert home.logged() == ["gate", "root", "leaf", "high", "plain", "background"]


def test_an_old_background_job_passes_a_new_critical_one(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    old = home.start("old", "--class", "benchmark", "--tier", "background")
    home.known("old")
    new = home.start("new", "--class", "benchmark", "--tier", "critical")
    home.known("new")

    def names() -> list[str]:
        return [each["name"] for each in home.queue()["queued"]]

    assert names() == ["new", "old"]
    assert home.run("config", "set", "queue.ageing_boost", "1000000").returncode == 0
    assert names() == ["new", "old"]
    assert home.run("config", "set", "queue.ageing_s", "1").returncode == 0
    until(lambda: names() == ["old", "new"])
    home.open("go")
    assert [ended(old)[0], ended(new)[0]] == [0, 0]
    assert home.logged() == ["gate", "old", "new"]


def test_a_job_that_was_blocked_never_starts_after_a_failure(home: Home) -> None:
    home.start("bad", "--class", "latency", gate="bad-ends", code=3)
    bad = home.known("bad")["bad"]
    first = home.start("first", "--depends-on", bad)
    anyway = home.start("anyway", "--depends-on", bad, "--allow-failed-dependencies")
    second = home.start("second", "--depends-on", home.known("first", "anyway")["first"])
    home.known("second")
    assert home.logged() == ["bad"]
    home.open("bad-ends")
    code, said = ended(first)
    assert code == 76
    assert f"job {bad}, which it depends on, ended as failed; nothing was started" in said
    code, said = ended(second)
    assert (code, "ended as dependency_failed" in said) == (76, True)
    assert ended(anyway)[0] == 0
    late = home.run("run", "--depends-on", bad, "--", *home.work("late"))
    assert late.returncode == 76
    assert home.logged() == ["bad", "anyway"]


def test_blocks_holds_a_job_that_waits_already(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    target = home.start("target")
    ids = home.known("target")
    home.start("fix", "--class", "latency", "--blocks", ids["target"], gate="fixed")
    until(lambda: "fix" in home.logged())
    home.open("go")
    assert ended(home.started[0])[0] == 0
    shown = home.queue()["blocked"]
    assert [(each["name"], each["waiting_on"][0]["name"]) for each in shown] == [("target", "fix")]
    late = home.run("run", "--blocks", home.known("fix")["fix"], "--", *home.work("late"))
    assert (late.returncode, "has begun or ended" in late.stderr) == (2, True)
    home.open("fixed")
    assert ended(target)[0] == 0
    assert home.logged() == ["gate", "fix", "target"]


def test_blockers_that_ended_make_room_and_failed_ones_still_count(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    target = home.start("target", "--mem", "1M")
    anyway = home.start("anyway", "--mem", "1M", "--allow-failed-dependencies")
    ids = home.known("target", "anyway")
    links = home.root / "state" / "bcoord" / "links.json"

    def block(name: str, *blocked: str, code: int = 0) -> None:
        found = ",".join(ids[each] for each in blocked)
        command = home.work(name, code=code)
        done = home.run("run", "--class", "latency", "--blocks", found, "--", *command)
        assert done.returncode == code, done.stderr

    block("good", "target", "anyway")
    until(lambda: json.loads(links.read_text()) == {})
    assert home.queue()["blocked"] == []
    block("bad", "target", "anyway", code=3)
    code, said = ended(target)
    assert (code, "ended as failed" in said) == (76, True)
    until(lambda: json.loads(links.read_text()) == {})
    block("good again", "anyway")
    home.open("go")
    assert ended(anyway)[0] == 0
    assert "target" not in home.logged()


def test_the_queue_shows_benchmarks_in_the_order_in_which_they_start(home: Home) -> None:
    assert home.run("config", "set", "queue.policy", "priority").returncode == 0
    home.start("hold", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["hold"])
    home.start("low", "--class", "benchmark", "--priority", "1")
    home.known("low")
    home.start("high", "--class", "benchmark", "--priority", "9")
    home.known("high")
    until(lambda: "low" in str(home.queue()["queued"][1]["why"]))
    shown = home.queue()
    names = [each["name"] for each in shown["queued"]]
    assert "low" not in shown["queued"][0]["why"]
    status = json.loads(home.run("status", "--json").stdout)["schedule"]
    assert [each["name"] for each in status["queued"]] == names
    text = home.run("queue").stdout
    assert text.index("queued 1: low") < text.index("queued 2: high")
    home.open("go")
    assert [ended(each)[0] for each in home.started] == [0, 0, 0]
    assert home.logged() == ["hold", *names] == ["hold", "low", "high"]


def test_a_child_of_a_paused_job_is_shown_after_the_benchmark_that_goes_first(home: Home) -> None:
    home.outer(nested=False)
    home.known("outer")
    home.start("b1", "--class", "benchmark", gate="b1-ends")
    until(lambda: home.logged() == ["b1"])
    home.start("b2", "--class", "benchmark")
    home.known("b2")
    home.open("child-go")
    home.known("child")
    until(lambda: home.states()["outer"] == "paused")
    shown = home.queue()
    assert [each["name"] for each in shown["running"]] == ["outer", "b1"]
    names = [each["name"] for each in shown["queued"]]
    home.open("b1-ends")
    assert [ended(each)[0] for each in home.started] == [0, 0, 0]
    assert home.logged() == ["b1", *names] == ["b1", "b2", "child"]


def test_what_waits_for_no_benchmark_is_shown_before_a_child_that_does(home: Home) -> None:
    free = json.loads(home.run("status", "--json").stdout)["free_bytes"]
    most, some = str(free * 7 // 10), str(free * 6 // 10)
    home.start("holder", "--class", "latency", "--mem", most, gate="holder-ends")
    home.outer(nested=True)
    until(lambda: home.logged() == ["holder"])
    until(lambda: home.states().get("mid") == "running")
    inner = [*BCOORD, "run", "--label", "inner", "--mem", some, "--", *home.work("inner")]
    until_the_end = [
        *(sys.executable, "-c"),
        "import os, subprocess, sys, time\n"
        "code = subprocess.call(sys.argv[2:])\n"
        "while not os.path.exists(sys.argv[1]): time.sleep(0.05)\n"
        "raise SystemExit(code)",
        str(home.root / "bench-ends"),
    ]
    home.gates.append(home.root / "bench-ends")
    bench = subprocess.Popen(
        [*BCOORD, "run", "--label", "bench", "--class", "benchmark", "--", *until_the_end, *inner],
        env=home.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    home.started.append(bench)
    home.known("inner")
    home.open("child-go")
    home.known("child")
    home.start("quick", "--class", "latency", "--mem", some)
    home.known("quick")
    states = home.states()
    assert (states["outer"], states["mid"], states["bench"]) == ("running", "paused", "running")
    names = [each["name"] for each in home.queue()["queued"]]
    assert names == ["inner", "quick", "child"]
    home.open("holder-ends")
    until(lambda: {"inner", "quick"} <= set(home.logged()))
    assert "child" not in home.logged()
    home.open("bench-ends")
    assert [ended(each)[0] for each in home.started] == [0] * len(home.started)
    assert home.logged()[-1] == "child"


def test_a_benchmark_that_depends_on_a_waiting_batch_job_lets_it_go_first(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    home.start("build")
    build = home.known("build")["build"]
    home.start("bench", "--class", "benchmark", "--depends-on", build)
    home.known("bench")
    home.open("go")
    assert [ended(each)[0] for each in home.started] == [0, 0, 0]
    assert home.logged() == ["gate", "build", "bench"]


def test_what_a_nested_job_depends_on_runs_while_its_benchmark_waits(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    home.start("needed", "--tier", "background")
    needed = home.known("needed")["needed"]
    inner = [*BCOORD, "run", "--depends-on", needed, "--", *home.work("inner")]
    outer = subprocess.Popen(
        [*BCOORD, "run", "--class", "benchmark", "--tier", "critical", "--", *inner],
        env=home.env,
        stderr=subprocess.PIPE,
        text=True,
    )
    home.started.append(outer)
    home.open("go")
    assert ended(outer)[0] == 0
    assert home.logged() == ["gate", "needed", "inner"]


def test_a_killed_dependency_counts_as_failed(home: Home) -> None:
    dependency = home.start("killed", "--class", "latency", gate="never")
    waits = home.start("waits", "--depends-on", home.known("killed")["killed"])
    home.known("waits")
    dependency.kill()
    code, said = ended(waits)
    assert (code, "nobody saw how" in said) == (76, True)
    assert "waits" not in home.logged()


def test_wrong_dependencies_are_refused_and_start_nothing(home: Home) -> None:
    home.start("gate", "--class", "benchmark", gate="go")
    until(lambda: home.logged() == ["gate"])
    home.start("waits")
    waits = home.known("waits")["waits"]
    many, more = (",".join(f"{part}{each:011x}" for each in range(17)) for part in "ab")
    cases = {
        ("--tier", "urgent"): "invalid choice",
        ("--estimate", "1e308"): "at most 31536000",
        ("--depends-on", "../../etc"): "is no job ID",
        ("--depends-on", ""): "is no job ID",
        ("--depends-on", "f" * 12): "there is no job",
        ("--depends-on", "f" * 32): "there is no job",
        ("--blocks", "f" * 12): "there is no job",
        ("--depends-on", many, "--depends-on", more): "more than 32",
        ("--depends-on", waits, "--blocks", waits): "wait for each other for ever",
    }

    def refused(options: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return home.run("run", *options, "--", *home.work("never"))

    with ThreadPoolExecutor(4) as pool:
        for done, why in zip(pool.map(refused, cases), cases.values(), strict=True):
            assert (done.returncode, why in done.stderr) == (2, True), done.stderr
    assert home.logged() == ["gate"]
    assert home.run("disable").returncode == 0
    off = refused(("--depends-on", waits))
    assert (off.returncode, "off, so nobody looks after" in off.stderr) == (2, True)
    assert home.run("enable").returncode == 0


def test_with_damaged_links_nothing_starts(home: Home) -> None:
    state = home.root / "state" / "bcoord"
    state.mkdir(parents=True)
    (state / "links.json").write_text("{damaged")
    done = home.run("run", "--max-wait", "0", "--", *home.work("never"))
    assert (done.returncode, "links.json" in done.stderr) == (75, True)
    refused = home.run("run", "--depends-on", "a" * 12, "--", *home.work("never"))
    assert (refused.returncode, "links.json" in refused.stderr) == (2, True)
    assert "problem: links.json" in home.run("status").stdout
    assert home.logged() == []


def test_the_settings_on_the_command_line(home: Home) -> None:
    changes = {
        "queue.ageing_boost": ("2.5", "100", "0"),
        "queue.default_tier": ("background", "normal", "urgent"),
        "queue.critical_path": ("false", "true", "maybe"),
    }
    for key, (value, default, wrong) in changes.items():
        assert home.run("config", "get", key).stdout.strip() == default
        assert home.run("config", "set", key, wrong).returncode == 2
        assert home.run("config", "set", key, value).returncode == 0
        assert home.run("config", "get", key).stdout.strip() == value
    shown = home.queue()
    assert (shown["critical_path"]["enabled"], shown["order"]) == (False, "first_fit")
    for key, (_, default, _) in changes.items():
        assert home.run("config", "reset", key).returncode == 0
        assert home.run("config", "get", key).stdout.strip() == default


def record(home: Home, job_id: str) -> dict[str, Any]:
    done = home.run("status", job_id, "--json")
    assert done.returncode == 0, done.stderr
    found: dict[str, Any] = json.loads(done.stdout)
    return found


def submit(home: Home, name: str, *options: str, gate: str = "", code: int = 0) -> str:
    command = home.work(name, gate=gate, code=code)
    done = home.run("submit", "--label", name, *options, "--", *command)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@POSIX_ONLY
def test_submitted_jobs_wait_for_each_other(home: Home) -> None:
    first = submit(home, "first", gate="first-ends")
    second = submit(home, "second", "--tier", "high", "--depends-on", first)
    third = submit(home, "third", "--key", "k", "--depends-on", f"{second},{first}")
    shown = home.queue()
    assert [each["id"] for each in shown["blocked"]] == [second, third]
    assert shown["critical_path"]["jobs"] == [first, second, third]
    again = home.run(
        *("submit", "--label", "third", "--key", "k", "--depends-on", first),
        *("--depends-on", second, "--", *home.work("third")),
    )
    assert again.stdout.strip() == third
    found = record(home, second)
    assert (found["state"], found["tier"], found["depends_on"]) == ("queued", "high", [first])
    assert home.logged() == ["first"]
    home.open("first-ends")
    assert home.run("wait", third, "--timeout", "40").returncode == 0
    assert home.logged() == ["first", "second", "third"]


@POSIX_ONLY
def test_a_cancelled_job_bars_those_that_depend_on_it(home: Home) -> None:
    first = submit(home, "first", gate="never")
    until(lambda: home.logged() == ["first"])
    second = submit(home, "second", "--depends-on", first)
    plain = home.start("plain", "--depends-on", first)
    home.known("second", "plain")
    assert home.run("cancel", first).returncode == 0
    assert home.run("wait", second, "--timeout", "40").returncode == 76
    found = record(home, second)
    assert found["state"] == "dependency_failed"
    assert found["reason"] == f"job {first}, which it depends on, ended as cancelled"
    assert ended(plain)[0] == 76
    assert home.logged() == ["first"]


@POSIX_ONLY
def test_a_submitted_job_can_block_another_from_the_first_moment(home: Home) -> None:
    root = submit(home, "root", gate="root-ends")
    target = submit(home, "target", "--depends-on", root)
    fix = submit(home, "fix", "--blocks", target, gate="fixed", code=4)
    home.open("root-ends")
    assert home.run("wait", root, "--timeout", "40").returncode == 0
    assert [each["id"] for each in home.queue()["blocked"]] == [target]
    circle = home.run("submit", "--depends-on", target, "--blocks", target, "--", "true")
    assert (circle.returncode, "wait for each other" in circle.stderr) == (2, True)
    unknown = home.run("submit", "--depends-on", "f" * 32, "--", "true")
    assert (unknown.returncode, "there is no job" in unknown.stderr) == (2, True)
    home.open("fixed")
    assert home.run("wait", fix, "--timeout", "40").returncode == 4
    assert home.run("wait", target, "--timeout", "40").returncode == 76
    assert "target" not in home.logged()


@POSIX_ONLY
def test_mcp_submits_with_dependencies(home: Home) -> None:
    first = submit(home, "first", gate="first-ends")

    def call(number: int, name: str, **given: object) -> str:
        params = {"name": name, "arguments": given}
        message = {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}
        return json.dumps(message)

    command = home.work("second")
    asked = "\n".join(
        [
            call(1, "submit_job", command=command, tier="critical", depends_on=[first]),
            call(2, "submit_job", command=command, depends_on=["f" * 32]),
            call(3, "submit_job", command=command, tier="urgent"),
        ]
    )
    done = subprocess.run(
        [*BCOORD, "mcp", "--allow-submit"],
        env=home.env,
        input=asked + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    answers = {each["id"]: each["result"] for each in map(json.loads, done.stdout.splitlines())}
    made = answers[1]["structuredContent"]
    assert (made["tier"], made["depends_on"], made["done"]) == ("critical", [first], False)
    assert "there is no job" in answers[2]["structuredContent"]["error"]
    assert "one of critical" in answers[3]["structuredContent"]["error"]
    home.open("first-ends")
    assert home.run("wait", made["id"], "--timeout", "40").returncode == 0
    assert home.logged() == ["first", "second"]
