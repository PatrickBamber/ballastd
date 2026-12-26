"""In-memory stand-ins for kernel32, ntdll, pdh, winreg and msvcrt.

They sit below :mod:`ctypes`: the code under test builds the real structures and
passes real pointers, and these fill them in, so layouts and calls are exercised on
every host.
"""

from __future__ import annotations

import ctypes
import errno
import os
import subprocess
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from ballastd.probes.windows_gpu import (
    DIRECTX_KEY,
    DISPLAY_CLASS_KEY,
    PDH_MORE_DATA,
    CounterItem,
)
from ballastd.win32 import CREATE_SUSPENDED, INVALID_HANDLE, Kernel32, SystemProcessInformation

GIB = 2**30
WIN_BOOT = "11111111-1111-4111-8111-111111111111"
FAILED = {
    "WaitForSingleObject": 0xFFFFFFFF,
    "ResumeThread": 0xFFFFFFFF,
    "CreateToolhelp32Snapshot": INVALID_HANDLE,
}
"""What a failed call returns, unless that is 0 or an ``NTSTATUS``."""
CLOCKS = {"GetTickCount64", "GetSystemTimePreciseAsFileTime"}
"""Calls that Windows does not let fail."""


class Function:
    """Callable like a ``ctypes`` function, including settable prototypes."""

    def __init__(self, call: Callable[..., Any]) -> None:
        self.call = call
        self.restype: Any = None
        self.argtypes: Any = None

    def __call__(self, *args: Any) -> Any:
        return self.call(*args)


@dataclass(eq=False)
class FakeProcess:
    pid: int
    created: int
    parent: int = 0
    working_set: int = 0
    private: int = 0
    exit_code: int | None = None
    suspended: bool = False
    denied: bool = False
    survives_break: bool = False
    unassignable: bool = False


@dataclass
class FakePort:
    """An I/O completion port: a queue of (message, value)."""

    queue: deque[tuple[int, int]] = field(default_factory=deque)


@dataclass
class FakeJob:
    name: str
    limits: int = 0
    pids: list[int] = field(default_factory=list)
    handles: int = 0
    port: FakePort | None = None

    def post(self, message: int, value: int) -> None:
        if self.port is not None:
            self.port.queue.append((message, value))

    def add(self, pid: int) -> None:
        self.pids.append(pid)
        self.post(6, pid)

    def leave(self, pid: int, code: int) -> None:
        self.pids.remove(pid)
        self.post(8 if code >= 0xC0000000 else 7, pid)
        if not self.pids:
            self.post(4, 0)


_Target = FakeProcess | FakeJob | FakePort | int | str


class FakeWindows:
    """Processes, jobs and handles; ``api`` is the real wrapper on top of them."""

    def __init__(self) -> None:
        self.processes: dict[int, FakeProcess] = {}
        self.jobs: dict[str, FakeJob] = {}
        self.handles: dict[int, _Target] = {}
        self.error = 0
        self.private_supported = True
        self.performance: tuple[int, int, int] | Literal["missing"] | None = (
            4096,
            72 * GIB // 4096,
            27 * GIB // 4096,
        )
        """Page size, commit limit and commit total in pages; ``None``: the call fails."""
        self.list_growth = 0
        self.console = True
        self.fail: dict[str, int] = {}
        self.calls: list[str] = []
        self.meanwhile: Callable[[str], None] = lambda _: None
        """Called with the name of every library call right before it: what others do."""
        self.lingering: list[FakeProcess] = []
        """Processes that are listed although they have ended."""
        self.breaks: list[int] = []
        self.looked_up: list[int] = []
        """The PIDs passed to ``OpenProcess``."""
        self._next_handle = 0x100
        self.next_pid = 4004
        self._clock = 133_000_000_000_000_000
        self.same_tick = False
        """Let the next process be as old as the last one, unless that one had its PID."""
        self.uptime_ms = 600_000
        self.pace_ms = 100
        """How long after the last process the next one is created."""
        self._identities: set[tuple[int, int, int]] = set()
        self._cursor = 0
        self.inherits_jobs = True
        self.own = FakeProcess(1000, 132_000_000_000_000_000)
        self.api = Kernel32(lambda _: self.library(), lambda: self.error)

    def library(self) -> Any:
        names = [n for n in dir(self) if n[0].isupper()]
        if self.performance == "missing":
            names.remove("K32GetPerformanceInfo")
        return type("Library", (), {n: Function(self._guard(n)) for n in names})

    def _guard(self, name: str) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            self.calls.append(name)
            self.meanwhile(name)
            if name in self.fail and name not in CLOCKS:
                self.error = self.fail[name]
                return self.error if name.startswith("Nt") else FAILED.get(name, 0)
            self.error = 0
            return getattr(self, name)(*args)

        return call

    def spawn(self, *, pid: int | None = None, **kwargs: Any) -> FakeProcess:
        """A new process, not older than any other; ``pid`` reuses one that is free."""
        if pid is None:
            pid = self.next_pid
            self.next_pid += 4
        parent = kwargs.get("parent", 0)
        assert pid not in self.processes
        if not self.same_tick or (pid, parent, self._clock) in self._identities:
            self.go_on(self.pace_ms)
        while (pid, parent, self._clock) in self._identities:
            self._clock += 1
        self.same_tick = False
        self._identities.add((pid, parent, self._clock))
        process = FakeProcess(pid, self._clock, **kwargs)
        self.processes[pid] = process
        return process

    def twin(self, process: FakeProcess, **kwargs: Any) -> FakeProcess:
        """Another process a list cannot tell from one that has ended, all within one tick."""
        assert process.exit_code is not None
        self.fork(process.parent, pid=process.pid, **kwargs)
        self._clock = process.created
        self.processes[process.pid].created = process.created
        return self.processes[process.pid]

    def go_on(self, ms: int) -> None:
        self._clock += ms * 10_000
        self.uptime_ms += ms

    def set_back(self, seconds: float) -> None:
        """Set the clock that dates processes, while the uptime goes on."""
        self._clock -= int(seconds * 10_000_000)

    def fork(self, parent: int, *, escapes: bool = False, **kwargs: Any) -> FakeProcess:
        """A child in its parent's jobs, or in none like those of packaged programs."""
        process = self.spawn(parent=parent, **kwargs)
        for job in self.jobs.values():
            if parent in job.pids and not escapes:
                job.add(process.pid)
        return process

    def workload_jobs(self) -> list[str]:
        return [name for name in self.jobs if name.startswith("Local\\")]

    def open_handles(self) -> list[int]:
        """Without the daemon's guard job, which is never closed."""
        guards = [job for name, job in self.jobs.items() if not name.startswith("Local\\")]
        return [handle for handle, target in self.handles.items() if target not in guards]

    def _named(self, pid: int) -> FakeProcess:
        return self.own if pid == self.own.pid else self.processes[pid]

    def exit(self, pid: int, code: int = 0) -> None:
        self._named(pid).exit_code = code
        for job in self.jobs.values():
            if pid in job.pids:
                job.leave(pid, code)

    def vanish(self, pid: int) -> None:
        """End a process nobody holds a handle to: its PID can be reused from now on."""
        assert self.processes[pid] not in self.handles.values()
        self.exit(pid)
        del self.processes[pid]

    def close_all(self) -> None:
        """What Windows does when the daemon dies."""
        for handle in list(self.handles):
            self.CloseHandle(handle)

    def _handle(self, target: _Target) -> int:
        self._next_handle += 4
        self.handles[self._next_handle] = target
        if isinstance(target, FakeJob):
            target.handles += 1
        return self._next_handle

    def _failed(self, code: int) -> int:
        self.error = code
        return 0

    def _job(self, handle: int) -> FakeJob:
        job = self.handles[handle]
        assert isinstance(job, FakeJob)
        return job

    def _process(self, handle: int) -> FakeProcess:
        process = self.own if handle == -1 else self.handles[handle]
        assert isinstance(process, FakeProcess)
        return process

    def CloseHandle(self, handle: int) -> int:
        target = self.handles.pop(handle)
        if isinstance(target, FakeJob):
            target.handles -= 1
            if not target.handles:
                assert target.limits == 0x2000 or not target.pids
                for pid in list(target.pids):
                    self.exit(pid, 1)
                del self.jobs[target.name]
        return 1

    def GlobalMemoryStatusEx(self, ref: Any) -> int:
        status = ref._obj
        assert status.dwLength == ctypes.sizeof(status) == 64
        status.ullTotalPhys, status.ullAvailPhys = 64 * GIB, 40 * GIB
        status.ullTotalPageFile, status.ullAvailPageFile = 72 * GIB, 45 * GIB
        return 1

    def K32GetPerformanceInfo(self, ref: Any, size: int) -> int:
        info = ref._obj
        assert size == info.cb == ctypes.sizeof(info)
        if not isinstance(self.performance, tuple):
            return 0
        info.PageSize, info.CommitLimit, info.CommitTotal = self.performance
        return 1

    def GetTickCount64(self) -> int:
        """It ticks about every 16 ms."""
        return self.uptime_ms // 16 * 16

    def CreateJobObjectW(self, _security: Any, name: str | None) -> int:
        name = name or f"unnamed-{len(self.jobs)}"
        if name in self.jobs:
            handle = self._handle(self.jobs[name])
            self.error = 183
            return handle
        self.jobs[name] = FakeJob(name)
        return self._handle(self.jobs[name])

    def OpenJobObjectW(self, _access: int, _inherit: bool, name: str) -> int:
        return self._handle(self.jobs[name]) if name in self.jobs else self._failed(2)

    def SetInformationJobObject(self, job: int, kind: int, ref: Any, size: int) -> int:
        if kind == 7:
            assert size == 16
            port = self.handles[ref._obj.CompletionPort]
            assert isinstance(port, FakePort)
            self._job(job).port = port
            for pid in self._job(job).pids:
                self._job(job).post(6, pid)
            return 1
        assert (kind, size) == (9, 144)
        self._job(job).limits = ref._obj.BasicLimitInformation.LimitFlags
        return 1

    def QueryInformationJobObject(
        self, handle: int, kind: int, ref: Any, _size: int, _returned: Any
    ) -> int:
        job, info = self._job(handle), ref._obj
        if kind == 1:
            info.ActiveProcesses = len(job.pids)
            return 1
        assert kind == 3
        info.NumberOfAssignedProcesses = len(job.pids)
        room = len(info.ProcessIdList)
        for index, pid in enumerate(job.pids[:room]):
            info.ProcessIdList[index] = pid
        info.NumberOfProcessIdsInList = min(room, len(job.pids))
        return 1 if room >= len(job.pids) else self._failed(234)

    def AssignProcessToJobObject(self, job: int, process: int) -> int:
        target = self._process(process)
        if target.exit_code is not None or target.unassignable:
            return self._failed(5)
        self._job(job).add(target.pid)
        return 1

    def CreateIoCompletionPort(self, file: int, existing: Any, _key: int, _threads: int) -> int:
        assert (file, existing) == (INVALID_HANDLE, None)
        return self._handle(FakePort())

    def GetQueuedCompletionStatus(
        self, handle: int, message: Any, _key: Any, value: Any, wait_ms: int
    ) -> int:
        port = self.handles[handle]
        assert isinstance(port, FakePort)
        assert wait_ms == 0
        if not port.queue:
            value._obj.value = None
            return self._failed(0x102)
        message._obj.value, value._obj.value = port.queue.popleft()
        return 1

    def PostQueuedCompletionStatus(self, handle: int, message: int, key: int, value: int) -> int:
        port = self.handles[handle]
        assert isinstance(port, FakePort)
        assert (message, key) == (0, 0)
        port.queue.append((message, value))
        return 1

    def GetSystemTimePreciseAsFileTime(self, time: Any) -> None:
        time._obj.dwHighDateTime, time._obj.dwLowDateTime = (
            self._clock >> 32,
            self._clock & 0xFFFFFFFF,
        )

    def GetCurrentProcess(self) -> int:
        return -1

    def TerminateJobObject(self, handle: int, code: int) -> int:
        for pid in list(self._job(handle).pids):
            self.exit(pid, code)
        return 1

    def IsProcessInJob(self, process: int, job: int, ref: Any) -> int:
        ref._obj.value = self._process(process).pid in self._job(job).pids
        return 1

    def OpenProcess(self, _access: int, _inherit: bool, pid: int) -> int:
        self.looked_up.append(pid)
        process = self.processes.get(pid)
        if process is None:
            return self._failed(87)
        return self._failed(5) if process.denied else self._handle(process)

    def GetProcessTimes(self, handle: int, created: Any, *_rest: Any) -> int:
        ticks = self._process(handle).created
        created._obj.dwHighDateTime, created._obj.dwLowDateTime = ticks >> 32, ticks & 0xFFFFFFFF
        return 1

    def NtQueryInformationProcess(
        self, handle: int, kind: int, ref: Any, size: int, _returned: Any
    ) -> int:
        assert (kind, size) == (0, 48)
        process = self._process(handle)
        ref._obj.UniqueProcessId = process.pid
        ref._obj.InheritedFromUniqueProcessId = process.parent
        return 0

    def NtQuerySystemInformation(self, kind: int, buffer: Any, size: int, returned: Any) -> int:
        """Entries of different lengths, as the threads of a process follow it."""
        assert kind == 5
        alive = [p for p in self.processes.values() if p.exit_code is None or p in self.lingering]
        entries = [FakeProcess(0, 0), FakeProcess(4, 0), self.own, *alive]
        lengths = [256 + 80 * (1 + n % 3) for n in range(len(entries))]
        returned._obj.value = sum(lengths) + self.list_growth
        if size < returned._obj.value:
            return 0xC0000004
        offset = 0
        for process, length in zip(entries, lengths, strict=True):
            info = SystemProcessInformation.from_buffer(buffer, offset)
            info.UniqueProcessId, info.CreateTime = process.pid, process.created
            info.InheritedFromUniqueProcessId = process.parent
            info.NextEntryOffset = 0 if process is entries[-1] else length
            offset += length
        return 0

    def RtlNtStatusToDosError(self, status: int) -> int:
        return {0xC0000001: 31, 0xC0000022: 5}.get(status, 317)

    def WaitForSingleObject(self, handle: int, _ms: int) -> int:
        return 0x102 if self._process(handle).exit_code is None else 0

    def K32GetProcessMemoryInfo(self, handle: int, ref: Any, size: int) -> int:
        process, info = self._process(handle), ref._obj
        extended = hasattr(info, "PrivateWorkingSetSize")
        assert size == (96 if extended else 80)
        if extended:
            if not self.private_supported:
                return self._failed(24)
            info.PrivateWorkingSetSize = process.private
        info.WorkingSetSize = process.working_set
        return 1

    def CreateToolhelp32Snapshot(self, _flags: int, _pid: int) -> int:
        self._cursor = 0
        return self._handle("snapshot")

    def _next_process(self) -> FakeProcess | None:
        alive = [p for _, p in sorted(self.processes.items()) if p.exit_code is None]
        if self._cursor >= len(alive):
            self.error = 18
            return None
        self._cursor += 1
        return alive[self._cursor - 1]

    def Thread32First(self, snapshot: int, ref: Any) -> int:
        return self.Thread32Next(snapshot, ref)

    def Thread32Next(self, _snapshot: int, ref: Any) -> int:
        process = self._next_process()
        if process is None:
            return 0
        ref._obj.th32OwnerProcessID, ref._obj.th32ThreadID = process.pid, process.pid + 1
        return 1

    def OpenThread(self, _access: int, _inherit: bool, thread: int) -> int:
        return self._handle(thread)

    def ResumeThread(self, handle: int) -> int:
        thread = self.handles[handle]
        assert isinstance(thread, int)
        process = self.processes[thread - 1]
        was, process.suspended = process.suspended, False
        return int(was)

    def GenerateConsoleCtrlEvent(self, event: int, group: int) -> int:
        assert event == 1
        if not self.console:
            return self._failed(6)
        self.breaks.append(group)
        if not self.processes[group].survives_break:
            self.exit(group, 0xC000013A)
        return 1


class FakePopen:
    """``subprocess.Popen`` on a :class:`FakeWindows`."""

    def __init__(self, host: FakeWindows, argv: list[str], **kwargs: Any) -> None:
        assert not kwargs.get("shell")
        self.host, self.argv, self.kwargs = host, argv, kwargs
        self.process = host.fork(
            host.own.pid,
            escapes=not host.inherits_jobs,
            suspended=bool(kwargs["creationflags"] & CREATE_SUSPENDED),
        )
        self.pid = self.process.pid

    def poll(self) -> int | None:
        return self.process.exit_code

    def wait(self, timeout: float | None = None) -> int:
        if self.process.exit_code is None:
            raise subprocess.TimeoutExpired(self.argv, timeout or 0)
        return self.process.exit_code

    def kill(self) -> None:
        if self.process.exit_code is None:
            self.host.exit(self.pid, 1)


class FakePdh:
    """Counter arrays by path; an absent path is a counter this host does not have."""

    def __init__(self, counters: Mapping[str, list[tuple[str, int, int]]]) -> None:
        self.counters = counters
        self.paths: dict[int, str] = {}
        self.collect_status = 0
        self.array_status = 0
        self.open_queries = 0
        self._names: list[Any] = []

    def library(self) -> Any:
        names = [n for n in dir(self) if n.startswith("Pdh")]
        return type("Library", (), {n: Function(getattr(self, n)) for n in names})

    def PdhOpenQueryW(self, _source: Any, _user: int, ref: Any) -> int:
        self.open_queries += 1
        ref._obj.value = 1
        return 0

    def PdhAddEnglishCounterW(self, _query: Any, path: str, _user: int, ref: Any) -> int:
        if path not in self.counters:
            return 0xC0000BB9
        handle = 0x10 + len(self.paths)
        self.paths[handle] = path
        ref._obj.value = handle
        return 0

    def PdhCollectQueryData(self, _query: Any) -> int:
        return self.collect_status

    def PdhGetFormattedCounterArrayW(
        self, counter: Any, fmt: int, size: Any, count: Any, buffer: Any
    ) -> int:
        assert fmt == 0x400
        if self.array_status:
            return self.array_status
        rows = self.counters[self.paths[counter.value]]
        needed = ctypes.sizeof(CounterItem) * len(rows)
        if rows and (buffer is None or size._obj.value < needed):
            size._obj.value = needed
            return PDH_MORE_DATA
        count._obj.value = len(rows)
        if rows:
            items = ctypes.cast(buffer, ctypes.POINTER(CounterItem))
            for index, (name, status, value) in enumerate(rows):
                items[index].szName = name
                items[index].FmtValue.CStatus = status
                items[index].FmtValue.largeValue = value
            self._names.append(items)
        return 0

    def PdhCloseQuery(self, _query: Any) -> int:
        self.open_queries -= 1
        return 0


class FakeKey:
    def __init__(self, tree: Mapping[str, Any]) -> None:
        self.tree = tree

    def __enter__(self) -> FakeKey:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FakeRegistry:
    """The ``winreg`` functions the probes use, over ``{path: {subkey: {value: data}}}``."""

    HKEY_LOCAL_MACHINE = object()
    KEY_READ = 0x20019
    KEY_WOW64_64KEY = 0x100

    def __init__(self, keys: Mapping[str, Mapping[str, Mapping[str, object] | None]]) -> None:
        self.keys = keys

    def OpenKey(self, key: Any, path: str, _reserved: int = 0, access: int = 0) -> FakeKey:
        assert access == 0x20119
        tree = self.keys.get(path) if key is self.HKEY_LOCAL_MACHINE else key.tree.get(path)
        if tree is None:
            raise PermissionError(errno.EACCES, "denied or missing", path)
        return FakeKey(tree)

    def EnumKey(self, key: FakeKey, index: int) -> str:
        names = list(key.tree)
        if index >= len(names):
            raise OSError("no more data")
        return names[index]

    def EnumValue(self, key: FakeKey, index: int) -> tuple[str, object, int]:
        values = list(key.tree.items())
        if index >= len(values):
            raise OSError("no more data")
        return (*values[index], 0)


def driver_entry(name: str, device: str, size: object = None) -> dict[str, object]:
    entry: dict[str, object] = {"DriverDesc": name, "MatchingDeviceId": f"PCI\\{device}"}
    if size is not None:
        entry["HardwareInformation.qwMemorySize"] = size
    return entry


def registry(
    classes: Mapping[str, Mapping[str, object] | None],
    directx: Mapping[str, int] | None = None,
) -> FakeRegistry:
    """Driver entries by class subkey, and DirectX LUIDs by adapter description."""
    keys: dict[str, Mapping[str, Mapping[str, object] | None]] = {DISPLAY_CLASS_KEY: classes}
    if directx is not None:
        keys[DIRECTX_KEY] = {
            f"{{{n}}}": {"Description": name, "AdapterLuid": luid}
            for n, (name, luid) in enumerate(directx.items())
        }
    return FakeRegistry(keys)


class FakeMsvcrt:
    """``msvcrt.locking`` for one process: a byte range locked through one descriptor."""

    LK_UNLCK = 0
    LK_NBLCK = 2

    def __init__(self) -> None:
        self.locked: dict[tuple[int, int], int] = {}

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        assert nbytes == 1
        assert os.lseek(fd, 0, os.SEEK_CUR) == 0
        st = os.fstat(fd)
        file = (st.st_dev, st.st_ino)
        if mode == self.LK_NBLCK:
            if file in self.locked:
                raise PermissionError(errno.EACCES, "Permission denied")
            self.locked[file] = fd
        else:
            assert self.locked.pop(file) == fd
