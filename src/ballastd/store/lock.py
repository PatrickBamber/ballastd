"""Exclusive, process-lifetime ownership of a daemon state directory.

Two daemons sharing one state directory would rebuild independent in-memory
ledgers from the same database and admit work against the same capacity
twice. Before migrating, recovering or serving, the daemon therefore takes a
non-blocking ``flock`` on ``<state_dir>/ballastd.lock`` and holds it until it
exits; the kernel drops the lock if the process dies, so a crash never leaves
a stale owner behind.

The directory itself must be trustworthy: a real directory (not a symlink)
owned by the daemon's user and not writable by group or others.

Both checks are POSIX-only: on Windows they raise
:class:`~ballastd.errors.PlatformUnsupportedError` (see :mod:`ballastd.hostos`).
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


def check_state_dir(state_dir: Path) -> None:
    """Refuse a state directory another user could redirect or tamper with."""
    hostos.require_posix("the local state store")
    try:
        st = state_dir.lstat()
    except OSError as exc:
        raise StateStoreUnavailable(f"cannot inspect state directory {state_dir}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise StateStoreUnavailable(f"state directory {state_dir} is a symlink; refusing it")
    if not stat.S_ISDIR(st.st_mode):
        raise StateStoreUnavailable(f"state directory {state_dir} is not a directory")
    if st.st_uid != hostos.geteuid("the local state store"):
        raise StateStoreUnavailable(f"state directory {state_dir} is not owned by this user")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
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
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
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
