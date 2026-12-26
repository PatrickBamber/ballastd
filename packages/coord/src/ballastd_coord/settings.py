"""Read and change one setting of the configuration file. The rest of the file stays as it is."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from ballastd_coord import filelock
from ballastd_coord.config import DEFAULT_TEXT, ConfigError, parse, state_directory

__all__ = ["DEFAULTS", "KEYS", "literal", "locked", "replaced", "show", "values", "write"]

Value = str | int | float | bool


def _flat(data: Mapping[str, Mapping[str, Value]]) -> dict[str, Value]:
    return {f"{table}.{key}": v for table, found in data.items() for key, v in found.items()}


DEFAULTS: Final[Mapping[str, Value]] = _flat(tomllib.loads(DEFAULT_TEXT))
KEYS: Final = tuple(DEFAULTS)
_OLD_VALUE: Final = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s#"']+)"""
_BY_HAND: Final = "the file is written in a way that bcoord does not change; edit it by hand"


def show(value: Value) -> str:
    """As it stands in the file."""
    return json.dumps(value, ensure_ascii=False)


def literal(key: str, text: str) -> str:
    """What a user typed, as a TOML value. Whether it is allowed is for ``parse`` to say."""
    if isinstance(DEFAULTS[key], str):
        return show(text.strip())
    text = text.strip()
    try:
        found = tomllib.loads(f"x = {text}")
    except (tomllib.TOMLDecodeError, RecursionError, ValueError) as exc:
        raise ConfigError(f"{key}: {text!r} is no number, true or false") from exc
    if set(found) != {"x"} or not re.fullmatch(_OLD_VALUE, text):
        raise ConfigError(f"{key}: {text!r} is no number, true or false")
    return text


def values(text: str) -> dict[str, Value]:
    """Every setting as it counts, with the default for what the file leaves out."""
    parse(text)
    return {**DEFAULTS, **_flat(tomllib.loads(text))}


@contextmanager
def locked(path: Path, *, create: bool = False) -> Iterator[None]:
    """One change of the file at a time. The lock is on its directory, so it leaves nothing.

    ``bcoord disable`` may remove the directory while others wait for the lock. They then
    have the lock of a directory that is gone, and begin again. Windows cannot lock a directory:
    there the lock is on ``config.lock`` in the state directory, which stays."""
    lock = _lock_file if filelock.on_windows() else _lock
    descriptor = lock(path.parent, create=create)
    try:
        yield
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _lock_file(directory: Path, *, create: bool) -> int | None:
    """Without a configuration directory and a state directory nothing is made, unless asked."""
    state = state_directory()
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    elif not directory.is_dir() and not state.is_dir():
        return None
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = filelock.open_flags(os.O_RDWR | os.O_CREAT)
    descriptor = os.open(state / "config.lock", flags, 0o600)
    try:
        filelock.exclusive(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _lock(directory: Path, *, create: bool) -> int | None:
    """The locked directory at this path, or ``None`` if there is none."""
    while True:
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(
                directory, filelock.open_flags(os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            )
        except FileNotFoundError:
            if create:
                continue
            return None
        try:
            filelock.exclusive(descriptor)
            if os.path.samestat(os.fstat(descriptor), directory.stat()):
                return descriptor
        except FileNotFoundError:
            pass
        except BaseException:
            os.close(descriptor)
            raise
        os.close(descriptor)


def replaced(text: str, key: str, value: str) -> str:
    """The file with one value changed, and checked: everything else has to mean the same."""
    table, _, name = key.partition(".")
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"the configuration is no valid TOML: {exc}") from exc
    line, eol = f"{name} = {value}", "\r\n" if "\r\n" in text else "\n"
    header = re.compile(
        rf"^[ \t]*\[[ \t]*{table}[ \t]*\][ \t]*(?:#[^\r\n]*)?(?=\r?$)", re.MULTILINE
    )
    if (found := header.search(text)) is None:
        gap = "" if not text else eol if text.endswith("\n") else eol * 2
        changed = f"{text}{gap}[{table}]{eol}{line}{eol}"
    else:
        following = re.compile(r"^[ \t]*\[", re.MULTILINE).search(text, found.end())
        end = following.start() if following else len(text)
        body = text[found.end() : end]
        old = re.compile(rf"^([ \t]*){name}[ \t]*=[ \t]*{_OLD_VALUE}", re.MULTILINE)
        if old.search(body):
            body = old.sub(lambda match: match[1] + line, body, count=1)
        else:
            body = f"{eol}{line}{body or eol}"
        changed = text[: found.end()] + body + text[end:]
    try:
        after = tomllib.loads(changed)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(_BY_HAND) from exc
    new = after[table].pop(name, None)
    old_table = before.get(table)
    if isinstance(old_table, dict):
        old_table.pop(name, None)
    else:
        before[table] = {}
    if after != before or new != tomllib.loads(f"x = {value}")["x"]:
        raise ConfigError(_BY_HAND)
    parse(changed)
    return changed


def write(path: Path, text: str) -> None:
    """All of it or nothing, also if the computer stops now. A link stays a link."""
    try:
        path = path.resolve()
        looped = path.is_symlink()
    except RuntimeError:
        looped = True
    if looped:
        raise ConfigError("the configuration is a link that leads to itself")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(text.encode())
            if sys.platform != "win32":
                mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
                os.fchmod(file.fileno(), mode)
            file.flush()
            os.fsync(file.fileno())
        Path(name).replace(path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
