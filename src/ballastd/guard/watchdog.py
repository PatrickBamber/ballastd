"""Ends every pause if the daemon can no longer do it itself.

``python -m ballastd.guard.watchdog <held file> <owner> [<earlier>]`` reads a line from
stdin for every sign of life. At the end of the input, on a signal or after :data:`TIMEOUT_S`
without a line it resumes and restores all that the file lists, then ends. What fails is tried
again for a few seconds. The file is only read, so what is left then is still there for the next
start of the daemon. ``owner`` names the run of the daemon that it guards (see
:mod:`~ballastd.guard.holds`). ``earlier`` names the run whose journal the daemon has read and
not taken over yet; what that one left is released too, until a line says ``own``. The watchdog
never looks up by itself whose journal it is, as that may be a later daemon by then. What any
other run has paused is never released. It is its own session, so that a signal to the
daemon's group does not reach it.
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
from contextlib import AbstractContextManager, suppress
from pathlib import Path
from typing import IO, Any, Final, Protocol

from ballastd.errors import ProbeError
from ballastd.guard import holds
from ballastd.guard.model import GuardHost, ProcessKey

__all__ = ["TIMEOUT_S", "Guardian", "Watchdog", "main", "watch"]

TIMEOUT_S: Final = 60.0
_READY: Final = b"ready\n"
_ALIVE: Final = b"\n"
_OWN: Final = b"own\n"
"""Also a sign of life: there is no earlier run (any more) whose pauses may be released."""
_START_S: Final = 10.0
_END_S: Final = 10.0
"""How long the daemon waits for the end of its watchdog before it kills it."""
_RETRY_S: Final = 8.0
"""How long the watchdog tries again to release what is left; less than :data:`_END_S`."""
_FIRST_WAIT_S: Final = 0.1
_LONGEST_WAIT_S: Final = 1.0
_LOCK_WAIT_S: Final = 0.5
"""How long the watchdog waits for a daemon that saves, before it tries again later."""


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
    owner: str,
    *,
    earlier: str | None = None,
    timeout_s: float = TIMEOUT_S,
    stop: threading.Event | None = None,
) -> str:
    """Waits until the daemon is lost, releases all that ``path`` lists for ``owner``, or
    still for ``earlier``, and says why."""
    stop = stop or threading.Event()
    own = threading.Event()
    lines: queue.Queue[bool] = queue.Queue()

    def read() -> None:
        with suppress(OSError, ValueError):
            while line := stream.readline():
                if line == _OWN:
                    own.set()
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
    _release(path, host, owner, None if own.is_set() else earlier)
    return why


def _release(path: Path, host: GuardHost, owner: str, earlier: str | None) -> None:
    """Releases all that ``path`` lists, and tries again what fails for :data:`_RETRY_S`.

    Each attempt proves anew which process it is; one that is gone is not tried again. Before
    each single release it is proven, under the lock that every save takes, that the journal
    is still of ``owner``, or of ``earlier``, the run before. So a daemon that takes over has
    paused nothing yet when that release is made, and once it is the owner, all is left to it.
    A journal that ``owner`` saves again meanwhile stays its own; if it then lists something
    else, that counts."""
    journal = holds.Journal(path)
    deadline = time.monotonic() + _RETRY_S
    wait = _FIRST_WAIT_S

    def owned() -> AbstractContextManager[None]:
        wait_s = max(0.0, min(_LOCK_WAIT_S, deadline - time.monotonic()))
        return journal.owned(owner, wait_s, earlier)

    listed: tuple[holds.Hold, ...] | None = None
    records: tuple[holds.Hold, ...] = ()
    own: frozenset[ProcessKey] = frozenset()
    while True:
        try:
            found = journal.read()
            if found is not None and found != listed:
                listed = records = found
            if not records:
                return
            records, released, _ = holds.undo(records, host, host.table.boot_id(), own, owned=owned)
            own |= released
            if not records:
                return
        except (holds.TakenOver, ValueError):
            return
        except (ProbeError, OSError):
            pass
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(wait, left))
        wait = min(2 * wait, _LONGEST_WAIT_S)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3):
        return 2
    platforms: Any = importlib.import_module("ballastd.guard.platforms")
    host: GuardHost | None = platforms.host_for_this_system()
    if host is None:
        return 2
    host.table.boot_id()
    earlier = argv[2] if len(argv) == 3 else None
    stop = threading.Event()
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, lambda *_: stop.set())
    os.write(sys.stdout.fileno(), _READY)
    watch(Path(argv[0]), host, sys.stdin.buffer, argv[1], earlier=earlier, stop=stop)
    return 0


def _spawn(path: Path, owner: str, earlier: str | None) -> subprocess.Popen[bytes]:
    names = [owner] if earlier is None else [owner, earlier]
    return subprocess.Popen(
        [sys.executable, "-m", "ballastd.guard.watchdog", str(path), *names],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class Watchdog:
    """The daemon's end of the watchdog process, which guards what ``owner`` holds.

    ``earlier`` says for which run before it may still release, if any. It is asked at each
    start and each sign of life, and once it is none, that is final for the running process."""

    def __init__(
        self,
        path: Path,
        owner: str,
        *,
        earlier: Callable[[], str | None] = lambda: None,
        spawn: Callable[[Path, str, str | None], subprocess.Popen[bytes]] = _spawn,
        start_s: float = _START_S,
    ) -> None:
        self.path = path
        self.owner = owner
        self._earlier = earlier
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
            process = self._spawn(self.path, self.owner, self._earlier())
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
                    os.write(process.stdin.fileno(), _ALIVE if self._earlier() else _OWN)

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
