"""Jobs that outlive the shell that started them: their records, their output, their processes.

Each job has a directory of its own, named by a random ID of 128 bits, which only this user can
read. The supervisor of the job writes the record; others only leave a request to cancel. The job is
alive as long as somebody holds one of its two locks: the command that submits it, until the
supervisor said that it is there, and then the supervisor or its watchdog.

A record never holds the arguments of the command, its environment, a hook or the address of a
webhook, as all of them can hold secrets. So a job whose supervisor and watchdog are both gone
cannot be started again, and nobody is told about it: it is ``lost``, and says so.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Final

from ballastd_coord.platforms.base import completed

if sys.platform != "win32":
    import fcntl

__all__ = [
    "FINISHED",
    "Jobs",
    "Output",
    "PsUnavailable",
    "Record",
    "UnknownJob",
    "began",
    "command_pid",
    "end",
    "fingerprint",
    "identifier",
    "members",
    "targets",
]

FINISHED: Final = frozenset({"succeeded", "failed", "cancelled", "gave_up", "lost"})
_ID_RE: Final = re.compile(r"[0-9a-f]{32}")
_CLAIM_RE: Final = re.compile(r"[A-Za-z0-9][\x21-\x7e]{0,511}")
_FILES: Final = (
    "orphan",
    "record.json",
    "submit.lock",
    "run.lock",
    "output",
    "output.1",
    "command.pid",
    "cancel",
)
_LARGEST: Final = 65536


class UnknownJob(Exception):
    """There is no such job, or its record has expired."""


class PsUnavailable(Exception):
    """``ps`` did not say which processes there are, so none of them counts as gone."""


@dataclass(frozen=True, slots=True)
class Record:
    id: str
    name: str = ""
    kind: str = ""
    memory_bytes: int = 0
    thread: str = ""
    run_id: str = ""
    state: str = "queued"
    """``queued`` until the command itself begins, ``running``, then one of :data:`FINISHED`."""
    reason: str = ""
    submitted_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int | None = None
    cancel_requested: bool = False
    output_bytes: int = 0
    output_dropped: int = 0
    """How much of the oldest output was thrown away to keep to the limit."""
    runner: int = 0
    runner_began: str = ""
    """Tells the runner from a later process with the same ID."""
    key: str = ""
    salt: str = ""
    request: str = ""
    """Hashes: of the idempotency key, and with ``salt`` of what was asked for."""
    notifications: tuple[dict[str, Any], ...] = field(default=())

    @property
    def finished(self) -> bool:
        return self.state in FINISHED

    def shown(self) -> dict[str, Any]:
        hidden = {"key", "salt", "request", "runner", "runner_began"}
        return {name: value for name, value in asdict(self).items() if name not in hidden}


def _parse(text: str) -> Record | None:
    try:
        data = json.loads(text)
        names = {each.name for each in fields(Record)}
        found = {name: value for name, value in data.items() if name in names}
        found["notifications"] = tuple(found.get("notifications", ()))
        record = Record(**found)
    except (ValueError, TypeError, AttributeError):
        return None
    texts = (record.id, record.state, record.name, record.thread, record.key)
    numbers = (record.submitted_at, record.runner)
    if not all(isinstance(each, str) for each in texts):
        return None
    return record if all(isinstance(each, int | float) for each in numbers) else None


def identifier(text: str) -> str:
    """The text if it can name a thread or a run, else nothing."""
    return text if _CLAIM_RE.fullmatch(text) else ""


def fingerprint(salt: str, asked: object) -> str:
    text = json.dumps([salt, asked], sort_keys=True)
    return hashlib.sha256(text.encode(errors="surrogateescape")).hexdigest()


def _is_locked(path: Path) -> bool:
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


class Jobs:
    def __init__(self, directory: Path, grace_s: float = 10.0) -> None:
        self.root = directory / "async"
        self._grace_s = grace_s

    def directory(self, job_id: str) -> Path:
        if _ID_RE.fullmatch(job_id) is None:
            raise UnknownJob(f"{job_id[:64]!r} is no job ID")
        return self.root / job_id

    def create(self, record: Record) -> tuple[Record, int]:
        """A new job and the lock on it. Only while :meth:`Registry.locked` is held."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.stat().st_uid != os.geteuid():
            raise PermissionError("the directory of the jobs belongs to another user")
        self.root.chmod(0o700)
        record = replace(record, id=secrets.token_hex(16), submitted_at=time.time())
        directory = self.directory(record.id)
        directory.mkdir(mode=0o700)
        self.lock(record.id, "run.lock", take=False)
        descriptor = self.lock(record.id, "submit.lock")
        self.write(record)
        return record, descriptor

    def lock(self, job_id: str, name: str, *, take: bool = True) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(self.directory(job_id) / name, flags, 0o600)
        if not take:
            os.close(descriptor)
            return -1
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return descriptor

    def write(self, record: Record) -> None:
        """All of it or nothing, also if the computer stops now."""
        directory = self.directory(record.id)
        descriptor, name = tempfile.mkstemp(prefix=".record-", dir=directory)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(json.dumps(asdict(record)).encode())
                file.flush()
                os.fsync(file.fileno())
            Path(name).replace(directory / "record.json")
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise

    def read(self, job_id: str) -> Record:
        path = self.directory(job_id) / "record.json"
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise UnknownJob(f"there is no job {job_id}, or its record has expired") from None
        with os.fdopen(descriptor, "rb") as file:
            record = _parse(file.read(_LARGEST).decode(errors="replace"))
        if record is None or record.id != job_id:
            raise UnknownJob(f"the record of job {job_id} cannot be read")
        return record

    def alive(self, job_id: str) -> bool:
        directory = self.directory(job_id)
        return any(_is_locked(directory / name) for name in ("submit.lock", "run.lock"))

    def request_cancel(self, job_id: str) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        os.close(os.open(self.directory(job_id) / "cancel", flags, 0o600))

    def cancel_requested(self, job_id: str) -> bool:
        return (self.directory(job_id) / "cancel").exists()

    def settled(self, job_id: str) -> Record:
        """The record as it stands. If nobody looks after the job any more, what is left of it is
        ended, and the job counts as lost once that is gone. Each call takes this one step further
        and none waits for it. While it cannot be told what is left, the job does not count as
        ended and the reason says so: ``ps_unavailable`` or ``environment_unreadable``. Only
        while :meth:`Registry.locked` is held."""
        record = self.read(job_id)
        if record.finished or self.alive(job_id):
            return record
        record = self.read(job_id)
        if record.finished:
            return record
        reason = "its supervisor ended before it did"
        try:
            alive = bool(record.runner_began) and began(record.runner) == record.runner_began
            left, unknown = (set(), False) if alive else _left_of(record)
            if alive or left:
                self._end_orphan(record, left)
        except PsUnavailable:
            return self._noted(record, "ps_unavailable")
        if unknown:
            return self._noted(record, "environment_unreadable")
        if alive or left:
            return self._noted(record, reason + "; what still runs is being ended")
        record = self.lost(record, reason)
        self.write(record)
        return record

    def _noted(self, record: Record, reason: str) -> Record:
        """The record of a job that has not ended, with this reason."""
        if record.reason != reason:
            record = replace(record, reason=reason)
            self.write(record)
        return record

    def _end_orphan(self, record: Record, left: set[int]) -> None:
        """All of the job if its runner is there, else those that it left behind."""
        asked = self.directory(record.id) / "orphan"
        command = command_pid(self.directory(record.id))
        try:
            passed = time.time() - asked.stat().st_mtime
        except FileNotFoundError:
            if left:
                _signal(left, signal.SIGTERM)
            else:
                end(record.runner, command, signal.SIGTERM)
            asked.touch(mode=0o600)
            return
        if left:
            if not 0 <= passed <= self._grace_s:
                _signal(left, signal.SIGKILL)
        elif not 0 <= passed <= 2 * self._grace_s + 5:
            end(record.runner, command, signal.SIGKILL, spare=False)
        elif passed > self._grace_s:
            end(record.runner, command, signal.SIGKILL)

    def lost(self, record: Record, reason: str) -> Record:
        """What is written down if nobody saw the end of the job. If its command had begun, that
        too: the same key then never starts it a second time."""
        started = record.started_at
        if started is None:
            with suppress(OSError):
                started = (self.directory(record.id) / "command.pid").stat().st_mtime
        return replace(
            record, state="lost", reason=reason, started_at=started, finished_at=time.time()
        )

    def all(self) -> list[Record]:
        """The newest first. Only while :meth:`Registry.locked` is held."""
        found = []
        for path in self.root.glob("*") if self.root.is_dir() else ():
            with suppress(UnknownJob):
                found.append(self.settled(path.name))
        return sorted(found, key=lambda each: (each.submitted_at, each.id), reverse=True)

    def expire(self, records: Sequence[Record], keep_s: float, keep: int) -> list[Record]:
        """Removes the records of jobs that ended long ago, and the oldest above the number to
        keep. Only while :meth:`Registry.locked` is held."""
        left, kept = [], 0
        for record in records:
            if record.finished and not self.alive(record.id):
                old = time.time() - (record.finished_at or record.submitted_at) > keep_s
                if old or kept >= keep:
                    self._remove(record.id)
                    continue
                kept += 1
            left.append(record)
        return left

    def _remove(self, job_id: str) -> None:
        directory = self.directory(job_id)
        for path in (*(directory / name for name in _FILES), *directory.glob(".record-*")):
            path.unlink(missing_ok=True)
        with suppress(OSError):
            directory.rmdir()

    def tail(self, job_id: str, limit: int) -> bytes:
        """The last ``limit`` bytes of the output that is kept."""
        directory = self.directory(job_id)
        parts: list[bytes] = []
        left = limit
        for name in ("output", "output.1"):
            if left <= 0:
                break
            try:
                descriptor = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:
                continue
            with os.fdopen(descriptor, "rb") as file:
                size = file.seek(0, os.SEEK_END)
                file.seek(max(0, size - left))
                parts.insert(0, file.read(left))
            left -= len(parts[0])
        return b"".join(parts)


class Output:
    """Keeps the last part of the output: two files, of which the older one goes."""

    def __init__(self, directory: Path, limit: int) -> None:
        self._directory = directory
        self._half = max(1, limit // 2)
        self._used = 0
        self._older = 0
        self.total = 0
        self._descriptor = self._open()

    def _open(self) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
        return os.open(self._directory / "output", flags, 0o600)

    @property
    def dropped(self) -> int:
        return self.total - self._used - self._older

    def add(self, data: bytes) -> None:
        self.total += len(data)
        view = memoryview(data)
        while view:
            if self._used >= self._half:
                os.close(self._descriptor)
                (self._directory / "output").replace(self._directory / "output.1")
                self._older, self._used = self._used, 0
                self._descriptor = self._open()
            written = os.write(self._descriptor, view[: self._half - self._used])
            self._used += written
            view = view[written:]

    def close(self) -> None:
        os.close(self._descriptor)


def _ps(*arguments: str) -> str:
    """What ``ps`` prints, also if ``PATH`` does not lead to it. Nothing if no process is as
    asked for, which ``ps`` tells by ending with 1 without a word."""
    places = f"{os.environ.get('PATH', os.defpath)}{os.pathsep}/bin{os.pathsep}/usr/bin"
    done = completed([shutil.which("ps", path=places) or "ps", *arguments])
    if done is not None:
        if done.returncode == 0:
            return done.stdout
        if done.returncode == 1 and not (done.stdout.strip() or done.stderr.strip()):
            return ""
    raise PsUnavailable("`ps` does not work")


def began(pid: int) -> str:
    """When a process started, in the words of ``ps``, or nothing if there is none. One that has
    ended and that its parent did not look at yet counts as none."""
    text = _ps("-o", "stat=", "-o", "lstart=", "-p", str(pid)) if pid > 0 else ""
    state, _, start = text.strip().partition(" ")
    return "" if state.startswith("Z") else start.strip()


def command_pid(directory: Path) -> int:
    """The process of the command itself, or 0 while it has not begun."""
    try:
        text = (directory / "command.pid").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return 0
    return int(text) if text.isdigit() else 0


def _session(pid: int) -> int:
    """The session of a process, or 0 if it has gone meanwhile."""
    try:
        return os.getsid(pid)
    except ProcessLookupError:
        return 0
    except OSError:
        raise PsUnavailable("the session of a process cannot be read") from None


def _processes() -> dict[int, tuple[int, int]]:
    """Parent and session of every process that has not ended."""
    text = _ps("-A", "-o", "pid=", "-o", "ppid=", "-o", "stat=")
    rows = [line.split() for line in text.splitlines()]
    rows = [row for row in rows if len(row) == 3 and row[0].isdigit() and row[1].isdigit()]
    if not rows:
        raise PsUnavailable("`ps` lists no process at all")
    return {
        int(row[0]): (int(row[1]), _session(int(row[0])))
        for row in rows
        if not row[2].startswith("Z")
    }


def _above(processes: Mapping[int, tuple[int, int]], pid: int) -> Iterator[int]:
    seen: set[int] = set()
    while pid in processes and pid not in seen:
        seen.add(pid)
        pid = processes[pid][0]
        yield pid


def targets(processes: Mapping[int, tuple[int, int]], runner: int, command: int) -> set[int]:
    """Which processes to end: the command and what it started, but not ``bcoord run`` and ``ballast
    reserve`` around it. They end by themselves then, and give the memory back. Before the
    command has begun it is ``bcoord run`` itself, and after the command has ended nobody: what is
    around it gives the memory back. One list of processes decides all of that."""
    members = {
        pid
        for pid, (_, session) in processes.items()
        if runner in {pid, session} or runner in _above(processes, pid)
    }
    if not command:
        return {runner} & members
    if command not in members:
        return set()
    return members - set(_above(processes, command))


def _signal(chosen: set[int], number: signal.Signals) -> set[int]:
    """Those that were still there to get it."""
    reached = set()
    for pid in chosen:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, number)
            reached.add(pid)
    return reached


def _left_of(record: Record) -> tuple[set[int], bool]:
    """Who is still in the session of a job whose runner is gone, and whether there is somebody of
    whom that cannot be told. The ID of that session may be in use again, so only a process with
    the ID of the job in its environment counts, and no other one is signalled."""
    if not record.runner:
        return set(), False
    found = {pid: _has_job(pid, record.id) for pid in members(record.runner)}
    return {pid for pid, has in found.items() if has}, None in found.values()


def _has_job(pid: int, job_id: str) -> bool | None:
    """Whether a process has the ID of the job in its environment. ``False`` also if it has
    gone, ``None`` if its environment cannot be read."""
    mark = f"BCOORD_ASYNC_JOB={job_id}"
    if Path("/proc/self/environ").exists():
        try:
            environment = Path(f"/proc/{pid}/environ").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            return False
        except OSError:
            return None
        return mark.encode() in environment.split(b"\0")
    try:
        shown = _ps("-E", "-ww", "-o", "command=", "-p", str(pid))
        if mark in shown.split():
            return True
        bare = _ps("-ww", "-o", "command=", "-p", str(pid))
    except PsUnavailable:
        return None
    shown, bare = shown.strip(), bare.strip()
    return False if not (shown and bare) or shown.startswith(f"{bare} ") else None


def members(runner: int) -> set[int]:
    """Who is still in the session of a job. A process that starts another one and ends while they
    are listed can hide it, so nobody is left only if a second list says so too."""
    for _ in range(2):
        if found := {pid for pid, (_, session) in _processes().items() if session == runner}:
            return found
    return set()


def end(runner: int, command: int, number: signal.Signals, *, spare: bool = True) -> set[int]:
    """Signals the processes of a job. With ``spare=False`` also those around the command."""
    processes = _processes()
    chosen = targets(processes, runner, command if spare else 0)
    if not spare:
        chosen |= {pid for pid, (_, session) in processes.items() if session == runner}
    return _signal(chosen, number)
