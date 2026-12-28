"""The guard's log: two files of bounded size."""

from __future__ import annotations

from pathlib import Path

import pytest

from ballastd.guard.log import GuardLog, scrub
from ballastd.guard.model import TreeKind
from ballastd.guard.wire import LogEntry, TreeView


def entry(number: int) -> LogEntry:
    return LogEntry(at=float(number), kind="problem", reason="x" * 100)


def test_rotates_and_reads_the_newest_across_both_files(tmp_path: Path) -> None:
    log = GuardLog(tmp_path, 4000)
    for number in range(100):
        log.write(entry(number), urgent=number % 10 == 0)
    assert log.path.stat().st_size <= 2000
    assert log.older.stat().st_size <= 2000
    found = log.entries(10)
    assert [each.at for each in found] == [float(n) for n in range(90, 100)]
    assert len(log.entries(1000)) < 40
    log.close()


def test_a_torn_last_line_does_not_damage_the_next(tmp_path: Path) -> None:
    log = GuardLog(tmp_path, 1_000_000)
    log.write(entry(1), urgent=True)
    log.close()
    with log.path.open("ab") as handle:
        handle.write(b'{"at": 2, "ki')
    again = GuardLog(tmp_path, 1_000_000)
    again.write(entry(3), urgent=True)
    assert [each.at for each in again.entries(10)] == [1.0, 3.0]
    again.close()


def test_a_failed_write_is_a_problem_and_nothing_else(tmp_path: Path) -> None:
    log = GuardLog(tmp_path / "missing", 1_000_000)
    log.write(entry(1), urgent=True)
    assert log.problem is not None
    assert log.entries(5) == ()


def test_a_lower_limit_counts_at_once_and_keeps_the_newest(tmp_path: Path) -> None:
    log = GuardLog(tmp_path, 40_000)
    for number in range(300):
        log.write(entry(number), urgent=False)
    log.resize(4000)
    assert log.path.stat().st_size + log.older.stat().st_size <= 4000
    assert log.entries(3)[-1].at == 299.0
    log.close()
    again = GuardLog(tmp_path, 2000)
    again.write(entry(300), urgent=True)
    assert again.path.stat().st_size + again.older.stat().st_size <= 2000
    assert again.entries(1)[0].at == 300.0
    again.close()


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("cannot read /srv/someone/app.py", "someone"),
        ("No such file: 'C:\\" + "Users\\someone\\a b'", "someone"),
        ("failed with HF_TOKEN=abc123 set", "abc123"),
        ("the header was Bearer abcdef", "abcdef"),
        ("key sk0123456789abcdefghijklmnop was refused", "sk0123456789"),
        ("run --api-key=hunter2", "hunter2"),
    ],
)
def test_free_text_loses_paths_and_secrets(tmp_path: Path, text: str, hidden: str) -> None:
    log = GuardLog(tmp_path, 1_000_000)
    log.write(LogEntry(at=1.0, kind="problem", reason=text), urgent=True)
    assert hidden not in log.path.read_text(encoding="utf-8")
    log.close()


def test_the_guards_own_texts_stay_as_they_are() -> None:
    for text in (
        "one tree always keeps running",
        "available_percent, compressor_percent, swap_disk_bytes",
        "it needs 40.0 GiB, more than the 32.0 GiB that guarded launches may take together",
        "process 4711 could not be paused: access denied",
    ):
        assert scrub(text) == text


def test_a_sample_with_trees_is_read_back(tmp_path: Path) -> None:
    tree = TreeView(
        pid=5,
        name="pytest",
        kind=TreeKind.TEST_RUNNER,
        processes=1,
        memory_bytes=1,
        guarded=False,
        lowered=False,
        paused=False,
        protected=None,
    )
    log = GuardLog(tmp_path, 1_000_000)
    log.write(LogEntry(at=1.0, kind="sample", trees=(tree,)), urgent=True)
    assert log.entries(5)[0].trees == (tree,)
    log.close()
