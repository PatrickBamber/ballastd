"""Where the ``ballast`` client finds the daemon, and which bearer token it sends.

Resolution order, first match wins (each step is unit-tested):

**Endpoint**

1. ``--uds`` / ``--url`` flags;
2. ``BALLAST_UDS`` / ``BALLAST_URL`` environment variables;
3. the ``[api]`` ``host``/``port`` of the user's default daemon config
   (``$XDG_CONFIG_HOME/ballastd/ballastd.toml``, else ``~/.config/ballastd/...``:
   the file ``ballast service install --scope user`` runs the daemon with). A
   wildcard bind address is mapped to loopback: ``0.0.0.0`` to ``127.0.0.1``,
   ``::`` to ``[::1]``;
4. ``http://127.0.0.1:7433``.

**Token** (each candidate is skipped when empty; comma-separated daemon token
lists contribute their first entry)

1. ``--token``;
2. ``BALLAST_TOKEN``, then ``BALLASTD_TOKEN``;
3. the role's daemon variable: read commands use ``BALLASTD_READ_TOKEN`` then
   ``BALLASTD_MUTATE_TOKEN``; mutating commands only ``BALLASTD_MUTATE_TOKEN``;
4. the same names (``BALLAST_TOKEN``, ``BALLASTD_TOKEN``, then the role's
   variables) from the user's default env file
   (``$XDG_CONFIG_HOME/ballastd/ballastd.env``), **only** when the endpoint is
   the local daemon described by the same directory (its ``ballastd.toml`` or
   the default URL). An explicit ``--url``/``--uds``/``BALLAST_URL``/
   ``BALLAST_UDS`` may point at any host, and the local daemon's tokens are
   never sent there. The file is read with the daemon's own
   fail-closed checks (:func:`ballastd.envfile.read_env_file`: no symlink,
   regular file owned by this user, mode 0600, at most 64 KiB). An insecure or
   malformed file is ignored with a warning that never contains a value, and
   unrelated keys in it are skipped without being named.

``ballast mcp --token-env NAME`` puts the variable ``NAME`` before all of these. If it is
empty, they apply as usual, unless ``NAME`` is one of its own (none of the above) and the
endpoint may be any host. It then stands for the token of that daemon, and the others may
belong to another one: only ``--token`` is still used.

The defaults only ever come from the invoking user's own config directory, so
``sudo`` or a shared host never hands one user's token to another. This module
is importable on every OS; on Windows the access list of the env file is checked
instead of its owner and mode.
"""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from ballastd.config import DEFAULT_PORT, ApiConfig
from ballastd.errors import BallastError, ConfigError

__all__ = [
    "CLIENT_TOKEN_ENV",
    "CONFIG_FILENAME",
    "DEFAULT_URL",
    "ENV_FILENAME",
    "Connection",
    "Role",
    "client_host",
    "local_url",
    "resolve_connection",
    "resolve_installed",
    "role_token_vars",
    "user_config_dir",
    "without_other_daemon",
]

Role = Literal["read", "mutate"]

DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
CONFIG_FILENAME = "ballastd.toml"
ENV_FILENAME = "ballastd.env"
#: Client-side token variables, in precedence order.
CLIENT_TOKEN_ENV = ("BALLAST_TOKEN", "BALLASTD_TOKEN")
_ENDPOINT_ENV = ("BALLAST_UDS", "BALLAST_URL")
_REFERENCE = re.compile(r"\$\{[^{}]*\}")
_READ_VAR = "BALLASTD_READ_TOKEN"
_MUTATE_VAR = "BALLASTD_MUTATE_TOKEN"


def role_token_vars(role: Role) -> tuple[str, ...]:
    """Daemon token variables a command of ``role`` may fall back to, in order."""
    return (_READ_VAR, _MUTATE_VAR) if role == "read" else (_MUTATE_VAR,)


def user_config_dir(home: Path | None = None, environ: Mapping[str, str] | None = None) -> Path:
    """``$XDG_CONFIG_HOME/ballastd`` (if absolute), else ``~/.config/ballastd``.

    The same directory ``ballast service`` uses for ``--scope user``.
    """
    environ = os.environ if environ is None else environ
    xdg = environ.get("XDG_CONFIG_HOME", "")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "ballastd"
    return (Path.home() if home is None else home) / ".config" / "ballastd"


def client_host(bind_host: str) -> str:
    """The URL host a local client should use to reach a daemon bound to ``bind_host``.

    Any spelling of an unspecified (wildcard) address maps to loopback of the
    same family: ``0.0.0.0`` to ``127.0.0.1``; ``::``, ``0::0``, ``::0``... to
    ``[::1]``.
    """
    bare = bind_host.strip("[]")
    if not bare:
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(bare.split("%", 1)[0])
    except ValueError:
        return bare  # a host name
    if address.is_unspecified:
        return "127.0.0.1" if address.version == 4 else "[::1]"
    return f"[{bare}]" if address.version == 6 else bare


@dataclass(frozen=True, slots=True)
class Connection:
    url: str
    uds: str | None
    token: str | None
    endpoint_source: str
    """Where the endpoint came from (``--url``, ``BALLAST_URL``, a config path, ``default``)."""
    token_source: str | None
    """Where the token came from (a flag, variable or ``<env file>:<VAR>``); never the value."""


def _first_token(value: str | None) -> str | None:
    """First non-empty entry of a (possibly comma-separated) token variable.

    ``${NAME}`` is no token: an MCP client that expands no variables passes it on as it is.
    """
    if not value or _REFERENCE.fullmatch(value.strip()):
        return None
    for part in value.split(","):
        if part.strip():
            return part.strip()
    return None


def _api_config(path: Path) -> ApiConfig:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        return ApiConfig.model_validate(data.get("api", {}))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as exc:
        reason = type(exc).__name__ if isinstance(exc, ValidationError) else str(exc)
        raise ConfigError(f"{path}: cannot read its [api] section ({reason})") from None


def _config_endpoint(path: Path, warn: Callable[[str], None]) -> str | None:
    if not path.is_file():
        return None
    try:
        api = _api_config(path)
    except ConfigError as exc:
        warn(f"ignoring {exc}")
        return None
    return f"http://{client_host(api.host)}:{api.port}"


def local_url(
    environ: Mapping[str, str] | None = None, warn: Callable[[str], None] = lambda _: None
) -> str:
    """The address of this machine's own daemon, whatever the environment names."""
    config = user_config_dir(environ=environ) / CONFIG_FILENAME
    return _config_endpoint(config, warn) or DEFAULT_URL


def _env_file_tokens(path: Path, warn: Callable[[str], None]) -> dict[str, str]:
    if not (path.exists() or path.is_symlink()):
        return {}
    from ballastd.envfile import read_env_file  # noqa: PLC0415 - only when the file exists

    allowed = {*CLIENT_TOKEN_ENV, _READ_VAR, _MUTATE_VAR}
    try:
        return read_env_file(path, allowed, ignore_unknown=True)
    except BallastError as exc:  # EnvFileError / PlatformUnsupportedError: never values
        warn(f"not using tokens from {path}: {exc}")
        return {}


def resolve_connection(
    role: Role,
    *,
    url: str | None = None,
    uds: str | None = None,
    token: str | None = None,
    token_env: str | None = None,
    environ: Mapping[str, str] | None = None,
    config_dir: Path | None = None,
    warn: Callable[[str], None] = lambda _: None,
) -> Connection:
    """Resolve the daemon endpoint and bearer token (see the module docstring).

    ``url``/``uds``/``token``/``token_env`` are the explicit flags (``None`` when not given).
    ``config_dir`` defaults to :func:`user_config_dir`.
    """
    environ = os.environ if environ is None else environ
    directory = user_config_dir(environ=environ) if config_dir is None else config_dir
    endpoint_url, endpoint_uds, source = _resolve_endpoint(url, uds, environ, directory, warn)
    # The env file holds the tokens of the daemon this directory configures: use it only
    # for that daemon, never for an endpoint the caller pointed somewhere else.
    local = source in (str(directory / CONFIG_FILENAME), "default")
    named = {} if token_env is None else {token_env: environ.get(token_env)}
    chosen, token_source = _resolve_token(
        role, {**named, "--token": token}, environ, directory if local else None, warn
    )
    return Connection(
        url=endpoint_url,
        uds=endpoint_uds,
        token=chosen,
        endpoint_source=source,
        token_source=token_source,
    )


def without_other_daemon(
    environ: Mapping[str, str], warn: Callable[[str], None]
) -> Mapping[str, str]:
    """``environ`` for a command that is about one certain daemon, whatever a terminal is for.

    An endpoint named there can be any host, and the tokens next to it are for that one.
    """
    if not any(environ.get(name) for name in _ENDPOINT_ENV):
        return environ
    names = {*_ENDPOINT_ENV, *CLIENT_TOKEN_ENV, *role_token_vars("read")}
    warn(f"not used, as they can be for another daemon: {', '.join(sorted(names & {*environ}))}")
    return {name: value for name, value in environ.items() if name not in names}


def resolve_installed(
    config: Path,
    *,
    host: str | None = None,
    port: int | None = None,
    env_file: Path | None = None,
    token: str | None = None,
    environ: Mapping[str, str] | None = None,
    warn: Callable[[str], None] = lambda _: None,
) -> Connection:
    """How to reach the daemon of an installed service, to change something there.

    ``config``, ``host``, ``port`` and ``env_file`` are what the service passes to it. No
    endpoint in the environment counts, as that can be any host, nor do the tokens next to
    it. :class:`ConfigError` if ``config`` is needed, but does not tell the address.
    """
    environ = os.environ if environ is None else environ
    source = "the installed service"
    if host is None or port is None:
        api = _api_config(config)
        host, port = api.host if host is None else host, api.port if port is None else port
        source = f"{source} and {config}"
    names = (*CLIENT_TOKEN_ENV, *role_token_vars("mutate"))
    environ = without_other_daemon(environ, warn)
    places = [("", {"--token": token} if token else {})]
    if env_file is not None and not token:
        places.append((f"{env_file}:", _env_file_tokens(env_file, warn)))
    places.append(("", {name: environ[name] for name in names if name in environ}))
    found = (
        (chosen, f"{place}{name}")
        for place, values in places
        for name in ("--token", *names)
        if (chosen := _first_token(values.get(name)))
    )
    chosen, token_source = next(found, (None, None))
    return Connection(f"http://{client_host(host)}:{port}", None, chosen, source, token_source)


def _resolve_endpoint(
    url: str | None,
    uds: str | None,
    environ: Mapping[str, str],
    directory: Path,
    warn: Callable[[str], None],
) -> tuple[str, str | None, str]:
    """``(url, uds, source)``: flags, then environment, then the config, then the default."""
    if uds is not None:
        return DEFAULT_URL, uds, "--uds"
    if url is not None:
        return url, None, "--url"
    if environ.get("BALLAST_UDS"):
        return DEFAULT_URL, environ["BALLAST_UDS"], "BALLAST_UDS"
    if environ.get("BALLAST_URL"):
        return environ["BALLAST_URL"], None, "BALLAST_URL"
    config = directory / CONFIG_FILENAME
    if (from_config := _config_endpoint(config, warn)) is not None:
        return from_config, None, str(config)
    return DEFAULT_URL, None, "default"


def _resolve_token(
    role: Role,
    flags: Mapping[str, str | None],
    environ: Mapping[str, str],
    directory: Path | None,
    warn: Callable[[str], None],
) -> tuple[str | None, str | None]:
    """``(token, source)``: flags, then environment, then ``directory``'s env file (if any).

    ``flags`` has the token for ``--token``, and that of the variable ``--token-env`` names.
    """
    names = (*CLIENT_TOKEN_ENV, *role_token_vars(role))
    own = flags.keys() - {"--token", *names} if directory is None else set()
    others = {} if own else {name: environ.get(name) for name in names}
    for source, value in (*flags.items(), *others.items()):
        if chosen := _first_token(value):
            return chosen, source
    for name in own:
        warn(f"{name} is not set: no token is sent")
    if directory is None:
        return None, None
    env_path = directory / ENV_FILENAME
    loaded = _env_file_tokens(env_path, warn)
    for name in names:
        if chosen := _first_token(loaded.get(name)):
            return chosen, f"{env_path}:{name}"
    return None, None
