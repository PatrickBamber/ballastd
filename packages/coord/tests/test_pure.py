"""The rules, the configuration and what is read from the system, without any process."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, cast

import pytest

from ballastd_coord import harness, mcp, rules, runner, settings
from ballastd_coord.config import (
    DEFAULT_TEXT,
    Config,
    ConfigError,
    JobSettings,
    QueueSettings,
    load,
    parse,
    size,
)
from ballastd_coord.host import parse_family
from ballastd_coord.platforms import (
    FallbackNice,
    LinuxCgroup,
    MacosQos,
    Memory,
    detect,
    macos,
    named,
)
from ballastd_coord.queuepolicy import Rules
from ballastd_coord.registry import Job, Registry
from ballastd_coord.runner import ram_pool
from conftest import OLD_JOBS

GIB = 2**30
STOP: int = getattr(signal, "SIGSTOP", 0)
CONTINUE: int = getattr(signal, "SIGCONT", 0)
GROUP_OF: Callable[[int], int] = getattr(os, "getpgid", lambda pid: pid)
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="needs what only POSIX has")


def job(name: str, kind: str, state: str = "running", **more: Any) -> Job:
    return Job(id=name, kind=kind, name=name, state=state, **more)


def queue(jobs: list[Job], policy: str, **more: Any) -> list[str]:
    """Whose turn it is among those that wait."""
    fits = more.pop("fits", lambda _: False)
    turns = more.pop("turns", {})
    queued = Rules(policy, **more)
    return [
        each.name
        for each in jobs
        if each.state == "waiting"
        and rules.queue_reason(jobs, each, queued, turns=turns, now=100.0, fits=fits) is None
    ]


def waits(name: str, since: float, kind: str = "batch", **more: Any) -> Job:
    return job(name, kind, "waiting", since=since, memory_bytes=GIB, **more)


def test_the_queue_policy_orders_the_jobs_that_wait_for_memory() -> None:
    jobs = [
        waits("a", 10.0, thread="ann", priority=1, estimate_s=9.0, longest_s=900.0),
        waits("b", 20.0, thread="ann", priority=5, estimate_s=5.0),
        waits("c", 30.0, thread="bob", longest_s=100.0),
        job("d", "batch", "running", thread="ann", memory_bytes=GIB),
    ]
    assert queue(jobs, "first_fit") == ["a", "b", "c"]
    assert queue(jobs, "fifo") == ["a"]
    assert queue(jobs, "priority") == ["b"]
    assert queue(jobs, "shortest") == ["b"]
    assert queue(jobs, "fair_share") == ["c"]
    assert queue(jobs, "deadline") == ["c"]
    assert queue(jobs, "priority", ageing_s=85.0) == ["a"]
    assert queue(jobs, "fifo", backfill=True, fits=lambda one: one.name != "a") == ["a", "b"]
    assert queue(jobs[:3], "fair_share", turns={"ann": 99.0, "bob": 50.0}) == ["c"]
    reason = rules.queue_reason(
        jobs, jobs[2], Rules("fifo"), turns={}, now=100.0, fits=lambda _: False
    )
    assert reason == "others are ahead (fifo): a (a), b (b)"


def test_the_queue_leaves_classes_benchmarks_and_nested_jobs_alone() -> None:
    """A job that a running one started must not wait for one that waits for that memory."""
    jobs = [
        job("outer", "batch", "running", memory_bytes=GIB),
        waits("first", 10.0),
        waits("nested", 20.0, parent="outer"),
        waits("server", 30.0, "latency"),
        waits("quiet", 40.0, "benchmark"),
        job("light", "batch", "waiting", since=50.0),
        waits("second", 60.0),
    ]
    assert queue(jobs, "fifo") == ["first", "nested", "server", "quiet", "light"]


def test_a_job_whose_reservation_is_on_its_way_keeps_its_room() -> None:
    held: dict[str, Any] = {"memory_bytes": GIB, "held_by_ballastd": True}
    jobs = [
        job("reserving", "batch", "running", **held),
        job("began", "batch", "running", **held),
        job("alone", "batch", "running", memory_bytes=GIB),
        waits("next", 1.0),
        waits("mine", 2.0),
    ]
    assert rules.promised(jobs, jobs[4], lambda each: each.name == "began") == GIB
    assert rules.promised(jobs, jobs[0], lambda each: each.name == "began") == 0


def test_auto_follows_the_policy_of_ballastd() -> None:
    auto = QueueSettings()
    assert runner.policy_of(auto, None) == "first_fit"
    assert runner.policy_of(auto, {"pools": []}) == "first_fit"
    assert runner.policy_of(auto, {"queue": {"policy": "priority"}}) == "priority"
    for odd in ({"policy": "newer"}, {"policy": 3}, "text", None):
        assert runner.policy_of(auto, {"queue": odd}) == "first_fit"
    own = QueueSettings(policy="shortest")
    assert runner.policy_of(own, {"queue": {"policy": "priority"}}) == "shortest"


def test_the_last_turn_of_each_thread_is_remembered(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "state")
    with registry.locked():
        assert registry.turns() == {}
        for number in range(300):
            registry.note_turn(f"t{number}")
        assert len(registry.turns()) == 256
        assert "t299" in registry.turns()
        (tmp_path / "state" / "turns.json").write_text('{"a": 1, "b": "x", "c": NaN}')
        assert registry.turns() == {"a": 1.0}
        (tmp_path / "state" / "turns.json").write_text("[")
        assert registry.turns() == {}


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
        '[queue]\npolicy = "random"',
        "[queue]\npolicy = 3",
        "[queue]\nageing_s = -1",
        "[queue]\nageing_s = nan",
        "[queue]\nbackfill = 1",
        "[queue]\nother = 1",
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
    for kernel in ("", f"{size}\n50\n", f"{size}\n50\n3\n"):
        unread = macos.parse_memory(pages, kernel)
        assert (unread.available, unread.problem) == (3200 * 16384, None)
        assert "cannot be read" in str(unread.notice)
    nothing = macos.parse_memory("something else", "")
    assert (nothing.available, nothing.problem) == (None, None)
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


@pytest.fixture
def two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Two runners with one registry, and the entries of an older and a more important job."""
    config = Config(enabled=True)
    registry = Registry(tmp_path / "state")
    monkeypatch.setattr(runner, "load", lambda: config)
    request = runner.Request(kind="batch", command=("fake",), memory_bytes=8 * GIB)
    runs = [runner._Run(request, config, registry) for _ in range(2)]
    fields: dict[str, Any] = {"id": "", "kind": "batch", "memory_bytes": 8 * GIB}
    with registry.locked():
        old = registry.add(Job(name="old", **fields))
        new = registry.add(Job(name="new", priority=9, **fields))
        old.update(since=old.job.since - 1)
    yield runs, old, new
    old.close()
    new.close()


def said(policy: str, room: int) -> dict[str, Any]:
    pool = {"kind": "ram", "pool": "ram", "headroom_bytes": room * GIB, "floor_bytes": 0}
    return {"pools": [pool], "queue": {"policy": policy}}


def test_jobs_agree_on_the_order_while_ballastd_does_not_answer(two: Any) -> None:
    (first, second), old, new = two
    memory = Memory(available=99 * GIB)
    for each in (first, second):
        each.platform = SimpleNamespace(memory=lambda: memory)
    first.ballast = SimpleNamespace(status=lambda: said("priority", 0))
    second.ballast = SimpleNamespace(status=lambda: said("fifo", 0))
    first._reason(old)
    second._reason(new)
    first.ballast = second.ballast = SimpleNamespace(status=lambda: None)
    assert "fifo" in second._reason(new)[0]
    assert first._reason(old)[0] is None


def test_the_room_of_a_job_that_starts_during_the_look_is_not_given_twice(two: Any) -> None:
    (first, second), old, new = two
    old.update(state="running", held_by_ballastd=True)

    def status() -> dict[str, Any]:
        first._marker(old.job).touch()
        return said("fifo", 10)

    second.ballast = SimpleNamespace(status=status)
    assert "room for 2.0 GiB" in second._reason(new)[0]
    second.ballast = SimpleNamespace(status=lambda: said("fifo", 10))
    assert second._reason(new)[0] is None


def test_a_damaged_list_of_turns_is_left_out(tmp_path: Path) -> None:
    registry = Registry(tmp_path)
    text = json.dumps({"a": 10**400, "b": -1, "c": 5.0, "d": True})
    (tmp_path / "turns.json").write_text(text, encoding="utf-8")
    assert registry.turns() == {"c": 5.0}


@pytest.mark.parametrize("at", [10**400, -1, True, "now", None, float("nan"), 1.0])
def test_a_damaged_or_old_policy_is_left_out(tmp_path: Path, at: object) -> None:
    registry = Registry(tmp_path)
    registry.note_policy("fifo")
    assert registry.policy() == "fifo"
    text = json.dumps({"policy": "fifo", "at": at})
    (tmp_path / "policy.json").write_text(text, encoding="utf-8")
    assert registry.policy() is None


@pytest.mark.parametrize("policy", ["fifo", "priority", "shortest", "fair_share", "deadline"])
@pytest.mark.parametrize("limit", ["commit", "capacity"])
def test_a_job_that_can_never_fit_holds_nobody_up(two: Any, policy: str, limit: str) -> None:
    (_, second), old, new = two
    old.update(memory_bytes=20 * GIB, priority=10, estimate_s=1.0, longest_s=1.0)
    status = said(policy, 14)
    status["pools"][0]["capacity_bytes"] = (99 if limit == "commit" else 16) * GIB
    if limit == "commit":
        sizes = {"limit_bytes": 16 * GIB, "admissible_bytes": 14 * GIB, "floor_bytes": GIB}
        status["commit"] = {"enforced": True, **sizes}
    second.ballast = SimpleNamespace(status=lambda: status)
    assert second._reason(new)[0] is None


def test_a_long_queue_of_long_names_does_not_hide_a_job(tmp_path: Path) -> None:
    label = chr(0x1F600) * 60
    jobs = [replace(waits(label, float(at)), id=str(at)) for at in range(40)]
    reason = rules.queue_reason(
        jobs, jobs[-1], Rules("fifo"), turns={}, now=99.0, fits=lambda _: False
    )
    assert reason is not None
    assert reason.endswith(" and 36 more")
    registry = Registry(tmp_path / "state")
    long: dict[str, Any] = {
        "name": label,
        "thread": "t" * 512,
        "run_id": "r" * 512,
        "memory_bytes": GIB,
    }
    with registry.locked():
        entry = registry.add(Job(id="", kind="batch", **long))
        entry.update(why=reason * 9)
        assert [job.id for job in registry.jobs()] == [entry.job.id]
    entry.close()


@pytest.mark.parametrize("text", ["[" * 1500 + "]" * 1500, "[" * 99999, "\xff", "[]", "3", ""])
def test_notes_that_are_damaged_count_as_none(tmp_path: Path, text: str) -> None:
    registry = Registry(tmp_path)
    for name in ("turns.json", "policy.json"):
        (tmp_path / name).write_text(text, encoding="latin-1")
    assert (registry.turns(), registry.policy()) == ({}, None)


def found_programs(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    found = "ballastd_coord.harness.shutil.which"
    monkeypatch.setattr(found, lambda name: name if name in names else None)


def test_the_default_harness_uses_the_command_of_the_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found_programs(monkeypatch, "agent")
    settings_ = JobSettings(wake_command="agent send {thread} {message}", thread_env=("MINE",))
    made = harness.resolve(settings_)
    assert (made.name, made.problem) == ("command", "")
    assert made.identity.thread({"MINE": "t1", "T3CODE_THREAD_ID": "t2"}) == "t1"
    assert made.waker.wake("t1") == harness.Wake(("agent", "send", "{thread}", "{message}"))


def test_the_harness_none_wakes_nobody_whatever_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found_programs(monkeypatch, "agent")
    made = harness.resolve(JobSettings(harness="none", wake_command="agent {thread}"))
    assert (made.name, made.problem) == ("none", "")
    assert made.identity.thread({"BALLAST_OWNER_THREAD": "t1"}) == "t1"
    assert made.waker.wake("t1") == harness.Wake(problem="jobs.harness is none")


def test_the_t3_code_preset_reads_its_variable_first_and_ignores_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found_programs(monkeypatch, "t3", "agent")
    made = harness.resolve(JobSettings(harness="t3-code", wake_command="agent {thread}"))
    both = {"BALLAST_OWNER_THREAD": "neutral", "T3CODE_THREAD_ID": "t3"}
    assert made.identity.thread(both) == "t3"
    assert made.identity.thread({"BALLAST_OWNER_THREAD": "neutral"}) == "neutral"
    assert made.waker.wake("t3").argv == ("t3", "thread", "send", "{thread}", "{message}")


def test_a_harness_that_is_not_known_wakes_nobody_and_says_so() -> None:
    made = harness.resolve(JobSettings(harness="other", wake_command="agent {thread}"))
    assert "not known: other" in made.problem
    assert made.identity.thread({"BALLAST_OWNER_THREAD": "t1"}) == "t1"
    assert made.waker.wake("t1") == harness.Wake(problem=made.problem)


def test_the_first_variable_that_holds_an_identifier_names_the_thread() -> None:
    identity = harness.EnvironmentIdentity(("A", "B", "C"))
    assert identity.thread({"B": "two", "C": "three"}) == "two"
    for wrong in ("", "has space", "x" * 513, "line\nbreak"):
        assert identity.thread({"A": wrong, "C": "three"}) == "three"
    assert identity.thread({"D": "four"}) == ""


@pytest.mark.parametrize(
    ("template", "thread", "problem"),
    [
        ("", "t1", "no harness is set up"),
        ('agent "open', "t1", "cannot be read"),
        ("{thread} send", "t1", "begin with the name of a program"),
        ("agent-{id} send", "t1", "begin with the name of a program"),
        ("agent --to={thread}", "", "thread is not known"),
        ("missing {thread}", "t1", "was not found: missing"),
    ],
)
def test_a_command_that_cannot_wake_says_why(
    monkeypatch: pytest.MonkeyPatch, template: str, thread: str, problem: str
) -> None:
    found_programs(monkeypatch, "agent")
    wake = harness.CommandWaker(template).wake(thread)
    assert wake.argv == ()
    assert problem in wake.problem


def test_places_are_filled_once_and_not_inside_what_was_filled_in() -> None:
    places = {"thread": "{message}", "message": "{id} {thread}", "id": "7"}
    argv = ("p", "--to={thread}", "{message}", "{id}{id}", "{other}", "{}")
    filled = harness.filled(argv, places)
    assert filled == ["p", "--to={message}", "{id} {thread}", "77", "{other}", "{}"]


@pytest.mark.parametrize("name", ["", "T3-Code", "-x", "a b", "a_b", "x" * 65])
def test_a_harness_name_of_the_wrong_form_is_refused(name: str) -> None:
    with pytest.raises(ConfigError, match="harness"):
        parse(f'[jobs]\nharness = "{name}"\n')


def test_the_settings_of_an_earlier_build_keep_their_meaning() -> None:
    found = parse(OLD_JOBS).jobs
    assert found.harness == "command"
    assert found.thread_env == ("T3CODE_THREAD_ID",)
    assert found.wake_command == "t3 thread send {thread} {message}"
    assert not found.wake
    new = parse(DEFAULT_TEXT).jobs
    assert (new.harness, new.thread_env, new.wake_command) == (
        "command",
        ("BALLAST_OWNER_THREAD",),
        "",
    )


def asked(server: mcp.Server, method: str, params: object = None) -> dict[str, Any]:
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert reply is not None
    assert reply["id"] == 1
    return reply


@pytest.fixture
def no_process(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*arguments: object, **more: object) -> None:
        raise AssertionError("a process was started")

    monkeypatch.setattr("ballastd_coord.mcp.subprocess.run", refuse)


@pytest.mark.usefixtures("no_process")
def test_the_mcp_server_answers_what_needs_no_tool() -> None:
    server = mcp.Server()
    for version in mcp.PROTOCOL_VERSIONS:
        result = asked(server, "initialize", {"protocolVersion": version})["result"]
        assert result["protocolVersion"] == version
    unknown = asked(server, "initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert unknown["protocolVersion"] == mcp.PROTOCOL_VERSIONS[0]
    assert asked(server, "ping")["result"] == {}
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 1, "result": {}}) is None
    assert asked(server, "no/such")["error"]["code"] == -32601
    assert asked(server, "ping", [1])["error"]["code"] == -32602
    broken: list[object] = [
        [],
        {"id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": True, "method": "x"},
    ]
    for wrong in broken:
        reply = server.handle(wrong)
        assert reply is not None
        assert reply["error"]["code"] == -32600


@pytest.mark.usefixtures("no_process")
def test_the_mcp_server_offers_submit_only_if_allowed() -> None:
    for allowed in (False, True):
        server = mcp.Server(allow_submit=allowed)
        tools = asked(server, "tools/list")["result"]["tools"]
        assert ("submit_job" in {tool["name"] for tool in tools}) is allowed
        assert all(tool["inputSchema"]["additionalProperties"] is False for tool in tools)
    reply = asked(mcp.Server(), "tools/call", {"name": "submit_job", "arguments": {}})
    assert reply["error"]["code"] == -32602


@pytest.mark.usefixtures("no_process")
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_status", {"extra": 1}),
        ("get_job", {}),
        ("get_job", {"job_id": "--force"}),
        ("list_jobs", {"thread": "--mine x"}),
        ("list_jobs", {"thread": "-x"}),
        ("wait_job", {"job_id": "0" * 32, "timeout_s": 301}),
        ("wait_job", {"job_id": "0" * 32, "timeout_s": True}),
        ("get_output", {"job_id": "0" * 32, "max_bytes": 1.5}),
        ("submit_job", {"command": "true"}),
        ("submit_job", {"command": []}),
        ("submit_job", {"command": ["a\0b"]}),
        ("submit_job", {"command": ["true"], "class": "urgent"}),
        ("submit_job", {"command": ["true"], "wake": "yes"}),
        ("submit_job", {"command": ["true"], "cwd": "relative"}),
    ],
)
def test_the_mcp_server_refuses_wrong_arguments_before_anything_starts(
    tool: str, arguments: dict[str, Any]
) -> None:
    params = {"name": tool, "arguments": arguments}
    result = asked(mcp.Server(allow_submit=True), "tools/call", params)["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"]


def test_a_call_that_is_cancelled_before_it_began_never_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    ran: list[str] = []

    def bcoord(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        job = next(each for each in argv if each in ("1" * 32, "2" * 32, "3" * 32))
        ran.append(job[0])
        if job[0] == "1":
            assert release.wait(30)
        return subprocess.CompletedProcess(argv, 0, b"text", b"")

    def call(number: int) -> dict[str, Any]:
        params = {"name": "get_output", "arguments": {"job_id": str(number) * 32}}
        return {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}

    def messages() -> Iterator[bytes]:
        cancel = {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 2},
        }
        for message in (call(1), call(2), cancel, call(3)):
            yield json.dumps(message).encode() + b"\n"
        release.set()

    monkeypatch.setattr("ballastd_coord.mcp._WAITS", 0)
    monkeypatch.setattr("ballastd_coord.mcp._OTHERS", 1)
    monkeypatch.setattr("ballastd_coord.mcp.subprocess.run", bcoord)
    said = io.BytesIO()
    assert mcp.serve(allow_submit=False, reader=cast(IO[bytes], messages()), writer=said) == 0
    assert ran == ["1", "3"]
    assert [json.loads(line)["id"] for line in said.getvalue().splitlines()] == [1, 3]
