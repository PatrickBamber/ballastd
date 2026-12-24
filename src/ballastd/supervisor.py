"""Keep ``ballast serve`` running on a host whose service manager does not (Windows).

``ballast service install`` registers a task that starts this loop with ``pythonw.exe``, so
there is no console whose window could be closed or that could pass on a Ctrl+C. The daemon
gets a console without a window, which it needs to ask workloads to stop. Both are in one
Job Object: whatever ends the loop ends the daemon, and the task then starts them again.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread
from typing import IO, Protocol

from ballastd import hostos

__all__ = ["LOG_NAME", "is_running", "serve_command", "supervise"]

LOG_NAME = "ballastd.log"
LOCK_NAME = "supervisor.lock"
FIRST_DELAY_S = 2.0
LONGEST_DELAY_S = 60.0
STEADY_S = 60.0
"""A daemon that ran this long did start, so the next end is the first one again."""
MAX_LOG = 5 * 1024 * 1024
_FEATURE = "supervising the daemon"
_CREATE_NO_WINDOW = 0x08000000
_LAST_WORDS_S = 2.0
"""A workload that outlives the daemon may keep its output open."""
_FOR_CLIENTS = ("BALLAST_URL", "BALLAST_UDS", "BALLAST_TOKEN", "BALLASTD_TOKEN")
"""They can name another daemon, whose token is no business of this one's workloads."""


@contextmanager
def _only_one(directory: Path) -> Iterator[bool]:
    """``False`` if another supervisor has this directory. The lock ends with its process."""
    fd = hostos.open_private(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, _FEATURE)
    try:
        try:
            hostos.flock_exclusive(fd, _FEATURE)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def is_running(directory: Path) -> bool:
    if not (directory / LOCK_NAME).exists():
        return False
    with _only_one(directory) as free:
        return not free


def serve_command(config: Path, env_file: Path | None) -> tuple[str, ...]:
    """``ballast serve`` of this installation, with the interpreter that can have a console."""
    python = Path(sys.executable)
    if hostos.is_windows():
        python = python.with_name("python.exe")
    tokens = () if env_file is None else ("--env-file", str(env_file))
    return (str(python), "-P", "-m", "ballastd", "serve", "--config", str(config), *tokens)


class Log(Protocol):
    def write(self, data: bytes, /) -> object: ...


class _RotatingLog:
    """One older file is kept. Closed after every write, as Windows renames no open file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, data: bytes) -> None:
        if self.path.exists() and self.path.stat().st_size > MAX_LOG:
            self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        with self.path.open("ab") as file:
            file.write(data)


def _run(command: Sequence[str], log: Log, environ: Mapping[str, str]) -> int:
    daemon = subprocess.Popen(  # noqa: S603
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=dict(environ),
        creationflags=_CREATE_NO_WINDOW if hostos.is_windows() else 0,
    )

    def copy(output: IO[bytes]) -> None:
        with output:
            while data := os.read(output.fileno(), 65536):
                with suppress(OSError):
                    log.write(data)

    copying = Thread(target=copy, args=(daemon.stdout,), daemon=True)
    copying.start()
    code = daemon.wait()
    copying.join(_LAST_WORDS_S)
    return code


def _share_fate() -> None:
    """Join a job whose only handle this process holds, as all it starts then does, too."""
    from ballastd.win32 import Kernel32  # noqa: PLC0415

    api = Kernel32()
    api.assign(api.create_job(), api.current_process())


def supervise(
    command: Sequence[str],
    directory: Path,
    *,
    run: Callable[[Sequence[str], Log, Mapping[str, str]], int] = _run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run ``command`` for ever, sooner again after a long run than after a failed start.

    Returns at once if another supervisor does that already.
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _only_one(directory) as first:
        if not first:
            return
        if hostos.is_windows():
            _share_fate()
        environ = {k: v for k, v in os.environ.items() if k.upper() not in _FOR_CLIENTS}
        delay = FIRST_DELAY_S
        log = _RotatingLog(directory / LOG_NAME)
        while True:
            started = clock()
            try:
                ended = f"ended with {run(command, log, environ)}"
            except OSError as exc:
                ended = f"did not start ({exc.strerror})"
            if clock() - started >= STEADY_S:
                delay = FIRST_DELAY_S
            now = datetime.now(UTC).isoformat(timespec="seconds")
            with suppress(OSError):
                log.write(f"{now} supervisor: ballastd {ended}, again in {delay:.0f} s\n".encode())
            sleep(delay)
            delay = min(delay * 2, LONGEST_DELAY_S)
