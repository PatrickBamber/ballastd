"""Who may open a file on Windows, for files that hold secrets.

Windows has no owner uid and no mode bits; its counterpart of ``chmod 600`` is an
access list that names nobody but the user, ``SYSTEM`` and the administrators, who
can read every file anyway. The list is read from the open handle, as Windows'
own text form (SDDL), and judged by :func:`problem`, which is pure. Whatever that
does not fully understand counts as access for others.
"""

from __future__ import annotations

import ctypes
import errno
import re
from collections.abc import Callable
from typing import Any, Final

from ballastd.win32 import Win32Error, last_error, load_library

__all__ = ["FileAccess", "problem"]

_HANDLE = ctypes.c_void_p
_PVOID = ctypes.c_void_p
_DWORD = ctypes.c_uint32
_BOOL = ctypes.c_int

_CURRENT_PROCESS_TOKEN: Final = -4
_TOKEN_USER: Final = 1
_SE_FILE_OBJECT: Final = 1
_OWNER_AND_DACL: Final = 0x1 | 0x4
_SDDL_REVISION_1: Final = 1
_GENERIC_WRITE: Final = 0x40000000
_READ_ATTRIBUTES: Final = 0x80
_CREATE_NEW: Final = 1
_NORMAL_NOT_THROUGH_A_LINK: Final = 0x80 | 0x00200000

_EXISTS: Final = frozenset({80, 183})
_ALWAYS_TRUSTED: Final = frozenset({"SY", "BA", "S-1-5-18", "S-1-5-32-544"})
_SID: Final = r"(?:S-1-[0-9A-Fa-fxX-]+|[A-Z]{2})"
_DESCRIPTOR: Final = re.compile(rf"O:({_SID})D:(?:P|AR|AI)*((?:\([^()]*\))+)")
_ENTRY: Final = re.compile(rf"\(([A-Z]+);[A-Z]*;[A-Za-z0-9]*;;;({_SID})\)")


def problem(sddl: str, user: str) -> str | None:
    """Why a file with this owner and access list is not private to ``user`` (a SID).

    ``None`` means it is. An access list that is missing (everyone has access) or
    has entries of an unknown kind is a problem. Windows abbreviates the built-in
    administrator account, whose SID ends in 500, as ``LA``.
    """
    trusted = _ALWAYS_TRUSTED | {user} | ({"LA"} if user.endswith("-500") else set())
    descriptor = _DESCRIPTOR.fullmatch(sddl)
    if descriptor is None:
        return "has no access list that ballastd can judge"
    owner, entries = descriptor.groups()
    if owner not in trusted:
        return f"is owned by {owner}, not by the daemon's user"
    for text in re.findall(r"\([^()]*\)", entries):
        entry = _ENTRY.fullmatch(text)
        if entry is None or entry[1] not in ("A", "D"):
            return "has an access rule that ballastd cannot judge"
        if entry[1] == "A" and entry[2] not in trusted | {"OW", "S-1-3-4"}:
            return f"is accessible to {entry[2]}"
    return None


class _SecurityAttributes(ctypes.Structure):
    _fields_ = (("length", _DWORD), ("descriptor", _PVOID), ("inherit", _BOOL))


class FileAccess:
    """Asks Windows for the current user and for the access list of an open file."""

    def __init__(
        self,
        load: Callable[[str], Any] = load_library,
        error: Callable[[], int] = last_error,
    ) -> None:
        self._error = error
        self._kernel32 = load("kernel32")
        self._advapi32 = load("advapi32")
        self._kernel32.LocalFree.restype = _HANDLE
        self._kernel32.LocalFree.argtypes = (_HANDLE,)
        about: tuple[Any, ...] = (ctypes.c_int, _DWORD, _PVOID, _PVOID, _PVOID, _PVOID, _PVOID)
        prototypes: tuple[tuple[str, Any, tuple[Any, ...]], ...] = (
            ("GetTokenInformation", _BOOL, (_HANDLE, ctypes.c_int, _PVOID, _DWORD, _PVOID)),
            ("ConvertSidToStringSidW", _BOOL, (_PVOID, _PVOID)),
            ("GetSecurityInfo", _DWORD, (_HANDLE, *about)),
            ("GetNamedSecurityInfoW", _DWORD, (ctypes.c_wchar_p, *about)),
            (
                "ConvertSecurityDescriptorToStringSecurityDescriptorW",
                _BOOL,
                (_PVOID, _DWORD, _DWORD, _PVOID, _PVOID),
            ),
        )
        for name, restype, argtypes in prototypes:
            function = getattr(self._advapi32, name)
            function.restype = restype
            function.argtypes = argtypes

    def _check(self, result: int, call: str) -> None:
        if not result:
            raise Win32Error(call, self._error())

    def _take_text(self, pointer: ctypes.c_void_p) -> str:
        try:
            return ctypes.wstring_at(pointer.value or 0)
        finally:
            self._kernel32.LocalFree(pointer)

    def user(self) -> str:
        """The SID of the user this process runs as."""
        size = _DWORD()
        token = _HANDLE(_CURRENT_PROCESS_TOKEN)
        self._advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        buffer = (ctypes.c_void_p * (size.value // ctypes.sizeof(ctypes.c_void_p) + 1))()
        self._check(
            self._advapi32.GetTokenInformation(
                token, _TOKEN_USER, buffer, size.value, ctypes.byref(size)
            ),
            "GetTokenInformation",
        )
        text = ctypes.c_void_p()
        self._check(
            self._advapi32.ConvertSidToStringSidW(buffer[0], ctypes.byref(text)),
            "ConvertSidToStringSidW",
        )
        return self._take_text(text)

    def sddl(self, target: int | str) -> str:
        """Owner and access list of an open file (its handle) or of a path."""
        descriptor = ctypes.c_void_p()
        call = "GetNamedSecurityInfoW" if isinstance(target, str) else "GetSecurityInfo"
        code = getattr(self._advapi32, call)(
            target,
            _SE_FILE_OBJECT,
            _OWNER_AND_DACL,
            None,
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if code:
            raise Win32Error(call, code)
        text = ctypes.c_void_p()
        try:
            self._check(
                self._advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    descriptor, _SDDL_REVISION_1, _OWNER_AND_DACL, ctypes.byref(text), None
                ),
                "ConvertSecurityDescriptorToStringSecurityDescriptorW",
            )
        finally:
            self._kernel32.LocalFree(descriptor)
        return self._take_text(text)

    def create(self, path: str) -> int:
        """The handle of a new file that is private from its first moment, for writing.

        Rights of the folder do not pass on to it. ``FileExistsError`` if anything is at
        ``path``, a broken link too.
        """
        convert = self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.restype = _BOOL
        convert.argtypes = (ctypes.c_wchar_p, _DWORD, _PVOID, _PVOID)
        create = self._kernel32.CreateFileW
        create.restype = _HANDLE
        create.argtypes = (ctypes.c_wchar_p, _DWORD, _DWORD, _PVOID, _DWORD, _DWORD, _HANDLE)
        user = self.user()
        sddl = f"O:{user}D:P(A;;FA;;;{user})(A;;FA;;;SY)(A;;FA;;;BA)"
        descriptor = ctypes.c_void_p()
        self._check(
            convert(sddl, _SDDL_REVISION_1, ctypes.byref(descriptor), None),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        )
        try:
            size = ctypes.sizeof(_SecurityAttributes)
            attributes = _SecurityAttributes(size, descriptor, 0)
            handle = create(
                path,
                _GENERIC_WRITE | _READ_ATTRIBUTES,
                0,
                ctypes.byref(attributes),
                _CREATE_NEW,
                _NORMAL_NOT_THROUGH_A_LINK,
                None,
            )
            code = self._error()
        finally:
            self._kernel32.LocalFree(descriptor)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            if code in _EXISTS:
                raise FileExistsError(errno.EEXIST, "is there already", path)
            raise Win32Error("CreateFileW", code)
        return int(handle)

    def problem(self, target: int | str) -> str | None:
        return problem(self.sddl(target), self.user())
