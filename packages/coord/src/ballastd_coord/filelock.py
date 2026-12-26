"""An exclusive lock on an open file, which the system lets go of when the process ends.

POSIX has ``flock``. On Windows the lock is on one byte far behind any content, as the locks of
``msvcrt`` are mandatory: a lock on the content would keep others from reading it.
"""

from __future__ import annotations

import errno
import os
import sys
import time
from typing import Final, Protocol

__all__ = ["exclusive", "on_windows", "open_flags", "try_exclusive"]

_FAR: Final = 2**30
_POLL_S: Final = 0.02


class Msvcrt(Protocol):
    @property
    def LK_NBLCK(self) -> int: ...  # noqa: N802

    def locking(self, fd: int, mode: int, nbytes: int, /) -> None: ...


def on_windows() -> bool:
    return sys.platform == "win32"


def open_flags(flags: int) -> int:
    """``flags`` and what this system offers to open a file safely: no link is followed, and no
    other process inherits the descriptor."""
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_BINARY", "O_NOINHERIT"):
        flags |= getattr(os, name, 0)
    return flags


def msvcrt_try(library: Msvcrt, descriptor: int) -> bool:
    os.lseek(descriptor, _FAR, os.SEEK_SET)
    try:
        library.locking(descriptor, library.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EDEADLK):
            return False
        raise
    return True


def msvcrt_exclusive(library: Msvcrt, descriptor: int) -> None:
    """Tries again and again: the blocking mode of ``msvcrt`` gives up after ten seconds."""
    while not msvcrt_try(library, descriptor):
        time.sleep(_POLL_S)


if sys.platform == "win32":
    import msvcrt

    def exclusive(descriptor: int) -> None:
        """Waits for the lock."""
        msvcrt_exclusive(msvcrt, descriptor)

    def try_exclusive(descriptor: int) -> bool:
        """``False`` if somebody else holds the lock."""
        return msvcrt_try(msvcrt, descriptor)

else:
    import fcntl

    def exclusive(descriptor: int) -> None:
        """Waits for the lock."""
        fcntl.flock(descriptor, fcntl.LOCK_EX)

    def try_exclusive(descriptor: int) -> bool:
        """``False`` if somebody else holds the lock."""
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
