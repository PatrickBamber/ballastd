"""Changing one process: priority, pause, resume and end. Never a hard kill on POSIX.

Every call proves the start time of the process first. None of them touches the first
processes of the system, this process, or a process of another user.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import platform
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

from ballastd import hostos
from ballastd.errors import PlatformUnsupportedError, ProbeError
from ballastd.guard.model import ControlError, ProcessControl, ProcessGone, ProcessKey
from ballastd.guard.processes import MacosIdentity, linux_alive, linux_stat, linux_status
from ballastd.guard.windows import (
    BELOW_NORMAL_PRIORITY_CLASS,
    IDLE_PRIORITY_CLASS,
    PROCESS_SET_INFORMATION,
    PROCESS_SUSPEND_RESUME,
    GuardKernel32,
)
from ballastd.probes.macos_uma import Runner
from ballastd.win32 import PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE, SYNCHRONIZE

__all__ = [
    "LinuxCalls",
    "LinuxControl",
    "MacosCalls",
    "MacosControl",
    "WindowsControl",
    "for_this_system",
    "of_later",
]

_NICE_STEP: Final = 10
_PRIO_DARWIN_PROCESS: Final = 4
_PRIO_DARWIN_BG: Final = 0x1000
_IOPRIO_WHO_PROCESS: Final = 1
_IOPRIO_IDLE: Final = 3 << 13
_IOPRIO_SYSCALLS: Final = {"x86_64": (251, 252), "amd64": (251, 252), "aarch64": (30, 31)}
"""``(ioprio_set, ioprio_get)``; other machines keep their I/O class."""
_SCHED_OTHER: Final = 0
_SCHED_BATCH: Final = 3
_PRIO_PROCESS: Final = 0
_PASSES: Final = 32
"""How often the threads of a process are listed to restore them all before giving up."""
_REPLACING_S: Final = 0.05
"""How long a thread that replaces the program may have the ID of the main one before the memory
of the old program is gone."""
_ENDING_S: Final = 0.05
"""How long a thread that is about to end may still be listed."""
_PROGRAM: Final = "program:memory"
"""Names, in a record, the program that ran when its threads were lowered. Like the figures of
single threads it does not hold for a child."""
_NO_RANDOM_ADDRESSES: Final = 0x0040000
_CLASS_ORDER: Final = (IDLE_PRIORITY_CLASS, BELOW_NORMAL_PRIORITY_CLASS, 0x20, 0x8000, 0x80, 0x100)


def _signal(name: str, fallback: int) -> int:
    return int(getattr(signal, name, fallback))


def _refuse(key: ProcessKey, own: int, lowest: int = 1) -> None:
    if key.pid <= lowest or key.pid == own:
        raise ControlError(f"process {key.pid} is never changed")


def _gone(key: ProcessKey) -> ProcessGone:
    return ProcessGone(f"process {key.pid} is no longer the one that was seen")


@contextmanager
def _changing(key: ProcessKey) -> Iterator[None]:
    try:
        yield
    except ProcessLookupError as exc:
        raise _gone(key) from exc
    except (OSError, ProbeError) as exc:
        raise ControlError(f"cannot change process {key.pid}: {exc}") from exc


class LinuxCalls:
    """The system calls of :class:`LinuxControl`, so that tests can stand in for them."""

    def __init__(self, machine: str | None = None) -> None:
        self._ioprio = _IOPRIO_SYSCALLS.get((machine or platform.machine()).lower())
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            self._ioprio = None

    def getpid(self) -> int:
        return os.getpid()

    def geteuid(self) -> int:
        return hostos.geteuid("the memory guard")

    def pidfd_open(self, pid: int) -> int:
        call: Callable[[int], int] | None = getattr(os, "pidfd_open", None)
        if call is None:
            raise OSError(errno.ENOSYS, "this system has no pidfd_open")
        return call(pid)

    def pidfd_send_signal(self, pidfd: int, number: int) -> None:
        call: Callable[[int, int], None] | None = getattr(signal, "pidfd_send_signal", None)
        if call is None:
            raise OSError(errno.ENOSYS, "this system has no pidfd_send_signal")
        call(pidfd, number)

    def can_signal(self) -> bool:
        return hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")

    def close(self, fd: int) -> None:
        os.close(fd)

    def _syscall(self, number: int, *arguments: int) -> int:
        library = ctypes.CDLL(None, use_errno=True)
        library.syscall.restype = ctypes.c_long
        result = int(library.syscall(ctypes.c_long(number), *map(ctypes.c_int, arguments)))
        if result < 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return result

    def ioprio_get(self, tid: int) -> int | None:
        if self._ioprio is None:
            return None
        return self._syscall(self._ioprio[1], _IOPRIO_WHO_PROCESS, tid)

    def ioprio_set(self, tid: int, value: int) -> None:
        if self._ioprio is not None:
            self._syscall(self._ioprio[0], _IOPRIO_WHO_PROCESS, tid, value)

    def get_scheduler(self, tid: int) -> int:
        posix: Any = os
        return int(posix.sched_getscheduler(tid))

    def set_scheduler(self, tid: int, policy: int) -> None:
        posix: Any = os
        posix.sched_setscheduler(tid, policy, posix.sched_param(0))

    def get_nice(self, tid: int) -> int:
        posix: Any = os
        return int(posix.getpriority(_PRIO_PROCESS, tid))

    def set_nice(self, tid: int, value: int) -> None:
        posix: Any = os
        posix.setpriority(_PRIO_PROCESS, tid, value)


_Attribute = tuple[
    str,
    Callable[[int], int | None],
    Callable[[int, int], None],
    Callable[[int], int | None],
]
"""Name, how to read it, how to set it and what to set instead of a value, if anything."""


def _is_lowest(name: str, value: int) -> bool:
    """Whether a thread with it looks like one that was lowered."""
    if name == "sched":
        return value == _SCHED_BATCH
    return name == "io" and value >> 13 == _IOPRIO_IDLE >> 13


def _pack(name: str, main: int, values: Mapping[int, int]) -> dict[str, int]:
    """The value of the main thread, and of each thread that had another one.

    If that of the main one looks lowered, each thread is listed, the main one too: one that is
    not listed is then known to have started later."""
    first = values.get(main, next(iter(values.values())))
    every = _is_lowest(name, first)
    found = {name: first}
    if every:
        found[f"{name}:{main}"] = first
    found.update(
        {f"{name}:{tid}": value for tid, value in values.items() if every or value != first}
    )
    return found


def of_later(previous: Mapping[str, int], name: str) -> int:
    """What a thread or process gets back that started after ``previous`` was recorded.

    It has what the one that started it had, and Linux does not tell which one that was. It gets
    what the main thread had, unless that itself looks lowered: then what the lowered ones had,
    if they all had the same, and else the default. Only ``SCHED_OTHER`` is ever lowered to
    ``SCHED_BATCH``, so that is what a later one with the latter gets."""
    first = previous[name]
    if name == "sched":
        return _SCHED_OTHER
    if not _is_lowest(name, first):
        return first
    raised = {
        value
        for each, value in previous.items()
        if each.startswith(f"{name}:") and not _is_lowest(name, value)
    }
    return raised.pop() if len(raised) == 1 else 0


def _program(proc_root: Path, pid: int) -> int | None:
    """A number that stays the same until the process replaces its program, ``None`` if it cannot
    be told.

    Linux gives each program random addresses when it starts, also if it is the same file again,
    and lists some in ``auxv``. The number can be written down, so it also serves a later daemon
    or a watchdog. Without random addresses it would not tell one start from the next."""
    try:
        alive = linux_alive(proc_root, pid)
        if alive is None:
            return None
        task = proc_root / str(pid) / "task" / str(alive[1])
        listed = (task / "auxv").read_bytes()
    except (OSError, ProbeError):
        return None
    with suppress(OSError, ValueError):
        if int((proc_root / "sys/kernel/randomize_va_space").read_text()) == 0:
            return None
    with suppress(OSError, ValueError):
        if int((task / "personality").read_text(), 16) & _NO_RANDOM_ADDRESSES:
            return None
    if not listed:
        return None
    return int.from_bytes(hashlib.sha256(listed).digest()[:8], "big") >> 1


def _differ(previous: Mapping[str, int]) -> bool:
    """Whether the threads did not all have the same, so that it matters which one it was."""
    return any(
        value != previous.get(name.partition(":")[0])
        for name, value in previous.items()
        if ":" in name and name != _PROGRAM
    )


def _with_program(previous: dict[str, int], program: int | None) -> dict[str, int]:
    if program is not None and _differ(previous):
        previous[_PROGRAM] = program
    return previous


class _Program:
    """Whether a process still runs the program it had when this was made.

    A thread that replaces it takes the ID and the start time of the main one. But the list of
    the memory of the old program, once open, is empty from then on."""

    def __init__(self, proc_root: Path, pid: int) -> None:
        self._path = proc_root / str(pid) / "maps"
        self._fd: int | None = None
        self.renew()

    def renew(self) -> None:
        """From now on it is about the program that runs now."""
        self.close()
        with suppress(OSError):
            self._fd = os.open(self._path, os.O_RDONLY)
        if self.replaced() is not False:
            self.close()

    def replaced(self) -> bool | None:
        """``None`` if it cannot be told."""
        if self._fd is None:
            return None
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            return not os.read(self._fd, 1)
        except OSError:
            return None

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


@dataclass(slots=True)
class _Restoration:
    """How far :meth:`LinuxControl.restore` is. A thread is its ID and when it began."""

    key: ProcessKey
    previous: Mapping[str, int]
    program: _Program
    seen: set[tuple[int, int | None]] = field(default_factory=set)
    """Restored, or found with a priority of its own."""
    unsure: set[tuple[int, int | None]] = field(default_factory=set)
    """Those of ``seen`` that may have chosen ``SCHED_BATCH``, or may be lowered."""
    inherited: frozenset[int] = frozenset()
    """Threads that were there before any was restored."""
    failed: list[OSError | ProbeError] = field(default_factory=list)
    raised: set[int] = field(default_factory=set)
    """Threads that were there and not idle after they were restored."""
    unclear: dict[str, frozenset[int]] = field(default_factory=dict)
    """For a program that was replaced: the values its threads may have been lowered to, by
    attribute, where nobody can tell what the one that replaced it had before."""


class LinuxControl:
    """Signals through a pidfd; priorities thread by thread.

    A priority can only be set by thread ID, and Linux has no handle that keeps one from
    being given out again. So each change is made right after the thread was still one of the
    process, and only if it still has the value that was read before that. Whether it is one
    is looked up again after lowering it: what was lowered in place of a thread that ended in
    between gets its priority back.
    """

    outlives_daemon = True

    def __init__(self, proc_root: Path = Path("/proc"), *, calls: LinuxCalls | None = None):
        self._root = proc_root
        self._calls = calls or LinuxCalls()

    def pause_problem(self) -> str | None:
        if not self._calls.can_signal():
            return "pausing needs pidfd, which this Linux or Python does not have"
        return None

    def _prove(self, key: ProcessKey) -> None:
        """A process goes on while any thread of it lives, also after its main thread ended."""
        _refuse(key, self._calls.getpid())
        with _changing(key):
            found = linux_alive(self._root, key.pid)
            if found is None or found[0].started != key.started:
                raise _gone(key)
            users = linux_status(self._root, key.pid)[0]
        own = self._calls.geteuid()
        if users is None:
            raise _gone(key)
        if users != (own, own):
            raise ControlError(f"process {key.pid} belongs to another user")

    def _send(self, key: ProcessKey, number: int) -> None:
        _refuse(key, self._calls.getpid())
        with _changing(key):
            handle = self._calls.pidfd_open(key.pid)
            try:
                self._prove(key)
                self._calls.pidfd_send_signal(handle, number)
            finally:
                self._calls.close(handle)

    def pause(self, key: ProcessKey) -> None:
        self._send(key, _signal("SIGSTOP", 19))

    def resume(self, key: ProcessKey) -> None:
        self._send(key, _signal("SIGCONT", 18))

    def terminate(self, key: ProcessKey) -> None:
        self._send(key, _signal("SIGTERM", 15))

    def _threads(self, key: ProcessKey) -> list[int]:
        entries = (self._root / str(key.pid) / "task").iterdir()
        return sorted((int(entry.name) for entry in entries), key=lambda tid: (tid != key.pid, tid))

    def _listed(self, key: ProcessKey) -> tuple[list[int], frozenset[int]]:
        """The threads, and all there were at some moment since the call, empty if that cannot
        be told.

        Linux can leave one out if another ends while it lists them. So a list is whole only
        if all that is on it is still there after that."""
        try:
            first = self._threads(key)
            again = self._threads(key)
        except FileNotFoundError:
            self._prove(key)
            raise
        return again, frozenset(first if set(first) <= set(again) else ())

    def _born(self, key: ProcessKey, tid: int) -> int | None:
        """When a thread began, which tells it from a later one of the process with its ID."""
        found = linux_stat(self._root / str(key.pid) / "task", tid)
        return None if found is None else found.started

    def _has(self, key: ProcessKey, tid: int) -> bool:
        """Whether ``tid`` is a thread of the process, also of one whose main thread ended."""
        try:
            (self._root / str(key.pid) / "task" / str(tid)).stat()
        except (FileNotFoundError, ProcessLookupError):
            return False
        found = linux_stat(self._root, key.pid)
        return found is not None and found.started == key.started

    def _read(self, key: ProcessKey, tid: int, get: Callable[[int], int | None]) -> int | None:
        """``None`` also if ``tid`` was no longer a thread of the process after that."""
        try:
            value = get(tid)
        except ProcessLookupError:
            return None
        return value if value is not None and self._has(key, tid) else None

    def _put(self, key: ProcessKey, tid: int, step: _Attribute, now: int, new: int) -> bool:
        """Changes ``now`` to ``new``, and nothing if another value is there by now."""
        _, get, put, _ = step
        try:
            if get(tid) != now:
                return False
            put(tid, new)
        except ProcessLookupError:
            return False
        except OSError:
            if self._has(key, tid):
                raise
            return False
        return True

    def _lower(self, key: ProcessKey, tid: int, step: _Attribute, old: int, new: int) -> bool:
        """Whether a thread of the process was lowered. Anything else gets ``old`` back, but
        an ordinary user cannot lower a niceness again."""
        if not self._put(key, tid, step, old, new):
            return False
        kept = False
        try:
            kept = self._has(key, tid)
        finally:
            if not kept:
                _, get, put, _ = step
                with suppress(ProcessLookupError, PermissionError):
                    if get(tid) == new:
                        put(tid, old)
        return kept

    def _attributes(self, nice: bool) -> list[_Attribute]:
        calls = self._calls
        found: list[_Attribute] = [
            (
                "io",
                calls.ioprio_get,
                calls.ioprio_set,
                lambda old: _IOPRIO_IDLE if old >> 13 != _IOPRIO_IDLE >> 13 else None,
            ),
            (
                "sched",
                calls.get_scheduler,
                calls.set_scheduler,
                lambda old: _SCHED_BATCH if old == _SCHED_OTHER else None,
            ),
        ]
        if nice:
            found.append(
                (
                    "nice",
                    calls.get_nice,
                    calls.set_nice,
                    lambda old: min(19, old + _NICE_STEP) if old < _NICE_STEP else None,
                )
            )
        return found

    def peek(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        self._prove(key)
        previous: dict[str, int] = {}
        with _changing(key):
            program = _program(self._root, key.pid)
            threads = self._threads(key)
            self._prove(key)
            for name, get, _, wanted in self._attributes(nice):
                before = {
                    tid: old for tid in threads if (old := self._read(key, tid, get)) is not None
                }
                if any(wanted(old) is not None for old in before.values()):
                    previous.update(_pack(name, key.pid, before))
        return _with_program(previous, program)

    def lower(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        """I/O class idle and ``SCHED_BATCH``; ``nice`` also adds 10 to a niceness below 10."""
        self._prove(key)
        previous: dict[str, int] = {}
        with _changing(key):
            program = _program(self._root, key.pid)
            threads = self._threads(key)
            self._prove(key)
            for step in self._attributes(nice):
                name, get, _, wanted = step
                before: dict[int, int] = {}
                changed = False
                for tid in threads:
                    old = self._read(key, tid, get)
                    if old is None:
                        continue
                    new = wanted(old)
                    if new is not None:
                        if not self._lower(key, tid, step, old, new):
                            continue
                        changed = True
                    before[tid] = old
                if changed:
                    previous.update(_pack(name, key.pid, before))
        return _with_program(previous, program)

    def _restore(self, key: ProcessKey, tid: int, step: _Attribute, value: int) -> bool:
        """Whether it was lowered and no longer is.

        Not looked up again after that: a later process with the priority of ``value`` may
        well have had it from the start, and would be lowered."""
        name, get, _, _ = step
        now = self._read(key, tid, get)
        if now is None or now == value:
            return False
        if name == "nice":
            if now > value:
                with suppress(PermissionError):
                    return self._put(key, tid, step, now, value)
        elif now == _SCHED_BATCH if name == "sched" else now >> 13 == _IOPRIO_IDLE >> 13:
            return self._put(key, tid, step, now, value)
        return False

    def _figure(
        self,
        key: ProcessKey,
        tid: int,
        step: _Attribute,
        previous: Mapping[str, int],
        later: bool,
    ) -> int | None:
        """What a thread had, ``None`` if nothing was lowered. With ``later`` it is not the one
        that was recorded under its ID.

        A record of an earlier version does not list the threads that were like a main one that
        looks lowered. Raises :class:`ProbeError` if one looks lowered that may be of those."""
        name, get, _, _ = step
        first = previous.get(name)
        if first is None:
            return None
        if not later and f"{name}:{tid}" in previous:
            return previous[f"{name}:{tid}"]
        if name == "nice":
            return first
        if not later:
            if tid == key.pid:
                return first
            if _is_lowest(name, first) and f"{name}:{key.pid}" not in previous:
                now = self._read(key, tid, get)
                if now is None or not _is_lowest(name, now):
                    return None
                raise ProbeError(f"whether thread {tid} was lowered cannot be told")
        return of_later(previous, name)

    def _restore_thread(
        self,
        key: ProcessKey,
        tid: int,
        previous: Mapping[str, int],
        failed: list[OSError | ProbeError],
        *,
        later: bool = False,
    ) -> bool:
        """Whether it had its own priority already, so that no thread it started since can be
        lowered. One that ended meanwhile may have started such a one.

        The I/O class comes last: a thread that is not idle any more was restored as a whole,
        see :meth:`_is_own` and :meth:`_may_have_chosen`. So one whose scheduler cannot be set
        stays idle, unless its record tells what it had."""
        own = True
        for step in reversed(self._attributes(nice=True)):
            try:
                old = self._figure(key, tid, step, previous, later)
                if old is not None and self._restore(key, tid, step, old):
                    own = False
            except (OSError, ProbeError) as exc:
                failed.append(exc)
                if step[0] == "sched" and not self._is_recorded(key, tid, previous, later):
                    break
        return self._has(key, tid) and own

    def _is_recorded(
        self, key: ProcessKey, tid: int, previous: Mapping[str, int], later: bool
    ) -> bool:
        """Whether the record names the scheduler of that very thread."""
        return not later and (tid == key.pid or f"sched:{tid}" in previous)

    def _may_have_chosen(
        self, key: ProcessKey, tid: int, previous: Mapping[str, int], later: bool
    ) -> bool:
        """Whether a thread that is ``SCHED_BATCH`` may have chosen that itself, after the one
        that started it was restored.

        One that inherited it from a lowered thread is idle too, as the I/O class is restored
        last. That tells nothing if the I/O class was not lowered or a thread was idle before.
        One that is not idle can also have inherited both and then changed its I/O class."""
        if "sched" not in previous or self._is_recorded(key, tid, previous, later):
            return False
        if self._read(key, tid, self._calls.get_scheduler) != _SCHED_BATCH:
            return False
        idle_before = "io" not in previous or any(
            name.partition(":")[0] == "io" and _is_lowest("io", value)
            for name, value in previous.items()
        )
        if idle_before:
            return True
        now = self._read(key, tid, self._calls.ioprio_get)
        return now is not None and not _is_lowest("io", now)

    def _is_untouched(self, key: ProcessKey, previous: Mapping[str, int]) -> bool:
        """Whether no restoration has begun yet, also none that failed or was cut off: what is
        restored first is still lowered. Every thread that is there then has its scheduler from
        before, or from a lowered one."""
        if previous.get("sched") == _SCHED_OTHER:
            return self._read(key, key.pid, self._calls.get_scheduler) == _SCHED_BATCH
        if "io" in previous and not _is_lowest("io", previous["io"]):
            now = self._read(key, key.pid, self._calls.ioprio_get)
            return now is not None and _is_lowest("io", now)
        found = {
            self._read(key, int(name.partition(":")[2]), self._calls.get_scheduler)
            for name, value in previous.items()
            if name.startswith("sched:") and value == _SCHED_OTHER
        }
        return found - {None} == {_SCHED_BATCH}

    def _is_own(self, key: ProcessKey, previous: Mapping[str, int], program: _Program) -> bool:
        """Whether the main thread, which was restored before, has the priority it wants: it is
        not a lowered one that has replaced the program since."""
        lowered = False
        for name, get, _, _ in self._attributes(nice=False):
            if name not in previous or _is_lowest(name, previous[name]):
                continue
            now = self._read(key, key.pid, get)
            if now is None:
                return False
            if _is_lowest(name, now):
                lowered = True
            elif name == "io":
                return True
        if program.replaced() is not False:
            return False
        if lowered:
            time.sleep(_REPLACING_S)
        return program.replaced() is False

    def _another_lives(self, key: ProcessKey, previous: Mapping[str, int]) -> bool:
        """Whether a recorded thread other than the main one is still there. All of them end
        when the program is replaced."""
        tids = {
            int(name.partition(":")[2])
            for name in previous
            if ":" in name and name != _PROGRAM and name != f"{name.partition(':')[0]}:{key.pid}"
        }
        return any(self._has(key, tid) for tid in tids)

    def _was_replaced(self, key: ProcessKey, previous: Mapping[str, int]) -> bool | None:
        """Whether the program was replaced since the record was made, ``None`` if it may have
        been. Asked only if the threads had different priorities.

        The one that replaces it has the ID of the main thread a moment before the new program
        is there."""
        recorded = previous.get(_PROGRAM)
        for last in (False, True):
            now = _program(self._root, key.pid)
            if recorded is not None and now is not None and recorded != now:
                return True
            if self._another_lives(key, previous):
                return False
            if not last:
                time.sleep(_REPLACING_S)
        return None if recorded is None or now is None else False

    def _take_for_another(self, run: _Restoration, *, sure: bool) -> None:
        """From now on the main thread, and what it starts, is one of the old program that is
        not known: it gets back what each that it can have been had.

        It has kept what that one was lowered to, or had if that was not lowered. It is none of
        those that were restored before if it is idle and they were not idle any more. If those
        that are left had different values, the attribute is left alone, see :meth:`_tell`.

        If it is not ``sure`` that the program was replaced, a thread that is not recorded can be
        lowered even where the main one is not."""
        key, previous = run.key, run.previous
        restored: set[int] = set()
        if "io" in previous:
            now = self._read(key, key.pid, self._calls.ioprio_get)
            if now is not None and _is_lowest("io", now):
                restored = run.raised
        found: dict[str, int] = {}
        for name, get, _, wanted in self._attributes(nice=True):
            if name not in previous:
                continue
            had = {
                int(each.partition(":")[2]): value
                for each, value in previous.items()
                if each.startswith(f"{name}:")
            }
            every = {previous[name], *had.values()}
            possible = {value for tid, value in had.items() if tid not in restored}
            if key.pid not in had or key.pid not in restored:
                possible.add(previous[name])
            possible = possible or every
            now = self._read(key, key.pid, get)
            lowered = {old: wanted(old) for old in possible}
            same = {old for old, new in lowered.items() if now == (old if new is None else new)}
            if not same:
                same = {old for old, new in lowered.items() if new is not None}
            if len(same) == 1 and lowered[old := next(iter(same))] is not None:
                found[name] = old
            elif len(same) > 1 or not sure:
                run.unclear[name] = frozenset(
                    new for old in every if (new := wanted(old)) is not None
                )
        run.previous = found

    def _tell(self, run: _Restoration) -> None:
        """Adds a problem if a thread of a replaced program may still be lowered, and nobody can
        tell whether it was, or what it had."""
        if not run.unclear:
            return
        threads, _ = self._listed(run.key)
        for name, get, _, _ in self._attributes(nice=True):
            lowered = run.unclear.get(name, frozenset())
            if any(self._read(run.key, tid, get) in lowered for tid in threads):
                run.failed.append(
                    ProbeError(
                        f"which thread replaced the program, and so had what {name} priority, "
                        "cannot be told"
                    )
                )

    def restore(self, key: ProcessKey, previous: Mapping[str, int]) -> None:
        """What we lowered and is still so. An ordinary user cannot lower a niceness again.

        A thread inherits the priority of the one that starts it, so one that is still lowered
        can start another behind the list of them. They are listed again until a whole list
        has only threads with their own priority: what those start has it too. Raises
        :class:`ControlError` if that does not come about.

        New ones come first, as they may end soon. Each thread is restored once, as it may
        lower itself after that; one that ended since then needs no other look. The main one is
        restored again only if a lowered one may have replaced the program, which takes over its
        ID and start time.

        A new one that may have chosen ``SCHED_BATCH`` itself is left alone. It is no problem if
        all threads there were at some moment before it had been restored; else it is told.

        If the threads had different priorities and one replaced the program since, it has the ID
        and start time of the main one, but not what that one had. It gets its own back if the
        record tells that, else it is left alone and that is told.

        One that fails does not keep the others low; it is told at the end."""
        if not previous:
            return
        self._prove(key)
        with _changing(key):
            run = _Restoration(key, previous, _Program(self._root, key.pid))
            try:
                replaced = _differ(previous) and self._was_replaced(key, previous)
                if replaced is not False:
                    self._take_for_another(run, sure=replaced is True)
                    run.program.renew()
                self._restore_all(run)
                self._tell(run)
            finally:
                run.program.close()
            if run.failed:
                raise run.failed[0]

    def _restore_all(self, run: _Restoration) -> None:
        key = run.key
        untouched = self._begin(run)
        for number in range(_PASSES):
            threads, whole = self._listed(key)
            self._prove(key)
            if untouched and not number:
                run.inherited = frozenset(threads)
            done = bool(whole)
            if not self._all_restored(run, whole):
                known = {tid for tid, _ in run.seen}
                for tid in sorted(threads, key=lambda tid: tid in known):
                    try:
                        done &= self._visit(run, tid, tid in known)
                    except (OSError, ProbeError) as exc:
                        run.failed.append(exc)
                run.inherited = frozenset()
            if done and self._settled(run):
                return
        if not run.failed:
            raise ControlError(
                f"process {key.pid} starts and ends threads too fast to tell whether "
                "all have their priority back"
            )

    def _begin(self, run: _Restoration) -> bool:
        """Whether nothing was restored yet.

        If the main thread was ``SCHED_BATCH`` before, it is restored before the first list: it
        then is not idle any more, unlike a lowered one that takes over its ID."""
        key, previous = run.key, run.previous
        try:
            untouched = self._is_untouched(key, previous)
            if previous.get("sched") != _SCHED_BATCH:
                return untouched
            return self._visit(run, key.pid, False) and untouched
        except (OSError, ProbeError) as exc:
            run.failed.append(exc)
            return False

    def _visit(self, run: _Restoration, tid: int, known: bool) -> bool:
        """Restores a thread that was not seen before. Whether it had its own priority, see
        :meth:`_restore_thread`. With ``known`` one with its ID was seen."""
        key = run.key
        born = self._born(key, tid)
        later = known
        if known and (born is None or (tid, born) in run.seen):
            if tid != key.pid or self._is_own(key, run.previous, run.program):
                return True
            later = False
        if tid == key.pid:
            replaced = run.program.replaced()
            later = replaced is True
            if _differ(run.previous) and (
                later or (replaced is None and known and not self._another_lives(key, run.previous))
            ):
                self._take_for_another(run, sure=later)
                later = True
        previous = run.previous
        run.seen.add((tid, born))
        if later and tid == key.pid:
            run.program.renew()
        elif tid not in run.inherited and self._may_have_chosen(key, tid, previous, later):
            run.unsure.add((tid, born))
            return True
        own = self._restore_thread(key, tid, previous, run.failed, later=later)
        now = self._read(key, tid, self._calls.ioprio_get)
        if now is not None and not _is_lowest("io", now):
            run.raised.add(tid)
        return own

    def _all_restored(self, run: _Restoration, whole: frozenset[int]) -> bool:
        """Whether all threads there were at some moment had been restored before it. What
        started since then has nothing from a lowered one."""
        if not whole or not whole <= {tid for tid, _ in run.seen}:
            return False
        key = run.key
        try:
            return all((tid, self._born(key, tid)) in run.seen for tid in whole) and (
                key.pid not in whole or self._is_own(key, run.previous, run.program)
            )
        except (OSError, ProbeError) as exc:
            run.failed.append(exc)
            return False

    def _settled(self, run: _Restoration) -> bool:
        """Whether nothing is left to look at. Tells of a thread that may have chosen
        ``SCHED_BATCH`` itself, or may be lowered.

        One that is about to end has no I/O class any more, but is listed for a moment. As it
        may have started another, the threads are then listed again."""
        if not run.unsure:
            return True
        time.sleep(_ENDING_S)
        for tid, born in sorted(run.unsure, key=lambda each: each[0]):
            try:
                if self._born(run.key, tid) == born and self._may_have_chosen(
                    run.key, tid, run.previous, later=True
                ):
                    run.failed.append(
                        ProbeError(f"whether thread {tid} chose its scheduler cannot be told")
                    )
            except (OSError, ProbeError) as exc:
                run.failed.append(exc)
        run.seen -= run.unsure
        run.unsure.clear()
        return bool(run.failed)

    def forget(self, key: ProcessKey) -> None:
        return None

    def close(self) -> None:
        return None


class MacosCalls:
    def getpid(self) -> int:
        return os.getpid()

    def kill(self, pid: int, number: int) -> None:
        os.kill(pid, number)

    def get_priority(self, which: int, who: int) -> int:
        posix: Any = os
        return int(posix.getpriority(which, who))

    def set_priority(self, which: int, who: int, value: int) -> None:
        posix: Any = os
        posix.setpriority(which, who, value)


class MacosControl:
    """Signals and the background band.

    macOS has no handle that stays with one process instance. The start time is read right
    before each call; a process that ends and whose PID is given out again between the two
    would be hit. PIDs are handed out in turn, so that needs all others to be used up in
    that moment.
    """

    outlives_daemon = True

    def __init__(
        self,
        runner: Runner = subprocess.run,
        *,
        identity: MacosIdentity | None = None,
        calls: MacosCalls | None = None,
    ) -> None:
        self._identity = identity or MacosIdentity(runner)
        self._calls = calls or MacosCalls()

    def pause_problem(self) -> str | None:
        return None

    def _prove(self, key: ProcessKey) -> None:
        _refuse(key, self._calls.getpid())
        with _changing(key):
            user = self._identity.user_of(key)
        if user is None:
            raise _gone(key)
        if user != self._identity.euid:
            raise ControlError(f"process {key.pid} belongs to another user")

    def _send(self, key: ProcessKey, number: int) -> None:
        self._prove(key)
        with _changing(key):
            self._calls.kill(key.pid, number)

    def pause(self, key: ProcessKey) -> None:
        self._send(key, _signal("SIGSTOP", 17))

    def resume(self, key: ProcessKey) -> None:
        self._send(key, _signal("SIGCONT", 19))

    def terminate(self, key: ProcessKey) -> None:
        self._send(key, _signal("SIGTERM", 15))

    def _before(self, key: ProcessKey, nice: bool) -> dict[str, int]:
        previous = {"background": 0}
        if nice:
            niceness = self._calls.get_priority(_PRIO_PROCESS, key.pid)
            if niceness < _NICE_STEP:
                previous["nice"] = niceness
        return previous

    def peek(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        self._prove(key)
        with _changing(key):
            return self._before(key, nice)

    def lower(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        """The background band (CPU, disk and network); ``nice`` also adds 10 once."""
        self._prove(key)
        with _changing(key):
            previous = self._before(key, nice)
            self._calls.set_priority(_PRIO_DARWIN_PROCESS, key.pid, _PRIO_DARWIN_BG)
            if "nice" in previous:
                self._calls.set_priority(_PRIO_PROCESS, key.pid, previous["nice"] + _NICE_STEP)
        return previous

    def restore(self, key: ProcessKey, previous: Mapping[str, int]) -> None:
        """Ends the background state. macOS does not tell that of another process, so one
        that somebody else had set from outside ends too."""
        if not previous:
            return
        self._prove(key)
        with _changing(key):
            failed: OSError | None = None
            if "background" in previous:
                try:
                    self._calls.set_priority(_PRIO_DARWIN_PROCESS, key.pid, previous["background"])
                except OSError as exc:
                    failed = exc
            old = previous.get("nice")
            if old is not None and self._calls.get_priority(_PRIO_PROCESS, key.pid) > old:
                with suppress(PermissionError):
                    self._calls.set_priority(_PRIO_PROCESS, key.pid, old)
            if failed is not None:
                raise failed

    def forget(self, key: ProcessKey) -> None:
        return None

    def close(self) -> None:
        return None


class _Api(Protocol):
    def open_with(self, pid: int, access: int) -> int | None: ...
    def current_process(self) -> int: ...
    def created_at(self, process: int) -> int: ...
    def running(self, process: int) -> bool: ...
    def user_sid(self, process: int) -> bytes: ...
    def priority_class(self, process: int) -> int: ...
    def set_priority_class(self, process: int, priority: int) -> None: ...
    def terminate_process(self, process: int, exit_code: int = 1) -> None: ...
    def can_change_process_state(self) -> bool: ...
    def suspend_process(self, process: int) -> int: ...
    def resume_process(self, state: int, process: int) -> None: ...
    def close(self, handle: int) -> None: ...
    def discard(self, handle: int) -> None: ...


class WindowsControl:
    """Suspension that ends with this process, priority classes and ``TerminateProcess``."""

    outlives_daemon = False

    def __init__(self, api: _Api | None = None, *, pid: int | None = None) -> None:
        self._api: _Api = api if api is not None else GuardKernel32()
        self._pid = os.getpid() if pid is None else pid
        self._paused: dict[ProcessKey, int] = {}

    def pause_problem(self) -> str | None:
        if not self._api.can_change_process_state():
            return "pausing is not possible on this Windows: ntdll has no process state change"
        return None

    @contextmanager
    def _proven(self, key: ProcessKey, access: int) -> Iterator[int]:
        """A handle to that very process, which also keeps its PID from being reused."""
        _refuse(key, self._pid, lowest=4)
        api = self._api
        with _changing(key):
            handle = api.open_with(
                key.pid, access | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
            )
            if handle is None:
                raise _gone(key)
            try:
                if api.created_at(handle) != key.started or not api.running(handle):
                    raise _gone(key)
                if api.user_sid(handle) != api.user_sid(api.current_process()):
                    raise ControlError(f"process {key.pid} belongs to another user")
                yield handle
            finally:
                api.discard(handle)

    def pause(self, key: ProcessKey) -> None:
        problem = self.pause_problem()
        if problem is not None:
            raise ControlError(problem)
        with self._proven(key, PROCESS_SUSPEND_RESUME | PROCESS_SET_INFORMATION) as handle:
            if key not in self._paused:
                self._paused[key] = self._api.suspend_process(handle)

    def resume(self, key: ProcessKey) -> None:
        try:
            with self._proven(key, PROCESS_SUSPEND_RESUME) as handle:
                state = self._paused.get(key)
                if state is not None:
                    self._api.resume_process(state, handle)
                    self._release(key)
        except ProcessGone:
            self._release(key)
            raise

    def _release(self, key: ProcessKey) -> None:
        state = self._paused.pop(key, None)
        if state is not None:
            self._api.discard(state)

    def _before(self, handle: int, wanted: int) -> dict[str, int]:
        current = self._api.priority_class(handle)
        if current not in _CLASS_ORDER or _CLASS_ORDER.index(current) <= _CLASS_ORDER.index(wanted):
            return {}
        return {"priority_class": current}

    def peek(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        wanted = IDLE_PRIORITY_CLASS if nice else BELOW_NORMAL_PRIORITY_CLASS
        with self._proven(key, PROCESS_SET_INFORMATION) as handle:
            return self._before(handle, wanted)

    def lower(self, key: ProcessKey, *, nice: bool) -> Mapping[str, int]:
        """Below normal, or idle with ``nice``; a class that is lower already stays."""
        wanted = IDLE_PRIORITY_CLASS if nice else BELOW_NORMAL_PRIORITY_CLASS
        with self._proven(key, PROCESS_SET_INFORMATION) as handle:
            previous = self._before(handle, wanted)
            if previous:
                self._api.set_priority_class(handle, wanted)
            return previous

    def forget(self, key: ProcessKey) -> None:
        self._release(key)

    def restore(self, key: ProcessKey, previous: Mapping[str, int]) -> None:
        """Only one that is still lowered."""
        if "priority_class" not in previous:
            return
        with self._proven(key, PROCESS_SET_INFORMATION) as handle:
            if self._api.priority_class(handle) in _CLASS_ORDER[:2]:
                self._api.set_priority_class(handle, previous["priority_class"])

    def terminate(self, key: ProcessKey) -> None:
        with self._proven(key, PROCESS_TERMINATE) as handle:
            self._api.terminate_process(handle, 1)

    def close(self) -> None:
        """Lets every paused process run again."""
        for key in tuple(self._paused):
            with suppress(ControlError):
                self.resume(key)
            self._release(key)


def for_this_system() -> ProcessControl:
    if hostos.is_linux():
        return LinuxControl()
    if hostos.is_macos():
        return MacosControl()
    if hostos.is_windows():
        return WindowsControl()
    raise PlatformUnsupportedError("the memory guard needs Linux, macOS or Windows")
