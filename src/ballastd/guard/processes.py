"""Every process of the host from one list, on Linux, macOS and Windows.

``memory`` is for ranking and for people only. On Linux it is ``RssAnon``, an upper bound
of what a process holds alone, as forks count the pages they share once each. On macOS it is
the physical footprint; where ``libproc`` cannot tell (another user) it is resident memory,
which also counts shared pages in every process that maps them.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Final, Protocol

from ballastd import hostos
from ballastd.errors import PlatformUnsupportedError, ProbeError
from ballastd.guard.model import ProcessKey, ProcessRow, ProcessTable
from ballastd.guard.windows import GuardKernel32, ProcessDetail
from ballastd.probes import macos_private
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.linux_uma import LinuxUMAProbe, count, reading
from ballastd.probes.macos_sysctl import SysctlReader
from ballastd.probes.macos_uma import MacosUnifiedMemoryProbe, Runner, run_tool
from ballastd.probes.process_group import (
    ProcessGroupProbe,
    _links,
    parse_group_scope,
    parse_lstart,
)
from ballastd.probes.windows_jobs import WindowsJobProbe, read_boot_id

__all__ = [
    "LinuxProcessTable",
    "LinuxStat",
    "MacosIdentity",
    "MacosProcessTable",
    "WindowsProcessTable",
    "for_this_system",
    "linux_alive",
    "linux_stat",
    "linux_status",
    "scope_reader",
    "started",
]

_PS: Final = "/bin/ps"
_PS_COLUMNS: Final = ("pid", "ppid", "uid", "ruid", "stat", "rss", "lstart", "command")
_ENDED: Final = ("Z", "X", "x")
_LOOKS: Final = 8
"""How often the threads of a process whose main one ended are looked at before giving up."""
_US: Final = 1_000_000
_WALKS: Final = 3
_SZOMB: Final = 5


@dataclass(frozen=True, slots=True)
class LinuxStat:
    """What ``/proc/<pid>/stat`` says of a process, or of one thread in its ``task``."""

    comm: str
    state: str
    parent: int
    started: int
    """Clock ticks after boot."""
    threads: int
    """How many the process has, with those that ended and were not waited for."""

    @property
    def thread_ended(self) -> bool:
        """Of a process that is only its main thread: the others may live on, see
        :func:`linux_alive`."""
        return self.state in _ENDED


def _linux_text(proc_root: Path, pid: int, name: str) -> str | None:
    """``None`` only if there is no such process. Any other failure is an error."""
    try:
        return (proc_root / str(pid) / name).read_bytes().decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError):
        return None


def linux_stat(proc_root: Path, pid: int) -> LinuxStat | None:
    """``None`` only if there is no such process.

    Raises :class:`ProbeError` if what it says cannot be read: it may well be alive."""
    with reading(f"the state of process {pid}"):
        text = _linux_text(proc_root, pid, "stat")
        if text is None:
            return None
        head, _, tail = text.rpartition(")")
        fields = tail.split()
        return LinuxStat(
            comm=head.partition("(")[2],
            state=fields[0],
            parent=int(fields[1]),
            started=int(fields[19]),
            threads=int(fields[17]),
        )


def _linux_threads(proc_root: Path, pid: int) -> tuple[LinuxStat | None, int, frozenset[int]]:
    """A thread that lives, its ID, and all that had ended before one was found."""
    ended: set[int] = set()
    threads = proc_root / str(pid) / "task"
    with reading(f"the threads of process {pid}"):
        try:
            tids = sorted(int(entry.name) for entry in threads.iterdir())
        except (FileNotFoundError, ProcessLookupError):
            tids = []
    for tid in tids:
        found = linux_stat(threads, tid)
        if found is not None and not found.thread_ended:
            return found, tid, frozenset(ended)
        if found is not None:
            ended.add(tid)
    return None, 0, frozenset(ended)


def linux_alive(proc_root: Path, pid: int) -> tuple[LinuxStat, int] | None:
    """The process ``pid`` and a thread of it that lives, whose state it has. ``None`` if there
    is no such process or all its threads ended.

    The main thread can end before the others. Linux then shows the process as a zombie, but
    counts more than one thread. A list alone does not prove that none of them lives: one can
    start another and end while it is read. It does if the same ended ones are found twice
    and the process had no others in between.

    Raises :class:`ProbeError` if it cannot be told."""
    released = False
    before: frozenset[int] = frozenset()
    for _ in range(_LOOKS):
        found = linux_stat(proc_root, pid)
        if found is None:
            return None
        if not found.thread_ended:
            return found, pid
        if found.threads == 1 or (released and not found.threads):
            return None
        if not found.threads:
            released = True
            continue
        living, tid, ended = _linux_threads(proc_root, pid)
        if living is not None:
            again = linux_stat(proc_root, pid)
            if again is not None and again.started == found.started:
                return replace(again, state=living.state), tid
        elif ended == before and len(ended) == found.threads:
            return None
        before = ended
    raise ProbeError(f"whether a thread of process {pid} still lives cannot be told")


def linux_status(proc_root: Path, pid: int) -> tuple[tuple[int, int] | None, int]:
    """``((real, effective) user, anonymous bytes)``; a kernel thread has no memory line.

    The user is ``None`` only if there is no such process. Raises :class:`ProbeError` if
    what it says cannot be read."""
    users: tuple[int, int] | None = None
    anonymous = 0
    with reading(f"the status of process {pid}"):
        text = _linux_text(proc_root, pid, "status")
        if text is None:
            return None, 0
        for line in text.splitlines():
            name, _, value = line.partition(":")
            if name == "Uid":
                real, effective = value.split()[:2]
                users = (int(real), int(effective))
            elif name == "RssAnon":
                anonymous = int(value.split()[0]) * 1024
        if users is None:
            raise ValueError("no user")
    return users, anonymous


class LinuxProcessTable:
    """One pass over ``/proc``. A process that ends during it or cannot be read is left out.

    One whose main thread ended is read through a thread that lives: only that one still has
    the memory, the arguments and the program."""

    def __init__(self, proc_root: Path = Path("/proc"), *, euid: int | None = None) -> None:
        self._root = proc_root
        self._probe = LinuxUMAProbe(proc_root)
        self._euid = euid

    @property
    def euid(self) -> int:
        if self._euid is None:
            self._euid = hostos.geteuid("the memory guard")
        return self._euid

    def boot_id(self) -> str:
        return self._probe.read_boot_id()

    def started(self, pid: int) -> int | None:
        found = linux_alive(self._root, pid)
        return None if found is None else found[0].started

    def key_of(self, pid: int) -> ProcessKey | None:
        started = self.started(pid)
        return None if started is None else ProcessKey(pid, started)

    def recorded(self, pid: int, start_time_ticks: int, boot_id: str) -> ProcessKey | None:
        return ProcessKey(pid, start_time_ticks) if boot_id == self.boot_id() else None

    def lives(self, key: ProcessKey) -> bool:
        return self.started(key.pid) == key.started

    def read(self, *, first: int | None = None) -> tuple[ProcessRow, ...]:
        """``first`` is for Windows only."""
        with reading("the process list"):
            names = (entry.name for entry in self._root.iterdir())
            pids = sorted(int(name) for name in names if name.isdecimal())
        rows = (self._row(pid) for pid in pids)
        return tuple(row for row in rows if row is not None)

    def _row(self, pid: int) -> ProcessRow | None:
        try:
            alive = linux_alive(self._root, pid)
            if alive is None:
                return None
            stat, tid = alive
            directory = self._root / str(pid)
            users, anonymous = linux_status(self._root, pid)
            if tid != pid:
                directory = directory / "task" / str(tid)
                _, anonymous = linux_status(directory.parent, tid)
        except ProbeError:
            return None
        if users is None:
            return None
        try:
            raw = (directory / "cmdline").read_bytes()
        except OSError:
            return None
        argv = tuple(raw.decode("utf-8", "replace").removesuffix("\0").split("\0")) if raw else ()
        return ProcessRow(
            key=ProcessKey(pid, stat.started),
            parent=stat.parent,
            name=self._name(directory, stat.comm, argv),
            argv=argv,
            memory=anonymous,
            mine=users == (self.euid, self.euid),
            paused=stat.state == "T",
        )

    @staticmethod
    def _name(directory: Path, comm: str, argv: tuple[str, ...]) -> str:
        """The file name of the executable; ``comm`` is cut to 15 characters."""
        try:
            target = str((directory / "exe").readlink())
        except OSError:
            first = PurePosixPath(argv[0]).name if argv else ""
            return first if len(comm) >= 15 and first.startswith(comm) else comm
        return PurePosixPath(target.removesuffix(" (deleted)")).name


class MacosIdentity:
    """When a macOS process started, in microseconds, and whose it is.

    ``libproc`` tells microseconds, and is asked for processes of our own user. Any other
    gets the whole seconds of ``ps``. A :class:`ProcessKey` says which of the two it has.
    """

    def __init__(
        self,
        runner: Runner = subprocess.run,
        *,
        library: Any = None,
        euid: int | None = None,
    ) -> None:
        self._runner = runner
        self.library = macos_private._load() if library is None else library
        self._euid = euid
        self.kill: Callable[[int, int], None] = os.kill

    @property
    def euid(self) -> int:
        if self._euid is None:
            self._euid = hostos.geteuid("the memory guard")
        return self._euid

    def own(self, pid: int) -> tuple[int, int] | None:
        """``(start, user)`` from ``libproc``, only for a live process whose real and effective
        user are ours."""
        if self.library is None:
            return None
        info = macos_private._BsdInfo()
        size = ctypes.sizeof(info)
        if self.library.proc_pidinfo(pid, macos_private._BSD_INFO, 0, ctypes.byref(info), size) != (
            size
        ):
            return None
        status, user, real = (int(info.numbers[index]) for index in (1, 5, 7))
        if status == _SZOMB or user != self.euid or real != self.euid:
            return None
        return int(info.start_s) * _US + int(info.start_us), user

    def footprint(self, pid: int) -> int | None:
        if self.library is None:
            return None
        usage = macos_private._Usage()
        if self.library.proc_pid_rusage(pid, macos_private._RUSAGE_V0, ctypes.byref(usage)):
            return None
        return int(usage.footprint)

    def look(self, pid: int) -> tuple[int, int] | None:
        """``(start, user)`` of a live process, or ``None`` if there is none. ``user`` is ours
        only if the effective and the real one are. Raises :class:`ProbeError` if neither
        ``libproc`` nor ``ps`` tells of it and it is not known to be gone."""
        return self.own(pid) or self._listed(pid)

    def user_of(self, key: ProcessKey) -> int | None:
        """Whose the live process ``key`` is, or ``None`` if it ended or its PID was given to
        another one.

        Of a key that came from ``ps`` the second is all there is to compare. Any other is the
        same process only if ``libproc`` tells the same microsecond; ``ps`` can only tell that
        it is not. Raises :class:`ProbeError` if the second is the same and ``libproc`` does
        not answer, or if it is not known where a key in whole seconds came from and
        ``libproc`` tells another microsecond: that is the same process or a later one."""
        own = self.own(key.pid)
        found = own or self._listed(key.pid)
        if found is None or found[0] // _US != key.started // _US:
            return None
        begun, user = found
        if key.exact is False or (own is not None and begun == key.started):
            return user
        if own is None:
            raise ProbeError(f"the exact start time of process {key.pid} cannot be read")
        if key.exact is None and key.started % _US == 0:
            raise ProbeError(f"nobody knows how exact the recorded start of process {key.pid} is")
        return None

    def _absent(self, pid: int) -> bool:
        """Whether the system knows no process ``pid``, not even one that has ended and was
        not waited for."""
        try:
            self.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (OSError, OverflowError):
            return False
        return False

    def _listed(self, pid: int) -> tuple[int, int] | None:
        """What ``ps`` tells, see :meth:`look`.

        It fails in the same way if there is no such process and if it could not look, so only
        the system itself can then tell that the process is gone."""
        argv = [_PS, "-p", str(pid), "-o", "uid=", "-o", "ruid=", "-o", "stat="]
        argv += ["-o", "lstart="]
        done = run_tool(argv, self._runner)
        if done.returncode < 0:
            raise ProbeError("ps was ended by a signal")
        if done.returncode != 0 or not done.stdout.strip():
            if self._absent(pid):
                return None
            raise ProbeError(f"ps does not tell of process {pid}")
        with reading("ps"):
            user, real, state, begun = done.stdout.strip().split(maxsplit=3)
            if state.startswith("Z"):
                return None
            whose = count(user)
            return parse_lstart(begun) * _US, count(real) if whose == self.euid else whose


def _parse_ps_names(text: str) -> dict[int, str]:
    """``{pid: argv[0]}`` of ``ps -o pid= -o comm=``; the name may hold spaces."""
    names: dict[int, str] = {}
    for line in text.splitlines():
        pid, _, name = line.strip().partition(" ")
        if pid.isdecimal():
            names[int(pid)] = name.strip()
    return names


def _split_command(command: str, first: str) -> tuple[str, ...]:
    """``ps`` joins arguments with spaces; only the first is known to be one piece."""
    if first and (command == first or command.startswith(first + " ")):
        return (first, *command[len(first) :].split())
    return tuple(command.split())


class MacosProcessTable:
    """Two ``ps`` calls: one for the figures and arguments, one for the program names."""

    def __init__(
        self,
        runner: Runner = subprocess.run,
        *,
        identity: MacosIdentity | None = None,
        sysctl: SysctlReader | None = None,
    ) -> None:
        self._runner = runner
        self._identity = identity or MacosIdentity(runner)
        self._probe = MacosUnifiedMemoryProbe(runner, sysctl)

    def boot_id(self) -> str:
        return self._probe.read_boot_id()

    def started(self, pid: int) -> int | None:
        found = self._identity.look(pid)
        return None if found is None else found[0]

    def key_of(self, pid: int) -> ProcessKey | None:
        own = self._identity.own(pid)
        found = own or self._identity.look(pid)
        return None if found is None else ProcessKey(pid, found[0], exact=own is not None)

    def recorded(self, pid: int, start_time_ticks: int, boot_id: str) -> ProcessKey | None:
        """The ledger has the whole seconds of ``ps``. They are a date, so that the boot does
        not matter."""
        return ProcessKey(pid, start_time_ticks * _US, exact=False)

    def lives(self, key: ProcessKey) -> bool:
        return self._identity.user_of(key) is not None

    def _ps(self, columns: Iterable[str]) -> str:
        argv = [_PS, "-A", "-ww"]
        for column in columns:
            argv += ["-o", f"{column}="]
        done = run_tool(argv, self._runner)
        if done.returncode != 0 or not done.stdout.strip():
            raise ProbeError("ps listed no process")
        return done.stdout

    def read(self, *, first: int | None = None) -> tuple[ProcessRow, ...]:
        """``first`` is for Windows only."""
        figures = self._ps(_PS_COLUMNS)
        names = _parse_ps_names(self._ps(("pid", "comm")))
        rows: list[ProcessRow] = []
        for line in figures.splitlines():
            row = self._row(line, names)
            if row is not None:
                rows.append(row)
        return tuple(rows)

    def _row(self, line: str, names: dict[int, str]) -> ProcessRow | None:
        fields = line.split(maxsplit=11)
        if len(fields) < 11 or fields[4].startswith("Z"):
            return None
        try:
            pid, parent, user, real, rss = (count(fields[index]) for index in (0, 1, 2, 3, 5))
            begun = parse_lstart(" ".join(fields[6:11])) * _US
        except (ValueError, ProbeError):
            return None
        first = names.get(pid)
        if first is None:
            return None
        mine = user == real == self._identity.euid
        unsure = False
        memory = rss * 1024
        exact = self._identity.own(pid) if mine else None
        if mine:
            mine = exact is not None or self._identity.library is None
            unsure = not mine
            if exact is not None:
                begun = exact[0]
                footprint = self._identity.footprint(pid)
                memory = memory if footprint is None else footprint
        return ProcessRow(
            key=ProcessKey(pid, begun, exact=exact is not None),
            parent=parent,
            name=PurePosixPath(first).name.removeprefix("-"),
            argv=_split_command(fields[11] if len(fields) > 11 else "", first),
            memory=memory,
            mine=mine,
            paused=fields[4].startswith("T"),
            unsure=unsure,
        )


class _Api(Protocol):
    def process_details(self) -> tuple[ProcessDetail, ...]: ...
    def open_process(self, pid: int) -> int | None: ...
    def current_process(self) -> int: ...
    def created_at(self, process: int) -> int: ...
    def running(self, process: int) -> bool: ...
    def user_sid(self, process: int) -> bytes: ...
    def command_line(self, process: int) -> str: ...
    def split_command_line(self, text: str) -> tuple[str, ...]: ...
    def discard(self, handle: int) -> None: ...


class WindowsProcessTable:
    """One system process list. Arguments are read for our own processes, once each.

    Looking into a process can take tens of milliseconds on a host that is short of
    memory. One read spends at most ``budget_s`` on new ones, the largest first. The rest
    are reported as not ours, so nothing touches them, and are looked at by later reads.
    """

    def __init__(
        self,
        api: _Api | None = None,
        *,
        boot_id: Callable[[], str] | None = None,
        budget_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget_s = budget_s
        self._clock = clock
        kernel = GuardKernel32()
        self._api: _Api = kernel if api is None else api
        self._read_boot = boot_id or (lambda: read_boot_id(kernel))
        self._boot: str | None = None
        self._user: bytes | None = None
        self._known: dict[ProcessKey, tuple[bool, tuple[str, ...]]] = {}
        self._lock = threading.Lock()

    def boot_id(self) -> str:
        if self._boot is None:
            self._boot = self._read_boot()
        return self._boot

    def started(self, pid: int) -> int | None:
        """One that may not be looked into is still in the list of the system."""
        try:
            handle = self._api.open_process(pid)
            if handle is None:
                return None
            try:
                return self._api.created_at(handle) if self._api.running(handle) else None
            finally:
                self._api.discard(handle)
        except OSError:
            with reading("the process list"):
                listed = self._api.process_details()
            return next((each.created for each in listed if each.pid == pid), None)

    def key_of(self, pid: int) -> ProcessKey | None:
        started = self.started(pid)
        return None if started is None else ProcessKey(pid, started)

    def recorded(self, pid: int, start_time_ticks: int, boot_id: str) -> ProcessKey | None:
        """The boot does not matter: a creation time is a date, and what stands for the boot
        can change without one, see :func:`~ballastd.probes.windows_jobs.read_boot_id`."""
        return ProcessKey(pid, start_time_ticks)

    def lives(self, key: ProcessKey) -> bool:
        return self.started(key.pid) == key.started

    def read(self, *, first: int | None = None) -> tuple[ProcessRow, ...]:
        """``first`` is looked into before all others, whatever the budget."""
        with self._lock:
            return self._read(first)

    def _read(self, first: int | None) -> tuple[ProcessRow, ...]:
        try:
            listed = self._api.process_details()
        except OSError as exc:
            raise ProbeError(f"cannot list processes: {exc}") from exc
        created = {each.pid: each.created for each in listed}
        known: dict[ProcessKey, tuple[bool, tuple[str, ...]]] = {}
        rows: list[ProcessRow] = []
        self._look_into(listed, known, first)
        for each in listed:
            if not each.pid:
                continue
            key = ProcessKey(each.pid, each.created)
            mine, argv = known.get(key, (False, ()))
            older = created.get(each.parent)
            row = ProcessRow(
                key=key,
                parent=each.parent,
                name=each.name[:-4] if each.name.lower().endswith(".exe") else each.name,
                argv=argv,
                memory=max(0, each.private_working_set),
                mine=mine,
                paused=each.suspended,
            )
            rows.append(replace(row, parent=0) if older is None or older > each.created else row)
        self._known = known
        return tuple(rows)

    def _look_into(
        self,
        listed: tuple[ProcessDetail, ...],
        known: dict[ProcessKey, tuple[bool, tuple[str, ...]]],
        first: int | None,
    ) -> None:
        new: list[tuple[int, ProcessKey]] = []
        for each in listed:
            key = ProcessKey(each.pid, each.created)
            found = self._known.get(key)
            if each.pid and each.pid == first and (found is None or not found[0]):
                known[key] = self._inspect(key)
            elif found is not None:
                known[key] = found
            elif each.pid:
                new.append((each.private_working_set, key))
        deadline = self._clock() + self._budget_s
        for _, key in sorted(new, reverse=True):
            known[key] = self._inspect(key)
            if self._clock() >= deadline:
                break

    def _inspect(self, key: ProcessKey) -> tuple[bool, tuple[str, ...]]:
        """``(mine, argv)``; what cannot be read is not ours."""
        api = self._api
        mine = False
        argv: tuple[str, ...] = ()
        with suppress(OSError):
            handle = api.open_process(key.pid)
            if handle is None:
                return mine, argv
            try:
                if self._user is None:
                    self._user = api.user_sid(api.current_process())
                if api.created_at(handle) == key.started and api.user_sid(handle) == self._user:
                    mine = True
                    argv = api.split_command_line(api.command_line(handle))
            finally:
                api.discard(handle)
        return mine, argv


def scope_reader(probe: object) -> Callable[[str], tuple[int, ...]] | None:
    """Every PID of a workload's scope as ``probe`` knows it, or ``None`` if it has no scopes.

    None at all only for a scope that is gone. Raises :class:`~ballastd.errors.ProbeError` or
    :class:`OSError` for one that cannot be listed.

    It may be called from a worker thread, and stores nothing. On macOS nobody has to prove
    whose group it is, as too much is better left alone than too little; no sweep moves
    a process from one record to another while they are read. On Windows
    a process that left its job is named only once a sweep has found it.
    """
    if isinstance(probe, CgroupV2Probe):
        cgroups = probe

        def of_cgroup(scope: str) -> tuple[int, ...]:
            """Again if a group below it was removed meanwhile, which fails the walk."""
            for _ in range(_WALKS - 1):
                with suppress(ProbeError):
                    return cgroups.scope_pids(scope)
                if cgroups.scope_removed(scope):
                    return ()
            return cgroups.scope_pids(scope)

        return of_cgroup
    if isinstance(probe, ProcessGroupProbe):
        groups = probe

        def of_group(scope: str) -> tuple[int, ...]:
            pgid, _ = parse_group_scope(scope)
            listed, unread = groups._every()
            links = _links(unread)
            if not listed or len(links) < len(unread):
                raise ProbeError("ps does not tell the group of every process")
            with groups._looking:
                known = groups._running(scope, listed)
                recorded = groups._recorded_pids(scope)
            found = {
                pid
                for pid, (_, row) in listed.items()
                if not row.zombie and (row.pgid == pgid or pid in known)
            }
            found |= {pid for pid, (_, group) in links.items() if group == pgid or pid in recorded}
            return tuple(sorted(found))

        return of_group
    if isinstance(probe, WindowsJobProbe):
        jobs = probe

        def of_job(scope: str) -> tuple[int, ...]:
            with jobs._lock, jobs._job(scope) as job:
                held = jobs._scopes.get(scope)
                if job is None or (held is not None and held.closing):
                    return ()
                pids = jobs._pids(job, held)
                return tuple(pids if held is None else pids | held.members.keys())

        return of_job
    return None


def for_this_system() -> ProcessTable:
    if hostos.is_linux():
        return LinuxProcessTable()
    if hostos.is_macos():
        return MacosProcessTable()
    if hostos.is_windows():
        return WindowsProcessTable()
    raise PlatformUnsupportedError("the memory guard needs Linux, macOS or Windows")


def started(pid: int) -> int | None:
    """Start time of the live process ``pid``, as the daemon on this system counts it."""
    return for_this_system().started(pid)
