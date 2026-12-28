"""Host-OS capability checks.

The ``ballast`` client (``--version``, ``mcp config``, ``init``, ``doctor`` and
every command that talks to a daemon over ``--url``) must import and run on
any OS, including Windows. The daemon and its state store run on POSIX hosts and
on Windows; what differs between them (exclusive file locks, opening a file
without following links, who may own it) is implemented here once. Paths that
exist on some OSes only (Unix sockets, cgroup v2, process groups with ``vm_stat``,
``ballast service``) call into this module and fail with a typed
:class:`~ballastd.errors.PlatformUnsupportedError` instead of an
``ImportError``/``AttributeError`` when the facility is missing.

Every check reads :data:`sys.platform` at call time (never at import time) so
it can be exercised on any host.
"""

from __future__ import annotations

import errno
import importlib
import os
import stat
import sys
from pathlib import Path
from typing import Any

from ballastd.errors import BallastError, PlatformUnsupportedError

try:
    import fcntl

    _HAVE_FLOCK = True
except ImportError:  # Windows: no POSIX advisory locks
    _HAVE_FLOCK = False

__all__ = [
    "CLIENT_HINT",
    "PACKAGED_PROGRAM_PROBLEM",
    "PACKAGED_PYTHON_PROBLEM",
    "SERVICE_PLATFORMS",
    "at_keyboard",
    "create_private",
    "flock_exclusive",
    "flock_release",
    "geteuid",
    "getuid",
    "is_linux",
    "is_macos",
    "is_packaged_windows_python",
    "is_redirect",
    "is_windows",
    "local_boot_id",
    "open_private",
    "owned_by_user",
    "require_daemon_host",
    "require_linux",
    "require_posix",
    "require_workload_host",
    "sync_directory",
    "windows_access_problem",
]

#: What still works on a host that cannot run the daemon.
CLIENT_HINT = (
    "on this host ballast works as a client: point it at a daemon running on Linux "
    "or macOS with --url (or BALLAST_URL)"
)
#: Hosts ``ballast service`` can manage.
SERVICE_PLATFORMS = "Linux (systemd), macOS (launchd) and Windows (Task Scheduler)"

PACKAGED_PYTHON_PROBLEM = (
    "the 'process' driver cannot run on the Python of the Microsoft Store: Windows creates the "
    "child processes of a packaged app outside Job Objects and refuses to put them into one "
    "(AssignProcessToJobObject error 5), so workloads could not be contained; install ballastd "
    "with a Python from python.org or uv"
)
"""Why :func:`is_packaged_windows_python` rules out launching workloads."""

PACKAGED_PROGRAM_PROBLEM = (
    "Windows started the program outside the daemon's Job Object, as it does with packaged "
    "programs such as the Python of the Microsoft Store, so it could not be contained if the "
    "daemon ended; use an ordinary program, for example a Python from python.org or uv"
)
"""Why a program cannot be a workload although ballastd itself is not packaged."""

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


_HOST_PID_NAMESPACE = "pid:[4026531836]"
"""``PROC_PID_INIT_INO`` of Linux, which is the same on every host."""


def has_host_pids() -> bool:
    """Whether a PID means the same to this process and to a daemon on the host. In a
    container it may be another process there, although the boot id is the same."""
    if not is_linux():
        return True
    try:
        return str(Path("/proc/self/ns/pid").readlink()) == _HOST_PID_NAMESPACE
    except OSError:
        return False


def is_windows() -> bool:
    return sys.platform == "win32"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_packaged_windows_python(prefix: str | None = None) -> bool:
    """Is this the Microsoft Store's Python, or a virtual environment made with it?

    ``prefix`` defaults to :data:`sys.base_prefix`, which names the installation behind a
    virtual environment. Packaged apps live in a directory called ``WindowsApps``.
    """
    path = sys.base_prefix if prefix is None else prefix
    return "windowsapps" in path.lower().replace("/", "\\").split("\\")


def _posix_ok() -> bool:
    return not is_windows() and _HAVE_FLOCK and hasattr(os, "geteuid")


def require_posix(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless this host offers POSIX facilities."""
    if not _posix_ok():
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: it needs a POSIX host "
            f"(Linux or macOS); {CLIENT_HINT}"
        )


def _msvcrt(feature: str) -> Any:
    try:
        return importlib.import_module("msvcrt")
    except ImportError as exc:
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: msvcrt is missing; {CLIENT_HINT}"
        ) from exc


def at_keyboard() -> bool:
    """Can somebody answer a prompt? On Windows ``isatty`` is true for ``NUL`` as well."""
    if not sys.stdin.isatty():
        return False
    if not is_windows():
        return True
    ctypes: Any = importlib.import_module("ctypes")
    handle = ctypes.c_void_p(_msvcrt("a prompt").get_osfhandle(sys.stdin.fileno()))
    mode = ctypes.c_ulong()
    return bool(ctypes.WinDLL("kernel32").GetConsoleMode(handle, ctypes.byref(mode)))


def require_daemon_host(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless a daemon's state can live here."""
    if is_windows():
        _msvcrt(feature)
    else:
        require_posix(feature)


def require_linux(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless this is a Linux host."""
    require_posix(feature)
    if not is_linux():
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: it needs Linux (cgroup v2, "
            f"pidfd, /proc); {CLIENT_HINT}"
        )


def require_workload_host(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless this is a POSIX host with real workloads.

    Windows has conditions of its own: :func:`ballastd.config.windows_problem`.
    """
    require_posix(feature)
    if not (is_linux() or is_macos()):
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: it needs Linux (cgroup v2) or "
            f"macOS (process groups); {CLIENT_HINT}"
        )


def sync_to_disk(fd: int) -> None:
    """``fsync``, and on macOS also past the cache of the drive, which ``fsync`` leaves alone
    there. A file system that cannot do that (such as a network share) keeps the first."""
    os.fsync(fd)
    if sys.platform == "darwin":
        fcntl: Any = importlib.import_module("fcntl")
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY):
                raise


def sync_directory(path: Path) -> None:
    """Make a rename in ``path`` survive a power failure (Windows cannot open a directory)."""
    flag = getattr(os, "O_DIRECTORY", None)
    if flag is None:
        return
    fd = os.open(path, os.O_RDONLY | flag)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def flock_exclusive(fd: int, feature: str) -> None:
    """Non-blocking exclusive file lock; :class:`BlockingIOError` if already held.

    ``flock`` on POSIX hosts, a lock on the first byte on Windows. The OS drops
    either when the process ends.
    """
    if is_windows():
        msvcrt = _msvcrt(feature)
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                raise BlockingIOError(errno.EAGAIN, "the file is locked") from exc
            raise
        return
    require_posix(feature)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def flock_release(fd: int) -> None:
    if is_windows():
        msvcrt = _msvcrt("releasing a file lock")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    elif _HAVE_FLOCK:
        fcntl.flock(fd, fcntl.LOCK_UN)


def is_redirect(st: os.stat_result) -> bool:
    """Does this ``lstat`` result describe a symlink or a Windows directory junction?"""
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT) and tag == _IO_REPARSE_TAG_MOUNT_POINT


def owned_by_user(st: os.stat_result, feature: str, *, writable: int) -> bool:
    """Is this file ours, with none of the ``writable`` mode bits set?

    Windows has neither uids nor mode bits (access follows from the inherited ACL),
    so there is nothing to compare there and the answer is yes.
    """
    if is_windows():
        return True
    return st.st_uid == geteuid(feature) and not st.st_mode & writable


def open_private(path: Path, flags: int, feature: str) -> int:
    """``os.open`` that never follows a symlink at ``path`` and is not inherited.

    Windows has no ``O_NOFOLLOW``: the opened file is compared with what ``path``
    itself names instead, and refused with ``ELOOP`` if that is something else.
    """
    require_daemon_host(feature)
    if not is_windows():
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    extra = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    fd = os.open(path, flags | extra, 0o600)
    try:
        named = path.lstat()
        if is_redirect(named) or not os.path.samestat(named, os.fstat(fd)):
            raise OSError(errno.ELOOP, "refusing to follow a link", str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def create_private(path: Path, feature: str) -> int:
    """A new file for secrets, open for writing and private before anything is in it.

    ``FileExistsError`` if there is something at ``path``.
    """
    if not is_windows():
        return open_private(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, feature)
    require_daemon_host(feature)
    acl: Any = importlib.import_module("ballastd.win32_acl")
    flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    return int(_msvcrt(feature).open_osfhandle(acl.FileAccess().create(str(path)), flags))


def windows_access_problem(target: int | Path, feature: str) -> str | None:
    """Why an open file or a path is not private to this user, by its Windows access list."""
    acl: Any = importlib.import_module("ballastd.win32_acl")
    found: str | None = acl.FileAccess().problem(
        str(target) if isinstance(target, Path) else _msvcrt(feature).get_osfhandle(target)
    )
    return found


def geteuid(feature: str) -> int:
    func = getattr(os, "geteuid", None)
    if is_windows() or func is None:
        require_posix(feature)
        raise PlatformUnsupportedError(f"{feature} needs os.geteuid()")  # pragma: no cover
    return int(func())


def getuid(feature: str) -> int:
    func = getattr(os, "getuid", None)
    if is_windows() or func is None:
        require_posix(feature)
        raise PlatformUnsupportedError(f"{feature} needs os.getuid()")  # pragma: no cover
    return int(func())


def local_boot_id() -> str | None:
    """This host's boot id, so a daemon elsewhere refuses our cgroups, PIDs and stdio sessions."""
    try:
        if is_windows():
            return str(importlib.import_module("ballastd.probes.windows_jobs").read_boot_id())
        probes = importlib.import_module("ballastd.probes")
        probe = probes.MacosUnifiedMemoryProbe if is_macos() else probes.LinuxUMAProbe
        return str(probe().read_boot_id())
    except BallastError:
        return None
