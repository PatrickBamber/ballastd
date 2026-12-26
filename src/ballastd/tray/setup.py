"""The first run: a computer on which this user has set up no daemon yet.

The tray then offers to do what ``ballast init --detect`` and ``ballast service install
--create-tokens`` do, through those very commands, after a confirmation.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ballastd import hostos, service
from ballastd.client import ApiError, DaemonUnreachable
from ballastd.clientconf import CONFIG_FILENAME
from ballastd.tray.model import Local
from ballastd.tray.session import ActionFailed, Session
from ballastd.tray.view import AnswerLink

__all__ = ["NewComputer", "find_new"]

_TIMEOUT_S = 5.0
_STEP_TIMEOUT_S = 180.0
_CREATE_NO_WINDOW = 0x08000000
_NO_CONFIG = "The memory of this computer could not be read. `ballast init --detect` says why"
_NO_SERVICE = (
    "The configuration is there, but ballastd did not start. "
    "`ballast service install --create-tokens` says why"
)

_NOT_NEW = "ballastd is set up here already, so nothing was changed"

Run = Callable[[Sequence[str]], bool]


def _run(arguments: Sequence[str]) -> bool:
    """Run ``ballast`` of this installation. Its output is dropped, never shown."""
    try:
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-P", "-m", "ballastd", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=_STEP_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW if hostos.is_windows() else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _is_there(path: Path) -> bool:
    """Also a broken link, and whatever cannot be looked at."""
    try:
        return os.path.lexists(path)
    except OSError:
        return True


def _service_is_there() -> bool:
    """A service of this user may have a configuration somewhere else."""
    try:
        return _is_there(service.service_paths(service.resolve_platform("auto"), "user").unit)
    except service.ServiceError:
        return False


@dataclass(frozen=True, slots=True)
class NewComputer:
    """Takes the place of :class:`~ballastd.tray.local.LocalDaemon` until there is one."""

    config: Path
    run: Run = field(default=_run, compare=False)
    session: None = None

    def look(self, watched: Session | None) -> Local:
        """Not new if somebody started a daemon at the default address by hand."""
        if watched is not None:
            try:
                watched.reader.without_token().call("GET", "/health", timeout=_TIMEOUT_S)
            except (ApiError, DaemonUnreachable):
                pass
            else:
                return Local(running=True, startable=False)
        return Local(running=False, startable=False, new=True)

    def start(self) -> str:
        if _is_there(self.config) or _service_is_there():
            raise ActionFailed(_NOT_NEW)
        config = str(self.config)
        if not self.run(("init", "--detect", "--output", config)):
            raise ActionFailed(_NO_CONFIG)
        if not self.run(("service", "install", "--create-tokens", "--config", config)):
            raise ActionFailed(_NO_SERVICE)
        return "ballastd is set up and starting. Open the dashboard from this menu"

    def answer(self, action: AnswerLink) -> str:
        raise ActionFailed(f"{action.label} cannot be answered before ballastd is set up")


def find_new(directory: Path, environ: Mapping[str, str]) -> NewComputer | None:
    """``None`` if there is a configuration or a service, or the tray shows another daemon."""
    if environ.get("BALLAST_URL") or environ.get("BALLAST_UDS"):
        return None
    config = directory / CONFIG_FILENAME
    return None if _is_there(config) or _service_is_there() else NewComputer(config)
