"""The ``ballast`` commands that the tray runs for a user who has no terminal."""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ballastd import hostos

__all__ = ["Refusal", "Run", "run_ballast"]

_STEP_TIMEOUT_S = 180.0
_CREATE_NO_WINDOW = 0x08000000
_REFUSAL = re.compile(r"([a-z][a-z_]*): (.+)")


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a command failed, as far as it said so in the form of the command line."""

    code: str = ""
    message: str = ""


Run = Callable[[Sequence[str]], Refusal | None]


def run_ballast(arguments: Sequence[str]) -> Refusal | None:
    """Run ``ballast`` of this installation. ``None`` if it did what it was asked."""
    try:
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-P", "-m", "ballastd", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_STEP_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW if hostos.is_windows() else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return Refusal()
    if done.returncode == 0:
        return None
    found = _REFUSAL.fullmatch((done.stderr.strip().splitlines() or [""])[-1])
    return Refusal() if found is None else Refusal(found[1], found[2])
