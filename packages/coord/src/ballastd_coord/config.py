"""The one small configuration file. Without it, everything is off."""

from __future__ import annotations

import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

__all__ = [
    "CLASSES",
    "DEFAULT_TEXT",
    "MACOS_BATCH",
    "Config",
    "ConfigError",
    "config_path",
    "load",
    "parse",
    "read",
    "size",
]

CLASSES: Final = ("latency", "batch", "benchmark")
MACOS_BATCH: Final = ("background", "utility", "nice")
_SIZE_RE: Final = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:iB|B)?", re.IGNORECASE)
_UNITS: Final = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4}

DEFAULT_TEXT: Final = """\
# bcoord: soft priorities for heavy jobs. `bcoord disable` removes this file.

# Share of the processor when it is short, against others (Linux with systemd; 100 is normal).
[weights]
latency = 300
batch = 35
benchmark = 300

[memory]
# Stays free when a job names its memory with --mem and ballastd is not running.
headroom = "2G"

[wait]
# How long a job waits for memory or a benchmark before it gives up, in seconds.
longest_s = 900

[limits]
# Allows `bcoord run --cpus N`, a hard limit. It costs throughput: use it for runaway jobs only.
allowed = false

[macos]
# How batch jobs give way: "utility", "background" (efficiency cores only, much slower) or "nice".
batch = "utility"
"""


class ConfigError(Exception):
    """The configuration cannot be used."""


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    weights: Mapping[str, int] = field(
        default_factory=lambda: {"latency": 300, "batch": 35, "benchmark": 300}
    )
    headroom_bytes: int = 2 * 2**30
    longest_wait_s: float = 900.0
    limits_allowed: bool = False
    macos_batch: str = "utility"


def size(text: str) -> int:
    """``2G``, ``512MiB`` or bytes. Units are powers of 1024."""
    found = _SIZE_RE.fullmatch(text.strip())
    if found is None:
        raise ValueError(f"{text!r} is no size, for example 2G or 512M")
    return int(float(found[1]) * 1024 ** _UNITS[found[2].upper()])


def _directory(variable: str, fallback: str) -> Path:
    given = os.environ.get(variable, "")
    return Path(given) if Path(given).is_absolute() else Path.home() / fallback


def config_path() -> Path:
    return _directory("XDG_CONFIG_HOME", ".config") / "bcoord" / "config.toml"


def state_directory() -> Path:
    return _directory("XDG_STATE_HOME", ".local/state") / "bcoord"


def _table(data: Mapping[str, object], name: str, known: frozenset[str]) -> Mapping[str, object]:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{name}] is no table")
    if unknown := sorted(set(table) - known):
        raise ConfigError(f"[{name}] has unknown keys: {', '.join(unknown)}")
    return table


def read(path: Path | None = None) -> str | None:
    """The text of the file with its own line ends, or ``None`` if there is no file."""
    try:
        return (path or config_path()).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"the configuration cannot be read: {type(exc).__name__}") from exc


def load(path: Path | None = None) -> Config:
    """The configuration, which is off if there is no file."""
    text = read(path)
    return Config() if text is None else parse(text)


def parse(text: str) -> Config:
    """What the text of the file means. Unknown keys and wrong values are refused."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"the configuration is no valid TOML: {exc}") from exc
    if unknown := sorted(set(data) - {"weights", "memory", "wait", "limits", "macos"}):
        raise ConfigError(f"the configuration has unknown keys: {', '.join(unknown)}")
    default = Config()
    weights = {**default.weights}
    for name, value in _table(data, "weights", frozenset(CLASSES)).items():
        if type(value) is not int or not 1 <= value <= 10000:
            raise ConfigError(f"[weights] {name} has to be a whole number from 1 to 10000")
        weights[name] = value
    headroom = _table(data, "memory", frozenset({"headroom"})).get("headroom", "2G")
    longest = _table(data, "wait", frozenset({"longest_s"})).get("longest_s", 900)
    allowed = _table(data, "limits", frozenset({"allowed"})).get("allowed", False)
    batch = _table(data, "macos", frozenset({"batch"})).get("batch", "utility")
    if batch not in MACOS_BATCH:
        raise ConfigError(f"[macos] batch has to be one of {', '.join(MACOS_BATCH)}")
    if not isinstance(headroom, str):
        raise ConfigError('[memory] headroom has to be text, for example "2G"')
    try:
        headroom_bytes = size(headroom)
    except ValueError as exc:
        raise ConfigError(f"[memory] headroom: {exc}") from exc
    if isinstance(longest, bool) or not isinstance(longest, int | float):
        raise ConfigError("[wait] longest_s has to be a number of seconds")
    if not math.isfinite(longest) or longest < 0:
        raise ConfigError("[wait] longest_s has to be a number of seconds")
    if not isinstance(allowed, bool):
        raise ConfigError("[limits] allowed has to be true or false")
    return Config(
        enabled=True,
        weights=weights,
        headroom_bytes=headroom_bytes,
        longest_wait_s=float(longest),
        limits_allowed=allowed,
        macos_batch=str(batch),
    )
