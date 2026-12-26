"""The rules, the configuration and what is read from the system, without any process."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from ballastd_coord import cli, host, notify, platforms, rules, runner, settings, supervisor
from ballastd_coord.config import DEFAULT_TEXT, Config, ConfigError, load, parse, size
from ballastd_coord.host import parse_family
from ballastd_coord.jobs import Jobs, Record
from ballastd_coord.platforms import (
    FallbackNice,
    LinuxCgroup,
    MacosQos,
    Memory,
    detect,
    macos,
    named,
)
from ballastd_coord.registry import Job
from ballastd_coord.runner import ram_pool

GIB = 2**30
STOP: int = getattr(signal, "SIGSTOP", 0)
CONTINUE: int = getattr(signal, "SIGCONT", 0)
GROUP_OF: Callable[[int], int] = getattr(os, "getpgid", lambda pid: pid)
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="needs what only POSIX has")


def job(name: str, kind: str, state: str = "running", **more: Any) -> Job:
    return Job(id=name, kind=kind, name=name, state=state, **more)


def test_the_file_that_enable_writes_holds_the_defaults(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(DEFAULT_TEXT)
    config = load(path)
    assert config == Config(enabled=True)
    assert config.weights["batch"] < 100 < config.weights["latency"]
    assert not config.limits_allowed
    assert not load(tmp_path / "none.toml").enabled


@pytest.mark.parametrize(
    "text",
    [
        "x = 1",
        "[weights]\nother = 1",
        "[weights]\nbatch = 0",
        "[weights]\nbatch = true",
        "[memory]\nheadroom = 2",
        '[memory]\nheadroom = "much"',
        "[wait]\nlongest_s = nan",
        "[wait]\nlongest_s = -1",
        "[limits]\nallowed = 1",
        "[macos]\nbatch = 1",
        '[macos]\nbatch = "fast"',
        "weights = 1",
        "[",
    ],
)
def test_a_wrong_configuration_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(ConfigError):
        load(path)


def test_sizes() -> None:
    assert [size(t) for t in ("2G", "512 MiB", "1.5g", "7", "1KB")] == [
        2 * GIB,
        512 * 2**20,
        3 * 2**29,
        7,
        1024,
    ]
    for bad in ("", "G", "-1G", "1X", "1e3"):
        with pytest.raises(ValueError, match="no size"):
            size(bad)


def test_a_benchmark_waits_for_batch_jobs_and_holds_back_new_ones() -> None:
    batch, bench = job("tests", "batch"), job("bench", "benchmark", "waiting")
    new = job("new", "batch", "waiting")
    assert "tests" in str(rules.turn_reason([batch, bench], bench))
    assert "bench" in str(rules.turn_reason([batch, bench, new], new))
    assert "bench" in str(rules.must_pause([batch, bench], "tests"))
    assert rules.turn_reason([job("tests", "batch", "paused"), bench], bench) is None
    assert rules.turn_reason([job("chat", "latency"), bench], bench) is None
    assert rules.turn_reason([bench, job("chat", "latency")], job("chat", "latency")) is None
    assert rules.must_pause([batch], "tests") is None


def test_benchmarks_take_turns_in_order() -> None:
    first = job("one", "benchmark", "waiting", since=1.0)
    second = job("two", "benchmark", "waiting", since=2.0)
    assert rules.turn_reason([first, second], first) is None
    assert "one" in str(rules.turn_reason([first, second], second))
    running = job("two", "benchmark", since=2.0)
    assert "two" in str(rules.turn_reason([first, running], first))


def test_a_job_never_waits_for_what_started_it_nor_for_what_it_started() -> None:
    bench = job("bench", "benchmark")
    inner = job("inner", "batch", "waiting", parent="bench")
    assert rules.turn_reason([bench, inner], inner) is None
    script = job("script", "batch")
    nested = job("nested", "benchmark", "waiting", parent="script")
    assert rules.turn_reason([script, nested], nested) is None
    assert rules.must_pause([script, nested], "script") is None
    loop = [job("a", "batch", parent="b"), job("b", "batch", parent="a")]
    assert rules.family(loop, "a") == {"a", "b"}


def test_scripts_that_start_jobs_themselves_never_wait_in_a_circle() -> None:
    script = job("script", "batch")
    waits = job("bench", "benchmark", "waiting", since=1.0)
    inner = job("inner", "batch", "waiting", parent="script", since=2.0)
    assert rules.turn_reason([script, waits, inner], inner) is None
    assert "script" in str(rules.turn_reason([script, waits, inner], waits))
    paused = job("inner", "batch", "paused", parent="script")
    assert rules.turn_reason([script, waits, paused], waits) is None
    other = job("other", "batch")
    one = job("one", "benchmark", "waiting", parent="script", since=1.0)
    two = job("two", "benchmark", "waiting", parent="other", since=2.0)
    assert rules.turn_reason([script, other, one, two], one) is None
    assert "one" in str(rules.turn_reason([script, other, one, two], two))


def test_what_belongs_to_a_benchmark_does_not_pause_for_another() -> None:
    first, second = job("one", "benchmark"), job("two", "benchmark", "waiting")
    inner = job("inner", "batch", parent="one")
    assert rules.must_pause([first, second, inner], "inner") is None
    assert rules.must_pause([first, second, inner], "one") is None


def test_memory_that_was_promised_is_not_free() -> None:
    mine = job("mine", "batch", "waiting", memory_bytes=4 * GIB)
    other = job("other", "batch", memory_bytes=6 * GIB, pid=7)
    assert rules.memory_reason([mine], mine, 7 * GIB, 2 * GIB, lambda _: 0) is None
    reason = rules.memory_reason([mine, other], mine, 10 * GIB, 2 * GIB, lambda _: GIB)
    assert reason == (
        "it needs 4.0 GiB, but 10.0 GiB are free, 5.0 GiB promised to other jobs, "
        "and 2.0 GiB stay free"
    )
    assert rules.memory_reason([mine, other], mine, 7 * GIB, 2 * GIB, lambda _: 9 * GIB) is None
    held = job("other", "batch", memory_bytes=6 * GIB, held_by_ballastd=True)
    assert rules.memory_reason([mine, held], mine, 7 * GIB, 2 * GIB, lambda _: 0) is None


def test_the_memory_of_macos() -> None:
    pages = (
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        "Pages free:                               1000.\n"
        "Pages active:                             5000.\n"
        "Pages inactive:                           4000.\n"
        "Pages speculative:                         500.\n"
        "Pages purgeable:                           200.\n"
        '"Translation faults":                 123456789.\n'
        "File-backed pages:                        2000.\n"
        "Anonymous pages:                          7000.\n"
    )
    size = 100_000 * 16384
    assert macos.parse_memory(pages, f"{size}\n50\n1\n") == Memory(3200 * 16384)
    assert macos.parse_memory(pages, f"{size}\n2\n1\n") == Memory(2000 * 16384)
    assert macos.parse_memory(pages, "") == Memory(3200 * 16384)
    assert macos.parse_memory("something else", "") == Memory()
    for level, word in ((2, "warning"), (4, "critical")):
        found = macos.parse_memory(pages, f"{size}\n50\n{level}\n")
        assert word in str(found.problem)


def test_the_limiter_of_macos_reads_and_reckons() -> None:
    listing = "  7   0:01.50\n  7   1:00.25\n 8 9:00.00\n  7 1:00:00.00\n 7 x\n"
    assert macos.group_seconds(listing, 7) == 1.5 + 60.25 + 3600
    assert macos.share(2.0, used_s=4.0, ran_s=0.5) == 0.25
    assert macos.share(2.0, used_s=0.5, ran_s=0.5) == 1.0
    assert macos.share(0.01, used_s=8.0, ran_s=0.5) == 0.02
    assert macos.share(1.0, used_s=-3.0, ran_s=0.5) is None
    assert macos.group_seconds("7 1-02:03:04\n", 7) == 86400 + 7384
    assert macos.share(0.5, used_s=0.0, ran_s=0.03) == 1.0
    assert macos.share(0.1, used_s=0.0, ran_s=0.01) == pytest.approx(0.1)


class Simulated:
    """A clock that only moves when somebody waits, and a job that ends at a set time."""

    pid = 7

    def __init__(self, lasts: float) -> None:
        self.now, self.lasts = 0.0, lasts

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def wait(self, timeout: float) -> int:
        self.now += timeout
        if self.now < self.lasts:
            raise subprocess.TimeoutExpired("job", timeout)
        return 0


def limited(monkeypatch: pytest.MonkeyPatch, per_look: float, lasts: float) -> list[object]:
    """What a limiter of half a processor does with a job that uses so much between two looks."""
    job = Simulated(lasts)
    did: list[object] = []
    used = iter(each * per_look for each in range(1000))

    def look(_: int) -> float:
        did.append("look")
        return next(used)

    monkeypatch.setattr("os.cpu_count", lambda: 8)
    monkeypatch.setattr(macos.DutyCycle, "_send", staticmethod(lambda _, sent: did.append(sent)))
    monkeypatch.setattr(macos, "time", job)
    assert macos.DutyCycle(0.5, look).watch(cast("subprocess.Popen[bytes]", job)) == 0
    return did


@POSIX_ONLY
def test_the_limiter_pauses_a_busy_job_and_looks_while_it_is_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did = limited(monkeypatch, 2.0, 2.2)
    sent = [each for each in did if each != "look"]
    assert len(sent) >= 10
    assert sent == [STOP, CONTINUE] * (len(sent) // 2)
    later = [at for at, each in enumerate(did) if each == "look"][2:]
    assert later
    assert all(did[at - 1] == STOP for at in later)


@POSIX_ONLY
def test_the_limiter_leaves_an_idle_job_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    did = limited(monkeypatch, 0.0, 1.8)
    assert did.count(STOP) == did.count(CONTINUE) > 0
    assert did[-2:] == ["look", "look"]
    assert STOP not in did[did.index("look", 1) + 1 :]


@POSIX_ONLY
def test_a_limit_never_pauses_ballast_reserve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    groups: list[int] = []

    class Watches:
        def watch(self, process: subprocess.Popen[bytes]) -> int:
            groups.append(GROUP_OF(process.pid))
            return process.wait()

    monkeypatch.setattr(MacosQos, "limiter", lambda *_: Watches())
    marker = str(tmp_path / "started")
    given = [marker, "macos-qos", "-", "100", "0.5", sys.executable, "-c", "raise SystemExit(5)"]
    assert runner.child(given) == 5
    assert len(groups) == 1
    assert groups[0] != GROUP_OF(0)
    assert Path(marker).exists()


def test_a_backend_is_found_by_its_name() -> None:
    for backend in (LinuxCgroup, MacosQos, FallbackNice):
        assert isinstance(named(backend.name), backend)


def test_every_platform_says_what_a_class_gets(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(enabled=True)
    assert "utility QoS" in MacosQos().gives("batch", config)
    assert "efficiency cores" in MacosQos().gives("batch", Config(macos_batch="background"))
    assert MacosQos().gives("latency", config) == "default QoS"
    assert MacosQos().treatment("batch", config) == "utility"
    assert parse("").macos_batch == parse(DEFAULT_TEXT).macos_batch == "utility"
    assert "weight 35" in LinuxCgroup().gives("batch", config)
    assert FallbackNice().gives("batch", config) == "nice 19"
    with pytest.raises(OSError, match="needs macOS"):
        FallbackNice().prefix(100, 1.0)
    monkeypatch.setattr(LinuxCgroup, "works", lambda: False)
    names = [detect(system).name for system in ("darwin", "linux", "freebsd14")]
    assert names == ["macos-qos", "fallback-nice", "fallback-nice"]


@POSIX_ONLY
def test_what_a_process_does_to_itself_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int, int]] = []
    monkeypatch.setattr("os.setpriority", lambda *given: calls.append(given))
    mac = MacosQos()
    assert mac.become("background", ["x"]) == ["x"]
    assert calls == [(4, 0, 0x1000), (0, 0, 19)]
    calls.clear()
    assert mac.become("utility", ["x"])[-3:] == ["-c", "utility", "x"]
    assert calls == [(4, 0, 0), (0, 0, 19)]
    calls.clear()
    assert mac.become("default", ["x"]) == ["x"]
    assert calls == [(4, 0, 0)]


def test_the_family_of_a_process() -> None:
    listing = " 10 1 5\n 11 10 100\n 12 11 300\n 13 1 900\n 14 14 7\n x y z\n"
    assert parse_family(listing, 10) == 300 * 1024
    assert parse_family(listing, 99) == 0


def test_the_pool_of_ballastd_that_programs_use() -> None:
    card = {"pool": "gpu0", "kind": "vram", "headroom_bytes": 9, "floor_bytes": 0}
    ram = {"pool": "ram", "kind": "ram", "headroom_bytes": 9, "floor_bytes": 2}
    assert ram_pool({"pools": [card, ram]}) == ("ram", 7)
    assert ram_pool({"pools": [card]}) is None
    assert ram_pool({"pools": [{**ram, "headroom_bytes": None}]}) is None


def test_a_setting_changes_and_all_else_stays() -> None:
    text = DEFAULT_TEXT.replace("batch = 35", "batch = 35  # mine")
    changed = settings.replaced(text, "weights.batch", "50")
    assert changed == text.replace("batch = 35  # mine", "batch = 50  # mine")
    assert settings.replaced(changed, "weights.batch", "35") == text
    assert parse(settings.replaced(text, "memory.headroom", '"4G"')).headroom_bytes == 4 * GIB
    assert settings.values(changed)["weights.batch"] == 50


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# only a comment",
        "[weights]",
        "[weights]\n# batch = 1\nlatency = 5",
        "[weights]\r\nbatch = 7\r\n",
        "[weights]\r\nlatency = 7\r\n",
        "[weights] # c\r\nlatency = 7\r\n",
        "[wait]\r\nlongest_s = 1\r\n",
        "[ weights ] # x\r\nbatch = 7\r\n\r\n[wait]\r\nlongest_s = 1\r\n",
        "[wait]\nlongest_s = 1\n[weights]\n\tbatch=7#x",
    ],
)
def test_a_setting_finds_its_place_in_any_file(text: str) -> None:
    before = settings.values(text)
    changed = settings.replaced(text, "weights.batch", "50")
    assert settings.values(changed) == {**before, "weights.batch": 50}
    assert "\n" not in changed.replace("\r\n", "") or "\r\n" not in text


@pytest.mark.parametrize(
    "text",
    [
        "weights = { batch = 7 }",
        "weights.batch = 7",
        '[weights]\n"batch" = 7',
        '["weights"]\nbatch = 35',
        '[memory]\nheadroom = """\n2G"""',
    ],
)
def test_a_file_that_it_cannot_change_safely_is_left_alone(text: str) -> None:
    key = "memory.headroom" if "memory" in text else "weights.batch"
    with pytest.raises(ConfigError, match="edit it by hand"):
        settings.replaced(text, key, '"3G"' if "memory" in text else "50")


@pytest.mark.parametrize(
    ("key", "typed"),
    [
        ("weights.batch", "0"),
        ("weights.batch", "2.5"),
        ("weights.batch", "true"),
        ("weights.batch", "5\nlatency = 1"),
        ("weights.batch", "5 # x"),
        ("weights.batch", "[5]"),
        ("weights.batch", ""),
        ("memory.headroom", "much"),
        ("memory.headroom", '2G"\nx = "'),
        ("wait.longest_s", "-1"),
        ("wait.longest_s", "nan"),
        ("limits.allowed", "yes"),
        ("limits.allowed", "1"),
        ("macos.batch", "fast"),
    ],
)
def test_a_wrong_value_is_refused_as_in_the_file(key: str, typed: str) -> None:
    with pytest.raises(ConfigError):
        settings.replaced(DEFAULT_TEXT, key, settings.literal(key, typed))


@POSIX_ONLY
def test_a_file_is_written_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, link = tmp_path / "real.toml", tmp_path / "config.toml"
    real.write_text("old")
    real.chmod(0o640)
    link.symlink_to(real)
    settings.write(link, "new")
    assert (link.is_symlink(), real.read_text()) == (True, "new")
    assert real.stat().st_mode & 0o777 == 0o640

    def full(_: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("os.fsync", full)
    with pytest.raises(OSError, match="disk full"):
        settings.write(link, "newer")
    assert real.read_text() == "new"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["config.toml", "real.toml"]


SINCE = "Mon Jan  1 00:00:00 2001"
JOB = "0" * 32


def done(code: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ps"], code, out, err)


class System:
    """The processes of a made-up computer, as ``ps``, ``/proc`` and signals show them."""

    def __init__(self) -> None:
        self.sessions: dict[int, int] = {}
        self.environments: dict[int, str] = {}
        self.broken = ""
        self.hidden: set[int] = set()
        self.unreadable: set[int] = set()
        self.refused: dict[int, type[OSError]] = {}
        self.renamed: set[int] = set()
        self.signals: list[tuple[int, int]] = []

    def getsid(self, pid: int) -> int:
        if pid in self.refused:
            raise self.refused[pid]
        return self.sessions.get(pid, 1)

    def start(self, pid: int, session: int, job: str = JOB) -> None:
        self.sessions[pid] = session
        self.environments[pid] = f"BCOORD_ASYNC_JOB={job}"

    def ps(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        listing = "-A" in argv
        raised: dict[str, Exception] = {
            "missing": FileNotFoundError("ps"),
            "timeout": subprocess.TimeoutExpired(argv, 10),
            "undecodable": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
        }
        if self.broken in raised:
            raise raised[self.broken]
        if self.broken == "error" or (self.broken == "listing" and listing):
            return done(2, err="ps: cannot")
        if self.broken == "empty listing" and listing:
            return done(1)
        if listing:
            rows = {1: 0, **dict.fromkeys(self.sessions, 1)}
            return done(0, "".join(f"{pid} {parent} S\n" for pid, parent in rows.items()))
        return self._one(argv, int(argv[-1]))

    def _one(self, argv: list[str], pid: int) -> subprocess.CompletedProcess[str]:
        if pid not in self.sessions:
            return done(1)
        if "lstart=" in argv:
            return done(0, f"S {SINCE}\n")
        if "-E" in argv and pid in self.unreadable:
            return done(2, err="ps: cannot")
        if "-E" not in argv:
            return done(0, "worker: busy\n" if pid in self.renamed else "sleep 60\n")
        return done(0, f"sleep 60 {'' if pid in self.hidden else self.environments[pid]}\n")

    def kill(self, pid: int, number: int) -> None:
        if pid not in self.sessions:
            raise ProcessLookupError
        self.signals.append((pid, number))


@pytest.fixture
def system(monkeypatch: pytest.MonkeyPatch) -> System:
    made = System()
    monkeypatch.setattr(subprocess, "run", made.ps)
    monkeypatch.setattr(os, "kill", made.kill)
    monkeypatch.setattr(os, "getsid", made.getsid, raising=False)
    if sys.platform == "win32":
        monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
        monkeypatch.setattr(signal, "SIGHUP", 1, raising=False)
    return made


def environments_from(monkeypatch: pytest.MonkeyPatch, system: System, source: str) -> None:
    """Has ``bcoord`` read environments from ``/proc`` as on Linux, or from ``ps`` as on macOS."""
    exists, read_bytes = Path.exists, Path.read_bytes

    def there(self: Path) -> bool:
        return source == "proc" if self.as_posix() == "/proc/self/environ" else exists(self)

    def content(self: Path) -> bytes:
        parts = self.as_posix().split("/")
        if parts[1:2] != ["proc"] or parts[-1] != "environ":
            return read_bytes(self)
        pid = int(parts[2])
        if pid not in system.sessions:
            raise FileNotFoundError(self)
        if pid in system.unreadable | system.hidden:
            raise PermissionError(self)
        return f"PATH=/bin\0{system.environments[pid]}\0".encode()

    monkeypatch.setattr(Path, "exists", there)
    monkeypatch.setattr(Path, "read_bytes", content)


class Kept(Jobs):
    """One job whose supervisor is gone, kept in memory so that no lock of POSIX is needed."""

    def __init__(self, directory: Path, grace_s: float = 0.1) -> None:
        super().__init__(directory, grace_s)
        self.directory(JOB).mkdir(parents=True)
        self.record = Record(id=JOB, runner=100, runner_began=SINCE)

    def read(self, job_id: str) -> Record:
        return self.record

    def alive(self, job_id: str) -> bool:
        return False

    def write(self, record: Record) -> None:
        self.record = record


@pytest.mark.parametrize(
    "broken", ["missing", "timeout", "undecodable", "error", "listing", "empty listing"]
)
def test_a_ps_that_fails_never_counts_a_job_as_gone(
    system: System, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str
) -> None:
    environments_from(monkeypatch, system, "proc")
    store = Kept(tmp_path)
    system.start(101, 100)
    system.broken = broken
    for _ in range(2):
        found = store.settled(JOB)
        assert (found.finished, found.reason) == (False, "ps_unavailable")
    assert system.signals == []
    system.broken = ""
    assert not store.settled(JOB).finished
    assert system.signals == [(101, signal.SIGTERM)]
    del system.sessions[101]
    assert store.settled(JOB).state == "lost"


def test_after_ps_failed_an_orphan_is_asked_before_it_is_forced(
    system: System, tmp_path: Path
) -> None:
    store = Kept(tmp_path)
    system.start(100, 100)
    system.broken = "listing"
    assert store.settled(JOB).reason == "ps_unavailable"
    time.sleep(0.4)
    system.broken = ""
    store.settled(JOB)
    assert system.signals == [(100, signal.SIGTERM)]


def test_the_time_to_end_a_job_does_not_run_while_ps_fails(system: System, tmp_path: Path) -> None:
    ending = supervisor._Ending(tmp_path, 100, 0.1)
    system.start(100, 100)
    system.broken = "listing"
    with contextlib.suppress(Exception):
        ending.step()
    time.sleep(0.4)
    system.broken = ""
    ending.step()
    assert system.signals == [(100, signal.SIGTERM)]


@pytest.mark.parametrize("source", ["proc", "ps"])
@pytest.mark.parametrize("why", ["unreadable", "hidden"])
def test_a_process_that_cannot_be_told_keeps_the_job_and_gets_no_signal(
    system: System, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str, why: str
) -> None:
    environments_from(monkeypatch, system, source)
    store = Kept(tmp_path)
    system.start(101, 100)
    system.start(102, 100)
    system.start(103, 100, "another")
    getattr(system, why).add(102)
    for _ in range(2):
        found = store.settled(JOB)
        assert (found.finished, found.reason) == (False, "environment_unreadable")
    assert {pid for pid, _ in system.signals} == {101}
    del system.sessions[101]
    assert not store.settled(JOB).finished
    del system.sessions[102]
    assert store.settled(JOB).state == "lost"
    assert {pid for pid, _ in system.signals} == {101}


def test_a_process_whose_session_cannot_be_read_is_not_counted_as_gone(
    system: System, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    environments_from(monkeypatch, system, "proc")
    store = Kept(tmp_path)
    system.start(101, 100)
    system.refused[101] = PermissionError
    found = store.settled(JOB)
    assert (found.finished, found.reason) == (False, "ps_unavailable")
    assert system.signals == []


def test_a_process_that_ends_while_it_is_listed_changes_nothing(
    system: System, tmp_path: Path
) -> None:
    store = Kept(tmp_path)
    system.start(200, 200)
    system.refused[200] = ProcessLookupError
    assert store.settled(JOB).state == "lost"


def test_a_command_that_changes_while_it_is_looked_at_keeps_the_job(
    system: System, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    environments_from(monkeypatch, system, "ps")
    store = Kept(tmp_path)
    system.start(101, 100)
    system.hidden.add(101)
    system.renamed.add(101)
    found = store.settled(JOB)
    assert (found.finished, found.reason) == (False, "environment_unreadable")
    assert system.signals == []


@pytest.mark.parametrize("broken", ["error", "listing"])
def test_a_watchdog_waits_until_ps_answers(
    system: System, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str
) -> None:
    store = Kept(tmp_path)
    system.start(101, 100)
    system.broken = broken
    seen: list[tuple[str, str]] = []

    def sleep(_: float) -> None:
        seen.append((store.record.state, store.record.reason))
        if len(seen) == 3:
            system.broken = ""
        if system.signals:
            system.sessions.clear()

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    monkeypatch.setattr(os, "dup2", lambda *_: None)
    watchdog = object.__new__(supervisor._Watchdog)
    watchdog._store, watchdog._id = store, JOB
    watchdog._notifier = notify.Notifier(notify.Plan())
    watchdog._grace_s, watchdog._end_leftovers = 0.1, True
    reader, writer = os.pipe()
    os.write(writer, f"100 {SINCE}\n".encode())
    os.close(writer)
    watchdog._watch(reader)
    assert seen[:3] == [("queued", "ps_unavailable")] * 3
    assert system.signals[0][0] == 101
    assert store.record.state == "lost"


def test_memory_that_cannot_be_read_holds_back_a_job_that_names_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    backend = platforms.named("windows-priority" if sys.platform == "win32" else "fallback-nice")
    monkeypatch.setattr(type(backend), "memory", lambda _: Memory())
    monkeypatch.setattr(platforms, "detect", lambda: backend)
    monkeypatch.setattr(host.Ballast, "status", lambda _: None)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("PYTHONPATH", str(Path(host.__file__).parents[1]))
    monkeypatch.delenv("BCOORD_JOB", raising=False)
    (tmp_path / "config" / "bcoord").mkdir(parents=True)
    (tmp_path / "config" / "bcoord" / "config.toml").write_text(DEFAULT_TEXT)
    marker = tmp_path / "ran"
    code = f"open({str(marker)!r}, 'w').close()"
    command = ["--", sys.executable, "-c", code]
    found = cli.main(["run", "--mem", "1G", "--max-wait", "0.3", *command])
    assert (found, marker.exists()) == (75, False)
    assert "cannot be read" in capsys.readouterr().err
    assert cli.main(["run", "--max-wait", "0.3", *command]) == 0
    assert marker.exists()
