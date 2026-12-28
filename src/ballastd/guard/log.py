"""The log that explains what happened: JSON lines in two files of bounded size.

``guard-log.jsonl`` is renamed to ``guard-log.jsonl.1`` when it reaches half of
``log_max_bytes``. Free text is passed through :func:`scrub`. A write that fails is kept as
:attr:`GuardLog.problem` and nothing else.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from ballastd import hostos
from ballastd.guard.wire import LogEntry
from ballastd.masking import MASK, homeless, masked

__all__ = ["FILE_NAME", "GuardLog", "scrub"]

FILE_NAME: Final = "guard-log.jsonl"
_BLOCK: Final = 65536
_MOST_LINE: Final = 256 * 1024
_FEATURE: Final = "the guard's log"
_MOST_TEXT: Final = 300
_PATH: Final = re.compile(r"(?<![\w.])(?:~|[A-Za-z]:)?(?:[\\/]+[^\\/\s\"',;:()<>\[\]]+)+[\\/]*")
_ASSIGNED: Final = re.compile(r"\b([A-Z][A-Z0-9_]{2,})=\S+")
_LONG: Final = re.compile(r"[A-Za-z0-9_+=.-]{24,}")


def _opaque(found: re.Match[str]) -> str:
    text = found[0]
    mixed = any(each.isdigit() for each in text) and any(each.isalpha() for each in text)
    return MASK if mixed else text


def scrub(text: str) -> str:
    """Free text without paths, values of variables, secrets or what looks like a token."""
    (plain,) = homeless(masked((text[: 4 * _MOST_TEXT],)))
    plain = _PATH.sub("[path]", _ASSIGNED.sub(rf"\1={MASK}", plain))
    return " ".join(_LONG.sub(_opaque, plain).split())[:_MOST_TEXT]


class GuardLog:
    def __init__(self, state_dir: Path, max_bytes: int) -> None:
        self.path = state_dir / FILE_NAME
        self.older = state_dir / f"{FILE_NAME}.1"
        self.max_bytes = max_bytes
        self.problem: str | None = None
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._closed = False
        self._size = 0
        self._fitted = 0

    def resize(self, max_bytes: int) -> None:
        """A lower limit counts at once, not only from the next entry on."""
        with self._lock:
            if self._closed:
                return
            self.max_bytes = max_bytes
            try:
                self._fit()
            except OSError as exc:
                self.problem = f"the guard's log cannot be shortened: {exc.strerror or exc}"

    def _fit(self) -> None:
        half = self.max_bytes // 2
        if half != self._fitted:
            self._close()
            _shorten(self.path, half)
            _shorten(self.older, half)
            self._fitted = half

    def write(self, entry: LogEntry, *, urgent: bool) -> None:
        """``urgent`` entries are on disk when this returns."""
        line = self._line(entry)
        with self._lock:
            half = self.max_bytes // 2
            if self._closed or len(line) > half:
                return
            try:
                self._fit()
                fd = self._open()
                if self._size and self._size + len(line) > half:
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
        if entry.reason is not None:
            entry = entry.model_copy(update={"reason": scrub(entry.reason)})
        line = _encoded(entry)
        if len(line) > min(_MOST_LINE, self.max_bytes // 2):
            line = _encoded(entry.model_copy(update={"trees": None}))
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
        """For good: what is written later is left out."""
        with self._lock:
            self._closed = True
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


def _encoded(entry: LogEntry) -> bytes:
    """Without what does not apply. A tree keeps its empty fields, which reading it needs."""
    absent = {name for name, value in entry if value is None}
    return entry.model_dump_json(exclude=absent).encode() + b"\n"


def _shorten(path: Path, most: int) -> None:
    """Keep the newest whole lines, ``most`` bytes at most, as after the limit was lowered."""
    try:
        if path.stat().st_size <= most:
            return
    except FileNotFoundError:
        return
    with os.fdopen(hostos.open_private(path, os.O_RDWR, _FEATURE), "r+b") as handle:
        handle.seek(-most - 1, os.SEEK_END)
        kept = handle.read().partition(b"\n")[2]
        handle.seek(0)
        handle.write(kept)
        handle.truncate()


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
