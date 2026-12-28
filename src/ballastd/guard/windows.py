"""The Win32 calls of the memory guard, on top of :class:`~ballastd.win32.Kernel32`."""

from __future__ import annotations

import ctypes
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from ballastd import win32
from ballastd.win32 import (
    Kernel32,
    PhysicalMemory,
    SystemProcessInformation,
    UnicodeString,
    Win32Error,
    last_error,
    load_library,
)

__all__ = [
    "BELOW_NORMAL_PRIORITY_CLASS",
    "IDLE_PRIORITY_CLASS",
    "PROCESS_SET_INFORMATION",
    "PROCESS_SUSPEND_RESUME",
    "GuardKernel32",
    "GuardMemory",
    "ProcessDetail",
    "SystemThreadInformation",
]

PROCESS_SUSPEND_RESUME: Final = 0x0800
PROCESS_SET_INFORMATION: Final = 0x0200
TOKEN_QUERY: Final = 0x0008
TOKEN_USER: Final = 1
PROCESS_COMMAND_LINE_INFORMATION: Final = 60
COMMAND_LINE_BYTES: Final = 2**17
STATE_CHANGE_ALL_ACCESS: Final = 0x001F_0001
THREAD_WAITING: Final = 5
WAIT_REASON_SUSPENDED: Final = 5
IDLE_PRIORITY_CLASS: Final = 0x0040
BELOW_NORMAL_PRIORITY_CLASS: Final = 0x4000

_DWORD = ctypes.c_uint32
_HANDLE = ctypes.c_void_p
_BOOL = ctypes.c_int
_PVOID = ctypes.c_void_p

_ADVAPI32: Final = (
    ("OpenProcessToken", _BOOL, (_HANDLE, _DWORD, _PVOID)),
    ("GetTokenInformation", _BOOL, (_HANDLE, ctypes.c_int, _PVOID, _DWORD, _PVOID)),
    ("GetLengthSid", _DWORD, (_PVOID,)),
)
_SHELL32: Final = (("CommandLineToArgvW", _PVOID, (ctypes.c_wchar_p, _PVOID)),)
_STATE_CHANGE: Final = (
    (
        "NtCreateProcessStateChange",
        ctypes.c_uint32,
        (_PVOID, _DWORD, _PVOID, _HANDLE, ctypes.c_uint64),
    ),
    (
        "NtChangeProcessState",
        ctypes.c_uint32,
        (_HANDLE, _HANDLE, ctypes.c_int, _PVOID, ctypes.c_size_t, ctypes.c_uint64),
    ),
)


class _SystemProcessRecord(SystemProcessInformation):
    """All of ``SYSTEM_PROCESS_INFORMATION``; the threads of the process follow it."""

    _fields_: ClassVar[list[tuple[str, Any]]] = [
        ("HandleCount", _DWORD),
        ("SessionId", _DWORD),
        ("UniqueProcessKey", ctypes.c_size_t),
        ("PeakVirtualSize", ctypes.c_size_t),
        ("VirtualSize", ctypes.c_size_t),
        ("PageFaultCount", _DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("Quotas", ctypes.c_size_t * 4),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivatePageCount", ctypes.c_size_t),
        ("IoCounters", ctypes.c_int64 * 6),
    ]


class SystemThreadInformation(ctypes.Structure):
    _fields_: ClassVar[list[tuple[str, Any]]] = [
        ("Times", ctypes.c_int64 * 3),
        ("WaitTime", _DWORD),
        ("StartAddress", _PVOID),
        ("ClientId", ctypes.c_size_t * 2),
        ("Priority", ctypes.c_int32),
        ("BasePriority", ctypes.c_int32),
        ("ContextSwitches", _DWORD),
        ("ThreadState", _DWORD),
        ("WaitReason", _DWORD),
    ]


@dataclass(frozen=True, slots=True)
class ProcessDetail:
    """One process of the system, with what a single list says about it."""

    pid: int
    parent: int
    created: int
    name: str
    private_working_set: int
    suspended: bool
    """Every thread it has is suspended."""


@dataclass(frozen=True, slots=True)
class GuardMemory:
    physical: PhysicalMemory
    commit_of_process: bool
    """The commit figures are those of ``GlobalMemoryStatusEx``, which a job limit on this
    process lowers, because the system's own could not be read."""


class GuardKernel32(Kernel32):
    """:class:`~ballastd.win32.Kernel32` with what the memory guard needs on top."""

    def __init__(
        self,
        load: Callable[[str], Any] = load_library,
        error: Callable[[], int] = last_error,
    ) -> None:
        super().__init__(load, error)
        self._state_library: Any = None

    def guard_memory(self) -> GuardMemory:
        physical = self.physical_memory()
        return GuardMemory(physical, self._system_commit() is None)

    def _process_list(self) -> ctypes.Array[ctypes.c_char]:
        size = win32.PROCESS_LIST_BYTES
        while True:
            buffer, needed = ctypes.create_string_buffer(size), _DWORD()
            status = self._nt.NtQuerySystemInformation(
                win32.SYSTEM_PROCESS_INFORMATION, buffer, size, ctypes.byref(needed)
            )
            if status != win32.STATUS_INFO_LENGTH_MISMATCH:
                self._nt_check(status, "NtQuerySystemInformation")
                return buffer
            if max(size + 1, needed.value) > win32.PROCESS_LIST_LIMIT:
                raise Win32Error("NtQuerySystemInformation", win32.ERROR_INSUFFICIENT_BUFFER)
            size = min(max(2 * size, needed.value), win32.PROCESS_LIST_LIMIT)

    def process_details(self) -> tuple[ProcessDetail, ...]:
        """Every process of the system with its name and memory, from a single system call."""
        return tuple(self._process_details(self._process_list()))

    @staticmethod
    def _process_details(buffer: ctypes.Array[ctypes.c_char]) -> Iterator[ProcessDetail]:
        offset, following = 0, 1
        header, each = ctypes.sizeof(_SystemProcessRecord), ctypes.sizeof(SystemThreadInformation)
        while following:
            info = _SystemProcessRecord.from_buffer(buffer, offset)
            name = info.ImageName
            threads = (
                SystemThreadInformation.from_buffer(buffer, offset + header + index * each)
                for index in range(info.NumberOfThreads)
            )
            yield ProcessDetail(
                pid=int(info.UniqueProcessId),
                parent=int(info.InheritedFromUniqueProcessId),
                created=int(info.CreateTime),
                name=ctypes.string_at(name.Buffer, name.Length).decode("utf-16-le", "replace")
                if name.Buffer
                else "",
                private_working_set=int(info.WorkingSetPrivateSize),
                suspended=info.NumberOfThreads > 0
                and all(
                    thread.ThreadState == THREAD_WAITING
                    and thread.WaitReason == WAIT_REASON_SUSPENDED
                    for thread in threads
                ),
            )
            following = int(info.NextEntryOffset)
            offset += following

    def open_with(self, pid: int, access: int) -> int | None:
        """A handle with exactly these rights; ``None`` only if there is no such process."""
        handle = self._dll.OpenProcess(access, False, pid)
        if handle:
            return int(handle)
        code = self._error()
        if code == win32.ERROR_INVALID_PARAMETER:
            return None
        raise Win32Error("OpenProcess", code)

    def command_line(self, process: int) -> str:
        buffer = ctypes.create_string_buffer(COMMAND_LINE_BYTES)
        self._nt_check(
            self._nt.NtQueryInformationProcess(
                process, PROCESS_COMMAND_LINE_INFORMATION, buffer, len(buffer), None
            ),
            "NtQueryInformationProcess",
        )
        text = UnicodeString.from_buffer(buffer)
        if not text.Buffer:
            return ""
        return ctypes.string_at(text.Buffer, text.Length).decode("utf-16-le", "replace")

    def split_command_line(self, text: str) -> tuple[str, ...]:
        """The arguments as a C program would see them."""
        if not text:
            return ()
        shell = self._bind("shell32", _SHELL32)
        dll = self._dll
        dll.LocalFree.restype = _PVOID
        dll.LocalFree.argtypes = (_PVOID,)
        count = ctypes.c_int()
        found = self._check(
            shell.CommandLineToArgvW(text, ctypes.byref(count)), "CommandLineToArgvW"
        )
        try:
            array = ctypes.cast(found, ctypes.POINTER(ctypes.c_wchar_p))
            return tuple(array[index] or "" for index in range(count.value))
        finally:
            dll.LocalFree(found)

    def user_sid(self, process: int) -> bytes:
        """The user a process runs as, as the bytes of its SID."""
        advapi = self._bind("advapi32", _ADVAPI32)
        token = _HANDLE()
        self._check(
            advapi.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)), "OpenProcessToken"
        )
        try:
            buffer, needed = ctypes.create_string_buffer(512), _DWORD()
            self._check(
                advapi.GetTokenInformation(
                    token, TOKEN_USER, buffer, len(buffer), ctypes.byref(needed)
                ),
                "GetTokenInformation",
            )
            sid = _PVOID.from_buffer(buffer)
            return ctypes.string_at(sid, int(advapi.GetLengthSid(sid)))
        finally:
            self.discard(int(token.value or 0))

    def priority_class(self, process: int) -> int:
        call = self._dll.GetPriorityClass
        call.restype, call.argtypes = _DWORD, (_HANDLE,)
        return int(self._check(call(process), "GetPriorityClass"))

    def set_priority_class(self, process: int, priority: int) -> None:
        call = self._dll.SetPriorityClass
        call.restype, call.argtypes = _BOOL, (_HANDLE, _DWORD)
        self._check(call(process, priority), "SetPriorityClass")

    def terminate_process(self, process: int, exit_code: int = 1) -> None:
        call = self._dll.TerminateProcess
        call.restype, call.argtypes = _BOOL, (_HANDLE, ctypes.c_uint32)
        self._check(call(process, exit_code), "TerminateProcess")

    def _state(self) -> Any:
        """The process state change of ``ntdll``, which not every Windows has."""
        with self._lock:
            if self._state_library is None:
                library = self._load("ntdll")
                for name, restype, argtypes in _STATE_CHANGE:
                    function = getattr(library, name, None)
                    if function is None:
                        raise OSError(f"ntdll.dll does not export {name}")
                    function.restype = restype
                    function.argtypes = argtypes
                self._state_library = library
            return self._state_library

    def can_change_process_state(self) -> bool:
        """Whether this Windows can suspend a process for only as long as we live."""
        try:
            self._state()
        except OSError:
            return False
        return True

    def suspend_process(self, process: int) -> int:
        """Suspend every thread. The process runs again once the returned handle is closed,
        also when that happens because this process died."""
        nt = self._state()
        state = _HANDLE()
        self._nt_check(
            nt.NtCreateProcessStateChange(
                ctypes.byref(state), STATE_CHANGE_ALL_ACCESS, None, process, 0
            ),
            "NtCreateProcessStateChange",
        )
        handle = int(state.value or 0)
        try:
            self._nt_check(
                nt.NtChangeProcessState(handle, process, 0, None, 0, 0), "NtChangeProcessState"
            )
        except OSError:
            self.discard(handle)
            raise
        return handle

    def resume_process(self, state: int, process: int) -> None:
        nt = self._state()
        self._nt_check(
            nt.NtChangeProcessState(state, process, 1, None, 0, 0), "NtChangeProcessState"
        )
