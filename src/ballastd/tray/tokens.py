"""What is in the way of a control token, and how an installed service starts its daemon.

Everything here only reads, as the tray looks at it with every poll.
"""

from __future__ import annotations

import os
import stat
from enum import Enum
from pathlib import Path

from ballastd import hostos, service, windows_task
from ballastd.clientconf import CLIENT_TOKEN_ENV, role_token_vars
from ballastd.envfile import read_env_file
from ballastd.errors import BallastError

__all__ = ["TokenFile", "installed_command", "token_file", "uses_other_file"]


class TokenFile(Enum):
    """The value is the line for the menu, empty if there is nothing to say."""

    ABSENT = ""
    CONTROL = " "
    SHARED = (
        "Only you may be able to open ballastd.env. Another user can, so it is not used "
        "and is left alone"
    )
    BROKEN = "ballastd.env cannot be read as a token file. It is not used and is left alone"
    NO_CONTROL = (
        "ballastd.env holds no control token and is left alone. Move that file away, then "
        "choose Start here and a new one is made"
    )

    @property
    def unusable(self) -> bool:
        return self in (TokenFile.SHARED, TokenFile.BROKEN)

    @property
    def problem(self) -> str | None:
        return self.value.strip() or None


def _open_to_others(path: Path) -> bool:
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return False
        if hostos.is_windows():
            return hostos.windows_access_problem(path, "--env-file") is not None
        return bool(stat.S_IMODE(info.st_mode) & 0o077)
    except (OSError, BallastError):
        return False


def token_file(path: Path) -> TokenFile:
    """Read ``path`` as every client does."""
    if not os.path.lexists(path):
        return TokenFile.ABSENT
    control = (*CLIENT_TOKEN_ENV, *role_token_vars("mutate"))
    try:
        found = read_env_file(path, {*control, *role_token_vars("read")}, ignore_unknown=True)
    except BallastError:
        return TokenFile.SHARED if _open_to_others(path) else TokenFile.BROKEN
    return TokenFile.CONTROL if any(name in found for name in control) else TokenFile.NO_CONTROL


def uses_other_file(platform: service.Platform, unit: Path, default: Path) -> bool:
    """:class:`~ballastd.service.ServiceError` if the unit does not tell which file it uses."""
    named = service.installed_env_file(platform, unit)
    return named is not None and os.path.normcase(named.path) != os.path.normcase(default)


def installed_command(
    platform: service.Platform, paths: service.ServicePaths
) -> service.InstalledDaemon:
    """The configuration and address that installing again has to keep.

    :class:`~ballastd.service.ServiceError` or :class:`ValueError` if somebody edited the
    command, or it cannot be read.
    """
    if platform != "taskscheduler":
        return service.installed_daemon(platform, paths.unit)
    try:
        words = windows_task.command_of(paths.unit.read_bytes())
    except OSError:
        raise ValueError("cannot be read") from None
    options = dict(zip(words[5::2], words[6::2], strict=True))
    env_file = options.get("--env-file")
    if "--config" not in options:
        raise ValueError("no configuration")
    spec = service.ServiceSpec(
        platform=platform,
        scope="user",
        executable=Path(words[0]),
        config=Path(options["--config"]),
        env_file=None if env_file is None else Path(env_file),
        log_dir=paths.log_dir,
    )
    if spec.argv() != tuple(words):
        raise ValueError("its command was edited")
    return service.InstalledDaemon(spec.config, None, None)
