"""Win32 bindings (kernel32) the Windows probes and process driver are built on.

Everything goes through :mod:`ctypes`, so there is no dependency to install. The
module imports on any host: libraries are loaded on first use, and structures are
declared with fixed-width types so their layout is the same (and testable)
everywhere. Failures raise :class:`Win32Error`, an :class:`OSError` that carries
the Win32 error code; nothing here decides what a failure means.
"""

from __future__ import annotations

import ctypes
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

__all__ = [
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_SUSPENDED",
    "ERROR_ACCESS_DENIED",
    "ERROR_ALREADY_EXISTS",
    "ExtendedLimitInformation",
    "JobAccounting",
    "Kernel32",
    "MemoryStatusEx",
    "PhysicalMemory",
    "ProcessEntry32",
    "ProcessMemory",
    "ProcessMemoryCountersEx2",
    "ThreadEntry32",
    "Win32Error",
    "clear_last_error",
    "last_error",
    "load_library",
]

CREATE_NEW_PROCESS_GROUP: Final = 0x0000_0200
CREATE_SUSPENDED: Final = 0x0000_0004

ERROR_FILE_NOT_FOUND: Final = 2
ERROR_ACCESS_DENIED: Final = 5
ERROR_NO_MORE_FILES: Final = 18
ERROR_INVALID_PARAMETER: Final = 87
ERROR_ALREADY_EXISTS: Final = 183
ERROR_MORE_DATA: Final = 234

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final = 0x2000
JOB_OBJECT_QUERY: Final = 0x0004
JOB_OBJECT_TERMINATE: Final = 0x0008
JOB_BASIC_ACCOUNTING: Final = 1
JOB_BASIC_PROCESS_ID_LIST: Final = 3
JOB_EXTENDED_LIMIT: Final = 9

PROCESS_TERMINATE: Final = 0x0001
PROCESS_SET_QUOTA: Final = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION: Final = 0x1000
SYNCHRONIZE: Final = 0x0010_0000
THREAD_SUSPEND_RESUME: Final = 0x0002
TH32CS_SNAPPROCESS: Final = 0x0002
TH32CS_SNAPTHREAD: Final = 0x0004

WAIT_OBJECT_0: Final = 0
WAIT_TIMEOUT: Final = 0x102
CTRL_BREAK_EVENT: Final = 1
RESUME_FAILED: Final = 0xFFFF_FFFF
INVALID_HANDLE: Final = ctypes.c_void_p(-1).value

_DWORD = ctypes.c_uint32
_HANDLE = ctypes.c_void_p
_BOOL = ctypes.c_int
_PVOID = ctypes.c_void_p


class Win32Error(OSError):
    """A failed Win32 call; ``code`` is what ``GetLastError`` said."""

    def __init__(self, call: str, code: int) -> None:
        super().__init__(code, f"{call} failed (error {code})")
        self.code = code


class MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", _DWORD),
        ("dwMemoryLoad", _DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class ProcessMemoryCountersEx(ctypes.Structure):
    _fields_ = [
        ("cb", _DWORD),
        ("PageFaultCount", _DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class ProcessMemoryCountersEx2(ProcessMemoryCountersEx):
    """Windows 10/11 22H2 with the September 2023 update, or later."""

    _fields_ = [
        ("PrivateWorkingSetSize", ctypes.c_size_t),
        ("SharedCommitUsage", ctypes.c_uint64),
    ]


class FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", _DWORD), ("dwHighDateTime", _DWORD)]


class JobAccounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", _DWORD),
        ("TotalProcesses", _DWORD),
        ("ActiveProcesses", _DWORD),
        ("TotalTerminatedProcesses", _DWORD),
    ]


class BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", _DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", _DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", _DWORD),
        ("SchedulingClass", _DWORD),
    ]


class ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicLimitInformation),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class ThreadEntry32(ctypes.Structure):
    _fields_ = [
        ("dwSize", _DWORD),
        ("cntUsage", _DWORD),
        ("th32ThreadID", _DWORD),
        ("th32OwnerProcessID", _DWORD),
        ("tpBasePri", ctypes.c_int32),
        ("tpDeltaPri", ctypes.c_int32),
        ("dwFlags", _DWORD),
    ]


class ProcessEntry32(ctypes.Structure):
    """``PROCESSENTRY32W``; the name is declared as UTF-16 units, as Windows lays it out."""

    _fields_ = [
        ("dwSize", _DWORD),
        ("cntUsage", _DWORD),
        ("th32ProcessID", _DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", _DWORD),
        ("cntThreads", _DWORD),
        ("th32ParentProcessID", _DWORD),
        ("pcPriClassBase", ctypes.c_int32),
        ("dwFlags", _DWORD),
        ("szExeFile", ctypes.c_uint16 * 260),
    ]


@dataclass(frozen=True, slots=True)
class PhysicalMemory:
    total: int
    available: int
    commit_limit: int
    commit_available: int


@dataclass(frozen=True, slots=True)
class ProcessMemory:
    working_set: int
    """Resident pages, including those shared with other processes."""
    private: int | None
    """Resident pages no other process shares (``None``: this Windows cannot tell)."""


def load_library(name: str) -> Any:
    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise OSError(f"{name}.dll is only available on Windows")
    return loader(name, use_last_error=True)


def clear_last_error() -> None:
    reset = getattr(ctypes, "set_last_error", None)
    if reset is not None:
        reset(0)


def last_error() -> int:
    read = getattr(ctypes, "get_last_error", None)
    return 0 if read is None else int(read())


_PROTOTYPES: tuple[tuple[str, Any, tuple[Any, ...]], ...] = (
    ("GlobalMemoryStatusEx", _BOOL, (_PVOID,)),
    ("GetTickCount64", ctypes.c_uint64, ()),
    ("CloseHandle", _BOOL, (_HANDLE,)),
    ("CreateJobObjectW", _HANDLE, (_PVOID, ctypes.c_wchar_p)),
    ("OpenJobObjectW", _HANDLE, (_DWORD, _BOOL, ctypes.c_wchar_p)),
    ("SetInformationJobObject", _BOOL, (_HANDLE, ctypes.c_int, _PVOID, _DWORD)),
    ("QueryInformationJobObject", _BOOL, (_HANDLE, ctypes.c_int, _PVOID, _DWORD, _PVOID)),
    ("AssignProcessToJobObject", _BOOL, (_HANDLE, _HANDLE)),
    ("TerminateJobObject", _BOOL, (_HANDLE, ctypes.c_uint32)),
    ("IsProcessInJob", _BOOL, (_HANDLE, _HANDLE, _PVOID)),
    ("OpenProcess", _HANDLE, (_DWORD, _BOOL, _DWORD)),
    ("GetCurrentProcess", _HANDLE, ()),
    ("GetProcessTimes", _BOOL, (_HANDLE, _PVOID, _PVOID, _PVOID, _PVOID)),
    ("WaitForSingleObject", _DWORD, (_HANDLE, _DWORD)),
    ("K32GetProcessMemoryInfo", _BOOL, (_HANDLE, _PVOID, _DWORD)),
    ("CreateToolhelp32Snapshot", _HANDLE, (_DWORD, _DWORD)),
    ("Process32FirstW", _BOOL, (_HANDLE, _PVOID)),
    ("Process32NextW", _BOOL, (_HANDLE, _PVOID)),
    ("Thread32First", _BOOL, (_HANDLE, _PVOID)),
    ("Thread32Next", _BOOL, (_HANDLE, _PVOID)),
    ("OpenThread", _HANDLE, (_DWORD, _BOOL, _DWORD)),
    ("ResumeThread", _DWORD, (_HANDLE,)),
    ("GenerateConsoleCtrlEvent", _BOOL, (_DWORD, _DWORD)),
)


class Kernel32:
    """Typed calls into ``kernel32.dll``. Handles are plain integers owned by the caller."""

    def __init__(
        self,
        load: Callable[[str], Any] = load_library,
        error: Callable[[], int] = last_error,
    ) -> None:
        self._load = load
        self._error = error
        self._library: Any = None
        self._lock = threading.Lock()

    @property
    def _dll(self) -> Any:
        with self._lock:
            if self._library is None:
                library = self._load("kernel32")
                for name, restype, argtypes in _PROTOTYPES:
                    function = getattr(library, name, None)
                    if function is None:
                        raise OSError(f"kernel32.dll does not export {name}")
                    function.restype = restype
                    function.argtypes = argtypes
                self._library = library
            return self._library

    def _check(self, result: Any, call: str) -> Any:
        if not result:
            raise Win32Error(call, self._error())
        return result

    def close(self, handle: int) -> None:
        self._check(self._dll.CloseHandle(handle), "CloseHandle")

    def physical_memory(self) -> PhysicalMemory:
        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        self._check(self._dll.GlobalMemoryStatusEx(ctypes.byref(status)), "GlobalMemoryStatusEx")
        return PhysicalMemory(
            total=int(status.ullTotalPhys),
            available=int(status.ullAvailPhys),
            commit_limit=int(status.ullTotalPageFile),
            commit_available=int(status.ullAvailPageFile),
        )

    def uptime_ms(self) -> int:
        return int(self._dll.GetTickCount64())

    def create_job(self, name: str | None = None) -> int:
        """A new job (unnamed by default) whose processes all die with its last handle.

        Raises :class:`FileExistsError` if a job of that name already exists.
        """
        dll = self._dll
        clear_last_error()
        handle = int(self._check(dll.CreateJobObjectW(None, name), "CreateJobObjectW"))
        if self._error() == ERROR_ALREADY_EXISTS:
            self.close(handle)
            raise FileExistsError(f"job object {name} already exists")
        limits = ExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            self._check(
                self._dll.SetInformationJobObject(
                    handle, JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)
                ),
                "SetInformationJobObject",
            )
        except OSError:
            self.close(handle)
            raise
        return handle

    def open_job(self, name: str) -> int | None:
        """An existing job by name; ``None`` only if there verifiably is none."""
        handle = self._dll.OpenJobObjectW(JOB_OBJECT_QUERY | JOB_OBJECT_TERMINATE, False, name)
        if handle:
            return int(handle)
        code = self._error()
        if code == ERROR_FILE_NOT_FOUND:
            return None
        raise Win32Error("OpenJobObjectW", code)

    def assign(self, job: int, process: int) -> None:
        self._check(self._dll.AssignProcessToJobObject(job, process), "AssignProcessToJobObject")

    def terminate_job(self, job: int, exit_code: int = 1) -> None:
        self._check(self._dll.TerminateJobObject(job, exit_code), "TerminateJobObject")

    def job_active(self, job: int) -> int:
        """How many processes (of nested jobs, too) are alive in the job."""
        return int(self._accounting(job).ActiveProcesses)

    def job_total(self, job: int) -> int:
        """How many processes have ever been in the job; it only grows."""
        return int(self._accounting(job).TotalProcesses)

    def _accounting(self, job: int) -> JobAccounting:
        info = JobAccounting()
        self._query_job(job, JOB_BASIC_ACCOUNTING, info)
        return info

    def _query_job(self, job: int, kind: int, info: ctypes.Structure) -> None:
        self._check(
            self._dll.QueryInformationJobObject(
                job, kind, ctypes.byref(info), ctypes.sizeof(info), None
            ),
            "QueryInformationJobObject",
        )

    def job_pids(self, job: int) -> tuple[int, ...]:
        capacity = max(16, 2 * self.job_active(job))
        while True:

            class ProcessIdList(ctypes.Structure):
                _fields_ = [
                    ("NumberOfAssignedProcesses", _DWORD),
                    ("NumberOfProcessIdsInList", _DWORD),
                    ("ProcessIdList", ctypes.c_size_t * capacity),
                ]

            listing = ProcessIdList()
            try:
                self._query_job(job, JOB_BASIC_PROCESS_ID_LIST, listing)
            except Win32Error as exc:
                if exc.code != ERROR_MORE_DATA:
                    raise
                capacity = max(2 * capacity, int(listing.NumberOfAssignedProcesses))
                continue
            return tuple(listing.ProcessIdList[: listing.NumberOfProcessIdsInList])

    def in_job(self, process: int, job: int) -> bool:
        result = _BOOL(0)
        self._check(self._dll.IsProcessInJob(process, job, ctypes.byref(result)), "IsProcessInJob")
        return bool(result.value)

    def current_process(self) -> int:
        """A pseudo handle to this process; it need not be closed."""
        return int(self._dll.GetCurrentProcess())

    def open_process(self, pid: int, *, manage: bool = False) -> int | None:
        """A handle to a process; ``None`` only if there is no such process.

        ``manage`` adds the rights needed to put it into a job. An open handle also
        keeps the PID from being reused.
        """
        access = PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        if manage:
            access |= PROCESS_SET_QUOTA | PROCESS_TERMINATE
        handle = self._dll.OpenProcess(access, False, pid)
        if handle:
            return int(handle)
        code = self._error()
        if code == ERROR_INVALID_PARAMETER:
            return None
        raise Win32Error("OpenProcess", code)

    @contextmanager
    def process(self, pid: int, *, manage: bool = False) -> Iterator[int | None]:
        handle = self.open_process(pid, manage=manage)
        try:
            yield handle
        finally:
            if handle is not None:
                self.close(handle)

    def created_at(self, process: int) -> int:
        """Creation time in 100 ns units since 1601: with the PID, one process instance."""
        created, exited, kernel, user = FileTime(), FileTime(), FileTime(), FileTime()
        self._check(
            self._dll.GetProcessTimes(
                process,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ),
            "GetProcessTimes",
        )
        return int(created.dwHighDateTime) << 32 | int(created.dwLowDateTime)

    def running(self, process: int) -> bool:
        state = int(self._dll.WaitForSingleObject(process, 0))
        if state not in (WAIT_OBJECT_0, WAIT_TIMEOUT):
            raise Win32Error("WaitForSingleObject", self._error())
        return state == WAIT_TIMEOUT

    def process_memory(self, process: int) -> ProcessMemory:
        full = ProcessMemoryCountersEx2()
        full.cb = ctypes.sizeof(full)
        if self._dll.K32GetProcessMemoryInfo(process, ctypes.byref(full), full.cb):
            return ProcessMemory(int(full.WorkingSetSize), int(full.PrivateWorkingSetSize))
        basic = ProcessMemoryCountersEx()
        basic.cb = ctypes.sizeof(basic)
        self._check(
            self._dll.K32GetProcessMemoryInfo(process, ctypes.byref(basic), basic.cb),
            "GetProcessMemoryInfo",
        )
        return ProcessMemory(int(basic.WorkingSetSize), None)

    def _snapshot(
        self, kind: int, entry: ctypes.Structure, first: str, following: str
    ) -> Iterator[None]:
        """Fill ``entry`` with every process or thread of the system in turn."""
        snapshot = self._dll.CreateToolhelp32Snapshot(kind, 0)
        if not snapshot or snapshot == INVALID_HANDLE:
            raise Win32Error("CreateToolhelp32Snapshot", self._error())
        try:
            more = getattr(self._dll, first)(snapshot, ctypes.byref(entry))
            while more:
                yield
                more = getattr(self._dll, following)(snapshot, ctypes.byref(entry))
            if (code := self._error()) != ERROR_NO_MORE_FILES:
                raise Win32Error(following, code)
        finally:
            self.close(int(snapshot))

    def process_parents(self) -> dict[int, int]:
        """The parent PID of every process. A parent may have ended and its PID be reused."""
        entry = ProcessEntry32()
        entry.dwSize = ctypes.sizeof(entry)
        return {
            int(entry.th32ProcessID): int(entry.th32ParentProcessID)
            for _ in self._snapshot(TH32CS_SNAPPROCESS, entry, "Process32FirstW", "Process32NextW")
        }

    def resume(self, pid: int) -> None:
        """Start a process created with :data:`CREATE_SUSPENDED`."""
        entry = ThreadEntry32()
        entry.dwSize = ctypes.sizeof(entry)
        threads = [
            int(entry.th32ThreadID)
            for _ in self._snapshot(TH32CS_SNAPTHREAD, entry, "Thread32First", "Thread32Next")
            if entry.th32OwnerProcessID == pid
        ]
        resumed = [self._resume_thread(thread) for thread in threads]
        if not any(resumed):
            raise Win32Error("ResumeThread", self._error())

    def _resume_thread(self, thread_id: int) -> bool:
        """Whether the thread was suspended; one that has ended meanwhile was not."""
        thread = self._dll.OpenThread(THREAD_SUSPEND_RESUME, False, thread_id)
        if not thread:
            return False
        try:
            previous = int(self._dll.ResumeThread(thread))
            if previous == RESUME_FAILED:
                raise Win32Error("ResumeThread", self._error())
            return previous > 0
        finally:
            self.close(thread)

    def ctrl_break(self, group: int) -> None:
        """Send Ctrl+Break to a console process group (its leader must still be alive)."""
        self._check(
            self._dll.GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, group), "GenerateConsoleCtrlEvent"
        )
