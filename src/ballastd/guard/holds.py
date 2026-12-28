"""What the guard has paused or lowered, on disk, so that it can always be undone.

A record is written before its process is changed, and leaves the file only after the
change was undone or the process was gone.

Each run of the daemon has a token of its own, the owner. ``guard-held.lock`` names the one
whose journal this is. It changes only under a lock on that file, and before the new owner
pauses anything, so whoever holds the lock and is the owner knows that no other run has.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from ballastd import hostos
from ballastd.errors import ProbeError
from ballastd.guard import classify
from ballastd.guard.control import of_later
from ballastd.guard.model import (
    ControlError,
    GuardHost,
    ProcessControl,
    ProcessGone,
    ProcessKey,
    ProcessRow,
)
from ballastd.guard.windows import BELOW_NORMAL_PRIORITY_CLASS

__all__ = [
    "FILE_NAME",
    "LOCK_NAME",
    "MOST_HOLDS",
    "Changed",
    "Hold",
    "Journal",
    "TakenOver",
    "born_of",
    "heirs",
    "inherited",
    "is_token",
    "release",
    "shared",
    "undo",
]

FILE_NAME: Final = "guard-held.json"
BAD_NAME: Final = "guard-held.bad"
LOCK_NAME: Final = "guard-held.lock"
MOST_HOLDS: Final = 4096
_MOST_BYTES: Final = 2 * 2**20
_MOST_PRIORITIES: Final = 8192
"""Linux records each thread whose priority differs from that of the main one."""
_FEATURE: Final = "the guard's journal"
_OWNER_BYTES: Final = 16
_HEX_DIGITS: Final = frozenset("0123456789abcdef")
_LOCK_WAIT_S: Final = 5.0
"""How long a save waits for a watchdog, which has the lock for one process at a time."""
_LOCK_POLL_S: Final = 0.01


class TakenOver(Exception):
    """The journal belongs to another run of the daemon, or to none."""


class Changed(Exception):
    """The run before saved the journal again after this one read it, so what it lists now has
    to be read before it is taken over."""


@dataclass(frozen=True, slots=True)
class Hold:
    """A process that is paused or lowered. One that is neither is below a lowered one but
    did not get its priority from it, or is never to be changed: it is left alone."""

    key: ProcessKey
    boot_id: str
    paused: bool = False
    lowered: bool = False
    previous: Mapping[str, int] = field(default_factory=dict)
    """What restores the priority."""


def _number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not -(2**63) <= value < 2**63:
        raise ValueError("not a number")
    return value


def _read(raw: object) -> Hold:
    if not isinstance(raw, dict) or set(raw) - {"exact"} != {
        "pid",
        "started",
        "boot_id",
        "paused",
        "lowered",
        "previous",
    }:
        raise ValueError("not a record")
    previous = raw["previous"]
    boot_id, paused, lowered = raw["boot_id"], raw["paused"], raw["lowered"]
    exact = raw.get("exact")
    if exact is not None and not isinstance(exact, bool):
        raise ValueError("not a record")
    if not isinstance(previous, dict) or len(previous) > _MOST_PRIORITIES:
        raise ValueError("no priority")
    if not isinstance(boot_id, str) or not isinstance(paused, bool):
        raise ValueError("not a record")
    if not isinstance(lowered, bool) or _number(raw["pid"]) <= 1:
        raise ValueError("not a record")
    return Hold(
        ProcessKey(_number(raw["pid"]), _number(raw["started"]), exact),
        boot_id,
        paused,
        lowered,
        {str(name): _number(value) for name, value in previous.items()},
    )


@dataclass(frozen=True, slots=True)
class _Raw:
    """A file as it was read. One that a later save puts in its place differs from it, also
    if both list the same."""

    inode: int
    modified_ns: int
    data: bytes


class Journal:
    """``owner`` names this run; its first claim or save makes the journal its own.

    It can lose the journal to another run after that, but never takes it back."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.owner = secrets.token_hex(_OWNER_BYTES)
        self._was_own = False
        self._loaded = False
        self._seen: _Raw | None = None
        """What :meth:`load` read, ``None`` if there was no file."""

    @contextmanager
    def _locked(self, flags: int, wait_s: float) -> Iterator[int]:
        """Raises :class:`BlockingIOError` if another has the lock for longer than ``wait_s``,
        and :class:`TakenOver` if nobody ever saved and ``flags`` do not create the lock."""
        try:
            fd = self._open_lock(os.O_RDWR | flags)
        except FileNotFoundError as exc:
            if flags & os.O_CREAT:
                raise
            raise TakenOver from exc
        with self._holding(fd, wait_s):
            yield fd

    def _open_lock(self, flags: int) -> int:
        return hostos.open_private(self.path.with_name(LOCK_NAME), flags, _FEATURE)

    @contextmanager
    def _holding(self, fd: int, wait_s: float) -> Iterator[None]:
        """Locks ``fd`` meanwhile, and closes it in any case."""
        deadline = time.monotonic() + wait_s
        try:
            while True:
                try:
                    hostos.flock_exclusive(fd, _FEATURE)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(_LOCK_POLL_S)
            try:
                yield
            finally:
                hostos.flock_release(fd)
        finally:
            os.close(fd)

    @contextmanager
    def owned(self, owner: str, wait_s: float, earlier: str | None = None) -> Iterator[None]:
        """While this lasts, no run can take the journal over, and so none but its owner can
        pause anything.

        Raises :class:`TakenOver` if the journal is neither of ``owner`` nor of ``earlier``, as
        when the lock file is damaged: it may be what is left of the name of a later run,
        and :class:`OSError` if that cannot be told."""
        with self._locked(0, wait_s) as fd:
            found = _owner(fd)
            if not (is_token(_name(found)) and _is_of(found, owner, earlier)):
                raise TakenOver
            yield

    @contextmanager
    def _steady(self, wait_s: float) -> Iterator[bytes]:
        """The owner, which stays the same while this lasts.

        A lock file that cannot be written is locked all the same, so this also works in a
        directory that is read-only. If there is none and none can be created, there is nothing
        to lock: no run is the owner, and none can become it before that file can be created.

        Raises :class:`OSError` if the owner cannot be told."""
        fd: int | None
        try:
            fd = self._open_lock(os.O_RDWR | os.O_CREAT)
        except OSError:
            try:
                fd = self._open_lock(os.O_RDONLY)
            except FileNotFoundError:
                fd = None
        if fd is None:
            yield b""
            return
        with self._holding(fd, wait_s):
            yield _owner(fd)

    @contextmanager
    def kept(self, earlier: str | None, wait_s: float) -> Iterator[None]:
        """Like :meth:`owned` for this run itself, to which a journal of none is as good as its
        own. Neither that nor ``earlier`` counts any more once the journal was this run's."""
        with self._steady(wait_s) as found:
            if not self._is_free(found, earlier):
                raise TakenOver
            yield

    @contextmanager
    def listed(self, wait_s: float) -> Iterator[tuple[Hold, ...]]:
        """The records, whoever they are of. While this lasts, no run can add any, and so
        none can pause or lower what is not among them.

        Raises :class:`OSError` or :class:`ValueError` if they cannot be told."""
        with self._steady(wait_s):
            yield self.read() or ()

    def _is_free(self, found: bytes, earlier: str | None) -> bool:
        """Whether the journal, which is of ``found``, is this run's or may become it.

        Once it was this run's, only its whole name counts. Anything else, also nothing, may be
        what is left of the name of a run that has taken it over since."""
        if self._was_own:
            return found == self.owner.encode()
        return not found or _is_of(found, self.owner, earlier)

    def named(self) -> str | None:
        """The run whose journal this is, or ``None`` if there is none. Changes nothing.

        If the lock file is damaged, this is what it holds, which names no run but can be
        given as ``earlier`` all the same.

        Raises :class:`OSError` if that cannot be told."""
        try:
            fd = hostos.open_private(self.path.with_name(LOCK_NAME), os.O_RDONLY, _FEATURE)
        except FileNotFoundError:
            return None
        try:
            return _name(_owner(fd)) or None
        finally:
            os.close(fd)

    def left_by(self, earlier: str) -> bool:
        """Whether no run but this one has taken the journal over since it was of ``earlier``,
        which is empty if it was of none. Changes nothing.

        Raises :class:`OSError` if that cannot be told."""
        return self._is_free(_bytes(self.named() or ""), earlier)

    def claim(self, earlier: str | None = None, last: Callable[[], bool] | None = None) -> bool:
        """Makes the journal this run's and leaves its records as they are, so that it needs
        no room on the disk for a new file. Raises :class:`OSError` if it cannot.

        With ``earlier`` it is taken over from that run only, or if it is of none; raises
        :class:`TakenOver` if another was faster, and :class:`Changed` if that run has saved
        since :meth:`load`: until then it may pause more, and nobody else would know of it.
        Without, it is taken over from any run, but only once: if another has it after it was
        this run's, that is final.

        ``last`` is called right before the owner changes, under the lock and with all of that
        proven: no run can change a process between it and the takeover. If it gives back
        ``False``, the journal stays as it is. Whether it is this run's now."""
        with self._locked(os.O_CREAT, _LOCK_WAIT_S) as lock:
            return self._claim(lock, earlier, last)

    def _claim(self, fd: int, earlier: str | None, last: Callable[[], bool] | None = None) -> bool:
        """Names this run as the owner. If that cannot be written, the one before stays it."""
        name = self.owner.encode()
        before = _owner(fd)
        if before == name:
            self._was_own = True
            return True
        if (self._was_own or earlier is not None) and not self._is_free(before, earlier):
            raise TakenOver
        if self._loaded and earlier is not None and self._raw() != self._seen:
            raise Changed
        if last is not None and not last():
            return False
        try:
            _write_owner(fd, name)
        except OSError:
            with suppress(OSError):
                _write_owner(fd, before)
            raise
        self._was_own = True
        return True

    def read(self) -> tuple[Hold, ...] | None:
        """The records, or ``None`` if there is no file. Changes nothing.

        Raises :class:`OSError` if the file cannot be read, :class:`ValueError` if it is
        damaged."""
        return self._parsed(self._raw())

    def _raw(self) -> _Raw | None:
        try:
            fd = hostos.open_private(self.path, os.O_RDONLY, _FEATURE)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            found = os.fstat(fd)
            return _Raw(found.st_ino, found.st_mtime_ns, handle.read(_MOST_BYTES + 1))

    def _parsed(self, raw_file: _Raw | None) -> tuple[Hold, ...] | None:
        if raw_file is None:
            return None
        data = raw_file.data
        if len(data) > _MOST_BYTES:
            raise ValueError("too large")
        try:
            raw = json.loads(data)
        except RecursionError as exc:
            raise ValueError("too deep") from exc
        if not isinstance(raw, list) or len(raw) > MOST_HOLDS:
            raise ValueError("not a list")
        return tuple(_read(each) for each in raw)

    def load(self) -> tuple[tuple[Hold, ...], str | None]:
        """The records and, if the file was damaged, what to tell; it is then moved aside.

        Raises :class:`OSError` if the file is there but cannot be read. Nobody knows then what
        it holds, so it must not be taken for empty, nor be replaced."""
        try:
            return self._load(), None
        except ValueError:
            pass
        with self._steady(_LOCK_WAIT_S):
            try:
                return self._load(), None
            except ValueError:
                with suppress(OSError):
                    self.path.replace(self.path.with_name(BAD_NAME))
                    self._seen = None
        return (), f"the guard's journal was damaged and is now {BAD_NAME}"

    def _load(self) -> tuple[Hold, ...]:
        self._seen = self._raw()
        self._loaded = True
        return self._parsed(self._seen) or ()

    def save(self, holds: Collection[Hold], earlier: str | None = None) -> None:
        """Atomic and durable. Raises :class:`OSError` and leaves the old file if it cannot.

        The journal is this run's from then on. Nothing may be paused before that. For
        ``earlier`` see :meth:`claim`."""
        if len(holds) > MOST_HOLDS:
            raise OSError("too many processes to record")
        if any(len(each.previous) > _MOST_PRIORITIES for each in holds):
            raise OSError("too many threads to record")
        data = json.dumps(
            [
                {
                    "pid": each.key.pid,
                    "started": each.key.started,
                    **({} if each.key.exact is None else {"exact": each.key.exact}),
                    "boot_id": each.boot_id,
                    "paused": each.paused,
                    "lowered": each.lowered,
                    "previous": dict(each.previous),
                }
                for each in holds
            ]
        ).encode()
        if len(data) + sum(each.paused + each.lowered for each in holds) > _MOST_BYTES:
            raise OSError("too much to record")
        temporary = self.path.with_name(f".guard-held-{os.getpid()}.tmp")
        temporary.unlink(missing_ok=True)
        fd = hostos.open_private(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FEATURE)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            with self._locked(os.O_CREAT, _LOCK_WAIT_S) as lock:
                self._claim(lock, earlier)
                self._replace(temporary)
        finally:
            temporary.unlink(missing_ok=True)
        hostos.sync_directory(self.path.parent)

    def _replace(self, temporary: Path) -> None:
        for _ in range(5):
            try:
                temporary.replace(self.path)
                return
            except PermissionError:
                time.sleep(0.02)
        temporary.replace(self.path)


def _owner(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    return os.read(fd, 4 * _OWNER_BYTES)


def _write_owner(fd: int, name: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    left = name
    while left:
        written = os.write(fd, left)
        if not written:
            raise OSError("the owner of the journal could not be written")
        left = left[written:]
    os.ftruncate(fd, len(name))


def _name(found: bytes) -> str:
    """What is in the lock file as a name, whatever it is: :func:`_bytes` gives back the same.

    So what a damaged one holds is the name of a run like any other. One that finds it there
    can take the journal over from it, and one that had the journal before is not that run."""
    return found.decode("ascii", "surrogateescape")


def _bytes(name: str) -> bytes:
    return name.encode("ascii", "surrogateescape")


def is_token(name: str) -> bool:
    """Whether a run may have that name, as :class:`Journal` gives it: all of it and nothing
    else. What a damaged lock file holds may not even be fit for a command line."""
    return len(name) == 2 * _OWNER_BYTES and set(name) <= _HEX_DIGITS


def _is_of(found: bytes, owner: str, earlier: str | None) -> bool:
    """Whether the lock file names ``owner`` or ``earlier``, which may be what a damaged one
    held when it was read.

    So does one that is part this and part that: ``owner`` began to take over from ``earlier``
    and could neither finish nor undo it. Tokens are random, so no third one looks like that.
    But the first few characters of a third one may, so a lock file that was cut short since
    names neither."""
    names = _bytes(owner), _bytes(earlier or "")
    if not found or found == names[1]:
        return bool(found)
    return len(found) == max(map(len, names)) and all(
        found[at : at + 1] in {name[at : at + 1] for name in names} for at in range(len(found))
    )


def shared(previous: Mapping[str, int]) -> dict[str, int]:
    """What also holds for a child: all but the figures of single threads.

    A Linux child has the priority of the thread that started it, not that of the main one."""
    return {
        name: of_later(previous, name) if name in ("io", "sched") else value
        for name, value in previous.items()
        if ":" not in name
    }


def inherited(above: Mapping[str, int], own: Mapping[str, int]) -> dict[str, int]:
    """What to restore of a process that a lowered one started: what its parent had, unless
    it has since been given a priority of its own (``own`` is what it has now)."""
    found = {**shared(above), **own}
    if "nice" in above and found["nice"] > above["nice"]:
        found["nice"] = above["nice"]
    if "priority_class" in above and found["priority_class"] == BELOW_NORMAL_PRIORITY_CLASS:
        found["priority_class"] = above["priority_class"]
    return found


def heirs(
    sources: Collection[ProcessKey],
    rows: Collection[ProcessRow],
    skip: Collection[ProcessKey] = (),
) -> Iterator[tuple[ProcessRow, ProcessKey]]:
    """Every descendant of ``sources`` with the source it comes from, parents first.

    What is in ``skip`` or belongs to another user is left out, with what is below it."""
    children: dict[int, list[ProcessRow]] = {}
    for row in rows:
        children.setdefault(row.parent, []).append(row)
    queue = [(row, row.key) for row in rows if row.key in sources]
    seen = {key for _, key in queue}
    while queue:
        parent, source = queue.pop()
        for row in children.get(parent.key.pid, ()):
            if row.key in seen or row.key in skip or not row.mine:
                continue
            if row.key.started >= parent.key.started:
                seen.add(row.key)
                queue.append((row, source))
                yield row, source


def born_of(
    records: Collection[Hold], rows: Collection[ProcessRow], skip: Collection[ProcessKey] = ()
) -> tuple[Hold, ...]:
    """Records for what lowered processes started and nothing was written down for.

    A child inherits the lowered priority of its parent. System programs, a daemon of ours
    and this process are left alone, as is what is in ``skip``, with what they started."""
    lowered = {each.key: each for each in records if each.lowered}
    known = {each.key for each in records} | set(skip)
    known |= {row.key for row in rows if row.key.pid == os.getpid() or classify.is_system(row)}
    return tuple(
        Hold(row.key, lowered[source].boot_id, lowered=True, previous=previous)
        for row, source in heirs(lowered.keys(), rows, known)
        if (previous := shared(lowered[source].previous))
    )


Owned = Callable[[], AbstractContextManager[None]]
"""Entered around each single release, for one who may only release while it is the owner."""


def release(
    holds: Collection[Hold], control: ProcessControl, boot_id: str, *, owned: Owned = nullcontext
) -> tuple[tuple[Hold, ...], tuple[str, ...]]:
    """Resumes and restores, the last record first.

    Gives back the records that still have to be undone, and why. :class:`TakenOver` of
    ``owned`` ends it."""
    left: list[Hold] = []
    problems: list[str] = []
    for hold in reversed(tuple(holds)):
        if hold.boot_id != boot_id:
            continue
        paused, lowered = hold.paused, hold.lowered
        try:
            if paused:
                with owned():
                    control.resume(hold.key)
                paused = False
            if lowered:
                with owned():
                    control.restore(hold.key, hold.previous)
                lowered = False
        except ProcessGone:
            control.forget(hold.key)
            continue
        except (ControlError, OSError) as exc:
            problems.append(f"process {hold.key.pid} could not be released: {exc}")
            left.append(Hold(hold.key, boot_id, paused, lowered, hold.previous))
    return tuple(reversed(left)), tuple(problems)


def undo(
    records: Collection[Hold],
    host: GuardHost,
    boot_id: str,
    skip: Collection[ProcessKey] = (),
    *,
    owned: Owned = nullcontext,
) -> tuple[tuple[Hold, ...], frozenset[ProcessKey], tuple[str, ...]]:
    """Releases ``records``, then what the lowered ones started and nobody recorded, but for
    ``skip``.

    The list of processes is read only once all that is recorded was released, so that a
    slow one holds up nothing. Gives back the records that still have to be undone, what has
    its own priority (again), and the problems."""
    left, problems = release(records, host.control, boot_id, owned=owned)
    current = [each for each in records if each.boot_id == boot_id]
    if any(each.lowered for each in current):
        try:
            born = born_of(current, host.table.read(), skip)
        except (ProbeError, ControlError, OSError) as exc:
            problems = (*problems, f"the processes cannot be read: {exc}")
        else:
            more, failed = release(born, host.control, boot_id, owned=owned)
            left, problems = (*left, *more), (*problems, *failed)
            current += born
    low = {each.key for each in left if each.lowered}
    return left, frozenset(each.key for each in current if each.key not in low), problems
