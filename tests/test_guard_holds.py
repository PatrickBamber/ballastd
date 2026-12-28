"""The journal of what is paused or lowered, and the watchdog that reads it."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ballastd import hostos
from ballastd.guard import holds, watchdog
from ballastd.guard.model import ProcessKey
from ballastd.guard.platforms import host_for_this_system
from ballastd.guard.synthetic import SyntheticGuardHost


def record(key: ProcessKey, boot: str = "synthetic") -> holds.Hold:
    return holds.Hold(key, boot, paused=True, lowered=True, previous={"nice": 0})


def test_saved_and_loaded_and_private(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    assert journal.load() == ((), None)
    records = (record(ProcessKey(5, 6)), record(ProcessKey(7, 8)))
    journal.save(records)
    assert journal.load() == (records, None)
    assert sorted(each.name for each in tmp_path.iterdir()) == [holds.FILE_NAME, holds.LOCK_NAME]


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


def _watch(
    path: Path,
    host: SyntheticGuardHost,
    stream: io.BytesIO | None = None,
    *,
    owner: str | None = None,
    **more: Any,
) -> str:
    """The watchdog of ``owner``, or of whoever has the journal when it begins."""
    if owner is None:
        lock = path.with_name(holds.LOCK_NAME)
        owner = lock.read_text(encoding="ascii") if lock.exists() else "nobody"
    return watchdog.watch(path, host.host, stream or io.BytesIO(b""), owner, **more)


def test_the_watchdog_resumes_at_the_end_of_input(tmp_path: Path) -> None:
    host, path = _paused(tmp_path)
    assert _watch(path, host, io.BytesIO(b"\n\n")) == "end of input"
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
    assert _watch(path, host, stream, timeout_s=0.05) == "no sign of life"
    assert not host.paused()
    stop = threading.Event()
    stop.set()
    assert _watch(path, host, stream, stop=stop) == "signal"
    stream.done.set()


def _python(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )


def test_the_daemon_side_of_the_watchdog(tmp_path: Path) -> None:
    code = "import sys; print('ready', flush=True); sys.stdin.read()"

    guardian = watchdog.Watchdog(tmp_path / "held", "owner", spawn=lambda *_: _python(code))
    assert not guardian.alive()
    assert guardian.ensure()
    guardian.beat()
    assert guardian.alive()
    guardian.close()
    assert not guardian.alive()


def test_a_watchdog_that_is_not_ready_counts_as_none(tmp_path: Path) -> None:
    assert not watchdog.Watchdog(
        tmp_path / "held", "owner", spawn=lambda *_: _python("pass")
    ).ensure()


def test_a_priority_of_many_threads_is_read_again(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    previous = {f"nice:{thread}": thread % 5 for thread in range(200)}
    records = (holds.Hold(ProcessKey(5, 6), "b", lowered=True, previous=previous),)
    journal.save(records)
    assert journal.load() == (records, None)


def _big(number: int, threads: int) -> holds.Hold:
    previous = {f"nice:{thread}": 0 for thread in range(threads)}
    return holds.Hold(ProcessKey(10 + number, 1), "b", lowered=True, previous=previous)


def test_the_journal_never_grows_beyond_what_it_reads(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    small = (record(ProcessKey(5, 6)),)
    journal.save(small)
    with pytest.raises(OSError, match="too much"):
        journal.save([_big(number, 8000) for number in range(30)])
    with pytest.raises(OSError, match="threads"):
        journal.save([_big(0, 9000)])
    assert journal.load() == (small, None)


def test_a_journal_at_its_limit_can_still_shrink(tmp_path: Path) -> None:
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    records: list[holds.Hold] = []

    def fill() -> None:
        while len(records) < 300:
            previous = {f"nice:{n}": 0 for n in range(900)}
            key = ProcessKey(10 + len(records), 1)
            records.append(replace(record(key), previous=previous))
            journal.save(records)

    with pytest.raises(OSError, match="too much"):
        fill()
    records.pop()
    released = [replace(each, paused=False, lowered=False) for each in records]
    journal.save(released)
    assert journal.load() == (tuple(released), None)


def test_a_record_of_a_lowered_process_covers_what_it_started() -> None:
    host = SyntheticGuardHost()
    parent = host.spawn("a")
    host.lower(parent, nice=True)
    child = host.spawn("b", parent=parent)
    grandchild = host.spawn("c", parent=child)
    stranger = host.spawn("d", parent=parent, mine=False)
    previous = {"nice": 0, "nice:7": 3, "background": 0}
    records = (holds.Hold(parent, "synthetic", lowered=True, previous=previous),)
    born = holds.born_of(records, host.read())
    assert [each.key for each in born] == [child, grandchild]
    assert stranger not in {each.key for each in born}
    assert born[0].previous == {"nice": 0, "background": 0}


def test_the_watchdog_restores_what_was_started_after_the_record(tmp_path: Path) -> None:
    host = SyntheticGuardHost()
    parent = host.spawn("a")
    previous = host.lower(parent, nice=True)
    child = host.spawn("b", parent=parent)
    path = tmp_path / holds.FILE_NAME
    holds.Journal(path).save(
        [holds.Hold(parent, "synthetic", lowered=True, previous=dict(previous))]
    )
    _watch(path, host)
    assert (host.niceness(child), host.background(child)) == (0, 0)


def test_a_close_while_the_watchdog_starts_leaves_none_behind(tmp_path: Path) -> None:
    code = "import sys, time; time.sleep(0.5); print('ready', flush=True); sys.stdin.read()"
    spawned = threading.Event()
    children: list[subprocess.Popen[bytes]] = []

    def spawn(*_: object) -> subprocess.Popen[bytes]:
        children.append(_python(code))
        spawned.set()
        return children[-1]

    guardian = watchdog.Watchdog(tmp_path / "held", "owner", spawn=spawn)
    starting = threading.Thread(target=guardian.ensure)
    starting.start()
    assert spawned.wait(5)
    assert not guardian.alive()
    guardian.close()
    starting.join()
    assert not guardian.alive()
    assert children[0].wait(5) is not None


def test_a_beat_and_a_close_do_not_cross(tmp_path: Path) -> None:
    code = "import sys; print('ready', flush=True); sys.stdin.read()"
    guardian = watchdog.Watchdog(tmp_path / "held", "owner", spawn=lambda *_: _python(code))
    failed: list[Exception] = []
    stop = threading.Event()

    def beat() -> None:
        while not stop.is_set():
            try:
                guardian.beat()
            except (OSError, ValueError, AttributeError, RuntimeError) as exc:
                failed.append(exc)

    beating = threading.Thread(target=beat)
    beating.start()
    for _ in range(3):
        assert guardian.ensure()
        guardian.close()
    stop.set()
    beating.join()
    assert not failed


def test_a_watchdog_that_does_not_read_blocks_neither_beat_nor_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("only a paused process that outlives the daemon needs a watchdog")
    code = "import time; print('ready', flush=True); time.sleep(60)"
    guardian = watchdog.Watchdog(tmp_path / "held", "owner", spawn=lambda *_: _python(code))
    assert guardian.ensure()
    process = guardian._process
    assert process is not None
    assert process.stdin is not None
    pipe = process.stdin.fileno()
    with pytest.raises(BlockingIOError):
        all(os.write(pipe, bytes(65536)) for _ in range(1000))
    guardian.beat()
    wait = process.wait
    monkeypatch.setattr(process, "wait", lambda timeout=None: wait(timeout and 0.1))
    closing = threading.Thread(target=guardian.close, daemon=True)
    closing.start()
    closing.join(5)
    assert not closing.is_alive()
    assert process.returncode is not None


def test_what_is_recorded_as_apart_is_left_alone_with_all_below() -> None:
    host = SyntheticGuardHost()
    parent = host.spawn("a")
    older = host.spawn("b", parent=parent)
    host.lower(older, nice=True)
    below = host.spawn("c", parent=older)
    host.lower(parent, nice=True)
    system = host.spawn("dockerd", parent=parent)
    records = (
        holds.Hold(parent, "synthetic", lowered=True, previous={"nice": 0, "background": 0}),
        holds.Hold(older, "synthetic"),
    )
    host.refused.add(("restore", parent.pid))
    left, own, problems = holds.undo(records, host.host, "synthetic")
    assert ([each.key for each in left], set(own)) == ([parent], {older})
    assert problems
    host.refused.clear()
    left, own, problems = holds.undo(left, host.host, "synthetic", own)
    assert (left, set(own), problems) == ((), {parent}, ())
    assert host.niceness(parent) == 0
    assert [host.niceness(key) for key in (older, below, system)] == [10, 10, 10]


@pytest.mark.parametrize(
    ("above", "own", "found"),
    [
        ({"io": 4, "io:7": 5}, {}, {"io": 4}),
        ({"io": 4}, {"io": 6}, {"io": 6}),
        ({"sched": 3, "sched:6": 3, "sched:7": 0}, {}, {"sched": 0}),
        ({"sched": 1, "sched:7": 0}, {}, {"sched": 0}),
        ({"io": 3 << 13, "io:6": 3 << 13, "io:7": 5, "io:8": 5}, {}, {"io": 5}),
        ({"io": 3 << 13, "io:7": 5, "io:8": 6}, {}, {"io": 0}),
        ({"nice": -5}, {"nice": 5}, {"nice": -5}),
        ({"nice": 5}, {"nice": 0}, {"nice": 0}),
        ({"priority_class": 0x80}, {"priority_class": 0x4000}, {"priority_class": 0x80}),
        ({"priority_class": 0x20}, {"priority_class": 0x80}, {"priority_class": 0x80}),
    ],
)
def test_what_a_child_gets_back(
    above: dict[str, int], own: dict[str, int], found: dict[str, int]
) -> None:
    assert holds.inherited(above, own) == found


class _Flaky(SyntheticGuardHost):
    """Its first ``failures`` resumes fail; ``during`` runs in each of them."""

    def __init__(self, failures: int, during: Callable[[], None] = lambda: None) -> None:
        super().__init__()
        self.failures = failures
        self.during = during
        self.tried: list[ProcessKey] = []

    def resume(self, key: ProcessKey) -> None:
        self._find(key)
        self.tried.append(key)
        if len(self.tried) <= self.failures:
            self.during()
            raise OSError(errno.EAGAIN, "try again")
        super().resume(key)


def _held(host: SyntheticGuardHost, tmp_path: Path, count: int = 1) -> list[ProcessKey]:
    keys = [host.spawn("a") for _ in range(count)]
    for key in keys:
        host.pause(key)
    holds.Journal(tmp_path / holds.FILE_NAME).save([record(key) for key in keys])
    return keys


def test_the_watchdog_tries_again_what_it_could_not_resume(tmp_path: Path) -> None:
    host = _Flaky(failures=1)
    (key,) = _held(host, tmp_path)
    path = tmp_path / holds.FILE_NAME
    assert _watch(path, host) == "end of input"
    assert host.tried == [key, key]
    assert not host.paused()


def test_the_watchdog_tries_again_to_read_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _Flaky(failures=0)
    _held(host, tmp_path)
    opened = hostos.open_private
    refused = [errno.EMFILE, errno.EIO]

    def flaky(path: Path, flags: int, feature: str) -> int:
        if refused:
            raise OSError(refused.pop(), "not now")
        return opened(path, flags, feature)

    monkeypatch.setattr(hostos, "open_private", flaky)
    _watch(tmp_path / holds.FILE_NAME, host)
    assert not host.paused()


def _taken_over(
    host: SyntheticGuardHost, journal: holds.Journal, before: ProcessKey | None
) -> ProcessKey:
    """A new daemon resumes what the one before left, and pauses and records another."""
    if before is not None:
        host.resume(before)
    other = host.spawn("other")
    host.pause(other)
    journal.save([record(other)])
    return other


@pytest.mark.parametrize("error", [errno.EMFILE, errno.EIO])
def test_a_journal_replaced_before_the_watchdog_could_read_it_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    host, path = _paused(tmp_path)
    (key,) = host.paused()
    opened = hostos.open_private
    others: list[ProcessKey] = []
    reads: list[int] = []

    def flaky(name: Path, flags: int, feature: str) -> int:
        if not flags & (os.O_WRONLY | os.O_RDWR):
            reads.append(flags)
            if len(reads) == 1:
                raise OSError(error, "not now")
        return opened(name, flags, feature)

    def sleep(_: float) -> None:
        if not others:
            others.append(_taken_over(host, holds.Journal(path), key))

    monkeypatch.setattr(hostos, "open_private", flaky)
    monkeypatch.setattr(time, "sleep", sleep)
    _watch(path, host)
    assert others
    assert host.paused() == set(others)


def test_a_journal_replaced_while_the_watchdog_reads_it_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, path = _paused(tmp_path)
    (key,) = host.paused()
    opened = hostos.open_private
    others: list[ProcessKey] = []

    def late(name: Path, flags: int, feature: str) -> int:
        if not flags & (os.O_WRONLY | os.O_RDWR) and not others:
            others.append(_taken_over(host, holds.Journal(path), key))
        return opened(name, flags, feature)

    monkeypatch.setattr(hostos, "open_private", late)
    _watch(path, host)
    assert others
    assert host.paused() == set(others)


def test_a_journal_that_appears_after_the_daemon_was_lost_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = SyntheticGuardHost()
    path = tmp_path / holds.FILE_NAME
    opened = hostos.open_private
    others: list[ProcessKey] = []

    def refused(name: Path, flags: int, feature: str) -> int:
        if not flags & (os.O_WRONLY | os.O_RDWR) and not others:
            others.append(_taken_over(host, holds.Journal(path), None))
            raise OSError(errno.EMFILE, "Too many open files")
        return opened(name, flags, feature)

    monkeypatch.setattr(hostos, "open_private", refused)
    _watch(path, host)
    if not others:
        others.append(_taken_over(host, holds.Journal(path), None))
    assert host.paused() == set(others)


def test_a_journal_nobody_could_look_at_is_released_only_if_it_is_from_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked = Path.stat
    opened = hostos.open_private
    blind = [True]

    def stat(name: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if name.name == holds.FILE_NAME and blind[0]:
            raise OSError(errno.EIO, "not now")
        return looked(name, follow_symlinks=follow_symlinks)

    def refused(name: Path, flags: int, feature: str) -> int:
        if not flags & (os.O_WRONLY | os.O_RDWR) and blind[0]:
            raise OSError(errno.EIO, "not now")
        return opened(name, flags, feature)

    def left_paused(replaced: bool) -> tuple[frozenset[ProcessKey], set[ProcessKey]]:
        directory = tmp_path / str(replaced)
        directory.mkdir()
        host, path = _paused(directory)
        (key,) = host.paused()
        before = path.stat().st_mtime_ns
        others: set[ProcessKey] = set()

        def sleep(_: float) -> None:
            if blind[0] and replaced:
                others.add(_taken_over(host, holds.Journal(path), key))
                later = before + 10**10
                os.utime(path, ns=(later, later))
            blind[0] = False

        with monkeypatch.context() as patch:
            blind[0] = True
            patch.setattr(Path, "stat", stat)
            patch.setattr(hostos, "open_private", refused)
            patch.setattr(time, "sleep", sleep)
            _watch(path, host)
        assert not blind[0]
        return host.paused(), others

    assert left_paused(False) == (frozenset(), set())
    paused, others = left_paused(True)
    assert others
    assert paused == others


def test_the_watchdog_tries_a_process_that_ended_meanwhile_no_more(tmp_path: Path) -> None:
    host = _Flaky(failures=2)
    first, second = _held(host, tmp_path, 2)
    host.during = lambda: host.exit(second) if len(host.tried) == 2 else None
    _watch(tmp_path / holds.FILE_NAME, host)
    assert host.tried == [second, first, first]
    assert not host.paused()


def test_the_watchdog_gives_up_in_time_and_leaves_the_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watchdog, "_RETRY_S", 0.5, raising=False)
    host = _Flaky(failures=1000)
    (key,) = _held(host, tmp_path)
    path = tmp_path / holds.FILE_NAME
    watching = threading.Thread(target=_watch, args=(path, host), daemon=True)
    watching.start()
    watching.join(10)
    assert not watching.is_alive()
    assert 1 < len(host.tried) < 10
    assert host.paused() == {key}
    assert holds.Journal(path).load() == ((record(key),), None)


class _Meanwhile:
    """Another process that does ``work`` from the moment it is started. It has done it
    before the watchdog tries again."""

    def __init__(self, patch: pytest.MonkeyPatch, work: Callable[[], object]) -> None:
        self.thread = threading.Thread(target=work, daemon=True)
        sleep = time.sleep

        def wait(seconds: float) -> None:
            if threading.current_thread() is not self.thread and self.thread.ident is not None:
                self.thread.join(10)
            sleep(seconds)

        patch.setattr(time, "sleep", wait)

    def start(self) -> None:
        self.thread.start()
        self.thread.join(0.3)


def test_the_watchdog_leaves_the_rest_to_a_daemon_that_took_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What that one pauses again must not be resumed by a watchdog of the one before."""
    host = _Flaky(failures=2)
    (key,) = _held(host, tmp_path)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    other = _Meanwhile(monkeypatch, lambda: journal.save([record(key)]))
    host.during = lambda: other.start() if len(host.tried) == 2 else None
    _watch(journal.path, host)
    assert host.tried == [key, key]
    assert host.paused() == {key}


def test_a_daemon_that_took_over_before_the_watchdog_looked_keeps_its_pauses(
    tmp_path: Path,
) -> None:
    host = SyntheticGuardHost()
    key = host.spawn("a")
    host.pause(key)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([record(key)])
    other = _taken_over(host, holds.Journal(journal.path), key)
    _watch(journal.path, host, owner=journal.owner)
    assert host.paused() == {other}


class _Overtaken(SyntheticGuardHost):
    """Runs ``during`` once a resume was decided and before it is made."""

    def __init__(self) -> None:
        super().__init__()
        self.during: Callable[[], None] | None = None

    def resume(self, key: ProcessKey) -> None:
        during, self.during = self.during, None
        if during is not None:
            during()
        super().resume(key)


def test_a_daemon_that_takes_over_during_a_release_keeps_its_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It pauses the very process again that the watchdog is about to resume."""
    host = _Overtaken()
    key = host.spawn("a")
    host.pause(key)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([record(key)])
    later = holds.Journal(journal.path)

    def take_over() -> None:
        host.resume(key)
        later.save([record(key)])
        host.pause(key)

    other = _Meanwhile(monkeypatch, take_over)
    host.during = other.start
    _watch(journal.path, host, owner=journal.owner)
    other.thread.join(10)
    assert not other.thread.is_alive()
    assert host.paused() == {key}
    assert later.load() == ((record(key),), None)


def test_a_journal_its_own_daemon_saves_again_is_still_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _Flaky(failures=1)
    key = host.spawn("a")
    host.pause(key)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([record(key)])
    before = journal.path.read_bytes()
    again = _Meanwhile(monkeypatch, lambda: journal.save([record(key)]))
    host.during = again.start
    _watch(journal.path, host, owner=journal.owner)
    assert host.tried == [key, key]
    assert not host.paused()
    assert journal.path.read_bytes() == before


def test_what_its_own_daemon_saved_last_is_what_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _Flaky(failures=1)
    first, second = host.spawn("a"), host.spawn("b")
    host.pause(first)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([record(first)])

    def more() -> None:
        journal.save([record(first), record(second)])
        host.pause(second)

    host.during = _Meanwhile(monkeypatch, more).start
    _watch(journal.path, host, owner=journal.owner)
    assert not host.paused()


def test_a_clock_set_back_and_a_failed_look_do_not_leave_anything_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _Flaky(failures=0)
    (key,) = _held(host, tmp_path)
    path = tmp_path / holds.FILE_NAME
    saved = path.stat().st_mtime_ns
    looked = Path.stat
    failures = [errno.EIO]

    def stat(name: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if name.name == holds.FILE_NAME and failures:
            raise OSError(failures.pop(), "not now")
        return looked(name, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(time, "time_ns", lambda: saved - 10 * 10**9)
    _watch(path, host)
    assert host.tried == [key]
    assert not host.paused()


def test_nothing_is_saved_while_a_release_is_under_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(holds, "_LOCK_WAIT_S", 0.05)
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    records = (record(ProcessKey(5, 6)),)
    journal.save(records)
    later = holds.Journal(journal.path)
    with journal.owned(journal.owner, 0), pytest.raises(BlockingIOError):
        later.save([])
    assert journal.load() == (records, None)
    later.save([])
    with pytest.raises(holds.TakenOver), journal.owned(journal.owner, 0):
        pass


def test_a_journal_from_before_there_were_owners_is_taken_over(tmp_path: Path) -> None:
    host, path = _paused(tmp_path)
    path.with_name(holds.LOCK_NAME).unlink()
    (key,) = host.paused()
    journal = holds.Journal(path)
    _watch(path, host, owner=journal.owner)
    assert host.paused() == {key}
    assert journal.load() == ((record(key),), None)
    journal.save([record(key)])
    _watch(path, host, owner=journal.owner)
    assert not host.paused()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads the state from /proc")
@pytest.mark.parametrize("later", [False, True])
def test_a_real_watchdog_releases_for_the_earlier_run_it_was_told_and_no_later_one(
    tmp_path: Path, later: bool
) -> None:
    host = host_for_this_system()
    assert host is not None
    path = tmp_path / holds.FILE_NAME
    child = _python("import time; time.sleep(60)")

    def stopped() -> bool:
        stat = Path(f"/proc/{child.pid}/stat").read_text(encoding="utf-8")
        return stat.rpartition(")")[2].split()[0] == "T"

    def wait_for(wanted: bool) -> bool:
        deadline = time.monotonic() + 5
        while stopped() != wanted and time.monotonic() < deadline:
            time.sleep(0.01)
        return stopped() == wanted

    try:
        key = next(row.key for row in host.table.read() if row.key.pid == child.pid)
        records = [holds.Hold(key, host.table.boot_id(), paused=True)]
        before = holds.Journal(path)
        before.save(records)
        host.control.pause(key)
        assert wait_for(True)
        guardian = watchdog.Watchdog(path, holds.Journal(path).owner, earlier=lambda: before.owner)
        assert guardian.ensure()
        if later:
            holds.Journal(path).save(records)
        guardian.close()
        assert wait_for(later)
    finally:
        child.kill()
        child.communicate()
        host.control.close()


def test_the_run_before_no_longer_counts_once_this_one_said_the_journal_is_its_own(
    tmp_path: Path,
) -> None:
    host, path = _paused(tmp_path)
    before = holds.Journal(path).named()
    assert before is not None
    _watch(path, host, io.BytesIO(b"\nown\n\n"), owner="nobody", earlier=before)
    assert host.paused()
    _watch(path, host, io.BytesIO(b"\n\n"), owner="nobody", earlier=before)
    assert not host.paused()


def test_the_daemon_tells_its_watchdog_when_the_run_before_no_longer_counts(
    tmp_path: Path,
) -> None:
    code = (
        "import sys; print('ready', flush=True); "
        "print([line.strip() for line in sys.stdin], flush=True)"
    )
    earlier: list[str | None] = ["before"]
    told: list[tuple[object, ...]] = []

    def spawn(*names: object) -> subprocess.Popen[bytes]:
        told.append(names)
        return _python(code)

    path = tmp_path / "held"
    guardian = watchdog.Watchdog(path, "owner", earlier=lambda: earlier[0], spawn=spawn)
    assert guardian.ensure()
    assert told == [(path, "owner", "before")]
    process = guardian._process
    assert process is not None
    assert process.stdin is not None
    assert process.stdout is not None
    guardian.beat()
    earlier[0] = None
    guardian.beat()
    process.stdin.close()
    assert process.stdout.readline().strip() == b"['', 'own']"
    guardian.close()


def test_a_journal_is_taken_over_only_from_the_run_it_was_read_of(tmp_path: Path) -> None:
    _, path = _paused(tmp_path)
    second, third = holds.Journal(path), holds.Journal(path)
    before = second.named()
    assert before is not None
    third.claim(before)
    with pytest.raises(holds.TakenOver):
        second.claim(before)
    with pytest.raises(holds.TakenOver):
        second.save([], before)
    assert second.named() == third.owner
    assert len(second.load()[0]) == 1
    assert not second.left_by(before)
    assert third.left_by(before)
    assert sorted(each.name for each in tmp_path.iterdir()) == [holds.FILE_NAME, holds.LOCK_NAME]


def test_a_journal_that_was_lost_to_another_run_is_never_taken_back(tmp_path: Path) -> None:
    _, path = _paused(tmp_path)
    first, second = holds.Journal(path), holds.Journal(path)
    before = first.named()
    assert before is not None
    first.claim(before)
    records = first.load()[0]
    second.save(records)
    for earlier in (None, "", before, second.owner):
        with pytest.raises(holds.TakenOver):
            first.claim(earlier)
        with pytest.raises(holds.TakenOver):
            first.save([], earlier)
        with pytest.raises(holds.TakenOver), first.kept(earlier, 0):
            pass
    assert second.named() == second.owner
    assert second.load()[0] == records


DAMAGED = [b"\x80", b"\0" * 32, b"\xff" * 70, b"~" * 32, b""]


@pytest.mark.parametrize("damaged", DAMAGED)
def test_a_journal_lost_to_another_run_is_not_free_once_its_lock_is_damaged(
    tmp_path: Path, damaged: bytes
) -> None:
    first, second = (holds.Journal(tmp_path / holds.FILE_NAME) for _ in range(2))
    lock = tmp_path / holds.LOCK_NAME
    first.save(())
    second.claim(first.owner)
    lock.write_bytes(damaged)
    for earlier in ("", first.named() or "", second.owner):
        assert not first.left_by(earlier)
        with pytest.raises(holds.TakenOver), first.kept(earlier, 0):
            pass
        with pytest.raises(holds.TakenOver):
            first.claim(earlier)
        with pytest.raises(holds.TakenOver):
            first.save((), earlier)
    assert lock.read_bytes() == damaged


@pytest.mark.parametrize("damaged", DAMAGED)
def test_a_damaged_lock_is_taken_over_only_as_it_was_found(tmp_path: Path, damaged: bytes) -> None:
    first, second, third = (holds.Journal(tmp_path / holds.FILE_NAME) for _ in range(3))
    lock = tmp_path / holds.LOCK_NAME
    first.save(())
    lock.write_bytes(damaged)
    found = second.named() or ""
    assert second.left_by(found)
    with second.kept(found, 0):
        pass
    third.claim(found)
    lock.write_bytes(third.owner[:9].encode() + b"\xfe" + third.owner[10:].encode())
    assert not second.left_by(found)
    with pytest.raises(holds.TakenOver), second.kept(found, 0):
        pass
    with pytest.raises(holds.TakenOver):
        second.claim(found)
    lock.write_bytes(damaged)
    second.claim(found)
    assert lock.read_bytes() == second.owner.encode()
    with second.kept(found, 0):
        pass


FORMER, SUCCESSOR, OTHER = "a" * 31 + "1", "a" * 31 + "2", "c" * 32
"""The first two differ only at the end, so whatever is cut off one is a part of the other."""


def _succeeded(tmp_path: Path) -> tuple[SyntheticGuardHost, ProcessKey, Path]:
    """What the successor of a run has paused, whose name looks much like that of the former."""
    host = SyntheticGuardHost()
    key = host.spawn("a")
    former, successor = (holds.Journal(tmp_path / holds.FILE_NAME) for _ in range(2))
    former.owner, successor.owner = FORMER, SUCCESSOR
    former.save(())
    successor.claim(FORMER)
    successor.save([record(key)])
    host.pause(key)
    return host, key, tmp_path / holds.LOCK_NAME


@pytest.mark.parametrize("length", [1, 2, 7, 16, 31])
@pytest.mark.parametrize("told", ["owner", "earlier", "cut earlier"])
def test_a_watchdog_leaves_a_successors_pause_alone_once_the_lock_is_cut_short(
    tmp_path: Path, told: str, length: int
) -> None:
    host, key, lock = _succeeded(tmp_path)
    lock.write_bytes(SUCCESSOR[:length].encode())
    owner, earlier = {
        "owner": (FORMER, None),
        "earlier": (OTHER, FORMER),
        "cut earlier": (OTHER, FORMER[:length]),
    }[told]
    _watch(tmp_path / holds.FILE_NAME, host, owner=owner, earlier=earlier)
    assert host.paused() == {key}


@pytest.mark.parametrize("length", [1, 2, 7, 16, 31])
def test_a_daemon_told_of_the_former_run_leaves_a_lock_cut_short_since_alone(
    tmp_path: Path, length: int
) -> None:
    """One that finds it so takes over from it all the same."""
    _, _, lock = _succeeded(tmp_path)
    cut = SUCCESSOR[:length]
    lock.write_bytes(cut.encode())
    late, new = (holds.Journal(tmp_path / holds.FILE_NAME) for _ in range(2))
    assert not late.left_by(FORMER)
    with pytest.raises(holds.TakenOver), late.kept(FORMER, 0):
        pass
    with pytest.raises(holds.TakenOver):
        late.claim(FORMER)
    assert new.named() == cut
    with new.kept(cut, 0):
        pass
    assert new.claim(cut)
    assert lock.read_bytes() == new.owner.encode()


@pytest.mark.parametrize("written", [1, 10, 31])
def test_a_watchdog_releases_after_a_takeover_that_was_cut_off(
    tmp_path: Path, written: int
) -> None:
    host, key, lock = _succeeded(tmp_path)
    lock.write_bytes((OTHER[:written] + SUCCESSOR[written:]).encode())
    path = tmp_path / holds.FILE_NAME
    _watch(path, host, owner=OTHER)
    _watch(path, host, owner=SUCCESSOR)
    assert host.paused() == {key}
    _watch(path, host, owner=OTHER, earlier=SUCCESSOR)
    assert not host.paused()


def test_only_a_whole_name_is_that_of_a_run(tmp_path: Path) -> None:
    token = holds.Journal(tmp_path / holds.FILE_NAME).owner
    assert holds.is_token(token)
    for other in ("", token[:1], token[:-1], token + "0", token[:-1] + "\n", token + "\n"):
        assert not holds.is_token(other)
    for each in ("A", "g", "~", "\0", "\udcff", "\u0661"):
        assert not holds.is_token(each + token[1:])


@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize("how", ["save", "claim"])
def test_a_journal_is_not_taken_over_if_the_run_before_saved_after_it_was_read(
    tmp_path: Path, how: str, same: bool
) -> None:
    """Also if it lists the same again: what was released may be paused once more."""
    first, second = (holds.Journal(tmp_path / holds.FILE_NAME) for _ in range(2))
    records = (record(ProcessKey(5, 6)),)
    first.save(records if same else ())
    second.load()
    first.save(records)
    before = first.path.read_bytes()

    def take_over() -> None:
        if how == "save":
            second.save((), first.owner)
        else:
            second.claim(first.owner)

    with pytest.raises(holds.Changed):
        take_over()
    assert first.named() == first.owner
    assert first.path.read_bytes() == before
    assert sorted(each.name for each in tmp_path.iterdir()) == [holds.FILE_NAME, holds.LOCK_NAME]
    assert second.load() == (records, None)
    take_over()
    assert first.named() == second.owner


def test_a_journal_that_was_replaced_while_it_was_found_damaged_is_not_moved_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (holds.Journal(tmp_path / holds.FILE_NAME) for _ in range(2))
    records = (record(ProcessKey(5, 6)),)
    first.save(())
    first.path.write_text("{", encoding="utf-8")
    parse = json.loads

    def meanwhile(data: bytes) -> object:
        monkeypatch.setattr(json, "loads", parse)
        first.save(records)
        return parse(data)

    monkeypatch.setattr(json, "loads", meanwhile)
    assert second.load() == (records, None)
    assert first.load() == (records, None)


def test_a_claim_changes_the_owner_and_no_record(tmp_path: Path) -> None:
    host, path = _paused(tmp_path)
    before = path.read_bytes()
    journal = holds.Journal(path)
    assert journal.named() not in (None, journal.owner)
    journal.claim()
    assert journal.named() == journal.owner
    assert path.read_bytes() == before
    _watch(path, host, owner=journal.owner)
    assert not host.paused()
    path.with_name(holds.LOCK_NAME).unlink()
    assert journal.named() is None
