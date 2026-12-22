"""Exclusive, process-lifetime ownership of a daemon state directory.

Two daemons sharing one state directory would rebuild independent in-memory
ledgers from the same database and admit work against the same capacity
twice. Before migrating, recovering or serving, the daemon therefore takes a
non-blocking exclusive lock (``flock``; ``msvcrt.locking`` on Windows) on
``<state_dir>/ballastd.lock`` and holds it until it exits; the OS drops the lock
if the process dies, so a crash never leaves a stale owner behind.

The directory itself must be trustworthy: a real directory (not a symlink or
junction) and, on POSIX hosts, owned by the daemon's user and not writable by group
or others. Windows has no such mode bits: there the directory's ACL decides, which
is private by default below the user's profile and is not checked here.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Self

from ballastd import hostos
from ballastd.errors import StateStoreLocked, StateStoreUnavailable

__all__ = ["LOCK_FILENAME", "StateDirLock", "check_state_dir"]

LOCK_FILENAME = "ballastd.lock"
_FEATURE = "the local state store"


def check_state_dir(state_dir: Path) -> None:
    """Refuse a state directory another user could redirect or tamper with."""
    hostos.require_daemon_host(_FEATURE)
    try:
        st = state_dir.lstat()
    except OSError as exc:
        raise StateStoreUnavailable(f"cannot inspect state directory {state_dir}: {exc}") from exc
    if hostos.is_redirect(st):
        raise StateStoreUnavailable(f"state directory {state_dir} is a symlink; refusing it")
    if not stat.S_ISDIR(st.st_mode):
        raise StateStoreUnavailable(f"state directory {state_dir} is not a directory")
    if not hostos.owned_by_user(st, _FEATURE, writable=0):
        raise StateStoreUnavailable(f"state directory {state_dir} is not owned by this user")
    if not hostos.owned_by_user(st, _FEATURE, writable=stat.S_IWGRP | stat.S_IWOTH):
        raise StateStoreUnavailable(
            f"state directory {state_dir} is group/world-writable; use mode 0700"
        )


class StateDirLock:
    """Held for the daemon's lifetime; :meth:`release` (or process exit) drops it."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd: int | None = fd
        self.path = path

    @classmethod
    def acquire(cls, state_dir: Path) -> Self:
        check_state_dir(state_dir)
        path = state_dir / LOCK_FILENAME
        try:
            fd = hostos.open_private(path, os.O_RDWR | os.O_CREAT, "the state directory lock")
        except OSError as exc:
            raise StateStoreUnavailable(f"cannot open lock file {path}: {exc}") from exc
        try:
            hostos.flock_exclusive(fd, "the state directory lock")
        except BlockingIOError:
            os.close(fd)
            raise StateStoreLocked(
                f"another ballastd already owns {state_dir} (lock {path} is held)"
            ) from None
        except OSError as exc:
            os.close(fd)
            raise StateStoreUnavailable(f"cannot lock {path}: {exc}") from exc
        return cls(fd, path)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                hostos.flock_release(fd)
            finally:
                os.close(fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
