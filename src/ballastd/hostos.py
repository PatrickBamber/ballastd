"""Host-OS capability checks.

The ``ballast`` client (``--version``, ``mcp config``, ``init``, ``doctor`` and
every command that talks to a daemon over ``--url``) must import and run on
any OS, including Windows. The daemon itself, its state store and the
service-manager integration rely on POSIX facilities (``fcntl`` advisory
locks, uid ownership checks, ``O_NOFOLLOW``, sessions/signals), and launching
workloads needs cgroup v2 (Linux) or process groups with ``vm_stat`` (macOS), so
those paths call into this module and fail with a typed
:class:`~ballastd.errors.PlatformUnsupportedError` instead of an
``ImportError``/``AttributeError`` when the facility is missing.

Every check reads :data:`sys.platform` at call time (never at import time) so
it can be exercised on any host.
"""

from __future__ import annotations

import os
import sys

from ballastd.errors import PlatformUnsupportedError

try:
    import fcntl

    _HAVE_FLOCK = True
except ImportError:  # Windows: no POSIX advisory locks
    _HAVE_FLOCK = False

__all__ = [
    "CLIENT_HINT",
    "SERVICE_PLATFORMS",
    "flock_exclusive",
    "flock_release",
    "geteuid",
    "getuid",
    "is_linux",
    "is_macos",
    "is_windows",
    "require_linux",
    "require_posix",
    "require_workload_host",
]

#: What still works on a host that cannot run the daemon.
CLIENT_HINT = (
    "on this host ballast works as a client: point it at a daemon running on Linux "
    "or macOS with --url (or BALLAST_URL)"
)
#: Hosts ``ballast service`` can manage.
SERVICE_PLATFORMS = "Linux (systemd) and macOS (launchd)"


def is_windows() -> bool:
    return sys.platform == "win32"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_macos() -> bool:
    return sys.platform == "darwin"


def _posix_ok() -> bool:
    return not is_windows() and _HAVE_FLOCK and hasattr(os, "geteuid")


def require_posix(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless this host offers POSIX facilities."""
    if not _posix_ok():
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: it needs a POSIX host "
            f"(Linux or macOS); {CLIENT_HINT}"
        )


def require_linux(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless this is a Linux host."""
    require_posix(feature)
    if not is_linux():
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: it needs Linux (cgroup v2, "
            f"pidfd, /proc); {CLIENT_HINT}"
        )


def require_workload_host(feature: str) -> None:
    """Raise :class:`PlatformUnsupportedError` unless real workloads can be managed here."""
    require_posix(feature)
    if not (is_linux() or is_macos()):
        raise PlatformUnsupportedError(
            f"{feature} is not supported on {sys.platform}: it needs Linux (cgroup v2) or "
            f"macOS (process groups); {CLIENT_HINT}"
        )


def flock_exclusive(fd: int, feature: str) -> None:
    """Non-blocking exclusive ``flock``; :class:`BlockingIOError` if already held."""
    require_posix(feature)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def flock_release(fd: int) -> None:
    if _HAVE_FLOCK:
        fcntl.flock(fd, fcntl.LOCK_UN)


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
