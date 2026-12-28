"""The one small configuration file. Without it, everything is off."""

from __future__ import annotations

import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from ballastd_coord.critical import DEFAULT_TIER, TIERS
from ballastd_coord.queuepolicy import POLICIES

__all__ = [
    "AUTO",
    "CLASSES",
    "DEFAULT_TEXT",
    "MACOS_BATCH",
    "Config",
    "ConfigError",
    "JobSettings",
    "QueueSettings",
    "config_path",
    "load",
    "parse",
    "read",
    "size",
]

AUTO: Final = "auto"
CLASSES: Final = ("latency", "batch", "benchmark")
MACOS_BATCH: Final = ("background", "utility", "nice")
_SIZE_RE: Final = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:iB|B)?", re.IGNORECASE | re.ASCII)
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

[queue]
# Who goes first when several jobs of a class wait for memory: "first_fit" (no order), "fifo",
# "priority", "shortest", "fair_share" or "deadline". "auto" is what ballastd says, if it runs.
policy = "auto"
# Whoever has waited this long goes ahead of all that waited less, in seconds. 0 turns it off.
ageing_s = 300
# In the critical-path order, the score rises by this for each second after ageing_s instead.
ageing_boost = 100
# The tier of a job without --tier: "critical", "high", "normal" or "background".
default_tier = "normal"
# Whether jobs that others wait for, and those of a higher tier, go first as soon as any job uses
# --tier, --depends-on or --blocks. Dependencies count in any case.
critical_path = true
# Whether a job that fits may pass one that is ahead of it and does not fit.
backfill = false

[limits]
# Allows `bcoord run --cpus N`, a hard limit. It costs throughput: use it for runaway jobs only.
allowed = false

[jobs]
# Jobs of `bcoord submit`. How long a finished one is remembered, in seconds, and how many of them.
keep_s = 259200
keep_finished = 200
# How many may wait or run at the same time.
active = 32
# How much output is kept for each job (the last part), and how much `bcoord output` shows.
output = "8M"
shown = "64K"
# How long `bcoord wait` waits, and how long a cancelled job has to end by itself, in seconds.
wait_s = 60
grace_s = 10
# Whether what the command started and left running in its process group is ended with the job.
end_leftovers = true
# The program that runs your agent. "command": the two settings below say all about it.
# "t3-code": a preset for T3 Code. "none": nobody is woken; ask with `bcoord wait`.
harness = "command"
# The variables that say for which agent thread a job runs. The first that is set counts.
thread_env = "BALLAST_OWNER_THREAD"
# Whether the end of a job wakes that thread, and the command for it (no shell), for example
# "my-agent send {thread} {message}". {id} is the job. Empty: nobody is woken.
wake = false
wake_command = ""
# A command and a webhook that are told about the end of every job. Empty: none.
notify = ""
webhook = ""
# Allows a webhook on another computer, with https only.
webhook_remote = false
notify_attempts = 3
notify_timeout_s = 20
notify_pause_s = 2

[macos]
# How batch jobs give way: "utility", "background" (efficiency cores only, much slower) or "nice".
batch = "utility"
"""


class ConfigError(Exception):
    """The configuration cannot be used."""


@dataclass(frozen=True, slots=True)
class JobSettings:
    keep_s: float = 259200.0
    keep_finished: int = 200
    active: int = 32
    output_bytes: int = 8 * 2**20
    shown_bytes: int = 64 * 2**10
    wait_s: float = 60.0
    grace_s: float = 10.0
    end_leftovers: bool = True
    harness: str = "command"
    thread_env: tuple[str, ...] = ("BALLAST_OWNER_THREAD",)
    wake: bool = False
    wake_command: str = ""
    notify: str = ""
    webhook: str = ""
    webhook_remote: bool = False
    notify_attempts: int = 3
    notify_timeout_s: float = 20.0
    notify_pause_s: float = 2.0


@dataclass(frozen=True, slots=True)
class QueueSettings:
    policy: str = AUTO
    ageing_s: float = 300.0
    backfill: bool = False
    ageing_boost: float = 100.0
    default_tier: str = DEFAULT_TIER
    critical_path: bool = True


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
    jobs: JobSettings = field(default_factory=JobSettings)
    queue: QueueSettings = field(default_factory=QueueSettings)


_MAX_SIZE_BYTES: Final = 2**63 - 1


def size(text: str) -> int:
    """``2G``, ``512MiB`` or bytes. Units are powers of 1024."""
    found = _SIZE_RE.fullmatch(text.strip())
    if found is None:
        raise ValueError(f"{text!r} is no size, for example 2G or 512M")
    unit: int = 1 << (10 * _UNITS[found[2].upper()])
    digits = found[1]
    if "." not in digits:
        try:
            result = int(digits) * unit
        except ValueError as exc:
            raise ValueError(f"{text!r} is too large to be a size") from exc
    else:
        try:
            exact = Decimal(digits) * unit
        except InvalidOperation as exc:
            raise ValueError(f"{text!r} is too large to be a size") from exc
        if not exact.is_finite():
            raise ValueError(f"{text!r} is too large to be a size")
        result = int(exact)
    if result > _MAX_SIZE_BYTES:
        raise ValueError(f"{text!r} is too large to be a size")
    return result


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


_JOBS: Final[Mapping[str, tuple[str, float, float]]] = {
    "keep_s": ("number", 60, 31_536_000),
    "keep_finished": ("whole number", 1, 10_000),
    "active": ("whole number", 1, 1000),
    "output": ("size", 1024, 2**30),
    "shown": ("size", 1, 2**30),
    "wait_s": ("number", 0, 86_400),
    "grace_s": ("number", 0.1, 3600),
    "end_leftovers": ("true or false", 0, 0),
    "harness": ("text", 1, 64),
    "thread_env": ("text", 0, 1000),
    "wake": ("true or false", 0, 0),
    "wake_command": ("text", 0, 1000),
    "notify": ("text", 0, 4000),
    "webhook": ("text", 0, 2048),
    "webhook_remote": ("true or false", 0, 0),
    "notify_attempts": ("whole number", 1, 20),
    "notify_timeout_s": ("number", 0.1, 600),
    "notify_pause_s": ("number", 0, 600),
}
"""What each setting of ``[jobs]`` is, and from where to where it may go. For text: its length."""


def _checked(name: str, value: object) -> object:
    kind, low, high = _JOBS[name]
    wrong = ConfigError(f"[jobs] {name} has to be {kind}, from {low:g} to {high:g}")
    if kind == "true or false":
        if not isinstance(value, bool):
            raise ConfigError(f"[jobs] {name} has to be true or false")
        return value
    if kind in ("text", "size"):
        if not isinstance(value, str):
            raise ConfigError(f"[jobs] {name} has to be text")
        if kind == "text":
            if len(value) > high or not value.isprintable():
                raise ConfigError(f"[jobs] {name} is too long, or no plain text")
            return value
        try:
            value = size(value)
        except ValueError as exc:
            raise ConfigError(f"[jobs] {name}: {exc}") from exc
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise wrong
    if kind == "whole number" and not isinstance(value, int):
        raise wrong
    if (isinstance(value, float) and not math.isfinite(value)) or not low <= value <= high:
        raise wrong
    return float(value) if kind == "number" else value


_SECRET: Final = re.compile(
    r"TOKEN|SECRET|PASSW|CREDENTIAL|AUTHORIZ|COOKIE|API_?KEY|(?:^|_)(?:KEY|PASS|AUTH|PAT)(?:_|$)",
    re.IGNORECASE,
)
"""Names of variables that nobody means as an identifier. ballastd refuses the same."""


def _jobs(data: Mapping[str, object]) -> JobSettings:
    places = {"output": "output_bytes", "shown": "shown_bytes"}
    found: dict[str, Any] = {
        places.get(name, name): _checked(name, value)
        for name, value in _table(data, "jobs", frozenset(_JOBS)).items()
    }
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", str(found.get("harness", "none"))) is None:
        raise ConfigError("[jobs] harness has to be a name, such as command, none or t3-code")
    if "thread_env" in found:
        names = tuple(each.strip() for each in str(found["thread_env"]).split(",") if each.strip())
        if any(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", each) is None for each in names):
            raise ConfigError("[jobs] thread_env has to be names of variables, with commas")
        if any(_SECRET.search(each) for each in names):
            raise ConfigError("[jobs] thread_env may not name a variable that can hold a secret")
        found["thread_env"] = names
    return JobSettings(**found)


def _queue(data: Mapping[str, object]) -> QueueSettings:
    default = QueueSettings()
    table = _table(data, "queue", frozenset(each.name for each in fields(default)))
    policy = table.get("policy", default.policy)
    ageing = table.get("ageing_s", default.ageing_s)
    backfill = table.get("backfill", default.backfill)
    if not isinstance(policy, str) or policy not in (AUTO, *POLICIES):
        raise ConfigError(f"[queue] policy has to be one of {', '.join((AUTO, *POLICIES))}")
    wrong = ConfigError("[queue] ageing_s has to be a number of seconds, from 0 to 86400")
    if isinstance(ageing, bool) or not isinstance(ageing, int | float):
        raise wrong
    if not 0 <= ageing <= 86400:
        raise wrong
    if not isinstance(backfill, bool):
        raise ConfigError("[queue] backfill has to be true or false")
    boost = table.get("ageing_boost", default.ageing_boost)
    if isinstance(boost, bool) or not isinstance(boost, int | float) or not 0.01 <= boost <= 1e6:
        raise ConfigError("[queue] ageing_boost has to be a number, from 0.01 to 1000000")
    tier = table.get("default_tier", default.default_tier)
    if not isinstance(tier, str) or tier not in TIERS:
        raise ConfigError(f"[queue] default_tier has to be one of {', '.join(TIERS)}")
    critical = table.get("critical_path", default.critical_path)
    if not isinstance(critical, bool):
        raise ConfigError("[queue] critical_path has to be true or false")
    return QueueSettings(policy, float(ageing), backfill, float(boost), tier, critical)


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


_TABLES: Final = frozenset({"weights", "memory", "wait", "queue", "limits", "jobs", "macos"})


def parse(text: str) -> Config:
    """What the text of the file means. Unknown keys and wrong values are refused."""
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError, ValueError) as exc:
        raise ConfigError(f"the configuration is no valid TOML: {exc}") from exc
    if unknown := sorted(set(data) - _TABLES):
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
    try:
        longest_float = float(longest)
    except OverflowError as exc:
        raise ConfigError("[wait] longest_s has to be a number of seconds") from exc
    if not math.isfinite(longest_float) or longest_float < 0:
        raise ConfigError("[wait] longest_s has to be a number of seconds")
    if not isinstance(allowed, bool):
        raise ConfigError("[limits] allowed has to be true or false")
    return Config(
        enabled=True,
        weights=weights,
        headroom_bytes=headroom_bytes,
        longest_wait_s=longest_float,
        limits_allowed=allowed,
        macos_batch=str(batch),
        jobs=_jobs(data),
        queue=_queue(data),
    )
