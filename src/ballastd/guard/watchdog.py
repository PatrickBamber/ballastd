"""Ends every pause if the daemon can no longer do it itself.

``python -m ballastd.guard.watchdog <held file>`` reads a line from stdin for every sign of
life. At the end of the input, on a signal or after :data:`TIMEOUT_S` without a line it
resumes and restores all that the file lists, then ends. It is its own session, so that a
signal to the daemon's group does not reach it.
"""

from __future__ import annotations

import importlib
import os
import queue
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import IO, Any, Final, Protocol

from ballastd.errors import BallastError
from ballastd.guard import holds
from ballastd.guard.model import GuardHost

__all__ = ["TIMEOUT_S", "Guardian", "Watchdog", "main", "watch"]

TIMEOUT_S: Final = 60.0
_READY: Final = b"ready\n"
_START_S: Final = 10.0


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
    journal = holds.Journal(path)
    records, _ = journal.load()
    boot_id = host.table.boot_id()
    current = [each for each in records if each.boot_id == boot_id]
    born: tuple[holds.Hold, ...] = ()
    if any(each.lowered for each in current):
        with suppress(BallastError, OSError):
            born = holds.born_of(current, host.table.read())
    holds.release([*records, *born], host.control, boot_id)
    return why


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
            self._process = process
            return True
        process.kill()
        self._end(process)
        return False

    def beat(self) -> None:
        with self._lock:
            process = self._process
            if process is not None and process.stdin is not None:
                with suppress(OSError, ValueError):
                    process.stdin.write(b"\n")
                    process.stdin.flush()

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
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()


if __name__ == "__main__":
    sys.exit(main())
