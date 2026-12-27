"""What every platform has to offer, and what several of them share."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from ballastd_coord.config import Config

__all__ = ["AS_IT_IS", "Backend", "Limiter", "Memory", "linux_memory", "output", "very_nice"]

AS_IT_IS: Final = "-"
_TIMEOUT_S: Final = 10.0


@dataclass(frozen=True, slots=True)
class Memory:
    """What is available, in bytes, if it is known. A ``problem`` holds back every job that asks
    for memory, also when ballastd has room. A ``notice`` says what could not be checked."""

    available: int | None = None
    problem: str | None = None
    notice: str | None = None


class Limiter(Protocol):
    def watch(self, process: subprocess.Popen[bytes]) -> int:
        """Holds the process group of ``process`` to its limit until that ends: its exit code."""


class Backend(Protocol):
    """How a platform keeps heavy jobs out of the way. A new one is one class and one line in
    :func:`ballastd_coord.platforms.detect` and in ``_BACKENDS``."""

    name: str
    limits: str
    """How ``--cpus`` is kept, in words. Empty if it is not possible here."""

    def gives(self, kind: str, config: Config) -> str:
        """What a job of this class gets, in words, for ``bcoord status``."""

    def prefix(self, weight: int, cpus: float | None) -> list[str]:
        """What goes before the command. Raises ``OSError`` if the limit cannot be set."""

    def adopt(self, weight: int, cpus: float | None) -> bool:
        """The same from inside, for a job that ``ballast reserve`` started. ``False`` if the
        limit could not be set."""

    def treatment(self, kind: str, config: Config) -> str:
        """The word that tells :meth:`become` in the new process what to do."""

    def become(self, treatment: str, command: Sequence[str]) -> list[str]:
        """Takes the priority in the new process. Returns the command to turn into."""

    def limiter(self, cpus: float) -> Limiter | None:
        """Keeps the limit from outside, or ``None`` if the system does it by itself."""

    def memory(self) -> Memory: ...


def output(argv: Sequence[str], timeout_s: float = _TIMEOUT_S) -> str | None:
    """What a program of the system prints in the plain ``C`` locale, or ``None`` if it fails or
    takes longer than ``timeout_s``."""
    try:
        done = subprocess.run(  # noqa: S603
            argv,
            env={**os.environ, "LC_ALL": "C"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return None if done.returncode else done.stdout


def very_nice() -> None:
    """``nice 19``. Lower than that is not possible, and higher needs root."""
    if sys.platform != "win32":
        with suppress(OSError):
            os.setpriority(os.PRIO_PROCESS, 0, 19)


def linux_memory() -> Memory:
    try:
        text = Path("/proc/meminfo").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return Memory()
    found = re.search(r"^MemAvailable:\s+(\d+) kB$", text, re.MULTILINE)
    return Memory() if found is None else Memory(int(found[1]) * 1024)
