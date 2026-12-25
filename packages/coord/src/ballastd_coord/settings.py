"""Read and change one setting of the configuration file. The rest of the file stays as it is."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from ballastd_coord.config import DEFAULT_TEXT, ConfigError, parse

__all__ = ["DEFAULTS", "KEYS", "literal", "replaced", "show", "values", "write"]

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
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{key}: {text!r} is no number, true or false") from exc
    if set(found) != {"x"} or not re.fullmatch(_OLD_VALUE, text):
        raise ConfigError(f"{key}: {text!r} is no number, true or false")
    return text


def values(text: str) -> dict[str, Value]:
    """Every setting as it counts, with the default for what the file leaves out."""
    parse(text)
    return {**DEFAULTS, **_flat(tomllib.loads(text))}


def replaced(text: str, key: str, value: str) -> str:
    """The file with one value changed, and checked: everything else has to mean the same."""
    table, _, name = key.partition(".")
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"the configuration is no valid TOML: {exc}") from exc
    line = f"{name} = {value}"
    header = re.compile(rf"^[ \t]*\[[ \t]*{table}[ \t]*\][ \t]*(?:#.*)?$", re.MULTILINE)
    if (found := header.search(text)) is None:
        gap = "" if not text else "\n" if text.endswith("\n") else "\n\n"
        changed = f"{text}{gap}[{table}]\n{line}\n"
    else:
        following = re.compile(r"^[ \t]*\[", re.MULTILINE).search(text, found.end())
        end = following.start() if following else len(text)
        body = text[found.end() : end]
        old = re.compile(rf"^([ \t]*){name}[ \t]*=[ \t]*{_OLD_VALUE}", re.MULTILINE)
        if old.search(body):
            body = old.sub(lambda match: match[1] + line, body, count=1)
        else:
            body = f"\n{line}{body or chr(10)}"
        changed = text[: found.end()] + body + text[end:]
    parse(changed)
    after = tomllib.loads(changed)
    new = after[table].pop(name, None)
    old_table = before.get(table)
    if isinstance(old_table, dict):
        old_table.pop(name, None)
    else:
        before[table] = {}
    if after != before or new != tomllib.loads(f"x = {value}")["x"]:
        raise ConfigError(_BY_HAND)
    return changed


def write(path: Path, text: str) -> None:
    """All of it or nothing, also if the computer stops now. A link stays a link."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(text.encode())
            os.fchmod(file.fileno(), stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600)
            file.flush()
            os.fsync(file.fileno())
        Path(name).replace(path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
