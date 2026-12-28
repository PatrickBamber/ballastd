"""Slots for ``ballast guard`` without a daemon: one locked file for each running command.

The system drops the lock when the process ends, however it ends. The files are never removed.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ballastd import hostos
from ballastd.errors import BallastError

__all__ = ["Slot", "UnsafeSlotDirectory", "acquire", "default_directory", "writable_by_others"]

_FEATURE: Final = "guard slots"
_WRITE_RIGHTS: Final = frozenset(
    ["DC", "LC", "DT", "SD", "WD", "WO", "FA", "FW", "GA", "GW", "KA", "KW"]
)
_WRITE_MASK: Final = 0x500D0046
_OWN_SANDBOXES: Final = "S-1-15-3-"


class UnsafeSlotDirectory(BallastError):
    code = "unsafe_slot_directory"


@dataclass(slots=True)
class Slot:
    """A held slot, until :meth:`close` or the end of the process."""

    fd: int

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def default_directory() -> Path:
    """Where this user's slot files are."""
    if hostos.is_windows():
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
    elif hostos.is_macos():
        base = Path.home() / "Library" / "Caches"
    else:
        state = os.environ.get("XDG_STATE_HOME", "")
        base = Path(state) if Path(state).is_absolute() else Path.home() / ".local" / "state"
    return base / "ballastd" / "guard-slots"


def writable_by_others(sddl: str, user: str) -> bool:
    """Whether a Windows access list lets somebody else change what is in a directory.

    Capability SIDs are the sandboxes of this user's own programs and do not count.
    """
    trusted = {user, "SY", "BA", "OW", "S-1-3-4", "S-1-3-0", "CO", "S-1-5-18", "S-1-5-32-544"}
    if user.endswith("-500"):
        trusted.add("LA")
    found = re.search(r"^O:(.*?)(?:G:|D:)", sddl)
    if found is None or found[1] not in trusted:
        return True
    for entry in re.findall(r"\(([^()]*)\)", sddl):
        parts = entry.split(";")
        if len(parts) != 6:
            return True
        kind, flags, rights, sid = parts[0], parts[1], parts[2], parts[5]
        if kind == "D" or sid in trusted or sid.startswith(_OWN_SANDBOXES) or "IO" in flags:
            continue
        if kind != "A":
            return True
        if rights.startswith("0x"):
            if int(rights, 16) & _WRITE_MASK:
                return True
        elif any(rights[at : at + 2] in _WRITE_RIGHTS for at in range(0, len(rights), 2)):
            return True
    return False


def _windows_problem(directory: Path) -> bool:
    from ballastd.win32_acl import FileAccess

    access = FileAccess()
    return writable_by_others(access.sddl(str(directory)), access.user())


def _prepare(directory: Path) -> None:
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        unsafe = (
            not stat.S_ISDIR(info.st_mode)
            or hostos.is_redirect(info)
            or not hostos.owned_by_user(info, _FEATURE, writable=0o022)
            or (hostos.is_windows() and _windows_problem(directory))
        )
    except OSError as exc:
        raise UnsafeSlotDirectory(f"cannot use {directory}: {exc.strerror}") from None
    if unsafe:
        raise UnsafeSlotDirectory(f"{directory} is not a directory that only you can change")


def acquire(count: int, directory: Path | None = None) -> Slot | None:
    """One of ``count`` slots, or ``None`` if all are held."""
    directory = default_directory() if directory is None else directory
    _prepare(directory)
    for number in range(count):
        try:
            fd = hostos.open_private(directory / f"slot-{number}", os.O_RDWR | os.O_CREAT, _FEATURE)
        except OSError as exc:
            raise UnsafeSlotDirectory(f"cannot use a slot file: {exc.strerror}") from None
        try:
            hostos.flock_exclusive(fd, _FEATURE)
        except BlockingIOError:
            os.close(fd)
            continue
        except OSError as exc:
            os.close(fd)
            raise UnsafeSlotDirectory(f"cannot lock a slot file: {exc.strerror}") from None
        return Slot(fd)
    return None
