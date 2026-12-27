"""The crash log: a small rolling record of what the memory looked like, readable after a panic.

One JSON object per line in ``<directory>/host.jsonl``; older files are ``host.1.jsonl`` (newest)
and up. Every flush opens the file, appends with one write, syncs it to the drive and closes it, so
a kernel panic loses nothing that was flushed.

A :class:`Record` is made only by the constructors below, from an allowlist of typed fields:
numbers, booleans and words of closed sets. The one free text is the name of a program, which
passes :func:`~ballastd.probes.programs.safe_name`. No owner, label, identifier, reason, path,
address or profile name can get into the file. Of the boot id only a short digest is written.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, get_args

from ballastd import advancedsettings, autosettings, hostos
from ballastd.advancedsettings import AdvancedSettings
from ballastd.audit import AuditEvent
from ballastd.errors import PlatformUnsupportedError
from ballastd.lifecycle import WorkloadState
from ballastd.probes.programs import safe_name
from ballastd.probes.protocol import HostSignal, PressureLevel, ProgramUsage
from ballastd.reservation import Attribution
from ballastd.topology import PoolKind

if TYPE_CHECKING:
    from ballastd.orchestrator.host_guard import HostVerdict

__all__ = [
    "Record",
    "TelemetryLog",
    "decision_record",
    "programs_record",
    "read_records",
    "sample_record",
    "start_record",
    "stop_record",
]

_FEATURE: Final = "the crash log"
_CURRENT: Final = "host.jsonl"
_ROTATED: Final = re.compile(r"host\.([1-9][0-9]*)\.jsonl")
_QUEUE: Final = 1024
_LONGEST_LINE: Final = 64 * 1024
_MOST_RECORDS: Final = 100_000
_LONGEST_NAME: Final = 64
_VERSION: Final = re.compile(
    r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:(?:\.dev|-dev\.|\.post|a|b|rc)[0-9]{1,6})?"
)
_FORMAT: Final = 1
_PLATFORM: Final = {"darwin": "macos", "linux": "linux", "win32": "windows"}.get(sys.platform)
_SIGNALS: Final = frozenset(get_args(HostSignal))
_LEVELS: Final = frozenset(get_args(PressureLevel))
_POOL_KINDS: Final = frozenset(kind.value for kind in PoolKind)
_EVENTS: Final = frozenset(get_args(AuditEvent))
_NUMBERS: Final = frozenset(
    {
        "bytes",
        "ttl_s",
        "idle_ttl_s",
        "expires_in_s",
        "elapsed_s",
        "planned_idle_s",
        "released_leases",
        "released_reservations",
        "errors",
        "ok",
        "close",
        "closed",
        "launched",
        "wait",
        *advancedsettings.SETTINGS,
        *autosettings.SETTINGS,
    }
)
_STATES: Final = frozenset(state.value for state in WorkloadState)
_WORDS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "state": _STATES,
        "previous": _STATES,
        "release": frozenset({"verified"}),
        "mode": frozenset({"new"}),
        "attribution": frozenset(get_args(Attribution)),
    }
)


@dataclass(frozen=True, slots=True)
class Record:
    """One entry without its time, which :meth:`TelemetryLog.note` adds."""

    kind: str
    fields: Mapping[str, object]


def _record(kind: str, **fields: object) -> Record:
    return Record(kind, MappingProxyType(fields))


def _number(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and math.isfinite(value):
        return float(value)
    return None


def _names(found: Iterable[str]) -> list[str]:
    return sorted(set(found) & _SIGNALS)


def sample_record(
    verdict: HostVerdict, pools: Iterable[tuple[str, int | None, int | None]]
) -> Record:
    """``pools``: ``(kind, available, headroom)`` of each pool; an unknown kind is left out."""
    pressure = verdict.pressure
    figures: dict[str, object] = {
        key: _number(getattr(pressure, attribute, None))
        for key, attribute in (
            ("available_percent", "available_percent"),
            ("mem_total_bytes", "mem_total"),
            ("mem_available_bytes", "mem_available"),
            ("compressor_bytes", "compressor_bytes"),
            ("compressor_segments_used", "segments_used"),
            ("compressor_segments_limit", "segments_limit"),
            ("swap_used_bytes", "swap_used"),
            ("swap_total_bytes", "swap_total"),
            ("swapfiles", "swapfiles"),
            ("disk_free_bytes", "vm_free"),
            ("disk_total_bytes", "vm_total"),
        )
    }
    level = None if pressure is None else pressure.level
    figures["pressure"] = level if level in _LEVELS else None
    rate = next((s.value for s in verdict.signals if s.name == "swapouts"), None)
    figures["swapout_bytes_per_s"] = _number(rate)
    errors = [s.name for s in verdict.signals if s.state == "error"]
    unsupported = [s.name for s in verdict.signals if s.state == "unsupported"]
    if pressure is not None:
        errors += list(pressure.errors)
        unsupported += list(pressure.unsupported)
    return _record(
        "sample",
        **{key: value for key, value in figures.items() if value is not None},
        refusing=bool(verdict.refusing),
        signals_refusing=_names(s.name for s in verdict.signals if s.refuses),
        signals_error=_names(errors),
        signals_unsupported=_names(unsupported),
        pools=[
            {
                "kind": str(kind),
                "available_bytes": _number(available),
                "headroom_bytes": _number(headroom),
            }
            for kind, available, headroom in pools
            if kind in _POOL_KINDS
        ],
    )


def programs_record(programs: Iterable[ProgramUsage], count: int) -> Record:
    """The ``count`` largest programs."""
    largest = sorted(programs, key=lambda p: p.rss_bytes, reverse=True)[: max(0, count)]
    return _record(
        "programs",
        processes=[
            {
                "name": safe_name(p.name)[:_LONGEST_NAME],
                "count": _number(p.processes),
                "rss_bytes": _number(p.rss_bytes),
            }
            for p in largest
        ],
    )


def decision_record(event: str, fields: Mapping[str, object]) -> Record:
    """An audit event with the figures and states that name nobody and nothing."""
    if event not in _EVENTS:
        raise ValueError("not an audit event")
    kept: dict[str, object] = {}
    for key, value in fields.items():
        if key in _NUMBERS:
            if isinstance(value, bool):
                kept[key] = bool(value)
            elif (number := _number(value)) is not None:
                kept[key] = number
        elif key in _WORDS and isinstance(value, str) and value in _WORDS[key]:
            kept[key] = str(value)
        elif key == "signals" and isinstance(value, str):
            kept[key] = _names(value.split(","))
    return _record("decision", event=str(event), **kept)


def start_record(version: str) -> Record:
    """A start that no stop came before marks a crash."""
    return _record("start", version=version if _VERSION.fullmatch(version) else None)


def stop_record() -> Record:
    return _record("stop")


def _problem_of(exc: Exception) -> str:
    number = exc.errno if isinstance(exc, OSError) else None
    name = errno.errorcode.get(number, "") if number is not None else ""
    return f"{type(exc).__name__} {name}".rstrip()


def _check_file(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(errno.EPERM, "not a plain file")
    if not hostos.owned_by_user(info, _FEATURE, writable=0o077):
        raise OSError(errno.EPERM, "not private")
    return info


def _open(path: Path, flags: int) -> int:
    return hostos.open_private(path, flags | getattr(os, "O_NONBLOCK", 0), _FEATURE)


def _write_all(fd: int, data: bytes) -> None:
    rest = memoryview(data)
    while rest:
        written = os.write(fd, rest)
        if written <= 0:
            raise OSError(errno.EIO, "nothing was written")
        rest = rest[written:]


def _rotated(directory: Path, index: int) -> Path:
    return directory / f"host.{index}.jsonl"


def _indexes(directory: Path) -> list[int]:
    """Of the rotated files, oldest first."""
    found = (_ROTATED.fullmatch(path.name) for path in directory.iterdir())
    return sorted((int(match[1]) for match in found if match), reverse=True)


class TelemetryLog:
    """:meth:`note` from anywhere, :meth:`flush` from a worker thread."""

    def __init__(
        self,
        directory: Path,
        settings: AdvancedSettings,
        *,
        clock: Callable[[], float] = time.time,
        boot_id: str | None = None,
    ) -> None:
        self._directory = directory
        self._settings = settings
        self._clock = clock
        self._boot = None if boot_id is None else hashlib.sha256(boot_id.encode()).hexdigest()[:16]
        self._queue: deque[bytes] = deque()
        self._dropped = 0
        self._closed = False
        self._lock = threading.Lock()
        self._io = threading.Lock()
        self.problem: str | None = None
        """Why the last flush failed: the type and ``errno`` name, never a path."""

    def _line(self, kind: str, fields: Mapping[str, object]) -> bytes:
        when = datetime.fromtimestamp(self._clock(), UTC).isoformat(timespec="milliseconds")
        entry = {
            **fields,
            "v": _FORMAT,
            "kind": kind,
            "at": when.replace("+00:00", "Z"),
            "boot": self._boot,
            "platform": _PLATFORM,
        }
        text = json.dumps(entry, separators=(",", ":"), allow_nan=False)
        return text.encode("ascii") + b"\n"

    def _trim(self) -> None:
        while len(self._queue) > _QUEUE:
            self._queue.popleft()
            self._dropped += 1

    def note(self, record: Record) -> None:
        """Queue ``record``; no I/O. A full queue loses its oldest entry and counts it."""
        line = self._line(record.kind, record.fields)
        with self._lock:
            if self._closed or not self._settings.telemetry_log:
                return
            self._queue.append(line)
            self._trim()

    def configure(self, settings: AdvancedSettings) -> None:
        """In force at once. Switched off, it keeps the files and writes only that it was switched
        off, so that nobody takes the end of the entries for a crash."""
        with self._lock:
            recorded, self._settings = self._settings.telemetry_log, settings
            if not settings.telemetry_log:
                if recorded:
                    self._queue.clear()
                    if not self._closed:
                        self._queue.append(self._line("off", {}))
                self._dropped = 0
                self.problem = None
                return
        if not self._io.acquire(blocking=False):
            return
        try:
            self._check_directory()
            self._prune(settings.telemetry_files)
        except FileNotFoundError:
            pass
        except (OSError, PlatformUnsupportedError) as exc:
            self.problem = _problem_of(exc)
        finally:
            self._io.release()

    def flush(self) -> None:
        """Write what is queued and ``fsync`` it. A failure is kept in :attr:`problem`."""
        with self._io:
            with self._lock:
                settings = self._settings
                if not (self._queue or self._dropped):
                    return
                batch = list(self._queue)
                self._queue.clear()
                dropped = self._dropped
            lines = batch
            if dropped:
                lines = [self._line("dropped", {"count": dropped}), *batch]
            done = [0]
            try:
                self._write(lines, settings, done)
                self.problem = None
            except (OSError, PlatformUnsupportedError) as exc:
                self.problem = _problem_of(exc) if self._settings.telemetry_log else None
            with self._lock:
                written = done[0]
                if dropped and written:
                    self._dropped = max(0, self._dropped - dropped)
                    written -= 1
                if written < len(batch) and self._settings.telemetry_log:
                    self._queue.extendleft(reversed(batch[written:]))
                    self._trim()

    def close(self) -> None:
        self.flush()
        with self._lock:
            self._closed = True

    def _prepare(self) -> None:
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_directory()

    def _check_directory(self) -> None:
        info = self._directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or hostos.is_redirect(info)
            or not hostos.owned_by_user(info, _FEATURE, writable=0o077)
        ):
            raise OSError(errno.EPERM, "not a private directory")

    def _prune(self, files: int) -> None:
        for index in _indexes(self._directory):
            if index >= files:
                _rotated(self._directory, index).unlink(missing_ok=True)

    def _rotate(self, files: int) -> None:
        current = self._directory / _CURRENT
        if files <= 1:
            current.unlink(missing_ok=True)
        else:
            _rotated(self._directory, files - 1).unlink(missing_ok=True)
            for index in range(files - 2, 0, -1):
                with contextlib.suppress(FileNotFoundError):
                    _rotated(self._directory, index).replace(_rotated(self._directory, index + 1))
            current.replace(_rotated(self._directory, 1))
        hostos.sync_directory(self._directory)

    def _write(self, lines: list[bytes], settings: AdvancedSettings, done: list[int]) -> None:
        self._prepare()
        self._prune(settings.telemetry_files)
        path = self._directory / _CURRENT
        while done[0] < len(lines):
            new = not os.path.lexists(path)
            fd = _open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
            try:
                size = _check_file(fd).st_size
                start = b""
                if size:
                    os.lseek(fd, size - 1, os.SEEK_SET)
                    if os.read(fd, 1) != b"\n":
                        start = b"\n"
                total = size + len(start)
                chunk: list[bytes] = []
                for line in lines[done[0] :]:
                    if total + len(line) > settings.telemetry_file_bytes and (chunk or size):
                        break
                    chunk.append(line)
                    total += len(line)
                if chunk:
                    try:
                        _write_all(fd, start + b"".join(chunk))
                        hostos.sync_to_disk(fd)
                    except OSError:
                        with contextlib.suppress(OSError):
                            os.ftruncate(fd, size)
                        raise
            finally:
                os.close(fd)
            if not chunk:
                self._rotate(settings.telemetry_files)
                continue
            done[0] += len(chunk)
            if new:
                hostos.sync_directory(self._directory)


def _entries(path: Path) -> Iterable[dict[str, object]]:
    fd = _open(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as file:
        _check_file(file.fileno())
        whole = True
        while line := file.readline(_LONGEST_LINE):
            begins, whole = whole, line.endswith(b"\n")
            if not begins or (not whole and len(line) == _LONGEST_LINE):
                continue
            try:
                entry = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                continue
            if isinstance(entry, dict):
                yield entry


def read_records(directory: Path, limit: int | None = None) -> list[dict[str, object]]:
    """The newest ``limit`` entries, oldest first; never more than 100 000.

    Broken lines and files that are not private plain files are left out."""
    most = _MOST_RECORDS if limit is None else max(0, min(limit, _MOST_RECORDS))
    found: deque[dict[str, object]] = deque(maxlen=most)
    try:
        names = [_rotated(directory, index) for index in _indexes(directory)]
    except OSError:
        return []
    for path in (*names, directory / _CURRENT):
        with contextlib.suppress(OSError, PlatformUnsupportedError):
            found.extend(_entries(path))
    return list(found)
