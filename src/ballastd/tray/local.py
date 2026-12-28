"""The daemon of the computer that the tray runs on, which need not be the one it shows.

``BALLAST_URL`` can point the tray at another machine. Whether this one's own daemon runs,
and who asks to be linked with it, can still only be settled here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from ballastd import service
from ballastd.client import ApiError, BallastClient, DaemonUnreachable, quote_segment
from ballastd.clientconf import (
    CONFIG_FILENAME,
    ENV_FILENAME,
    resolve_connection,
    resolve_installed,
    user_config_dir,
    without_other_daemon,
)
from ballastd.errors import BallastError
from ballastd.tray.command import Refusal, Run, run_ballast
from ballastd.tray.model import LinkRequest, Local
from ballastd.tray.session import ActionFailed, Session, session_for
from ballastd.tray.tokens import TokenFile, installed_command, token_file, uses_other_file
from ballastd.tray.view import AnswerLink

__all__ = [
    "FOREIGN_SERVICE",
    "LocalDaemon",
    "find_local",
    "installed_service",
    "is_there",
    "service_is_there",
]

_TIMEOUT_S = 5.0
FOREIGN_SERVICE = "Its service was not made by ballast, so the tray leaves it alone"
_DENIED = 401
_START_FAILED = "ballastd could not be started here. {} may say why"
_LOGS = {
    "taskscheduler": "The file ballastd.log in its log folder",
    "launchd": "The file ballastd.err.log in its log folder",
    "systemd": "The system log",
}
_BAD_ENV_FILE = "The token file ballastd.env cannot be used, so ballastd was not changed"
_UNKNOWN_CALLER = (
    "ballastd wants a token that this tray does not have. If another program started it, quit "
    "that one, then choose Start here"
)
_ONLY_READS = "The token of this tray can only read, so it cannot change anything here"
_EDITED = "The command of its service was changed or cannot be read, so the tray changes nothing"
_NEW_SERVICE = "A service of ballastd was added meanwhile. Nothing was changed"
_ANSWERS = "ballastd is running by now, so nothing was changed"
_CHANGED = "Nothing was changed: ballastd or its token file is not as it was"
_OTHER_PROGRAM = (
    "ballastd was started by another program. Quit that one first, then choose Start here"
)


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


def _somebody(client: BallastClient) -> bool:
    """Whether anything answers there, whatever it says."""
    try:
        client.call("GET", "/health", timeout=_TIMEOUT_S)
    except DaemonUnreachable:
        return False
    except ApiError:
        return True
    return True


@dataclass(frozen=True, slots=True)
class LocalDaemon:
    session: Session
    installed: tuple[service.Platform, service.ServicePaths] | None = field(compare=False)
    problem: str | None = None
    directory: Path | None = None
    """Of the configuration and token file. ``None``: the tray makes nothing here."""
    run: Run = field(default=run_ballast, compare=False)
    runner: service.Runner = field(default=service.run_command, compare=False)

    def look(self, watched: Session | None) -> Local:
        """``watched``: the session whose figures the tray shows, perhaps of the same daemon."""
        try:
            self.session.reader.without_token().call("GET", "/health", timeout=_TIMEOUT_S)
        except DaemonUnreachable:
            free = self.installed is None and self.problem is None
            return Local(
                running=False,
                startable=self.installed is not None,
                problem=self.problem,
                installable=free and self.directory is not None,
                token_problem=self._file().problem,
            )
        except ApiError:
            return Local(running=False, startable=False)
        same = watched is not None and _place(watched) == _place(self.session)
        token_problem, protectable = self._tokens()
        return Local(
            running=True,
            startable=False,
            requests=self._requests(),
            dashboard=None if same else self.session.dashboard,
            token_problem=token_problem,
            protectable=protectable,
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

    def _has_control(self) -> bool:
        return self.session.connections[1].token is not None

    def _file(self) -> TokenFile:
        """``CONTROL`` also if nothing has to be looked at."""
        if self.directory is None or self._has_control():
            return TokenFile.CONTROL
        return token_file(self.directory / ENV_FILENAME)

    def _unused(self) -> bool:
        """Whether the token file is good, but the command of our service names none.

        The daemon then runs without tokens. That is left behind by an installation that
        failed half way, or a file that was added by hand.
        """
        if self.installed is None or self.directory is None:
            return False
        platform, paths = self.installed
        try:
            named = service.installed_env_file(platform, paths.unit)
        except service.ServiceError:
            return False
        return named is None and token_file(self.directory / ENV_FILENAME) is TokenFile.CONTROL

    def _open(self) -> bool | None:
        """Whether the daemon answers without a token; ``None`` if that cannot be told."""
        try:
            self.session.reader.without_token().call("GET", "/about", timeout=_TIMEOUT_S)
        except ApiError as exc:
            return False if exc.status == _DENIED else None
        except DaemonUnreachable:
            return None
        return True

    def _tokens(self) -> tuple[str | None, bool]:
        """What to say about the tokens of a running daemon, and whether to offer them."""
        if self.directory is None:
            return None, False
        if self._has_control():
            return None, self._unused() and self._open() is True
        found = self._file()
        if found.problem is not None:
            return found.problem, False
        opened = self._open()
        reads = self.session.connections[0].token is not None
        if opened is False:
            return (_ONLY_READS if reads else _UNKNOWN_CALLER), False
        if opened is None:
            return None, False
        return None, found is TokenFile.ABSENT and self._may_protect()

    def _may_protect(self) -> bool:
        if self.installed is None or self.directory is None:
            return False
        platform, paths = self.installed
        try:
            return not uses_other_file(platform, paths.unit, self.directory / ENV_FILENAME)
        except service.ServiceError:
            return False

    def _failed(self, refusal: Refusal | None = None) -> str:
        if refusal is not None and self.directory is not None:
            if (problem := token_file(self.directory / ENV_FILENAME).problem) is not None:
                return problem
            if refusal.code == "env_file_invalid":
                return _BAD_ENV_FILE
        platform = None if self.installed is None else self.installed[0]
        return _START_FAILED.format(_LOGS.get(platform or "", "Its log"))

    def start(self) -> str:
        """Without a control token and a token file the service is installed again, as its
        command may not name any file."""
        if self.installed is None:
            raise ActionFailed(self._failed())
        platform, paths = self.installed
        if self._unused():
            self._nobody_there(platform, paths)
            self._reinstall(platform, paths)
            return "ballastd is starting on this computer"
        found = self._file()
        if found is not TokenFile.CONTROL and self.directory is not None:
            try:
                other = uses_other_file(platform, paths.unit, self.directory / ENV_FILENAME)
            except service.ServiceError:
                raise ActionFailed(_EDITED) from None
            if not other and found is TokenFile.ABSENT:
                self._nobody_there(platform, paths)
                self._reinstall(platform, paths)
                return "ballastd is starting on this computer"
            if not other and found.unusable:
                raise ActionFailed(found.value)
        try:
            service.start(platform, "user", paths.unit)
        except (service.ServiceError, BallastError, OSError):
            raise ActionFailed(self._failed()) from None
        said = "ballastd is starting on this computer"
        return said if found.problem is None else f"{said}. {found.problem}"

    def _nobody_there(self, platform: service.Platform, paths: service.ServicePaths) -> None:
        """Installing restarts what runs, so a menu that is old must not lead to it."""
        try:
            kept = installed_command(platform, paths)
            there = resolve_installed(kept.config, host=kept.host, port=kept.port)
        except (service.ServiceError, BallastError, ValueError, LookupError):
            raise ActionFailed(_EDITED) from None
        clients = (self.session.reader.without_token(), BallastClient(there.url))
        if any(map(_somebody, clients)):
            raise ActionFailed(_ANSWERS)

    def _reinstall(self, platform: service.Platform, paths: service.ServicePaths) -> None:
        try:
            kept = installed_command(platform, paths)
        except (service.ServiceError, BallastError, ValueError, LookupError):
            raise ActionFailed(_EDITED) from None
        arguments = ["service", "install", "--create-tokens", "--config", str(kept.config)]
        if kept.host is not None:
            arguments += ["--host", kept.host]
        if kept.port is not None:
            arguments += ["--port", str(kept.port)]
        if (refusal := self.run(tuple(arguments))) is not None:
            raise ActionFailed(self._failed(refusal))

    def install(self) -> str:
        """For a configuration without a service. Looks again, as the menu may be old."""
        if self.directory is None or self.installed is not None:
            raise ActionFailed(_CHANGED)
        if service_is_there():
            raise ActionFailed(_NEW_SERVICE)
        if _somebody(self.session.reader.without_token()):
            raise ActionFailed(_ANSWERS)
        if (found := self._file()).unusable:
            raise ActionFailed(found.value)
        config = str(self.directory / CONFIG_FILENAME)
        install = ("service", "install", "--create-tokens", "--config", config)
        if (refusal := self.run(install)) is not None:
            raise ActionFailed(self._failed(refusal))
        return "ballastd is starting on this computer"

    def protect(self) -> str:
        """Only the daemon of our own service: installing would not replace any other."""
        if (
            self.installed is None
            or not (self._file() is TokenFile.ABSENT or self._unused())
            or self._open() is not True
            or not self._may_protect()
        ):
            raise ActionFailed(_CHANGED)
        platform, paths = self.installed
        try:
            report = service.status(platform, "user", paths.unit, runner=self.runner)
        except (service.ServiceError, BallastError, OSError):
            raise ActionFailed(_OTHER_PROGRAM) from None
        if report.state.get("running") is not True:
            raise ActionFailed(_OTHER_PROGRAM)
        self._reinstall(platform, paths)
        return "ballastd is restarting with a token"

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
    """``None`` if this user has set up no daemon here. ``ValueError`` if it cannot be used.

    With ``BALLAST_URL`` or ``BALLAST_UDS`` set the tray shows another daemon, and then
    makes no service and no tokens here.
    """
    directory = user_config_dir()
    if not os.path.isfile(directory / CONFIG_FILENAME):  # noqa: PTH113
        return None
    environ = without_other_daemon(os.environ, lambda _: None)
    reads, changes = (
        resolve_connection(role, environ=environ, config_dir=directory)
        for role in ("read", "mutate")
    )
    installed = installed_service()
    foreign = installed is None and service_is_there()
    session = session_for(reads, changes, timeout=30.0)
    elsewhere = bool(os.environ.get("BALLAST_URL") or os.environ.get("BALLAST_UDS"))
    problem = FOREIGN_SERVICE if foreign else None
    return LocalDaemon(session, installed, problem, None if elsewhere else directory)


def is_there(path: Path) -> bool:
    """Also a broken link, and whatever cannot be looked at."""
    try:
        return os.path.lexists(path)
    except OSError:
        return True


def service_is_there() -> bool:
    """A service of this user, whoever made it and wherever its configuration is."""
    try:
        return is_there(service.service_paths(service.resolve_platform("auto"), "user").unit)
    except service.ServiceError:
        return False


def installed_service() -> tuple[service.Platform, service.ServicePaths] | None:
    try:
        platform = service.resolve_platform("auto")
        paths = service.service_paths(platform, "user")
    except service.ServiceError:
        return None
    return (platform, paths) if service.is_generated(platform, paths.unit) else None
