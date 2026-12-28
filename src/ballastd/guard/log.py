"""The log that explains what happened: JSON lines in two files of bounded size.

``guard-log.jsonl`` is renamed to ``guard-log.jsonl.1`` when it reaches half of
``log_max_bytes``. A write that fails is kept as :attr:`GuardLog.problem` and nothing else.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from ballastd import hostos
from ballastd.guard.wire import LogEntry

__all__ = ["FILE_NAME", "GuardLog"]

FILE_NAME: Final = "guard-log.jsonl"
_BLOCK: Final = 65536
_MOST_LINE: Final = 256 * 1024
_FEATURE: Final = "the guard's log"


class GuardLog:
    def __init__(self, state_dir: Path, max_bytes: int) -> None:
        self.path = state_dir / FILE_NAME
        self.older = state_dir / f"{FILE_NAME}.1"
        self.max_bytes = max_bytes
        self.problem: str | None = None
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._size = 0

    def write(self, entry: LogEntry, *, urgent: bool) -> None:
        """``urgent`` entries are on disk when this returns."""
        line = self._line(entry)
        with self._lock:
            try:
                fd = self._open()
                if self._size and self._size + len(line) > self.max_bytes // 2:
                    self._close()
                    self.path.replace(self.older)
                    fd = self._open()
                os.write(fd, line)
                self._size += len(line)
                if urgent:
                    os.fsync(fd)
                self.problem = None
            except OSError as exc:
                self.problem = f"the guard's log cannot be written: {exc.strerror or exc}"
                self._close()

    def _line(self, entry: LogEntry) -> bytes:
        line = entry.model_dump_json(exclude_none=True).encode() + b"\n"
        if len(line) > min(_MOST_LINE, self.max_bytes // 2):
            line = entry.model_dump_json(exclude_none=True, exclude={"trees"}).encode() + b"\n"
        return line

    def _open(self) -> int:
        if self._fd is None:
            fd = hostos.open_private(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, _FEATURE)
            self._fd = fd
            self._size = os.fstat(fd).st_size
            if self._size:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    os.write(fd, b"\n")
                    self._size += 1
        return self._fd

    def _close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            with suppress(OSError):
                os.close(fd)

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                with suppress(OSError):
                    os.fsync(self._fd)
            self._close()

    def entries(self, limit: int) -> tuple[LogEntry, ...]:
        """The newest ``limit`` entries, the oldest first. Lines that are damaged are left out."""
        found: list[LogEntry] = []
        with self._lock:
            for path in (self.path, self.older):
                if len(found) >= limit:
                    break
                try:
                    for line in _backwards(path):
                        with suppress(ValidationError):
                            found.append(LogEntry.model_validate_json(line))
                        if len(found) >= limit:
                            break
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    self.problem = f"the guard's log cannot be read: {exc.strerror or exc}"
        return tuple(reversed(found))


def _backwards(path: Path) -> Iterator[bytes]:
    fd = hostos.open_private(path, os.O_RDONLY, _FEATURE)
    with os.fdopen(fd, "rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        rest = b""
        while position > 0:
            size = min(_BLOCK, position)
            position -= size
            handle.seek(position)
            lines = (handle.read(size) + rest).split(b"\n")
            rest = lines.pop(0)
            if len(rest) > _MOST_LINE:
                rest = b""
            yield from (line for line in reversed(lines) if line)
        if rest:
            yield rest
