"""The first run: a computer on which this user has set up no daemon yet.

The tray then offers to do what ``ballast init --detect`` and ``ballast service install
--create-tokens`` do, through those very commands, after a confirmation.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ballastd.client import ApiError, DaemonUnreachable
from ballastd.clientconf import CONFIG_FILENAME, ENV_FILENAME
from ballastd.tray.command import Refusal, Run
from ballastd.tray.command import run_ballast as _run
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
from ballastd.tray.tokens import token_file
from ballastd.tray.view import AnswerLink

__all__ = ["Blocked", "NewComputer", "Refusal", "find_blocked", "find_here", "find_new"]

_TIMEOUT_S = 5.0
_NO_CONFIG = "The configuration could not be made, and nothing else was changed"
_NO_MEMORY = "The memory of this computer could not be read: {}"
_NO_SERVICE = "The configuration is there, but ballastd did not start. {}"
_BAD_ENV_FILE = "The token file ballastd.env cannot be used"
_SEE_LOG = "Its log may say why"
_NOT_NEW = "ballastd is set up here already, so nothing was changed"
_NEW_SERVICE = (
    "A service of ballastd was added meanwhile. It was left alone, and nothing was started"
)
_BROKEN_LINK = "Its ballastd.toml is a link to a file that is not there"
_NO_FILE = "Its ballastd.toml is not a file that can be read"
_ELSEWHERE = "Its service is there, but not ballastd.toml, so the tray leaves it alone"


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
        if (refusal := self.run(install)) is not None:
            why = token_file(self.config.parent / ENV_FILENAME).problem
            if why is None:
                why = _BAD_ENV_FILE if refusal.code == "env_file_invalid" else _SEE_LOG
            raise ActionFailed(_NO_SERVICE.format(why))
        return "ballastd is set up and starting. Open the dashboard from this menu"

    def install(self) -> str:
        raise ActionFailed(_NOT_NEW)

    def protect(self) -> str:
        raise ActionFailed(_NOT_NEW)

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

    def install(self) -> str:
        raise ActionFailed(self.problem)

    def protect(self) -> str:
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
