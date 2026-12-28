"""The journal of what is paused or lowered, and the watchdog that reads it."""

from __future__ import annotations

import io
import subprocess
import sys
import threading
from pathlib import Path

from ballastd.guard import holds, watchdog
from ballastd.guard.model import ProcessKey
from ballastd.guard.synthetic import SyntheticGuardHost


def record(key: ProcessKey, boot: str = "synthetic") -> holds.Hold:
    return holds.Hold(key, boot, paused=True, lowered=True, previous={"nice": 0})


def test_saved_and_loaded_and_private(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    assert journal.load() == ((), None)
    records = (record(ProcessKey(5, 6)), record(ProcessKey(7, 8)))
    journal.save(records)
    assert journal.load() == (records, None)
    assert [each.name for each in tmp_path.iterdir()] == [holds.FILE_NAME]


def test_a_damaged_journal_is_moved_aside(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    for damaged in ("{", '[{"pid": 1}]', '{"a": 1}', "[" * 100_000):
        journal.path.write_text(damaged, encoding="utf-8")
        journal.path.chmod(0o600)
        records, problem = journal.load()
        assert records == ()
        assert problem is not None
        assert "damaged" in problem
        assert not journal.path.exists()


def test_release_undoes_the_last_first_and_keeps_what_failed() -> None:
    host = SyntheticGuardHost()
    first, second = host.spawn("a"), host.spawn("b")
    for key in (first, second):
        host.pause(key)
    gone = ProcessKey(1234, 1)
    host.calls.clear()
    host.refused.add(("resume", first.pid))
    records = [record(first), record(second), record(gone), record(second, "old boot")]
    left, problems = holds.release(records, host, host.boot_id())
    assert [each.key for each in left] == [first]
    assert len(problems) == 1
    assert [call.key for call in host.calls if call.action == "resume"] == [second]
    assert host.paused() == {first}


def _paused(tmp_path: Path) -> tuple[SyntheticGuardHost, Path]:
    host = SyntheticGuardHost()
    key = host.spawn("a")
    host.pause(key)
    path = tmp_path / holds.FILE_NAME
    holds.Journal(path).save([record(key)])
    return host, path


def test_the_watchdog_resumes_at_the_end_of_input(tmp_path: Path) -> None:
    host, path = _paused(tmp_path)
    assert watchdog.watch(path, host.host, io.BytesIO(b"\n\n")) == "end of input"
    assert not host.paused()


class _Silent(io.BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.done = threading.Event()

    def readline(self, size: int | None = -1) -> bytes:
        self.done.wait(1)
        return b""


def test_the_watchdog_resumes_after_silence_or_a_signal(tmp_path: Path) -> None:
    host, path = _paused(tmp_path)
    stream = _Silent()
    assert watchdog.watch(path, host.host, stream, timeout_s=0.05) == "no sign of life"
    assert not host.paused()
    stop = threading.Event()
    stop.set()
    assert watchdog.watch(path, host.host, stream, stop=stop) == "signal"
    stream.done.set()


def _python(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )


def test_the_daemon_side_of_the_watchdog(tmp_path: Path) -> None:
    code = "import sys; print('ready', flush=True); sys.stdin.read()"

    guardian = watchdog.Watchdog(tmp_path / "held", spawn=lambda _: _python(code))
    assert not guardian.alive()
    assert guardian.ensure()
    guardian.beat()
    assert guardian.alive()
    guardian.close()
    assert not guardian.alive()


def test_a_watchdog_that_is_not_ready_counts_as_none(tmp_path: Path) -> None:
    assert not watchdog.Watchdog(tmp_path / "held", spawn=lambda _: _python("pass")).ensure()


def test_a_priority_of_many_threads_is_read_again(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    previous = {f"nice:{thread}": thread % 5 for thread in range(200)}
    records = (holds.Hold(ProcessKey(5, 6), "b", lowered=True, previous=previous),)
    journal.save(records)
    assert journal.load() == (records, None)
