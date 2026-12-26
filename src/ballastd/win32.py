"""Win32 bindings (kernel32, ntdll) the Windows probes and process driver are built on.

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
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Final

__all__ = [
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_SUSPENDED",
    "ERROR_ACCESS_DENIED",
    "ERROR_ALREADY_EXISTS",
    "CompletionPortAssociation",
    "ExtendedLimitInformation",
    "JobAccounting",
    "Kernel32",
    "MemoryStatusEx",
    "PhysicalMemory",
    "ProcessBasicInformation",
    "ProcessEntry",
    "ProcessMemory",
    "ProcessMemoryCountersEx2",
    "SystemProcessInformation",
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
ERROR_INSUFFICIENT_BUFFER: Final = 122
ERROR_ALREADY_EXISTS: Final = 183
ERROR_MORE_DATA: Final = 234

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: Final = 0x2000
JOB_OBJECT_QUERY: Final = 0x0004
JOB_OBJECT_TERMINATE: Final = 0x0008
JOB_BASIC_ACCOUNTING: Final = 1
JOB_BASIC_PROCESS_ID_LIST: Final = 3
JOB_ASSOCIATE_COMPLETION_PORT: Final = 7
JOB_EXTENDED_LIMIT: Final = 9
MARK: Final = 0
"""Job objects never use this as the number of a message."""
JOB_MSG_NEW_PROCESS: Final = 6
JOB_MSG_EXIT_PROCESS: Final = 7
JOB_MSG_ABNORMAL_EXIT_PROCESS: Final = 8

SYSTEM_PROCESS_INFORMATION: Final = 5
PROCESS_BASIC_INFORMATION: Final = 0
STATUS_INFO_LENGTH_MISMATCH: Final = 0xC000_0004
PROCESS_LIST_BYTES: Final = 2**19
PROCESS_LIST_LIMIT: Final = 2**28

PROCESS_TERMINATE: Final = 0x0001
PROCESS_SET_QUOTA: Final = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION: Final = 0x1000
SYNCHRONIZE: Final = 0x0010_0000
THREAD_SUSPEND_RESUME: Final = 0x0002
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


class PerformanceInformation(ctypes.Structure):
    """``PERFORMANCE_INFORMATION``; all amounts but ``PageSize`` are in pages."""

    _fields_ = (
        ("cb", _DWORD),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", _DWORD),
        ("ProcessCount", _DWORD),
        ("ThreadCount", _DWORD),
    )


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


class CompletionPortAssociation(ctypes.Structure):
    _fields_ = [("CompletionKey", _PVOID), ("CompletionPort", _HANDLE)]


class UnicodeString(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_uint16), ("MaximumLength", ctypes.c_uint16), ("Buffer", _PVOID)]


class SystemProcessInformation(ctypes.Structure):
    """The start of ``SYSTEM_PROCESS_INFORMATION``; ``NextEntryOffset`` skips the rest."""

    _fields_ = [
        ("NextEntryOffset", _DWORD),
        ("NumberOfThreads", _DWORD),
        ("WorkingSetPrivateSize", ctypes.c_int64),
        ("HardFaultCount", _DWORD),
        ("NumberOfThreadsHighWatermark", _DWORD),
        ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("ImageName", UnicodeString),
        ("BasePriority", ctypes.c_int32),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


class ProcessBasicInformation(ctypes.Structure):
    _fields_ = [
        ("ExitStatus", ctypes.c_int32),
        ("PebBaseAddress", _PVOID),
        ("AffinityMask", ctypes.c_size_t),
        ("BasePriority", ctypes.c_int32),
        ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


@dataclass(frozen=True, slots=True)
class ProcessEntry:
    """One process of the system. Its parent may have ended and that PID be reused."""

    pid: int
    parent: int
    created: int
    """As :meth:`Kernel32.created_at` reports it: with the PID, one process instance."""


@dataclass(frozen=True, slots=True)
class Mark:
    """What :meth:`Kernel32.mark` put between the notices of a port."""

    number: int


@dataclass(frozen=True, slots=True)
class Notice:
    """A process joined the job, or ended in it. Its PID may be in use again by now."""

    pid: int
    ended: bool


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


_Prototypes = tuple[tuple[str, Any, tuple[Any, ...]], ...]

_KERNEL32: Final[_Prototypes] = (
    ("GlobalMemoryStatusEx", _BOOL, (_PVOID,)),
    ("GetTickCount64", ctypes.c_uint64, ()),
    ("GetSystemTimePreciseAsFileTime", None, (_PVOID,)),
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
    ("Thread32First", _BOOL, (_HANDLE, _PVOID)),
    ("Thread32Next", _BOOL, (_HANDLE, _PVOID)),
    ("OpenThread", _HANDLE, (_DWORD, _BOOL, _DWORD)),
    ("ResumeThread", _DWORD, (_HANDLE,)),
    ("GenerateConsoleCtrlEvent", _BOOL, (_DWORD, _DWORD)),
    ("CreateIoCompletionPort", _HANDLE, (_HANDLE, _HANDLE, ctypes.c_size_t, _DWORD)),
    ("GetQueuedCompletionStatus", _BOOL, (_HANDLE, _PVOID, _PVOID, _PVOID, _DWORD)),
    ("PostQueuedCompletionStatus", _BOOL, (_HANDLE, _DWORD, ctypes.c_size_t, _PVOID)),
)
_NTDLL: Final[_Prototypes] = (
    ("NtQuerySystemInformation", ctypes.c_uint32, (ctypes.c_int, _PVOID, _DWORD, _PVOID)),
    (
        "NtQueryInformationProcess",
        ctypes.c_uint32,
        (_HANDLE, ctypes.c_int, _PVOID, _DWORD, _PVOID),
    ),
    ("RtlNtStatusToDosError", _DWORD, (ctypes.c_uint32,)),
)


class Kernel32:
    """Typed calls into ``kernel32.dll``, and ``ntdll.dll`` for what only that can tell.

    Handles are plain integers owned by the caller, until it closes or discards them.
    """

    def __init__(
        self,
        load: Callable[[str], Any] = load_library,
        error: Callable[[], int] = last_error,
    ) -> None:
        self._load = load
        self._error = error
        self._libraries: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._discarded: list[int] = []
        self._discarding = threading.Lock()

    def _bind(self, dll: str, prototypes: _Prototypes) -> Any:
        with self._lock:
            if dll not in self._libraries:
                library = self._load(dll)
                for name, restype, argtypes in prototypes:
                    function = getattr(library, name, None)
                    if function is None:
                        raise OSError(f"{dll}.dll does not export {name}")
                    function.restype = restype
                    function.argtypes = argtypes
                self._libraries[dll] = library
            return self._libraries[dll]

    @property
    def _dll(self) -> Any:
        return self._bind("kernel32", _KERNEL32)

    @property
    def _nt(self) -> Any:
        return self._bind("ntdll", _NTDLL)

    def _nt_check(self, status: int, call: str) -> None:
        """Raise the Win32 equivalent of a failed ``NTSTATUS``."""
        if status:
            raise Win32Error(call, int(self._nt.RtlNtStatusToDosError(status)))

    def _check(self, result: Any, call: str) -> Any:
        if not result:
            raise Win32Error(call, self._error())
        return result

    def close(self, handle: int) -> None:
        """Close a handle. If that fails, the caller still owns it."""
        self._check(self._dll.CloseHandle(handle), "CloseHandle")

    def discard(self, handle: int) -> None:
        """Close a handle that has no other owner, now or as soon as Windows lets us.

        One that cannot be closed is kept here and tried again whenever another one is
        discarded or a job is created or opened, so the name of a job is not taken forever.
        """
        self._sweep(handle)

    def _sweep(self, *handles: int) -> None:
        with self._discarding:
            self._discarded += handles
            for handle in tuple(self._discarded):
                with suppress(Win32Error):
                    self.close(handle)
                    self._discarded.remove(handle)

    def physical_memory(self) -> PhysicalMemory:
        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        self._check(self._dll.GlobalMemoryStatusEx(ctypes.byref(status)), "GlobalMemoryStatusEx")
        commit = self._system_commit() or (
            int(status.ullTotalPageFile),
            int(status.ullAvailPageFile),
        )
        return PhysicalMemory(
            total=int(status.ullTotalPhys),
            available=int(status.ullAvailPhys),
            commit_limit=commit[0],
            commit_available=commit[1],
        )

    def _system_commit(self) -> tuple[int, int] | None:
        """The system's commit limit and what is left of it, or ``None`` if it cannot tell.

        The page file figures of ``GlobalMemoryStatusEx`` are the lower of the system's and the
        calling process's limit, so a job limit on the daemon would distort them.
        ``K32GetPerformanceInfo`` reports the system's own.
        """
        call = getattr(self._dll, "K32GetPerformanceInfo", None)
        if call is None:
            return None
        call.restype = _BOOL
        call.argtypes = (_PVOID, _DWORD)
        info = PerformanceInformation()
        info.cb = ctypes.sizeof(info)
        if not call(ctypes.byref(info), info.cb):
            return None
        page = int(info.PageSize)
        limit = int(info.CommitLimit) * page
        return limit, max(0, limit - int(info.CommitTotal) * page)

    def uptime_ms(self) -> int:
        return int(self._dll.GetTickCount64())

    def create_job(self, name: str | None = None) -> int:
        """A new job (unnamed by default) whose processes all die with its last handle.

        Raises :class:`FileExistsError` if a job of that name already exists.
        """
        self._sweep()
        dll = self._dll
        clear_last_error()
        handle = int(self._check(dll.CreateJobObjectW(None, name), "CreateJobObjectW"))
        if self._error() == ERROR_ALREADY_EXISTS:
            self.discard(handle)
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
            self.discard(handle)
            raise
        return handle

    def open_job(self, name: str) -> int | None:
        """An existing job by name; ``None`` only if there verifiably is none."""
        self._sweep()
        handle = self._dll.OpenJobObjectW(JOB_OBJECT_QUERY | JOB_OBJECT_TERMINATE, False, name)
        if handle:
            return int(handle)
        code = self._error()
        if code == ERROR_FILE_NOT_FOUND:
            return None
        raise Win32Error("OpenJobObjectW", code)

    def assign(self, job: int, process: int) -> None:
        self._check(self._dll.AssignProcessToJobObject(job, process), "AssignProcessToJobObject")

    def create_port(self) -> int:
        """An I/O completion port of its own, for the notifications of one job."""
        port = self._dll.CreateIoCompletionPort(INVALID_HANDLE, None, 0, 1)
        return int(self._check(port, "CreateIoCompletionPort"))

    def notify(self, job: int, port: int) -> None:
        """Have the kernel report what happens in the job to a completion port."""
        target = CompletionPortAssociation(None, port)
        self._check(
            self._dll.SetInformationJobObject(
                job, JOB_ASSOCIATE_COMPLETION_PORT, ctypes.byref(target), ctypes.sizeof(target)
            ),
            "SetInformationJobObject",
        )

    def mark(self, port: int, number: int) -> None:
        """Queue a mark behind every notice posted so far, and before all later ones."""
        self._check(
            self._dll.PostQueuedCompletionStatus(port, MARK, 0, number),
            "PostQueuedCompletionStatus",
        )

    def notices(self, port: int) -> Iterator[Notice | Mark | None]:
        """What happened in the job since the port was last read, in order.

        ``None`` stands for anything else. Each is taken off the queue as it is returned, so
        none is lost if the caller stops. It has to: there may be ever more of them.
        """
        message, key, value = _DWORD(), ctypes.c_size_t(), _PVOID()
        while self._dll.GetQueuedCompletionStatus(
            port, ctypes.byref(message), ctypes.byref(key), ctypes.byref(value), 0
        ):
            number = value.value or 0
            if message.value == MARK:
                yield Mark(number)
            elif message.value == JOB_MSG_NEW_PROCESS:
                yield Notice(number, ended=False)
            elif message.value in (JOB_MSG_EXIT_PROCESS, JOB_MSG_ABNORMAL_EXIT_PROCESS):
                yield Notice(number, ended=True)
            else:
                yield None
        if (code := self._error()) != WAIT_TIMEOUT:
            raise Win32Error("GetQueuedCompletionStatus", code)

    def terminate_job(self, job: int, exit_code: int = 1) -> None:
        self._check(self._dll.TerminateJobObject(job, exit_code), "TerminateJobObject")

    def job_active(self, job: int) -> int:
        """How many processes (of nested jobs, too) are alive in the job."""
        return int(self._accounting(job).ActiveProcesses)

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
                self.discard(handle)

    def now(self) -> int:
        """The time as :meth:`created_at` counts it. Unlike the uptime, it can be set back."""
        time = FileTime()
        self._dll.GetSystemTimePreciseAsFileTime(ctypes.byref(time))
        return int(time.dwHighDateTime) << 32 | int(time.dwLowDateTime)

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

    def parent_of(self, process: int) -> int:
        """The PID of the process that started this one, whoever has it now."""
        info = ProcessBasicInformation()
        self._nt_check(
            self._nt.NtQueryInformationProcess(
                process, PROCESS_BASIC_INFORMATION, ctypes.byref(info), ctypes.sizeof(info), None
            ),
            "NtQueryInformationProcess",
        )
        return int(info.InheritedFromUniqueProcessId)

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

    def processes(self) -> tuple[ProcessEntry, ...]:
        """Every process of the system, from a single system call."""
        size = PROCESS_LIST_BYTES
        while True:
            buffer, needed = ctypes.create_string_buffer(size), _DWORD()
            status = self._nt.NtQuerySystemInformation(
                SYSTEM_PROCESS_INFORMATION, buffer, size, ctypes.byref(needed)
            )
            if status != STATUS_INFO_LENGTH_MISMATCH:
                self._nt_check(status, "NtQuerySystemInformation")
                return tuple(self._process_entries(buffer))
            if max(size + 1, needed.value) > PROCESS_LIST_LIMIT:
                raise Win32Error("NtQuerySystemInformation", ERROR_INSUFFICIENT_BUFFER)
            size = min(max(2 * size, needed.value), PROCESS_LIST_LIMIT)

    @staticmethod
    def _process_entries(buffer: ctypes.Array[ctypes.c_char]) -> Iterator[ProcessEntry]:
        offset, following = 0, 1
        while following:
            info = SystemProcessInformation.from_buffer(buffer, offset)
            yield ProcessEntry(
                pid=int(info.UniqueProcessId),
                parent=int(info.InheritedFromUniqueProcessId),
                created=int(info.CreateTime),
            )
            following = int(info.NextEntryOffset)
            offset += following

    def _threads(self, pid: int) -> Iterator[int]:
        snapshot = self._dll.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        if not snapshot or snapshot == INVALID_HANDLE:
            raise Win32Error("CreateToolhelp32Snapshot", self._error())
        entry = ThreadEntry32()
        entry.dwSize = ctypes.sizeof(entry)
        try:
            more = self._dll.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    yield int(entry.th32ThreadID)
                more = self._dll.Thread32Next(snapshot, ctypes.byref(entry))
            if (code := self._error()) != ERROR_NO_MORE_FILES:
                raise Win32Error("Thread32Next", code)
        finally:
            self.discard(int(snapshot))

    def resume(self, pid: int) -> None:
        """Start a process created with :data:`CREATE_SUSPENDED`."""
        resumed = [self._resume_thread(thread) for thread in tuple(self._threads(pid))]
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
            self.discard(int(thread))

    def ctrl_break(self, group: int) -> None:
        """Send Ctrl+Break to a console process group (its leader must still be alive)."""
        self._check(
            self._dll.GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, group), "GenerateConsoleCtrlEvent"
        )
