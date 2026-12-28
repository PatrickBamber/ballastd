"""The real command, with a home directory of its own and a stand-in for ``ballast``."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

assert sys.platform != "win32"

import fcntl  # noqa: E402

BCOORD = [sys.executable, "-m", "ballastd_coord"]
LINUX = sys.platform.startswith("linux")
MAC = sys.platform == "darwin"


class Home:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        self.started: list[subprocess.Popen[str]] = []
        keep = ("PATH", "LANG", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
        self.env = {key: os.environ[key] for key in keep if key in os.environ}
        self.env |= {"HOME": str(root), "PATH": f"{self.bin}:{self.env['PATH']}"}
        self.ballast("exit 3")

    def ballast(self, script: str) -> None:
        path = self.bin / "ballast"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def run(self, *arguments: str, **more: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*BCOORD, *arguments],
            env=self.env | more,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def start(self, *arguments: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [*BCOORD, *arguments],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.started.append(process)
        return process

    def jobs(self) -> dict[str, dict[str, Any]]:
        found = json.loads(self.run("status", "--json").stdout)["jobs"]
        return {job["name"]: job for job in found}


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    made = Home(tmp_path)
    assert made.run("enable").returncode == 0
    yield made
    for process in made.started:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def in_state(home: Home, name: str, state: str) -> Callable[[], bool]:
    return lambda: home.jobs().get(name, {}).get("state") == state


def python(code: str) -> tuple[str, ...]:
    return ("--", sys.executable, "-c", code)


def test_until_it_is_enabled_the_command_runs_as_it_is(tmp_path: Path) -> None:
    home = Home(tmp_path)
    done = home.run("run", "--mem", "9999T", *python("import os; print(os.nice(0)); exit(3)"))
    assert (done.returncode, done.stdout.strip()) == (3, str(os.nice(0)))
    assert "bcoord enable" in done.stderr
    assert not (tmp_path / ".local").exists()


def test_batch_gives_way_and_the_exit_code_is_that_of_the_command(home: Home) -> None:
    code = "import os, sys; print(os.nice(0), os.environ['BCOORD_JOB']); sys.exit(7)"
    done = home.run("run", *python(code))
    assert done.returncode == 7
    assert done.stdout.startswith("19 ")
    latency = home.run("run", "--class", "latency", *python("import os; print(os.nice(0))"))
    assert latency.stdout.strip() == str(os.nice(0))
    assert home.jobs() == {}


def test_with_systemd_each_class_has_its_weight(home: Home) -> None:
    if json.loads(home.run("status", "--json").stdout)["platform"] != "linux-cgroup":
        pytest.skip("no systemd user session here")
    code = (
        "p = open('/proc/self/cgroup').read().strip().split('::')[1];"
        "print(open('/sys/fs/cgroup' + p + '/cpu.weight').read())"
    )
    for kind, weight in (("batch", "35"), ("latency", "300")):
        assert home.run("run", "--class", kind, *python(code)).stdout.strip() == weight


def test_a_hard_limit_needs_the_configuration_and_the_means(home: Home) -> None:
    refused = home.run("run", "--cpus", "1", *python("print('ran')"))
    assert (refused.returncode, refused.stdout) == (2, "")
    path = home.root / ".config" / "bcoord" / "config.toml"
    path.write_text(path.read_text().replace("allowed = false", "allowed = true"))
    possible = json.loads(home.run("status", "--json").stdout)["limits"]
    done = home.run("run", "--cpus", "1", *python("print('ran')"))
    assert (done.returncode, done.stdout) == ((0, "ran\n") if possible else (2, ""))


LEVEL = """
import ctypes, os, time
def look():
    found = (ctypes.c_uint64 * 40)()
    assert ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 3, found) == 0
    return found[20:27]
before = look()
end = time.process_time() + 0.2
while time.process_time() < end: pass
names = "default maintenance background utility legacy user_initiated user_interactive".split()
used = {name: new - old for name, new, old in zip(names, look(), before)}
print(max(used, key=used.get), os.nice(0))
"""
"""Prints for which quality of service macOS counted the processor time of a process, and its nice
value. After an ID of 16 bytes and 18 numbers, ``rusage_info_v3`` has the time of each level. What
came before does not count, as ``bcoord`` itself runs in the same process first."""


def outside() -> str:
    """The level without ``bcoord``. On the Macs of GitHub that is ``utility`` already."""
    done = subprocess.run(
        [sys.executable, "-c", LEVEL], capture_output=True, text=True, timeout=60, check=True
    )
    return done.stdout.split()[0]


@pytest.mark.skipif(not MAC, reason="quality of service is of macOS")
def test_on_macos_a_batch_job_and_what_it_starts_get_the_level_that_is_set(home: Home) -> None:
    nested = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {LEVEL!r}])"

    def level(*options: str) -> list[str]:
        return home.run("run", *options, *python(nested)).stdout.split()

    assert level() == ["utility", "19"]
    plain = outside()
    for kind in ("latency", "benchmark"):
        assert level("--class", kind) == [plain, str(os.nice(0))]
    for name, wanted in (("background", "background"), ("nice", plain), ("utility", "utility")):
        assert home.run("config", "set", "macos.batch", name).returncode == 0
        assert level() == [wanted, "19"]


@pytest.mark.skipif(not MAC, reason="quality of service is of macOS")
@pytest.mark.parametrize(("outer", "stays"), [("background", False), ("utility", True)])
def test_on_macos_a_latency_job_leaves_the_background_but_not_utility_around_it(
    home: Home, outer: str, stays: bool
) -> None:
    home.run("config", "set", "macos.batch", outer)
    inner = [*BCOORD, "run", "--class", "latency", *python(LEVEL)]
    found = home.run("run", *python(f"import subprocess; subprocess.run({inner!r})"))
    assert found.stdout.split()[0] == (outer if stays else outside())


@pytest.mark.skipif(not MAC, reason="the limiter is for macOS")
def test_on_macos_a_limit_holds_for_all_processes_of_a_job(home: Home) -> None:
    home.run("config", "set", "limits.allowed", "true")
    home.run("config", "set", "macos.batch", "nice")
    code = (
        "import os, time, subprocess, sys;"
        "burn = 'import time\\ne = time.monotonic() + 6\\nwhile time.monotonic() < e: pass';"
        "many = [subprocess.Popen([sys.executable, '-c', burn]) for _ in range(2)];"
        "[each.wait() for each in many];"
        "used = os.times(); print(used.children_user + used.children_system)"
    )
    free = float(home.run("run", *python(code)).stdout)
    held = float(home.run("run", "--cpus", "0.5", *python(code)).stdout)
    assert held < 0.7 * free
    assert held < 6


@pytest.mark.skipif(not MAC, reason="the limiter is for macOS")
def test_on_macos_a_limited_job_still_gets_signals(home: Home) -> None:
    home.run("config", "set", "limits.allowed", "true")
    process = home.start("run", "--cpus", "0.1", "--label", "x", *python("while True: pass"))
    until(in_state(home, "x", "running"))
    time.sleep(1.5)
    process.terminate()
    assert process.wait(timeout=10) == 128 + signal.SIGTERM


def test_a_command_that_is_missing_or_was_not_given(home: Home) -> None:
    assert home.run("run", "--", "no-such-program-here").returncode == 127
    assert home.run("run").returncode == 2
    assert home.run("run", "--mem", "much", "--", "true").returncode == 2


def test_memory_that_does_not_fit_is_waited_for_and_then_given_up(home: Home) -> None:
    done = home.run("run", "--mem", "900T", "--max-wait", "1", *python("print('ran')"))
    assert (done.returncode, done.stdout) == (75, "")
    assert "it needs" in done.stderr
    assert "nothing was started" in done.stderr
    assert home.run("run", "--mem", "1M", *python("print('ran')")).stdout == "ran\n"


def test_a_benchmark_gets_quiet_and_the_others_go_on_afterwards(home: Home) -> None:
    flag = home.root / "end"
    loop = (
        "import os, subprocess, sys, time\n"
        f"while not os.path.exists({str(flag)!r}):\n"
        "    subprocess.run([sys.executable, '-m', 'ballastd_coord', 'checkpoint'], check=True)\n"
        "    time.sleep(0.05)\n"
    )
    batch = home.start("run", "--label", "tests", *python(loop))
    until(in_state(home, "tests", "running"))
    seen = home.root / "seen"
    quiet = f"import os, time\nwhile not os.path.exists({str(seen)!r}): time.sleep(0.05)"
    bench = home.start("run", "--class", "benchmark", "--label", "bench", *python(quiet))
    until(in_state(home, "bench", "running"))
    assert home.jobs()["tests"]["state"] == "paused"
    late = home.start("run", "--label", "late", *python("print('ran')"))
    until(in_state(home, "late", "waiting"))
    assert "bench" in home.jobs()["late"]["why"]
    seen.touch()
    assert bench.wait(30) == 0
    assert late.communicate(timeout=30)[0] == "ran\n"
    until(in_state(home, "tests", "running"))
    flag.touch()
    assert batch.wait(30) == 0


def test_a_benchmark_does_not_start_next_to_a_job_that_goes_on(home: Home) -> None:
    home.start("run", "--label", "tests", *python("import time; time.sleep(60)"))
    until(in_state(home, "tests", "running"))
    done = home.run("run", "--class", "benchmark", "--max-wait", "1", *python("print('ran')"))
    assert (done.returncode, done.stdout) == (75, "")
    assert "tests" in done.stderr


def test_a_benchmark_may_run_batch_work_itself(home: Home) -> None:
    inner = "import subprocess, sys; sys.exit(subprocess.run([sys.executable, '-m',"
    inner += " 'ballastd_coord', 'run', '--max-wait', '1', '--', 'true']).returncode)"
    assert home.run("run", "--class", "benchmark", *python(inner)).returncode == 0


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGKILL])
def test_a_job_that_ends_in_any_way_leaves_the_list(home: Home, number: signal.Signals) -> None:
    mark = home.root / "child"
    code = f"import os, time; open({str(mark)!r}, 'w').write(str(os.getpid())); time.sleep(20)"
    process = home.start("run", "--label", "tests", *python(code))
    until(lambda: mark.exists() and mark.read_text() != "")
    until(in_state(home, "tests", "running"))
    process.send_signal(number)
    process.wait(30)
    assert home.jobs() == {}
    child = int(mark.read_text())
    if number is signal.SIGKILL:
        os.kill(child, signal.SIGKILL)
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
        assert process.returncode == 128 + number


def test_a_signal_ends_a_job_that_waits(home: Home) -> None:
    process = home.start("run", "--mem", "900T", "--label", "big", *python("print('ran')"))
    until(in_state(home, "big", "waiting"))
    process.terminate()
    assert process.communicate(timeout=30)[0] == ""
    assert process.returncode == 128 + signal.SIGTERM
    assert home.jobs() == {}


def test_no_argument_is_written_down_and_nobody_else_may_look(home: Home) -> None:
    home.start("run", "--", sys.executable, "-c", "import time; time.sleep(20)", "s3cret-value")
    until(lambda: len(home.jobs()) == 1)
    state = home.root / ".local" / "state" / "bcoord"
    kept = [path for path in state.rglob("*") if path.is_file()]
    assert len(kept) >= 2
    assert all("s3cret" not in path.read_text() for path in kept)
    assert all(path.stat().st_mode & 0o077 == 0 for path in [state, *state.rglob("*")])


ROOM = '{"pools": [{"pool": "main", "kind": "unified", "headroom_bytes": %d, "floor_bytes": 0}]}'


def test_ballastd_holds_the_memory_if_it_runs(home: Home) -> None:
    log = home.root / "log"
    home.ballast(
        f"""if [ "$1" = status ]; then echo '{ROOM % 2**30}'; exit 0; fi
echo "$@" >>{log}
while [ "$1" != -- ]; do shift; done
shift
exec "$@" """
    )
    code = "import os, sys; print(os.nice(0)); sys.exit(4)"
    done = home.run("run", "--mem", "512M", "--label", "tests", *python(code))
    assert (done.returncode, done.stdout.strip()) == (4, "19")
    first = f"reserve --pool main 536870912 --no-evict --label tests -- {sys.executable}"
    assert log.read_text().startswith(first)
    too_big = home.run("run", "--mem", "2G", "--max-wait", "1", *python("print('ran')"))
    assert too_big.returncode == 75
    assert "ballastd has room for 1.0 GiB" in too_big.stderr


def test_a_refusal_by_ballastd_is_waited_out(home: Home) -> None:
    mark = home.root / "asked"
    home.ballast(
        f"""if [ "$1" = status ]; then echo '{ROOM % 2**30}'; exit 0; fi
[ -e {mark} ] || {{ touch {mark}; exit 4; }}
while [ "$1" != -- ]; do shift; done
shift
exec "$@" """
    )
    done = home.run("run", "--mem", "1M", *python("print('ran')"))
    assert (done.returncode, done.stdout) == (0, "ran\n")
    assert "ballastd refused" in done.stderr


def test_disable_removes_what_enable_wrote_and_nothing_else(tmp_path: Path) -> None:
    home = Home(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    assert home.run("enable", "--skill", "claude-code", "--skill", "codex").returncode == 0
    skill = tmp_path / ".claude" / "skills" / "bcoord" / "SKILL.md"
    assert "bcoord run" in skill.read_text()
    skill.write_text("mine")
    assert "left alone" in home.run("disable").stdout
    assert skill.read_text() == "mine"
    skill.unlink()
    left = [path for path in sorted(tmp_path.rglob("*")) if path.is_file()]
    assert left == [path for path in before if path.is_file()]
    config = tmp_path / ".config" / "bcoord" / "config.toml"
    home.run("enable")
    config.write_text("[weights]\nbatch = 10\n")
    home.run("disable")
    assert config.with_suffix(".toml.off").read_text() == "[weights]\nbatch = 10\n"


def test_disable_removes_its_empty_directory_only(tmp_path: Path) -> None:
    home = Home(tmp_path)
    directory = tmp_path / ".config" / "bcoord"
    home.run("enable")
    assert home.run("disable").stdout == "off\n"
    assert not directory.exists()
    assert directory.parent.is_dir()
    assert home.run("disable").stdout == "it was off\n"
    assert home.run("enable").returncode == 0
    (directory / "notes").write_text("mine")
    home.run("disable")
    assert [path.name for path in directory.iterdir()] == ["notes"]


def test_enable_survives_a_disable_that_removes_the_directory(home: Home) -> None:
    """Both wait for the lock of a directory that the first of them may remove."""
    path = home.root / ".config/bcoord/config.toml"
    for _ in range(3):
        home.run("enable")
        holder = os.open(path.parent, os.O_RDONLY)
        fcntl.flock(holder, fcntl.LOCK_EX)
        waiting = [home.start("disable"), home.start("enable"), home.start("enable")]
        time.sleep(0.5)
        os.close(holder)
        said = [each.communicate(timeout=20) for each in waiting]
        assert [each.returncode for each in waiting] == [0, 0, 0], said
        assert path.parent.exists() == path.exists()


def test_status_in_plain_words(home: Home) -> None:
    text = home.run("status").stdout
    assert text.startswith("on\n")
    assert "jobs: none" in text
    assert "  batch: " in text
    assert "checked by the system" in text


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_a_checkpoint_that_is_ended_does_not_leave_its_job_paused(
    home: Home, number: signal.Signals
) -> None:
    mark = home.root / "end it"
    code = (
        "import os, subprocess, sys, time\n"
        "code = 0\n"
        "while code == 0:\n"
        "    p = subprocess.Popen([sys.executable, '-m', 'ballastd_coord', 'checkpoint'])\n"
        f"    while p.poll() is None and not os.path.exists({str(mark)!r}): time.sleep(0.05)\n"
        f"    if p.poll() is None: p.send_signal({int(number)})\n"
        "    code = p.wait()\n"
        "time.sleep(30)\n"
    )
    home.start("run", "--label", "tests", *python(code))
    until(in_state(home, "tests", "running"))
    home.start(
        "run", "--class", "benchmark", "--label", "late", *python("import time; time.sleep(30)")
    )
    until(in_state(home, "tests", "paused"))
    until(in_state(home, "late", "running"))
    assert home.jobs()["tests"]["state"] == "paused"
    mark.touch()
    until(in_state(home, "tests", "running"))
    assert home.jobs()["late"]["state"] == "running"


def test_a_job_that_a_batch_job_starts_does_not_wait_for_a_waiting_benchmark(home: Home) -> None:
    mark = home.root / "go"
    code = (
        "import os, subprocess, sys, time\n"
        f"while not os.path.exists({str(mark)!r}): time.sleep(0.05)\n"
        "c = [sys.executable, '-m', 'ballastd_coord', 'run', '--max-wait', '5', '--', 'true']\n"
        "sys.exit(subprocess.run(c).returncode)\n"
    )
    batch = home.start("run", "--label", "outer", *python(code))
    until(in_state(home, "outer", "running"))
    bench = home.start("run", "--class", "benchmark", "--label", "bench", "--", "true")
    until(in_state(home, "bench", "waiting"))
    mark.touch()
    assert batch.wait(30) == 0
    assert bench.wait(30) == 0


def test_a_file_that_is_no_text_is_kept(home: Home) -> None:
    path = home.root / ".config" / "bcoord" / "config.toml"
    path.write_bytes(b"\xff\xfe")
    assert home.run("disable").returncode == 0
    assert path.with_suffix(".toml.off").read_bytes() == b"\xff\xfe"


def test_a_link_to_a_skill_is_left_alone(home: Home) -> None:
    home.run("enable", "--skill", "codex")
    skill = home.root / ".codex" / "skills" / "bcoord" / "SKILL.md"
    mine = home.root / "mine.md"
    skill.replace(mine)
    skill.symlink_to(mine)
    assert "left alone" in home.run("disable").stdout
    assert skill.is_symlink()


def test_only_run_takes_a_command(home: Home) -> None:
    assert home.run("disable", "--", "--help").returncode == 2
    assert (home.root / ".config" / "bcoord" / "config.toml").exists()


def test_every_setting_can_be_changed_from_the_command_line(home: Home) -> None:
    path = home.root / ".config/bcoord/config.toml"
    default = path.read_bytes()
    wanted = {
        "weights.latency": "400",
        "weights.batch": "50",
        "weights.benchmark": "200",
        "memory.headroom": "4G",
        "wait.longest_s": "1.5",
        "queue.policy": "fifo",
        "queue.ageing_s": "60",
        "queue.ageing_boost": "2.5",
        "queue.default_tier": "background",
        "queue.critical_path": "false",
        "queue.backfill": "true",
        "limits.allowed": "true",
        "jobs.keep_s": "120",
        "jobs.keep_finished": "7",
        "jobs.active": "3",
        "jobs.output": "2M",
        "jobs.shown": "1K",
        "jobs.wait_s": "5",
        "jobs.grace_s": "2.5",
        "jobs.end_leftovers": "false",
        "jobs.harness": "none",
        "jobs.thread_env": "ONE,TWO",
        "jobs.wake": "true",
        "jobs.wake_command": "tell {thread} {message}",
        "jobs.notify": "say {id}",
        "jobs.webhook": "http://127.0.0.1:9/done",
        "jobs.webhook_remote": "true",
        "jobs.notify_attempts": "2",
        "jobs.notify_timeout_s": "3",
        "jobs.notify_pause_s": "0.5",
        "macos.batch": "background",
    }
    shown = home.run("config", "get").stdout
    assert [line.split(" = ")[0] for line in shown.splitlines()] == list(wanted)
    for key, value in wanted.items():
        done = home.run("config", "set", key, value)
        assert (done.returncode, done.stderr) == (0, "")
        assert home.run("config", "get", key).stdout == f"{value}\n"
    status = json.loads(home.run("status", "--json").stdout)
    assert status["weights"] == {"latency": 400, "batch": 50, "benchmark": 200}
    assert status["headroom_bytes"] == 4 * 2**30
    assert "weights.batch = 50  # default: 35" in home.run("config", "get").stdout
    for key in wanted:
        assert home.run("config", "reset", key).returncode == 0
    assert path.read_bytes() == default


def test_a_refused_change_leaves_the_file(home: Home) -> None:
    path = home.root / ".config/bcoord/config.toml"
    before = path.read_bytes()
    for arguments in (("weights.batch", "0"), ("wait.longest_s", "-1"), ("weights.other", "5")):
        assert home.run("config", "set", *arguments).returncode == 2
    assert path.read_bytes() == before
    path.write_text("[weights]\nbatch = 0\n")
    assert home.run("config", "get").returncode == 2
    assert home.run("config", "set", "weights.batch", "60").returncode == 0
    assert home.run("config", "get", "weights.batch").stdout == "60\n"


def test_a_change_does_not_turn_it_on(tmp_path: Path) -> None:
    home = Home(tmp_path)
    done = home.run("config", "set", "weights.batch", "50")
    assert (done.returncode, "bcoord enable" in done.stderr) == (2, True)
    assert not (tmp_path / ".config/bcoord").exists()
    assert not (tmp_path / ".local").exists()
    assert "off" in home.run("config", "get").stdout


def test_changes_at_the_same_time_are_all_kept(home: Home) -> None:
    keys = ("weights.latency", "weights.batch", "weights.benchmark", "wait.longest_s")
    changes = [home.start("config", "set", key, "77") for key in keys]
    assert [change.wait(timeout=30) for change in changes] == [0] * len(keys)
    assert [home.run("config", "get", key).stdout for key in keys] == ["77\n"] * len(keys)


def test_a_change_never_undoes_a_disable(home: Home) -> None:
    path = home.root / ".config/bcoord/config.toml"
    holder = os.open(path.parent, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    waiting = [home.start("config", "set", "weights.batch", "50"), home.start("disable")]
    time.sleep(1)
    assert [each.poll() for each in waiting] == [None, None]
    os.close(holder)
    codes = [each.wait(timeout=20) for each in waiting]
    assert codes[1] == 0
    assert codes[0] in (0, 2)
    assert not path.exists()


def test_a_link_that_leads_to_itself_is_an_error_in_words(tmp_path: Path) -> None:
    home = Home(tmp_path)
    path = tmp_path / ".config/bcoord/config.toml"
    path.parent.mkdir(parents=True)
    path.symlink_to(path)
    done = home.run("enable")
    assert (done.returncode, "Traceback" in done.stderr) == (2, False)
