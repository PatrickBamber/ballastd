"""The guard's log: two files of bounded size."""

from __future__ import annotations

from pathlib import Path

from ballastd.guard.log import GuardLog
from ballastd.guard.wire import LogEntry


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
