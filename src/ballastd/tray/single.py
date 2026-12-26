"""One tray for each daemon: a second start would only show the same icon twice."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from ballastd import hostos

__all__ = ["AlreadyRunning", "only_one"]


class AlreadyRunning(Exception):
    """Another tray of this user already shows this daemon."""


def _name(watched: str) -> str:
    if not watched:
        return "tray.lock"
    return f"tray-{hashlib.sha256(watched.encode()).hexdigest()[:12]}.lock"


@contextmanager
def only_one(directory: Path, watched: str) -> Iterator[None]:
    """Hold the lock for ``watched``, which is empty for the daemon found by default.

    A folder that cannot be written is no reason to show no icon.
    """
    path = directory / _name(watched)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        yield
        return
    try:
        try:
            hostos.flock_exclusive(fd, "the tray")
        except BlockingIOError:
            raise AlreadyRunning from None
        try:
            yield
        finally:
            if not hostos.is_windows():
                path.unlink(missing_ok=True)
            hostos.flock_release(fd)
    finally:
        os.close(fd)
        if hostos.is_windows():
            with suppress(OSError):
                path.unlink(missing_ok=True)
