"""The rules, the configuration and what is read from the system, without any process."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ballastd_coord import rules
from ballastd_coord.config import DEFAULT_TEXT, Config, ConfigError, load, size
from ballastd_coord.host import parse_family, parse_vm_stat
from ballastd_coord.registry import Job
from ballastd_coord.runner import ram_pool

GIB = 2**30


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


def test_the_figures_of_the_system() -> None:
    text = (
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        "Pages free:                               1000.\n"
        "Pages active:                             5000.\n"
        "Pages inactive:                           2000.\n"
        "Pages speculative:                         500.\n"
    )
    assert parse_vm_stat(text) == 3500 * 16384
    assert parse_vm_stat("something else") is None
    listing = " 10 1 5\n 11 10 100\n 12 11 300\n 13 1 900\n 14 14 7\n x y z\n"
    assert parse_family(listing, 10) == 300 * 1024
    assert parse_family(listing, 99) == 0


def test_the_pool_of_ballastd_that_programs_use() -> None:
    card = {"pool": "gpu0", "kind": "vram", "headroom_bytes": 9, "floor_bytes": 0}
    ram = {"pool": "ram", "kind": "ram", "headroom_bytes": 9, "floor_bytes": 2}
    assert ram_pool({"pools": [card, ram]}) == ("ram", 7)
    assert ram_pool({"pools": [card]}) is None
    assert ram_pool({"pools": [{**ram, "headroom_bytes": None}]}) is None
