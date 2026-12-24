"""The daemon of the computer that the tray runs on, which need not be the one it shows.

``BALLAST_URL`` can point the tray at another machine. Whether this one's own daemon runs,
and who asks to be linked with it, can still only be settled here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, ValidationError

from ballastd import service
from ballastd.client import ApiError, DaemonUnreachable, quote_segment
from ballastd.clientconf import (
    CONFIG_FILENAME,
    resolve_connection,
    user_config_dir,
    without_other_daemon,
)
from ballastd.errors import BallastError
from ballastd.tray.model import LinkRequest, Local
from ballastd.tray.session import ActionFailed, Session, session_for
from ballastd.tray.view import AnswerLink

__all__ = ["LocalDaemon", "find_local"]

_TIMEOUT_S = 5.0
_START_FAILED = "ballastd could not be started here. `ballast service status` says more"


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class _Dashboard(_Reply):
    fingerprint: str
    name: str
    access: str | None


class _Links(_Reply):
    enabled: bool
    may_share: bool = True
    dashboards: list[_Dashboard] = []


def _place(session: Session) -> tuple[str, str | None]:
    return session.connections[0].url, session.connections[0].uds


@dataclass(frozen=True, slots=True)
class LocalDaemon:
    session: Session
    installed: tuple[service.Platform, service.ServicePaths] | None = field(compare=False)

    def look(self, watched: Session | None) -> Local:
        """``watched``: the session whose figures the tray shows, perhaps of the same daemon."""
        try:
            self.session.reader.without_token().call("GET", "/health", timeout=_TIMEOUT_S)
        except DaemonUnreachable:
            return Local(running=False, startable=self.installed is not None)
        except ApiError:
            return Local(running=False, startable=False)
        same = watched is not None and _place(watched) == _place(self.session)
        return Local(
            running=True,
            startable=False,
            requests=self._requests(),
            dashboard=None if same else self.session.dashboard,
        )

    def _requests(self) -> tuple[LinkRequest, ...]:
        """None if the daemon is older, links nothing or gives the tray no control."""
        try:
            reply = self.session.actor.call("GET", "/links", timeout=_TIMEOUT_S)
            found = _Links.model_validate(reply)
        except (ApiError, DaemonUnreachable, ValidationError):
            return ()
        return tuple(
            LinkRequest(d.fingerprint, d.name, allowable=found.may_share)
            for d in found.dashboards
            if d.access is None
        )

    def start(self) -> str:
        if self.installed is None:
            raise ActionFailed(_START_FAILED)
        platform, paths = self.installed
        try:
            service.start(platform, "user", paths.unit)
        except (service.ServiceError, BallastError, OSError):
            raise ActionFailed(_START_FAILED) from None
        return "ballastd is starting on this computer"

    def answer(self, action: AnswerLink) -> str:
        path = f"/links/dashboards/{quote_segment(action.fingerprint)}"
        try:
            if action.access is None:
                self.session.actor.call("POST", f"{path}/refuse")
                return f"{action.label} was refused"
            self.session.actor.call("POST", f"{path}/approve", {"access": action.access})
        except (ApiError, DaemonUnreachable):
            raise ActionFailed("Nothing was changed: the request may have expired") from None
        may = "fully control" if action.access == "control" else "view"
        return f"{action.label} may now {may} this computer"


def find_local() -> LocalDaemon | None:
    """``None`` if this user has set up no daemon here. ``ValueError`` if it cannot be used."""
    directory = user_config_dir()
    if not (directory / CONFIG_FILENAME).is_file():
        return None
    environ = without_other_daemon(os.environ, lambda _: None)
    reads, changes = (
        resolve_connection(role, environ=environ, config_dir=directory)
        for role in ("read", "mutate")
    )
    return LocalDaemon(session_for(reads, changes, timeout=30.0), _installed())


def _installed() -> tuple[service.Platform, service.ServicePaths] | None:
    try:
        platform = service.resolve_platform("auto")
        paths = service.service_paths(platform, "user")
    except service.ServiceError:
        return None
    return (platform, paths) if service.is_generated(platform, paths.unit) else None
