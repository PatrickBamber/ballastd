"""Bearer-token environment files for ``ballast serve --env-file``.

launchd has no ``EnvironmentFile=``, and a plist must never hold secrets, so the
daemon can read its bearer tokens itself from a ``KEY=VALUE`` file. The file is
treated as a credential store and checked fail-closed on the *open descriptor*
(never stat-then-open, so it cannot be swapped between check and read):

* opened with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_NOCTTY | O_CLOEXEC``: a
  symlink (as the last path component) is refused, and a FIFO or device cannot
  block or hijack startup;
* ``fstat`` must show a regular file owned by the daemon's effective uid with no
  group/other permission bits (``chmod 600``), at most :data:`MAX_ENV_FILE_BYTES`.

Syntax (strict; anything else is an error naming only the line number):

* blank lines and lines whose first non-blank character is ``#`` are ignored;
* every other line is ``KEY=VALUE``, optionally prefixed by ``export``;
* ``VALUE`` may be wrapped in one pair of matching ``'`` or ``"`` quotes, which
  are removed; there are no escapes and no variable expansion, so a value must
  not contain whitespace, quotes, ``\\``, ``$``, a backtick or control
  characters, and must not be empty;
* each key may appear once, and only the daemon's token variables are allowed
  (an unknown name is never echoed: a stray bare token may look like ``KEY=``)
  (``BALLASTD_READ_TOKEN`` / ``BALLASTD_MUTATE_TOKEN``, or the names given by
  ``--read-token-env`` / ``--mutate-token-env``).

Precedence: none. A token variable that is set (non-empty) both in the process
environment and in the file is an error, so a stale exported token can never
silently override, or be overridden by, the file. Values are handed to the
daemon's auth configuration only; they are never exported to ``os.environ``,
so workloads cannot inherit them. Error messages never contain values.

On Windows the file is opened without following a link at its path
(:func:`ballastd.hostos.open_private`), and instead of uid and mode its access list
must name nobody but this user, ``SYSTEM`` and the administrators
(:mod:`ballastd.win32_acl`).
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import stat
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import ClassVar

from ballastd import hostos
from ballastd.errors import ConfigError

__all__ = [
    "MAX_ENV_FILE_BYTES",
    "TOKEN_ENV_DEFAULTS",
    "EnvFileError",
    "create_env_file",
    "merge_environment",
    "parse_env_text",
    "read_env_file",
]

#: Upper bound on the file size: a few tokens never come close.
MAX_ENV_FILE_BYTES = 64 * 1024
#: The daemon's default token variables (``serve --read-token-env/--mutate-token-env``).
TOKEN_ENV_DEFAULTS = frozenset({"BALLASTD_READ_TOKEN", "BALLASTD_MUTATE_TOKEN"})

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FORBIDDEN_VALUE = re.compile(r"[\s'\"\\$`\x00-\x1f\x7f]")


class EnvFileError(ConfigError):
    """The ``--env-file`` is missing, insecure or malformed (never echoes values)."""

    code: ClassVar[str] = "env_file_invalid"


def _open_flags() -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:  # pragma: no cover - every POSIX host has it
        hostos.require_posix("--env-file")
        raise EnvFileError("--env-file needs O_NOFOLLOW, which this host lacks")
    flags: int = os.O_RDONLY | int(nofollow)
    for name in ("O_CLOEXEC", "O_NONBLOCK", "O_NOCTTY"):
        flags |= int(getattr(os, name, 0))
    return flags


def _open(path: Path) -> int:
    try:
        if hostos.is_windows():
            return hostos.open_private(path, os.O_RDONLY, "--env-file")
        return os.open(path, _open_flags())
    except OSError as exc:
        if exc.errno == errno.ELOOP or (exc.errno == errno.EMLINK and path.is_symlink()):
            reason = "is a symbolic link; point --env-file at the file itself"
        elif exc.errno == errno.ENOENT:
            reason = "does not exist"
        elif exc.errno in (errno.EACCES, errno.EPERM):
            reason = "is not readable by this user"
        else:
            reason = f"cannot be opened ({exc.strerror or exc.errno})"
        raise EnvFileError(f"--env-file {path} {reason}") from None


def _unreadable(path: Path, exc: OSError) -> EnvFileError:
    return EnvFileError(f"--env-file {path} cannot be read ({exc.strerror or exc.errno})")


def _check_private(fd: int, path: Path, info: os.stat_result, euid: int | None) -> None:
    if hostos.is_windows():
        try:
            problem = hostos.windows_access_problem(fd, "--env-file")
        except OSError as exc:
            raise EnvFileError(
                f"--env-file {path}: its access rights cannot be read ({exc.strerror})"
            ) from None
        if problem is not None:
            raise EnvFileError(
                f"--env-file {path} {problem}; it holds secrets and must be accessible only "
                "to your user, SYSTEM and Administrators: change it under Properties > Security"
            )
        return
    owner = hostos.geteuid("--env-file") if euid is None else euid
    if info.st_uid != owner:
        raise EnvFileError(
            f"--env-file {path} is owned by uid {info.st_uid}, not by the daemon's user "
            f"(uid {owner}); chown it"
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise EnvFileError(
            f"--env-file {path} has mode {mode:04o}; it holds secrets and must not be "
            f"accessible to group or others: chmod 600 {path}"
        )


def _check_descriptor(fd: int, path: Path, euid: int | None) -> None:
    try:
        info = os.fstat(fd)
    except OSError as exc:
        raise _unreadable(path, exc) from None
    if not stat.S_ISREG(info.st_mode):
        raise EnvFileError(f"--env-file {path} is not a regular file")
    _check_private(fd, path, info, euid)
    if info.st_size > MAX_ENV_FILE_BYTES:
        raise EnvFileError(f"--env-file {path} is larger than {MAX_ENV_FILE_BYTES} bytes")


def _read(fd: int, path: Path) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        try:
            chunk = os.read(fd, MAX_ENV_FILE_BYTES + 1 - size)
        except OSError as exc:
            raise _unreadable(path, exc) from None
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > MAX_ENV_FILE_BYTES:  # grew after fstat
            raise EnvFileError(f"--env-file {path} is larger than {MAX_ENV_FILE_BYTES} bytes")


def _value(raw: str, where: str) -> str:
    value = raw
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    if not value:
        raise EnvFileError(f"{where}: empty value (remove the line or set a token)")
    if _FORBIDDEN_VALUE.search(value):
        raise EnvFileError(
            f"{where}: value contains whitespace, a quote, '\\', '$', '`' or a control "
            "character (no escapes or expansion are supported)"
        )
    return value


def parse_env_text(
    text: str, path: Path, allowed: Collection[str], *, ignore_unknown: bool = False
) -> dict[str, str]:
    """Parse the strict ``KEY=VALUE`` syntax described in the module docstring.

    ``ignore_unknown`` (the ``ballast`` client reading the service's env file)
    skips lines whose key is not allowed, without validating or naming them.
    """
    values: dict[str, str] = {}
    first_line: dict[str, int] = {}
    allowed_list = ", ".join(sorted(allowed))
    for number, line in enumerate(text.split("\n"), start=1):
        where = f"--env-file {path} line {number}"
        stripped = line.removesuffix("\r").strip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export") and stripped[6:7] in (" ", "\t"):
            stripped = stripped[6:].lstrip(" \t")
        key, sep, raw = stripped.partition("=")
        if not sep or _KEY_RE.fullmatch(key) is None:
            raise EnvFileError(f"{where}: expected KEY=VALUE")
        if key not in allowed:
            if ignore_unknown:
                continue
            # Never echo the name: a bare base32/base64 token ("MZXW6===") parses as KEY=.
            raise EnvFileError(f"{where}: variable is not allowed here (allowed: {allowed_list})")
        if key in values:
            raise EnvFileError(
                f"{where}: {key} is set more than once (first on line {first_line[key]})"
            )
        values[key] = _value(raw, where)
        first_line[key] = number
    return values


def read_env_file(
    path: Path,
    allowed: Collection[str],
    *,
    euid: int | None = None,
    ignore_unknown: bool = False,
) -> dict[str, str]:
    """Securely read ``path`` and return its ``KEY -> VALUE`` pairs.

    ``euid`` (default: this process's) is the uid that must own the file (not used on Windows).
    ``ignore_unknown`` skips keys outside ``allowed`` (see :func:`parse_env_text`).
    Raises :class:`EnvFileError` (exit 2) for any problem, or
    :class:`~ballastd.errors.PlatformUnsupportedError` on a host without the facilities.
    """
    hostos.require_daemon_host("--env-file")
    fd = _open(path)
    try:
        _check_descriptor(fd, path, euid)
        data = _read(fd, path)
    finally:
        os.close(fd)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise EnvFileError(f"--env-file {path} is not valid UTF-8") from None
    return parse_env_text(text, path, allowed, ignore_unknown=ignore_unknown)


def create_env_file(path: Path) -> bool:
    """Make ``path`` with a new random token for reading and one for control.

    ``False`` if there is something at ``path`` already, which stays as it is.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = hostos.open_private(path, flags, "--create-tokens")
    except FileExistsError:
        return False
    lines = [f"{name}={secrets.token_hex(32)}\n" for name in sorted(TOKEN_ENV_DEFAULTS)]
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write("".join(lines).encode())
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return True


def merge_environment(environ: Mapping[str, str], loaded: Mapping[str, str]) -> dict[str, str]:
    """``environ`` plus ``loaded``; a key set (non-empty) in both is an error."""
    clash = sorted(key for key in loaded if environ.get(key))
    if clash:
        raise EnvFileError(
            f"{', '.join(clash)} set both in the environment and in --env-file; "
            "unset one of them (neither takes precedence)"
        )
    return {**environ, **loaded}
