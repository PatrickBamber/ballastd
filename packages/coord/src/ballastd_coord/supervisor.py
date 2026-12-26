"""Looks after one job that was submitted: starts it, keeps its output, ends it, tells about it.

The command runs under an ordinary ``bcoord run``, so it waits, gets its priority and its memory
as it always does. Around it are two processes that no shell or agent owns:

* the supervisor, which does the work;
* its watchdog, a fork that only waits for the supervisor to end. If that happens before the
  job is done, it ends the job, writes down that it was lost, and tells whoever was to be told.

If both are killed at once, ``bcoord run`` goes on to the end of the command and gives the memory
back by itself. The next ``bcoord`` command then finds that nobody holds the lock, and asks what is
left to end.
"""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Final

from ballastd_coord import jobs, platforms
from ballastd_coord.config import Config
from ballastd_coord.jobs import Jobs, Output, Record, UnknownJob
from ballastd_coord.notify import Notifier, Plan
from ballastd_coord.registry import Registry

__all__ = ["Refused", "Submission", "submit", "supervise", "wait_for_word"]

_GO: Final = b"go\n"
_TICK_S: Final = 0.2
_STARTS_WITHIN_S: Final = 30.0
_DRAINS_WITHIN_S: Final = 1.0
_FORCES_WITHIN_S: Final = 5.0
_GAVE_UP: Final = 75


class Refused(Exception):
    """The job was not taken."""


@dataclass(frozen=True, slots=True)
class Submission:
    command: tuple[str, ...]
    options: tuple[str, ...]
    """Those of ``bcoord run``."""
    record: Record
    key: str = ""
    plan: Plan = field(default_factory=Plan)


def _request(salt: str, asked: Submission) -> str:
    """The same command in another directory is another job."""
    return jobs.fingerprint(salt, [asked.command, asked.options, str(Path.cwd())])


def _known(records: Sequence[Record], asked: Submission, key: str) -> Record | None:
    """The job that was submitted with this key before."""
    for record in records:
        if record.key != key:
            continue
        if record.state == "lost" and record.started_at is None:
            continue
        same = _request(record.salt, asked)
        if same != record.request:
            raise Refused(
                "this key was used for another command, other options or in another directory"
            )
        return record
    return None


def submit(asked: Submission, config: Config, registry: Registry) -> tuple[Record, bool]:
    """Returns as soon as the job has a supervisor: its record, and whether it was there before."""
    try:
        works = bool(jobs.began(os.getpid()))
    except jobs.PsUnavailable:
        works = False
    if not works:
        raise Refused("`ps` does not work here, and without it a job cannot be ended")
    store = Jobs(registry.directory, config.jobs.grace_s)
    limits = config.jobs
    key = jobs.fingerprint("key", asked.key) if asked.key else ""
    with registry.locked():
        records = store.expire(store.all(), limits.keep_s, limits.keep_finished)
        if key and (known := _known(records, asked, key)) is not None:
            return known, True
        active = sum(not each.finished for each in records)
        if active >= limits.active:
            raise Refused(f"{active} jobs are not done yet, and jobs.active allows {limits.active}")
        salt = os.urandom(16).hex()
        record = replace(
            asked.record,
            key=key,
            salt=salt,
            request=_request(salt, asked),
        )
        record, lock = store.create(record)
    try:
        problem = _launch(store, record, asked, config)
    finally:
        os.close(lock)
    if problem is not None:
        with registry.locked():
            store.settled(record.id)
        raise Refused(problem)
    return store.read(record.id), False


def _launch(store: Jobs, record: Record, asked: Submission, config: Config) -> str | None:
    """Starts the supervisor outside the session and, with systemd, the service of its caller."""
    spec = {
        "command": list(asked.command),
        "options": list(asked.options),
        "plan": asdict(asked.plan),
        "grace_s": config.jobs.grace_s,
        "end_leftovers": config.jobs.end_leftovers,
        "output_bytes": config.jobs.output_bytes,
    }
    argv = [sys.executable, "-m", "ballastd_coord", "_supervise", str(store.root.parent), record.id]
    process = subprocess.Popen(
        [*platforms.detect().prefix(100, None), *argv],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    with process.stdout, selectors.DefaultSelector() as selector:
        try:
            with process.stdin:
                process.stdin.write(json.dumps(spec).encode())
        except BrokenPipeError:
            return "the supervisor of the job did not start"
        selector.register(process.stdout, selectors.EVENT_READ)
        if selector.select(_STARTS_WITHIN_S) and process.stdout.readline() == b"ready\n":
            return None
    process.kill()
    process.wait()
    return "the supervisor of the job did not start"


def _clear(runner: int, grace_s: float) -> bool:
    """Ends what a job started and left behind in its session. ``False`` if ``ps`` did not say
    what is there, so that this has to be tried again."""
    try:
        _end_left(runner, grace_s)
    except jobs.PsUnavailable:
        return False
    return True


def _end_left(runner: int, grace_s: float) -> None:
    """What is left would use memory that nobody holds any more. Asked first if there is time for
    that, then forced, also those that were started in the meantime. No later process can have the
    ID of the runner as long as somebody is left in its session."""
    if jobs.began(runner):
        return
    until = time.monotonic() + grace_s
    left = jobs.members(runner)
    if left:
        jobs.end(runner, 0, signal.SIGTERM if grace_s else signal.SIGKILL, spare=False)
    while left and time.monotonic() < until + _FORCES_WITHIN_S:
        time.sleep(_TICK_S)
        left = jobs.members(runner)
        if left and time.monotonic() >= until:
            jobs.end(runner, 0, signal.SIGKILL, spare=False)


class _Ending:
    """Ends a job step by step: asks the command, then forces it, then all that is left. If the
    command has ended already, what is around it has the whole time to give the memory back. The
    time counts from the first step in which ``ps`` said who is there."""

    def __init__(self, directory: Path, runner: int, grace_s: float) -> None:
        self._directory = directory
        self._runner = runner
        self._grace_s = grace_s
        self._began: float | None = None
        self._next = 0.0
        self._asked: set[int] = set()
        self.reached = False
        """Whether a signal got to anybody. If not, the job ended by itself."""
        self.begun = False
        self.blind = False
        """Whether ``ps`` did not say who is there, the last time that it was asked."""

    def step(self) -> None:
        now = time.monotonic()
        self.begun = True
        if now < self._next:
            return
        self._next = now + min(1.0, max(_TICK_S, self._grace_s / 4))
        command = jobs.command_pid(self._directory)
        passed = 0.0 if self._began is None else now - self._began
        longest = 2 * self._grace_s + 5
        try:
            if passed > longest:
                sent = jobs.end(self._runner, command, signal.SIGKILL, spare=False)
            elif passed > self._grace_s:
                sent = jobs.end(self._runner, command, signal.SIGKILL)
            elif not self._asked or (command and command not in self._asked):
                sent = self._asked = jobs.end(self._runner, command, signal.SIGTERM)
            else:
                return
        except jobs.PsUnavailable:
            self.blind = True
            return
        self.blind = False
        if self._began is None:
            self._began = now
        self.reached = self.reached or bool(sent)

    def rest(self) -> bool:
        """What the command left behind in its session. ``False`` if it has to be tried again."""
        return _clear(self._runner, 0)


class _Watchdog:
    """The other process. It knows what the supervisor told it through the pipe."""

    def __init__(
        self, store: Jobs, job_id: str, notifier: Notifier, spec: Mapping[str, Any]
    ) -> None:
        self._store = store
        self._id = job_id
        self._notifier = notifier
        self._grace_s: float = spec["grace_s"]
        self._end_leftovers: bool = spec["end_leftovers"]
        reader, self._writer = os.pipe()
        self.pid = os.fork()
        if self.pid == 0:
            try:
                os.close(self._writer)
                os.setsid()
                self._watch(reader)
            finally:
                os._exit(0)
        os.close(reader)

    def say(self, word: str) -> None:
        os.write(self._writer, f"{word}\n".encode())

    def done(self) -> None:
        self.say("done")
        os.close(self._writer)
        os.waitpid(self.pid, 0)

    def _watch(self, reader: int) -> None:
        for each in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(each, signal.SIG_IGN)
        nowhere = os.open(os.devnull, os.O_RDWR)
        for standard in range(3):
            os.dup2(nowhere, standard)
        runner, since = 0, ""
        with os.fdopen(reader, "r", encoding="ascii") as told:
            for line in told:
                word = line.strip()
                if word == "done":
                    return
                number, _, since = word.partition(" ")
                runner = int(number)
        ending = _Ending(self._store.directory(self._id), runner, self._grace_s)
        while since:
            try:
                if jobs.began(runner) != since:
                    break
            except jobs.PsUnavailable:
                self._blind()
            else:
                ending.step()
                if ending.blind:
                    self._blind()
            time.sleep(_TICK_S)
        record = self._store.read(self._id)
        if runner and (self._end_leftovers or not record.finished):
            while not ending.rest():
                self._blind()
                time.sleep(_TICK_S)
            record = self._store.read(self._id)
        if not record.finished:
            reason = "its supervisor was killed, so the job was ended"
            record = self._store.lost(record, reason)
            self._store.write(record)
        self._store.write(replace(record, notifications=self._notifier.tell(record)))

    def _blind(self) -> None:
        """Says in the record that ``ps`` keeps the job from going on. What cannot be written
        now is tried again with the next tick."""
        with suppress(OSError, UnknownJob):
            record = self._store.read(self._id)
            if not record.finished and record.reason != "ps_unavailable":
                self._store.write(replace(record, reason="ps_unavailable"))


class _Supervisor:
    def __init__(self, store: Jobs, job_id: str, spec: Mapping[str, Any]) -> None:
        self._store = store
        self._directory = store.directory(job_id)
        self._spec = spec
        plan = dict(spec["plan"])
        plan["wake"], plan["command"] = tuple(plan["wake"]), tuple(plan["command"])
        self._notifier = Notifier(Plan(**plan))
        self.record = store.read(job_id)
        self._stop = False

    def _save(self, **changes: Any) -> None:
        self.record = replace(self.record, **changes)
        self._store.write(self.record)

    def _blind(self, blind: bool) -> None:
        """Says in the record whether ``ps`` keeps the job from going on. What cannot be written
        now is tried again with the next tick."""
        reason = "ps_unavailable" if blind else ""
        if self.record.reason != reason:
            record = replace(self.record, reason=reason)
            with suppress(OSError):
                self._store.write(record)
                self.record = record

    def _asked_to_stop(self, *_: object) -> None:
        self._stop = True

    def run(self) -> None:
        self._store.lock(self.record.id, "run.lock")
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, self._asked_to_stop)
        watchdog = _Watchdog(self._store, self.record.id, self._notifier, self._spec)
        runner = subprocess.Popen(
            [
                *(sys.executable, "-m", "ballastd_coord"),
                *("_told", str(self._directory / "command.pid"), "run"),
                *self._spec["options"],
                "--",
                *self._spec["command"],
            ],
            env={**os.environ, "BCOORD_ASYNC_JOB": self.record.id},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        since = jobs.began(runner.pid)
        if not since:
            raise RuntimeError("the job did not start")
        watchdog.say(f"{runner.pid} {since}")
        self._save(runner=runner.pid, runner_began=since)
        self._let_go(runner)
        with suppress(BrokenPipeError):
            os.write(1, b"ready\n")
        nowhere = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nowhere, 1)
        os.close(nowhere)
        self._watch(runner)
        self._save(notifications=self._notifier.tell(self.record))
        watchdog.done()

    def _let_go(self, runner: subprocess.Popen[bytes]) -> None:
        """The runner waits for this word, and ends without it. So no command ever begins that
        neither the watchdog nor the record knows of."""
        assert runner.stdin is not None
        with suppress(BrokenPipeError), runner.stdin:
            runner.stdin.write(_GO)

    def _watch(self, runner: subprocess.Popen[bytes]) -> None:
        assert runner.stdout is not None
        kept = Output(self._directory, self._spec["output_bytes"])
        ending = _Ending(self._directory, runner.pid, self._spec["grace_s"])
        pipe = runner.stdout.fileno()
        os.set_blocking(pipe, False)
        ended_at: float | None = None
        owed = False
        with selectors.DefaultSelector() as selector:
            selector.register(pipe, selectors.EVENT_READ)
            while True:
                if selector.get_map():
                    ready = selector.select(_TICK_S)
                else:
                    time.sleep(_TICK_S)
                    ready = []
                data = b""
                if ready:
                    data = os.read(pipe, 65536)
                    kept.add(data)
                    if not data:
                        selector.unregister(pipe)
                self._notice()
                if ended_at is None:
                    if self._cancelled() and runner.poll() is None:
                        ending.step()
                        self._blind(ending.blind)
                    if runner.poll() is not None:
                        ended_at = time.monotonic()
                        if ending.begun:
                            owed = not ending.rest()
                elif (
                    not selector.get_map()
                    or not data
                    or time.monotonic() - ended_at > _DRAINS_WITHIN_S
                ):
                    break
        runner.stdout.close()
        kept.close()
        finished_at = time.time()
        if self._spec["end_leftovers"] or owed:
            grace_s = self._spec["grace_s"] if self._spec["end_leftovers"] else 0
            while not _clear(runner.pid, grace_s):
                self._blind(True)
                time.sleep(_TICK_S)
                self._cancelled()
        self._finish(runner.returncode, kept, finished_at, cancelled=ending.reached)

    def _cancelled(self) -> bool:
        asked = self._stop or self._store.cancel_requested(self.record.id)
        if asked and not self.record.cancel_requested:
            self._save(cancel_requested=True)
        return asked

    def _notice(self) -> None:
        if self.record.started_at is None and jobs.command_pid(self._directory):
            self._save(state="running", started_at=time.time())

    def _finish(self, code: int, kept: Output, finished_at: float, *, cancelled: bool) -> None:
        self._notice()
        code = 128 - code if code < 0 else code
        state, reason = ("succeeded" if code == 0 else "failed"), ""
        if cancelled:
            state = "cancelled"
        elif code == _GAVE_UP and self.record.started_at is None:
            state, reason = "gave_up", "it waited too long for its turn or its memory"
        self._save(
            state=state,
            reason=reason,
            exit_code=code,
            finished_at=finished_at,
            output_bytes=kept.total,
            output_dropped=kept.dropped,
        )


def wait_for_word() -> None:
    """Goes on when the supervisor says so, then without any input. Ends if it is gone."""
    if os.read(0, len(_GO)) != _GO:
        raise SystemExit(1)
    nowhere = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nowhere, 0)
    os.close(nowhere)


def supervise(arguments: Sequence[str]) -> int:
    directory, job_id = arguments
    spec = json.loads(sys.stdin.buffer.read())
    _Supervisor(Jobs(Path(directory)), job_id, spec).run()
    return 0
