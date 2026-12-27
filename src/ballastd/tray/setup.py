"""The first run: a computer on which this user has set up no daemon yet.

The tray then offers to do what ``ballast init --detect`` and ``ballast service install
--create-tokens`` do, through those very commands, after a confirmation.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ballastd import hostos
from ballastd.client import ApiError, DaemonUnreachable
from ballastd.clientconf import CONFIG_FILENAME
from ballastd.tray.local import (
    FOREIGN_SERVICE,
    LocalDaemon,
    find_local,
    installed_service,
    is_there,
    service_is_there,
)
from ballastd.tray.model import Local
from ballastd.tray.session import ActionFailed, Session
from ballastd.tray.view import AnswerLink

__all__ = ["Blocked", "NewComputer", "Refusal", "find_blocked", "find_here", "find_new"]

_TIMEOUT_S = 5.0
_STEP_TIMEOUT_S = 180.0
_CREATE_NO_WINDOW = 0x08000000
_NO_CONFIG = "The configuration could not be made. `ballast init --detect` says why"
_NO_MEMORY = "The memory of this computer could not be read: {}"
_NO_SERVICE = (
    "The configuration is there, but ballastd did not start. "
    "`ballast service install --create-tokens` says why"
)
_NOT_NEW = "ballastd is set up here already, so nothing was changed"
_NEW_SERVICE = (
    "A service of ballastd was added meanwhile. It was left alone, and nothing was started"
)
_BROKEN_LINK = "Its ballastd.toml is a link to a file that is not there"
_NO_FILE = "Its ballastd.toml is not a file that can be read"
_ELSEWHERE = "Its service is there, but not ballastd.toml. See: ballast service status"

_REFUSAL = re.compile(r"([a-z][a-z_]*): (.+)")


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a command failed, as far as it said so in the form of the command line."""

    code: str = ""
    message: str = ""


Run = Callable[[Sequence[str]], Refusal | None]


def _run(arguments: Sequence[str]) -> Refusal | None:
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


def _answers(watched: Session | None) -> bool:
    """Whether somebody started a daemon by hand at the address that the tray shows."""
    if watched is None:
        return False
    try:
        watched.reader.without_token().call("GET", "/health", timeout=_TIMEOUT_S)
    except (ApiError, DaemonUnreachable):
        return False
    return True


@dataclass(frozen=True, slots=True)
class NewComputer:
    """Takes the place of :class:`~ballastd.tray.local.LocalDaemon` until there is one."""

    config: Path
    run: Run = field(default=_run, compare=False)
    session: None = None

    def look(self, watched: Session | None) -> Local:
        if _answers(watched):
            return Local(running=True, startable=False)
        return Local(running=False, startable=False, new=True)

    def start(self) -> str:
        """Looks again before each step. What the second command said may be about the token
        file, so it is never shown."""
        if is_there(self.config) or service_is_there():
            raise ActionFailed(_NOT_NEW)
        config = str(self.config)
        if (refusal := self.run(("init", "--detect", "--output", config))) is not None:
            if refusal.code == "output_exists" or is_there(self.config):
                raise ActionFailed(_NOT_NEW)
            said = refusal.message
            raise ActionFailed(_NO_MEMORY.format(said) if said else _NO_CONFIG)
        if service_is_there():
            raise ActionFailed(_NEW_SERVICE)
        install = ("service", "install", "--create-tokens", "--config", config)
        if self.run(install) is not None:
            raise ActionFailed(_NO_SERVICE)
        return "ballastd is set up and starting. Open the dashboard from this menu"

    def answer(self, action: AnswerLink) -> str:
        raise ActionFailed(f"{action.label} cannot be answered before ballastd is set up")


@dataclass(frozen=True, slots=True)
class Blocked:
    """Something is here that the tray neither uses nor replaces: it only says what."""

    problem: str
    session: None = None

    def look(self, watched: Session | None) -> Local:
        if _answers(watched):
            return Local(running=True, startable=False)
        return Local(running=False, startable=False, problem=self.problem)

    def start(self) -> str:
        raise ActionFailed(self.problem)

    def answer(self, action: AnswerLink) -> str:
        raise ActionFailed(f"{action.label} cannot be answered. {self.problem}")


def _elsewhere(environ: Mapping[str, str]) -> bool:
    return bool(environ.get("BALLAST_URL") or environ.get("BALLAST_UDS"))


def find_new(directory: Path, environ: Mapping[str, str]) -> NewComputer | None:
    """``None`` if there is a configuration or a service, or the tray shows another daemon."""
    config = directory / CONFIG_FILENAME
    if _elsewhere(environ) or is_there(config) or service_is_there():
        return None
    return NewComputer(config)


def find_blocked(directory: Path, environ: Mapping[str, str]) -> Blocked | None:
    """Why there is neither a usable daemon nor a new computer; ``None`` if that is not so."""
    config = directory / CONFIG_FILENAME
    if _elsewhere(environ):
        return None
    if is_there(config):
        if os.path.isfile(config):  # noqa: PTH113
            return None
        broken = os.path.islink(config) and not os.path.exists(config)  # noqa: PTH110, PTH114
        return Blocked(_BROKEN_LINK if broken else _NO_FILE)
    if service_is_there():
        return Blocked(FOREIGN_SERVICE if installed_service() is None else _ELSEWHERE)
    return None


def find_here(
    directory: Path, environ: Mapping[str, str]
) -> LocalDaemon | NewComputer | Blocked | None:
    """How ballastd is on this computer; ``None`` only if the tray shows another daemon."""
    return find_local() or find_new(directory, environ) or find_blocked(directory, environ)
