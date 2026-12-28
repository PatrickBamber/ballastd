"""Slots for ``ballast guard`` without a daemon: one locked file for each running command.

The system drops the lock when the process ends, however it ends. The lock files are never
removed. Beside a held slot, a small record says what was started, so that wrappers without a
daemon count each other and ``ballast-guard watch`` knows the launch. Who reads or writes a
record holds the admission lock.
"""

from __future__ import annotations

import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final

from pydantic import Field, StringConstraints, ValidationError
from pydantic.types import Strict

from ballastd import hostos
from ballastd.errors import BallastError
from ballastd.guard import processes
from ballastd.guard.model import TreeKind
from ballastd.guard.wire import TicketId
from ballastd.ownership import ProgramName
from ballastd.strict import ByteCount, PositiveByteCount, StrictModel

__all__ = [
    "Launch",
    "Slot",
    "UnsafeSlotDirectory",
    "acquire",
    "admission_lock",
    "default_directory",
    "identity",
    "listed",
    "prepare",
    "registered",
    "writable_by_others",
]

_FEATURE: Final = "guard slots"
_WRITE_RIGHTS: Final = frozenset(
    ["DC", "LC", "DT", "SD", "WD", "WO", "FA", "FW", "GA", "GW", "KA", "KW"]
)
_WRITE_MASK: Final = 0x500D0046
_OWN_SANDBOXES: Final = "S-1-15-3-"
_ADMISSION: Final = "admission.lock"
_LOCK_WAIT_S: Final = 10.0
_MOST_BYTES: Final = 4096
_RECORD: Final = re.compile(r"slot-(\d{1,6})\.json")


class UnsafeSlotDirectory(BallastError):
    code = "unsafe_slot_directory"


class Launch(StrictModel):
    """What is recorded of a held slot: never an argument or a path."""

    ticket_id: TicketId
    pid: Annotated[int, Strict(), Field(ge=2, le=2**32 - 1)]
    pid_start: Annotated[int, Strict(), Field(ge=0, le=2**63 - 1)]
    boot_id: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    program: ProgramName | None = None
    kind: TreeKind = TreeKind.OTHER
    workers: Annotated[int, Strict(), Field(ge=1, le=4096)] | None = None
    memory_bytes: ByteCount
    limit_bytes: PositiveByteCount | None = None
    """The hard memory limit of the command's scope, if it has one."""
    running: Annotated[bool, Strict()] = False
    """Whether ``pid`` is the command; before it starts it is the wrapper."""


@dataclass(slots=True)
class Slot:
    """A held slot, until :meth:`close` or the end of the process."""

    fd: int
    record: Path

    def register(self, launch: Launch) -> None:
        """Write the record, atomically and private. The caller holds the admission lock."""
        temporary = self.record.with_suffix(f".{os.getpid()}.tmp")
        with suppress(FileNotFoundError):
            temporary.unlink()
        fd = hostos.create_private(temporary, _FEATURE)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(launch.model_dump_json().encode("utf-8"))
            temporary.replace(self.record)
        finally:
            with suppress(OSError):
                temporary.unlink()

    def close(self) -> None:
        if self.fd >= 0:
            with suppress(OSError):
                self.record.unlink()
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

    Capability SIDs are the sandboxes of this user's own programs and do not count. A list
    that is missing or empty counts as writable. An inherit-only entry counts if files or
    folders made inside inherit it.
    """
    trusted = {user, "SY", "BA", "OW", "S-1-3-4", "S-1-3-0", "CO", "S-1-5-18", "S-1-5-32-544"}
    if user.endswith("-500"):
        trusted.add("LA")
    found = re.search(r"^O:(.*?)(?:G:|D:)", sddl)
    listed = re.search(r"D:(?!NO_ACCESS_CONTROL)[A-Z]*\(", sddl)
    if found is None or found[1] not in trusted or listed is None:
        return True
    for entry in re.findall(r"\(([^()]*)\)", sddl):
        parts = entry.split(";")
        if len(parts) != 6:
            return True
        kind, flags, rights, sid = parts[0], parts[1], parts[2], parts[5]
        inherited = {flags[at : at + 2] for at in range(0, len(flags), 2)}
        idle = "IO" in inherited and not inherited & {"OI", "CI"}
        if kind == "D" or sid in trusted or sid.startswith(_OWN_SANDBOXES) or idle:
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


def prepare(directory: Path) -> None:
    """Make ``directory``, or refuse it if somebody else can change what is in it."""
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


def _lock(path: Path, flags: int) -> int | None:
    """The locked file, or ``None`` if somebody else holds it."""
    try:
        fd = hostos.open_private(path, flags, _FEATURE)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UnsafeSlotDirectory(f"cannot use a slot file: {exc.strerror}") from None
    try:
        hostos.flock_exclusive(fd, _FEATURE)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError as exc:
        os.close(fd)
        raise UnsafeSlotDirectory(f"cannot lock a slot file: {exc.strerror}") from None
    return fd


def acquire(count: int, directory: Path | None = None) -> Slot | None:
    """One of ``count`` slots, or ``None`` if all are held."""
    directory = default_directory() if directory is None else directory
    prepare(directory)
    for number in range(count):
        fd = _lock(directory / f"slot-{number}", os.O_RDWR | os.O_CREAT)
        if fd is None:
            continue
        record = directory / f"slot-{number}.json"
        with suppress(OSError):
            record.unlink()
        return Slot(fd, record)
    return None


@contextmanager
def admission_lock(directory: Path | None = None) -> Iterator[bool]:
    """One at a time decides who may start. ``False`` if the lock could not be had in time."""
    directory = default_directory() if directory is None else directory
    prepare(directory)
    deadline = time.monotonic() + _LOCK_WAIT_S
    fd = _lock(directory / _ADMISSION, os.O_RDWR | os.O_CREAT)
    while fd is None and time.monotonic() < deadline:
        time.sleep(0.01)
        fd = _lock(directory / _ADMISSION, os.O_RDWR | os.O_CREAT)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            os.close(fd)


def identity(pid: int) -> tuple[int, str] | None:
    """Start time and boot of the live process ``pid``, if they can be read."""
    try:
        table = processes.for_this_system()
        started = table.started(pid)
        return None if started is None else (started, table.boot_id())
    except (BallastError, OSError):
        return None


def _held(path: Path) -> bool:
    try:
        fd = _lock(path, os.O_RDWR)
    except (FileNotFoundError, UnsafeSlotDirectory):
        return False
    if fd is None:
        return True
    os.close(fd)
    return False


def _read(path: Path) -> Launch | None:
    try:
        fd = hostos.open_private(path, os.O_RDONLY, _FEATURE)
        with os.fdopen(fd, "rb") as file:
            data = file.read(_MOST_BYTES + 1)
        if len(data) > _MOST_BYTES:
            return None
        return Launch.model_validate_json(data)
    except (OSError, ValueError, ValidationError, RecursionError):
        return None


def listed(directory: Path | None = None) -> tuple[Launch, ...]:
    """The records of held slots whose process lives. The caller holds the admission lock."""
    directory = default_directory() if directory is None else directory
    found: list[Launch] = []
    for path in sorted(directory.glob("slot-*.json")):
        if _RECORD.fullmatch(path.name) is None or not _held(path.with_suffix("")):
            continue
        launch = _read(path)
        if launch is not None and identity(launch.pid) == (launch.pid_start, launch.boot_id):
            found.append(launch)
    return tuple(found)


def registered(directory: Path | None = None) -> tuple[Launch, ...]:
    """What the wrappers without a daemon run now."""
    directory = default_directory() if directory is None else directory
    if not directory.is_dir():
        return ()
    with admission_lock(directory) as locked:
        return listed(directory) if locked else ()
