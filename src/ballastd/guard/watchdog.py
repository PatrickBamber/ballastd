"""Ends every pause if the daemon can no longer do it itself.

``python -m ballastd.guard.watchdog <held file>`` reads a line from stdin for every sign of
life. At the end of the input, on a signal or after :data:`TIMEOUT_S` without a line it
resumes and restores all that the file lists, then ends. What fails is tried again for a few
seconds. The file is only read, so what is left then is still there for the next start of the
daemon. It is its own session, so that a signal to the daemon's group does not reach it.
"""

from __future__ import annotations

import importlib
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import IO, Any, Final, Protocol

from ballastd.errors import ProbeError
from ballastd.guard import holds
from ballastd.guard.model import GuardHost, ProcessKey

__all__ = ["TIMEOUT_S", "Guardian", "Watchdog", "main", "watch"]

TIMEOUT_S: Final = 60.0
_READY: Final = b"ready\n"
_START_S: Final = 10.0
_END_S: Final = 10.0
"""How long the daemon waits for the end of its watchdog before it kills it."""
_RETRY_S: Final = 8.0
"""How long the watchdog tries again to release what is left; less than :data:`_END_S`."""
_FIRST_WAIT_S: Final = 0.1
_LONGEST_WAIT_S: Final = 1.0


class Guardian(Protocol):
    """What the engine needs of a watchdog."""

    def ensure(self) -> bool:
        """Start one if none runs; whether one runs now."""
        ...

    def beat(self) -> None: ...

    def alive(self) -> bool: ...

    def close(self) -> None: ...


def watch(
    path: Path,
    host: GuardHost,
    stream: IO[bytes],
    *,
    timeout_s: float = TIMEOUT_S,
    stop: threading.Event | None = None,
) -> str:
    """Waits until the daemon is lost, releases all that ``path`` lists and says why."""
    stop = stop or threading.Event()
    lines: queue.Queue[bool] = queue.Queue()

    def read() -> None:
        with suppress(OSError, ValueError):
            while stream.readline():
                lines.put(True)
        lines.put(False)

    threading.Thread(target=read, daemon=True).start()
    why = "signal"
    silent = 0.0
    step = min(1.0, timeout_s)
    while not stop.is_set():
        try:
            if not lines.get(timeout=step):
                why = "end of input"
                break
            silent = 0.0
        except queue.Empty:
            silent += step
            if silent >= timeout_s:
                why = "no sign of life"
                break
    _release(path, host)
    return why


def _version(path: Path) -> tuple[int, int] | None:
    """Tells one saved file from the next; ``None`` if there is none.

    Raises :class:`OSError` if nobody can tell."""
    try:
        found = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return found.st_ino, found.st_mtime_ns


def _release(path: Path, host: GuardHost) -> None:
    """Releases all that ``path`` lists, and tries again what fails for :data:`_RETRY_S`.

    Each attempt proves anew which process it is; one that is gone is not tried again. Only
    the file that was there when the daemon was lost counts. One that replaced it, or came
    where none was, is of a daemon that has taken over, and what it pauses is left alone. If
    the file could not be looked at then, one saved later is taken for such a one. While
    nobody can tell which file is there, nothing is released."""
    lost = time.time_ns()
    deadline = time.monotonic() + _RETRY_S
    wait = _FIRST_WAIT_S
    version: tuple[int, int] | None = None
    with suppress(OSError):
        version = _version(path)
        if version is None:
            return
    records: tuple[holds.Hold, ...] | None = None
    own: frozenset[ProcessKey] = frozenset()
    while True:
        try:
            current = _version(path)
            if version is None:
                if current is None or current[1] > lost:
                    return
                version = current
            elif current not in (None, version):
                return
            if records is None:
                found, _ = holds.Journal(path).load()
                if _version(path) not in (None, version):
                    return
                records = found
            records, released, _ = holds.undo(records, host, host.table.boot_id(), own)
            own |= released
        except (ProbeError, OSError):
            pass
        if records is not None and not records:
            return
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(wait, left))
        wait = min(2 * wait, _LONGEST_WAIT_S)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        return 2
    platforms: Any = importlib.import_module("ballastd.guard.platforms")
    host: GuardHost | None = platforms.host_for_this_system()
    if host is None:
        return 2
    host.table.boot_id()
    stop = threading.Event()
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, lambda *_: stop.set())
    os.write(sys.stdout.fileno(), _READY)
    watch(Path(argv[0]), host, sys.stdin.buffer, stop=stop)
    return 0


def _spawn(path: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-m", "ballastd.guard.watchdog", str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class Watchdog:
    """The daemon's end of the watchdog process."""

    def __init__(
        self,
        path: Path,
        *,
        spawn: Callable[[Path], subprocess.Popen[bytes]] = _spawn,
        start_s: float = _START_S,
    ) -> None:
        self.path = path
        self._spawn = spawn
        self._start_s = start_s
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = threading.RLock()

    def alive(self) -> bool:
        process = self._process
        return process is not None and process.poll() is None

    def ensure(self) -> bool:
        with self._lock:
            return self.alive() or self._start()

    def _start(self) -> bool:
        self.close()
        try:
            process = self._spawn(self.path)
        except OSError:
            return False
        ready: list[bytes] = []
        output = process.stdout
        if output is not None:
            reader = threading.Thread(target=lambda: ready.append(output.readline()), daemon=True)
            reader.start()
            reader.join(self._start_s)
        if ready and ready[0].strip() == _READY.strip():
            if process.stdin is not None and sys.platform != "win32":
                os.set_blocking(process.stdin.fileno(), False)
            self._process = process
            return True
        process.kill()
        self._end(process)
        return False

    def beat(self) -> None:
        """Never waits for a watchdog that does not read: a full pipe takes no more."""
        with self._lock:
            process = self._process
            if process is not None and process.stdin is not None:
                with suppress(OSError, ValueError):
                    os.write(process.stdin.fileno(), b"\n")

    def close(self) -> None:
        with self._lock:
            process, self._process = self._process, None
            if process is not None:
                self._end(process)

    def _end(self, process: subprocess.Popen[bytes]) -> None:
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        try:
            process.wait(timeout=_END_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()


if __name__ == "__main__":
    sys.exit(main())
