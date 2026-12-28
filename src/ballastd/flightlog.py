"""Read the recorder log: parse, sanitise, split into runs and find events. It only reads.

The log is not trusted to be clean. Only known fields are taken, text that is not a short code
or a plain program name is left out, and a line that cannot be used is counted, never fatal.
Nothing here enters a decision.

Two logs are read: the host log in ``<state_dir>/telemetry`` and the guard's log in
``<state_dir>``. The guard's entries name no boot, so they join a run of the host log by time.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import socket
import stat
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from itertools import accumulate
from pathlib import Path
from typing import Any, Final, TypeVar, get_args

from ballastd.api.hostviews import MAX_PROGRAMS, ProgramKind, ProgramView, RunEnd, Tone
from ballastd.probes.protocol import PressureLevel
from ballastd.strict import MAX_BYTES

__all__ = [
    "LOG_DIRECTORY",
    "MAX_BYTES_READ",
    "MAX_EVENTS",
    "MAX_MOMENTS",
    "MAX_RUNS",
    "Decision",
    "Event",
    "LogRead",
    "Program",
    "Programs",
    "Record",
    "Run",
    "Sample",
    "Start",
    "Stop",
    "boot_hash",
    "cap_events",
    "compressor_percent",
    "kind_of",
    "latest",
    "program_name",
    "program_views",
    "read_log",
    "run_end",
    "run_events",
    "signature",
    "split_runs",
    "spread",
    "thin",
]

LOG_DIRECTORY: Final = "telemetry"
MAX_BYTES_READ: Final = 32 * 1024 * 1024
MAX_EVENTS: Final = 500
MAX_MOMENTS: Final = 60
"""The most moments of programs in one answer."""
MAX_RUNS: Final = 200
"""The most runs that are kept, the newest ones."""

_LATEST_BYTES: Final = 256 * 1024
_OFF: Final = "recorder.off"
RUNNING_WITHIN_S: Final = 120.0
"""The newest run of this boot still runs if it wrote this recently."""
COMPRESSOR_HIGH: Final = 80.0
"""This and the other thresholds here only mark a chart. No decision of ballastd uses them."""
COMPRESSOR_FULL: Final = 95.0
"""Percent of the compressor segments that marks a chart as full."""
HYSTERESIS: Final = 5.0
"""How far the compressor must fall below a threshold before it is marked again."""
DISK_LOW_SHARE: Final = 0.10
"""A chart marks the disk as low below this share or ``DISK_LOW_BYTES``, the smaller one."""
DISK_LOW_BYTES: Final = 25 * 2**30
"""See ``DISK_LOW_SHARE``."""
DISK_REARM: Final = 1.1
"""How far above its threshold the free disk must rise before it is marked again."""
GUARD_DECISION_WITHIN_S: Final = 5.0
"""A change of ``refusing`` with a decision record this close needs no mark of its own."""

_MAX_LINE: Final = 64 * 1024
_MAX_AT: Final = 2**40
_MAX_COUNT: Final = 2**53
_MAX_RATE: Final = 1e15
_MAX_FIGURES: Final = 12
_MAX_LIST: Final = 500
_MAX_REASONS: Final = 12
_MAX_NAME: Final = 64
_HIDDEN: Final = "hidden"
_NOT_SHOWN: Final = "Reason not shown"
_PLATFORMS: Final = {
    "macos": "darwin",
    "darwin": "darwin",
    "linux": "linux",
    "windows": "win32",
    "win32": "win32",
}
_UTC_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|\+00:00)")
_GUARD_FILES: Final = ("guard-log.jsonl", "guard-log.jsonl.1")
_MAX_GUARD_LINE: Final = 256 * 1024
_GUARD_EVENTS: Final = {
    "decision": frozenset({"deprioritise", "pause", "stop", "resume", "restore"}),
    "ticket": frozenset({"ticket_granted", "ticket_waiting", "ticket_refused", "ticket_ended"}),
}
_GUARD_IGNORED: Final = frozenset({"relief", "problem"})
_LEVELS: Final[tuple[PressureLevel, ...]] = get_args(PressureLevel)
_KINDS: Final[tuple[ProgramKind, ...]] = get_args(ProgramKind)
_ENVELOPE: Final = frozenset(
    {"v", "kind", "at", "boot", "platform", "event", "signals", "decision", "reason"}
)

_FILE_NAME = re.compile(r"host(?:\.([0-9]{1,4}))?\.jsonl")
_BOOT = re.compile(r"[0-9a-f]{1,64}")
_CODE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_EVENT = re.compile(r"[a-z][a-z0-9_.]{0,63}")
_FIGURE = re.compile(r"[a-z][a-z0-9_]{0,40}")
_SECRET_KEY = re.compile(r"token|secret|key|pid|password")
_BLOB = re.compile(
    r"[A-Za-z0-9]{24,}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
)
_ADDRESS = re.compile(
    r"[0-9]{1,3}(?:[.-][0-9]{1,3}){3}|::|(?:[0-9a-fA-F]{1,4}:){2}",
)
_KEY = re.compile(
    r"(?<![a-z0-9])(?:sk|pk|gh[a-z]|github_pat|glpat|xox[a-z]|akia)[-_]", re.IGNORECASE
)
_HOST = re.compile(
    r"\.(?:local|lan|home|internal|localdomain|ts\.net)\.?(?![a-z0-9])", re.IGNORECASE
)
_HOME = re.compile(r"(?:^|[\\/])(?:home|users)[\\/]+[^\\/]+[\\/ ]*$", re.IGNORECASE)
_JOINERS = re.compile(r"[-_.]")
_HOST_WORD: Final = 5
"""A shorter host name could be a part of the name of any program."""
_ARGUMENTS = re.compile(
    r"""\s+(?=-{1,2}[^\s-]|["'/~]|\.{1,2}[\\/]|[A-Za-z]:[\\/]|\S*[=@:]|"""
    r"""\S*\.(?:py|js|mjs|cjs|ts|sh|rb|pl|jar|gguf|bin|safetensors|json|toml|ya?ml|txt|conf)"""
    r"""(?:\s|$))""",
    re.IGNORECASE,
)
_SEPARATOR = re.compile(r"[\\/]")
_NOT_ALLOWED = re.compile(r"[^A-Za-z0-9 ._+()-]")
_LONG_NAMES: Final = frozenset({"lm studio", "virtual machine service"})
_PROGRAM_WORDS: Final = frozenset(
    {
        "app",
        "bun",
        "cargo",
        "clang",
        "code",
        "colima",
        "deno",
        "docker",
        "gcc",
        "jest",
        "lima",
        "llama",
        "machine",
        "make",
        "mlx",
        "mlx_lm",
        "model",
        "ninja",
        "node",
        "ollama",
        "pytest",
        "python",
        "qemu",
        "rustc",
        "server",
        "service",
        "studio",
        "virtual",
        "vitest",
        "vllm",
    }
)


def _words(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])")


_KIND_PATTERNS: Final[tuple[tuple[ProgramKind, re.Pattern[str]], ...]] = (
    ("test_runner", _words(r"pytest|py\.test|xdist|jest|vitest")),
    ("model_server", _words(r"llama-server|ollama|vllm|lm studio|mlx")),
    (
        "vm",
        _words(
            r"lima|limactl|colima|qemu|vmmem|vmmemwsl|virtual machine service|"
            r"com\.apple\.virtualization|docker|vfkit|krunkit"
        ),
    ),
    ("node", _words(r"node|bun|deno")),
    (
        "compiler",
        re.compile(
            r"(?<![a-z0-9])(?:rustc|cargo|clang|gcc|cc1|cc1plus|ninja|swift-frontend|tsc)"
            r"(?![a-z0-9])|(?<![a-z0-9])g\+\+|^(?:ld|make|cl|link)$"
        ),
    ),
)


@lru_cache(maxsize=1)
def _private_words() -> frozenset[str]:
    found: list[str] = []
    for read in (getpass.getuser, lambda: Path.home().name):
        try:
            found.append(read())
        except (OSError, KeyError, RuntimeError, ImportError):
            continue
    with suppress(OSError):
        host = socket.gethostname().partition(".")[0]
        if len(host) >= _HOST_WORD:
            found.append(host)
    return frozenset(word.lower() for word in found)


def _is_secret_like(text: str) -> bool:
    joined = _JOINERS.sub("", text)
    return any(
        len(part) >= 24 and sum(letter.isdigit() for letter in part) >= 3 for part in joined.split()
    )


def _reveals(text: str, private: frozenset[str] | None) -> bool:
    """Whether ``text`` could name a user, a machine or a secret."""
    if "@" in text or "=" in text or _is_secret_like(text):
        return True
    if any(pattern.search(text) for pattern in (_ADDRESS, _BLOB, _KEY, _HOST)):
        return True
    lowered = text.lower()
    words = _private_words() if private is None else private
    return any(
        len(word) >= 3 and word.lower() not in _PROGRAM_WORDS and word.lower() in lowered
        for word in words
    )


def program_name(raw: object, private: frozenset[str] | None = None) -> str:
    """The plain name of a program, or ``hidden`` if that cannot be had safely."""
    if not isinstance(raw, str):
        return _HIDDEN
    command = _ARGUMENTS.split(raw.strip()[:4096], maxsplit=1)[0]
    words = command.split()
    if len(words) > 1 and not _SEPARATOR.search(words[0]):
        cut = next((i for i, word in enumerate(words) if _SEPARATOR.search(word)), None)
        if cut is not None:
            command = " ".join(words[:cut])
    if _HOME.search(command):
        return _HIDDEN
    base = _SEPARATOR.split(command.rstrip("\\/ "))[-1].strip()
    words = base.split()
    titled = all(word[0].isupper() or word[0] == "(" for word in words)
    if len(words) > 1 and not titled and base.lower() not in _LONG_NAMES:
        base = words[0]
    name = _NOT_ALLOWED.sub("", base).strip()
    if not name or _reveals(base, private) or _reveals(name, private):
        return _HIDDEN
    command_line = _SEPARATOR.search(raw) and len(raw.split()) > 1
    if command_line and name.lower() not in _LONG_NAMES and not _is_known(name):
        return _HIDDEN
    return name[:_MAX_NAME].strip()


def _is_known(name: str) -> bool:
    lowered = name.lower().removesuffix(".exe")
    return any(pattern.fullmatch(lowered) for _, pattern in _KIND_PATTERNS)


def kind_of(name: str) -> ProgramKind:
    lowered = name.lower().removesuffix(".exe")
    for kind, pattern in _KIND_PATTERNS:
        if pattern.search(lowered):
            return kind
    return "other"


@dataclass(frozen=True, slots=True)
class Start:
    at: float
    boot: str | None
    platform: str


@dataclass(frozen=True, slots=True)
class Stop:
    at: float
    boot: str | None
    platform: str


@dataclass(frozen=True, slots=True)
class Sample:
    """One sample; what was not measured, or could not be read, is ``None``."""

    at: float
    boot: str | None
    platform: str
    mem_total_bytes: int | None = None
    mem_available_bytes: int | None = None
    swap_total_bytes: int | None = None
    swap_used_bytes: int | None = None
    swapfiles: int | None = None
    swapout_bytes_per_s: float | None = None
    compressor_segments_used: int | None = None
    compressor_segments_limit: int | None = None
    compressor_bytes: int | None = None
    disk_free_bytes: int | None = None
    disk_total_bytes: int | None = None
    commit_limit_bytes: int | None = None
    commit_available_bytes: int | None = None
    psi_some_avg10: float | None = None
    psi_full_avg10: float | None = None
    pressure: PressureLevel | None = None
    compressor_share: float | None = None
    """Percent of the segments, where the log has no counts."""
    refusing: bool | None = None
    signals_refusing: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Program:
    name: str
    kind: ProgramKind
    processes: int
    rss_bytes: int


@dataclass(frozen=True, slots=True)
class Programs:
    at: float
    boot: str | None
    platform: str
    programs: tuple[Program, ...]


@dataclass(frozen=True, slots=True)
class Decision:
    """A decision record; ``reasons`` are already plain words."""

    at: float
    boot: str | None
    platform: str
    event: str
    decision: str | None = None
    reasons: tuple[str, ...] = ()
    figures: tuple[tuple[str, int | float], ...] = ()


Record = Start | Stop | Sample | Programs | Decision


@dataclass(frozen=True, slots=True)
class LogRead:
    records: tuple[Record, ...]
    """Oldest first."""
    unreadable_lines: int
    missing: bool
    failed: bool


def _number(value: object, most: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not 0 <= value <= most:
        return None
    return float(value)


def _whole(value: object, most: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= most:
        return None
    return value


_T = TypeVar("_T")


class _Fields:
    """The fields of one line. ``bad`` once any of them could not be used."""

    def __init__(self, data: dict[str, Any], private: frozenset[str] | None) -> None:
        self.data = data
        self.private = private
        self.bad = False

    def take(self, name: str, convert: Callable[[object], _T | None]) -> _T | None:
        value = self.data.get(name)
        if value is None:
            return None
        converted = convert(value)
        self.bad |= converted is None
        return converted

    def bytes_(self, name: str) -> int | None:
        return self.take(name, lambda value: _whole(value, MAX_BYTES))

    def count(self, name: str) -> int | None:
        return self.take(name, lambda value: _whole(value, _MAX_COUNT))

    def rate(self, name: str) -> float | None:
        return self.take(name, lambda value: _number(value, _MAX_RATE))

    def percent(self, name: str) -> float | None:
        return self.take(name, lambda value: _number(value, 100))


def _pressure(value: object) -> PressureLevel | None:
    return next((level for level in _LEVELS if level == value), None)


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


_WORDS: Final = {
    "level": "memory pressure",
    "pressure": "memory pressure",
    "segments": "compressor segments",
    "compressor": "compressor segments",
    "swapfiles": "swap files",
    "swap": "swap",
    "swapouts": "swapping out",
    "disk": "free disk",
    "heavy": "heavy work",
}


def _plain(code: object, private: frozenset[str] | None) -> str | None:
    """A short code in plain words; ``None`` for anything else."""
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return None
    if code in _WORDS:
        return _WORDS[code]
    if _reveals(code, private):
        return None
    return code.replace("_", " ").replace(".", " ")


def _codes(value: object) -> list[object] | None:
    return value[:_MAX_LIST] if isinstance(value, list) else None


def _sample(fields: _Fields, at: float, boot: str | None, platform: str) -> Sample:
    signals = fields.take("signals_refusing", _codes) or []
    words = [_plain(code, fields.private) or _NOT_SHOWN for code in signals]
    return Sample(
        at,
        boot,
        platform,
        mem_total_bytes=fields.bytes_("mem_total_bytes"),
        mem_available_bytes=fields.bytes_("mem_available_bytes"),
        swap_total_bytes=fields.bytes_("swap_total_bytes"),
        swap_used_bytes=fields.bytes_("swap_used_bytes"),
        swapfiles=fields.count("swapfiles"),
        swapout_bytes_per_s=fields.rate("swapout_bytes_per_s"),
        compressor_segments_used=fields.count("compressor_segments_used"),
        compressor_segments_limit=fields.count("compressor_segments_limit"),
        compressor_bytes=fields.bytes_("compressor_bytes"),
        disk_free_bytes=fields.bytes_("disk_free_bytes"),
        disk_total_bytes=fields.bytes_("disk_total_bytes"),
        commit_limit_bytes=fields.bytes_("commit_limit_bytes"),
        commit_available_bytes=fields.bytes_("commit_available_bytes"),
        psi_some_avg10=fields.percent("psi_some_avg10"),
        psi_full_avg10=fields.percent("psi_full_avg10"),
        pressure=fields.take("pressure", _pressure),
        refusing=fields.take("refusing", _flag),
        signals_refusing=tuple(dict.fromkeys(words))[:_MAX_REASONS],
    )


def _program(item: object, private: frozenset[str] | None) -> Program | None:
    if not isinstance(item, dict):
        return None
    processes = _whole(item.get("count"), _MAX_COUNT)
    rss = _whole(item.get("rss_bytes"), MAX_BYTES)
    if processes is None or rss is None or not isinstance(item.get("name"), str):
        return None
    name = program_name(item["name"], private)
    given = item.get("kind")
    kind = next((kind for kind in _KINDS if kind == given), None) or kind_of(name)
    return Program(name, kind, processes, rss)


def _merged(programs: Iterable[Program]) -> tuple[Program, ...]:
    """Same names as one, the largest first, at most ``MAX_PROGRAMS``."""
    merged: dict[str, Program] = {}
    for item in sorted(programs, key=lambda program: -program.rss_bytes):
        known = merged.get(item.name)
        merged[item.name] = (
            item
            if known is None
            else Program(
                known.name,
                known.kind,
                min(known.processes + item.processes, _MAX_COUNT),
                min(known.rss_bytes + item.rss_bytes, MAX_BYTES),
            )
        )
    largest = sorted(merged.values(), key=lambda program: (-program.rss_bytes, program.name))
    return tuple(largest[:MAX_PROGRAMS])


def program_views(programs: Iterable[Program]) -> tuple[ProgramView, ...]:
    """The programs as an answer shows them: merged, largest first, at most ``MAX_PROGRAMS``."""
    return tuple(
        ProgramView(name=p.name, kind=p.kind, processes=p.processes, rss_bytes=p.rss_bytes)
        for p in _merged(programs)
    )


def _programs(fields: _Fields, at: float, boot: str | None, platform: str) -> Programs | None:
    items = fields.data.get("processes")
    if not isinstance(items, list):
        return None
    read = [_program(item, fields.private) for item in items[:_MAX_LIST]]
    fields.bad |= None in read
    return Programs(at, boot, platform, _merged(filter(None, read)))


def _figures(fields: _Fields) -> tuple[tuple[str, int | float], ...]:
    found: list[tuple[str, int | float]] = []
    for name, value in fields.data.items():
        if len(found) == _MAX_FIGURES:
            break
        if (
            name in _ENVELOPE
            or not _FIGURE.fullmatch(name)
            or _SECRET_KEY.search(name)
            or _reveals(name, fields.private)
            or isinstance(value, bool)
            or not isinstance(value, int | float)
        ):
            continue
        if -MAX_BYTES <= value <= MAX_BYTES:
            found.append((name, value))
        else:
            fields.bad = True
    return tuple(found)


def _decision(fields: _Fields, at: float, boot: str | None, platform: str) -> Decision | None:
    event = fields.data.get("event")
    if not isinstance(event, str) or not _EVENT.fullmatch(event):
        return None
    if event not in _TITLES and _reveals(event, fields.private):
        return None
    codes = list(fields.take("signals", _codes) or [])
    if fields.data.get("reason") is not None:
        codes.append(fields.data["reason"])
    reasons = dict.fromkeys(_plain(code, fields.private) or _NOT_SHOWN for code in codes)
    return Decision(
        at,
        boot,
        platform,
        event,
        decision=_plain(fields.data.get("decision"), fields.private),
        reasons=tuple(reasons)[:_MAX_REASONS],
        figures=_figures(fields),
    )


def _dropped(fields: _Fields, at: float, boot: str | None, platform: str) -> Decision:
    count = fields.count("count")
    figures = () if count is None else (("count", count),)
    return Decision(at, boot, platform, "recorder.dropped", figures=figures)


_READERS: Final[dict[str, Callable[[_Fields, float, str | None, str], Record | None]]] = {
    "start": lambda _, at, boot, platform: Start(at, boot, platform),
    "stop": lambda _, at, boot, platform: Stop(at, boot, platform),
    "sample": _sample,
    "programs": _programs,
    "decision": _decision,
    "dropped": _dropped,
    "off": lambda _, at, boot, platform: Decision(at, boot, platform, _OFF),
}


def _refuse(constant: str) -> float:
    raise ValueError(f"not a finite number: {constant}")


def _object(line: bytes, most: int = _MAX_LINE) -> dict[str, Any] | None:
    if len(line) > most:
        return None
    try:
        data = json.loads(line.decode("utf-8"), parse_constant=_refuse)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _time(value: object) -> float | None:
    """Unix seconds from a number or from an ISO 8601 time in UTC."""
    if not isinstance(value, str):
        return _number(value, _MAX_AT)
    if not _UTC_TIME.fullmatch(value):
        return None
    try:
        return _number(datetime.fromisoformat(value).timestamp(), _MAX_AT)
    except (ValueError, OverflowError):
        return None


def _parse(line: bytes, private: frozenset[str] | None) -> tuple[Record | None, bool]:
    """The record of a host line, and whether anything of the line could not be used."""
    data = _object(line)
    if data is None or type(data.get("v")) is not int or data["v"] != 1:
        return None, True
    kind, boot, platform = data.get("kind"), data.get("boot"), data.get("platform")
    at = _time(data.get("at"))
    if (
        not isinstance(kind, str)
        or kind not in _READERS
        or at is None
        or not (boot is None or (isinstance(boot, str) and _BOOT.fullmatch(boot)))
        or not (platform is None or isinstance(platform, str))
    ):
        return None, True
    fields = _Fields(data, private)
    record = _READERS[kind](fields, at, boot, _PLATFORMS.get(platform or "", "other"))
    return record, record is None or fields.bad


def _guard_sample(fields: _Fields, at: float) -> list[Record]:
    """The figures of the host and the largest trees of a sample of the guard."""
    sample = Sample(
        at,
        None,
        "other",
        mem_total_bytes=fields.bytes_("total_bytes"),
        mem_available_bytes=fields.bytes_("available_bytes"),
        swap_used_bytes=fields.bytes_("swap_used_bytes"),
        disk_free_bytes=fields.bytes_("swap_disk_free_bytes"),
        commit_available_bytes=fields.bytes_("commit_available_bytes"),
        compressor_share=fields.percent("compressor_percent"),
        psi_some_avg10=fields.percent("psi_some_percent"),
        psi_full_avg10=fields.percent("psi_full_percent"),
        pressure=_pressure(fields.data.get("level")),
    )
    trees = fields.take("trees", _codes)
    if trees is None:
        return [sample]
    items = [
        {
            "name": tree.get("name"),
            "kind": tree.get("kind"),
            "count": tree.get("processes"),
            "rss_bytes": tree.get("memory_bytes"),
        }
        for tree in trees
        if isinstance(tree, dict)
    ]
    read = [_program(item, fields.private) for item in items]
    fields.bad |= None in read or len(items) < len(trees)
    return [sample, Programs(at, None, "other", _merged(filter(None, read)))]


def _guard_decision(fields: _Fields, at: float, kind: str) -> list[Record]:
    """Of an entry only the event, ``workers`` and ``ok``; its reason is free text."""
    event = fields.data.get("event")
    if not isinstance(event, str) or event not in _GUARD_EVENTS[kind]:
        fields.bad = True
        return []
    figures: list[tuple[str, int | float]] = []
    workers, ok = fields.count("workers"), fields.take("ok", _flag)
    if workers is not None:
        figures.append(("workers", workers))
    if ok is not None:
        figures.append(("ok", int(ok)))
    reasons = () if fields.data.get("reason") is None else (_NOT_SHOWN,)
    return [Decision(at, None, "other", event, reasons=reasons, figures=tuple(figures))]


def _parse_guard(line: bytes, private: frozenset[str] | None) -> tuple[list[Record], bool]:
    """The records of a line of the guard's log, and whether anything of it could not be used."""
    data = _object(line, _MAX_GUARD_LINE)
    if data is None:
        return [], True
    kind, at = data.get("kind"), _time(data.get("at"))
    if not isinstance(kind, str) or at is None:
        return [], True
    fields = _Fields(data, private)
    records: list[Record] = []
    if kind in _GUARD_EVENTS:
        records = _guard_decision(fields, at, kind)
    elif kind == "sample":
        records = _guard_sample(fields, at)
    elif kind == "level":
        level = _pressure(data.get("level"))
        if level is not None:
            records = [Decision(at, None, "other", f"level.{level}")]
    elif kind == "start":
        records = [Start(at, None, "other")]
    elif kind == "stop":
        records = [Stop(at, None, "other")]
    elif kind not in _GUARD_IGNORED:
        fields.bad = True
    return records, fields.bad


def _regular(paths: Iterable[Path]) -> list[tuple[Path, os.stat_result]]:
    """Those of ``paths`` that are regular files. Any error but "not found" is raised."""
    found: list[tuple[Path, os.stat_result]] = []
    for path in paths:
        try:
            status = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(status.st_mode):
            found.append((path, status))
    return found


def _log_files(directory: Path) -> list[tuple[Path, os.stat_result]]:
    """The regular log files, newest first. Raises ``OSError`` if they cannot be listed."""
    numbered = sorted(
        (int(match[1] or 0), path)
        for path in directory.iterdir()
        if (match := _FILE_NAME.fullmatch(path.name))
    )
    return _regular(path for _, path in numbered)


def signature(
    directory: Path, *, guard: Path | None = None
) -> tuple[tuple[str, int, int], ...] | None:
    """Name, size and time of each file; ``None`` if they cannot be listed."""
    try:
        try:
            files = _log_files(directory)
        except FileNotFoundError:
            files = []
        if guard is not None:
            files += _regular(guard / name for name in _GUARD_FILES)
    except OSError:
        return None
    return tuple((path.name, status.st_size, status.st_mtime_ns) for path, status in files)


def _read_tail(path: Path, budget: int) -> tuple[bytes, tuple[int, int] | None, bool] | None:
    """At most the last ``budget`` bytes, the file's identity and whether its start was cut.

    ``None`` for anything that is not a regular file.
    """
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        status = os.fstat(file.fileno())
        if not stat.S_ISREG(status.st_mode):
            return None
        cut = status.st_size > budget
        if cut:
            file.seek(status.st_size - budget - 1)
        data = file.read(budget + 1 if cut else budget)
    identity = (status.st_dev, status.st_ino) if status.st_ino else None
    return data, identity, cut


def _newest_chunks(
    files: Sequence[tuple[Path, os.stat_result]], max_bytes: int
) -> tuple[list[bytes], int, bool]:
    """Contents newest first, the lines lost to the budget, and whether a file failed."""
    chunks: list[bytes] = []
    seen: set[tuple[int, int]] = set()
    lost, failed, left = 0, False, max_bytes
    for path, _ in files:
        if left <= 0:
            break
        try:
            read = _read_tail(path, left)
        except FileNotFoundError:
            continue
        except OSError:
            failed = True
            continue
        if read is None or read[1] in seen:
            continue
        data, identity, cut = read
        if identity is not None:
            seen.add(identity)
        if cut:
            partial, _, data = data.partition(b"\n")
            lost += bool(partial)
        left -= len(data)
        chunks.append(data)
        if cut:
            break
    return chunks, lost, failed


def _lines(chunks: Sequence[bytes]) -> Iterable[bytes]:
    """Oldest first, without the empty ones."""
    for chunk in reversed(chunks):
        yield from (line for line in chunk.split(b"\n") if line.strip())


def _place(record: Record) -> tuple[int, float]:
    """A start stays first and a stop last, however the clock was set in between."""
    return (0 if isinstance(record, Start) else 2 if isinstance(record, Stop) else 1), record.at


def _in_order(records: Iterable[Record]) -> list[Record]:
    """By time within each run, and in file order across runs, whatever the clock did."""
    ordered: list[Record] = []
    for run in _segments(records):
        ordered.extend(sorted(run, key=_place))
    return ordered


def _segments(records: Iterable[Record]) -> list[list[Record]]:
    segments: list[list[Record]] = []
    last: Record | None = None
    boot: str | None = None
    for record in records:
        if (
            last is None
            or isinstance(record, Start)
            or isinstance(last, Stop)
            or (boot is not None and record.boot is not None and record.boot != boot)
        ):
            segments.append([])
            boot = None
        segments[-1].append(record)
        boot = boot or record.boot
        last = record
    return segments


def _between_runs(records: Iterable[Record]) -> Iterable[Record]:
    """Without what lies after a stop and before the next start."""
    stopped = False
    for record in records:
        if isinstance(record, Start):
            stopped = False
        if not stopped:
            yield record
        stopped = stopped or isinstance(record, Stop)


def _joined(host: Sequence[Record], guard: Sequence[Record]) -> list[Record]:
    """The host log with the decisions and programs of the guard, each in its run by time.

    Without any record of the host, the guard's log alone makes the runs.
    """
    if not host:
        return _in_order(_between_runs(guard))
    segments = _segments(_in_order(host))
    starts = [min(record.at for record in segment) for segment in segments]
    earliest = list(accumulate(reversed(starts), min))[::-1]
    added: list[list[Record]] = [[] for _ in segments]
    for record in guard:
        if not isinstance(record, Decision | Programs):
            continue
        index = bisect_right(earliest, record.at) - 1
        if index < 0:
            continue
        last = segments[index][-1]
        if not (isinstance(last, Stop) and record.at > last.at):
            added[index].append(record)
    return [
        record
        for segment, more in zip(segments, added, strict=True)
        for record in sorted([*segment, *more], key=_place)
    ]


def _read_host(directory: Path, max_bytes: int, private: frozenset[str] | None) -> LogRead:
    try:
        chunks, unreadable, failed = _newest_chunks(_log_files(directory), max_bytes)
    except FileNotFoundError:
        return LogRead((), 0, missing=True, failed=False)
    except OSError:
        return LogRead((), 0, missing=False, failed=True)
    records: list[Record] = []
    for line in _lines(chunks):
        record, bad = _parse(line, private)
        unreadable += bad
        if record is not None:
            records.append(record)
    return LogRead(tuple(records), unreadable, missing=False, failed=failed)


def _read_guard(state_dir: Path, max_bytes: int, private: frozenset[str] | None) -> LogRead:
    try:
        files = _regular(state_dir / name for name in _GUARD_FILES)
    except OSError:
        return LogRead((), 0, missing=False, failed=True)
    chunks, unreadable, failed = _newest_chunks(files, max_bytes)
    records: list[Record] = []
    for line in _lines(chunks):
        found, bad = _parse_guard(line, private)
        unreadable += bad
        records.extend(found)
    return LogRead(tuple(records), unreadable, missing=not files, failed=failed)


def read_log(
    directory: Path,
    *,
    guard: Path | None = None,
    max_bytes: int = MAX_BYTES_READ,
    private: frozenset[str] | None = None,
) -> LogRead:
    """Read the newest ``max_bytes`` of each log. Never raises for what the files hold.

    ``directory`` holds the host log, ``guard`` is the state directory with the guard's.
    ``missing`` is about the host log.
    """
    host = _read_host(directory, max_bytes, private)
    other = (
        LogRead((), 0, missing=True, failed=False)
        if guard is None
        else _read_guard(guard, max_bytes, private)
    )
    return LogRead(
        tuple(_joined(host.records, other.records)),
        host.unreadable_lines + other.unreadable_lines,
        missing=host.missing,
        failed=host.failed or other.failed,
    )


def boot_hash(boot_id: str) -> str:
    """How the log names a boot."""
    return hashlib.sha256(boot_id.encode()).hexdigest()[:16]


def _newest_lines(path: Path) -> list[bytes]:
    """The lines at the end of a file, newest first; none if it is not there."""
    try:
        if not _regular((path,)):
            return []
        read = _read_tail(path, _LATEST_BYTES)
    except FileNotFoundError:
        return []
    if read is None:
        return []
    data, _, cut = read
    if cut:
        data = data.partition(b"\n")[2]
    return [line for line in reversed(data.split(b"\n")) if line.strip()]


def _latest_host(
    directory: Path, boot: str, private: frozenset[str] | None
) -> tuple[Sample | None, Programs | None]:
    sample: Sample | None = None
    programs: Programs | None = None
    for name in ("host.jsonl", "host.1.jsonl"):
        for line in _newest_lines(directory / name):
            record = _parse(line, private)[0]
            if record is None or record.boot != boot:
                continue
            if sample is None and isinstance(record, Sample):
                sample = record
            elif programs is None and isinstance(record, Programs):
                programs = record
            if sample is not None and programs is not None:
                break
        if sample is not None:
            break
    return sample, programs


def _latest_trees(state_dir: Path, private: frozenset[str] | None) -> Programs | None:
    for name in _GUARD_FILES:
        for line in _newest_lines(state_dir / name):
            for record in _parse_guard(line, private)[0]:
                if isinstance(record, Programs):
                    return record
    return None


def latest(
    directory: Path,
    boot: str | None,
    *,
    guard: Path | None = None,
    private: frozenset[str] | None = None,
) -> tuple[Sample | None, Programs | None]:
    """The newest sample and programs of the boot with hash ``boot``, from the end of the logs.

    ``host.1.jsonl`` is read only if ``host.jsonl`` has no such sample. With ``guard``, the state
    directory, the newest trees of the guard stand in if the host log has no fresher programs;
    they name no boot, so their ``at`` says how old they are. A missing log gives
    ``(None, None)``; any other ``OSError`` is raised.
    """
    if boot is None:
        return None, None
    sample, programs = _latest_host(directory, boot, private)
    trees = None if guard is None else _latest_trees(guard, private)
    if trees is not None and (programs is None or trees.at > programs.at):
        programs = trees
    return sample, programs


@dataclass(frozen=True, slots=True)
class Run:
    """One run of the daemon."""

    id: int
    records: tuple[Record, ...]

    @property
    def started_at(self) -> float:
        return min(record.at for record in self.records)

    @property
    def last_at(self) -> float:
        return max(record.at for record in self.records)

    @property
    def boot(self) -> str | None:
        return next((record.boot for record in self.records if record.boot), None)

    @property
    def platform(self) -> str:
        found = (record.platform for record in self.records if record.platform != "other")
        return next(found, "other")

    @property
    def stopped(self) -> bool:
        return isinstance(self.records[-1], Stop)

    @property
    def switched_off(self) -> bool:
        """Whether the recorder was switched off, and no figure came after that."""
        last = next(
            (
                record
                for record in reversed(self.records)
                if isinstance(record, Sample)
                or (isinstance(record, Decision) and record.event == _OFF)
            ),
            None,
        )
        return isinstance(last, Decision)

    @property
    def samples(self) -> tuple[Sample, ...]:
        return tuple(record for record in self.records if isinstance(record, Sample))

    @property
    def programs(self) -> tuple[Programs, ...]:
        return tuple(record for record in self.records if isinstance(record, Programs))

    @property
    def worst(self) -> PressureLevel | None:
        levels = [sample.pressure for sample in self.samples if sample.pressure]
        return max(levels, key=_LEVELS.index, default=None)


def split_runs(records: Sequence[Record]) -> tuple[Run, ...]:
    """The newest ``MAX_RUNS``, oldest first.

    An ``id`` is the time of the first record in milliseconds, made unique.
    """
    runs: list[Run] = []
    taken: set[int] = set()
    for segment in _segments(records)[-MAX_RUNS:]:
        number = int(segment[0].at * 1000)
        while number in taken:
            number += 1
        taken.add(number)
        runs.append(Run(number, tuple(segment)))
    return tuple(runs)


def run_end(run: Run, following: Run | None, *, now: float, boot: str | None) -> RunEnd:
    """How ``run`` ended. ``boot`` is the hash of the current boot."""
    if run.stopped:
        return "clean"
    if run.switched_off or run.boot is None:
        return "unknown"
    if following is not None:
        if following.boot is None:
            return "unknown"
        return "computer" if following.boot != run.boot else "daemon"
    if boot is not None and run.boot != boot:
        return "computer"
    recent = now - run.last_at <= RUNNING_WITHIN_S
    return "running" if boot is not None and recent else "unknown"


@dataclass(frozen=True, slots=True)
class Event:
    at: float
    code: str
    title: str
    tone: Tone
    decision: str | None = None
    reasons: tuple[str, ...] = ()
    figures: dict[str, int | float] = field(default_factory=dict)


_TITLES: Final[dict[str, tuple[str, Tone]]] = {
    "guard.refuse": ("New work is refused", "critical"),
    "guard.clear": ("New work is allowed again", "good"),
    "admission_denied": ("A start was denied", "critical"),
    "ticket_refused": ("A request for room was refused", "critical"),
    "stop": ("A workload was told to stop", "critical"),
    "throttled": ("Work was slowed down", "warning"),
    "deprioritise": ("Work was given a lower priority", "warning"),
    "pause": ("Work was paused", "warning"),
    "eviction": ("A workload was evicted", "warning"),
    "ticket_waiting": ("A request is waiting for room", "warning"),
    "resume": ("Work was resumed", "good"),
    "restore": ("Work was given its priority back", "good"),
    "ticket_granted": ("A request for room was granted", "info"),
    "ticket_ended": ("A request for room ended", "info"),
    "lease.acquire": ("A lease was taken", "info"),
    "lease.renew": ("A lease was renewed", "info"),
    "lease.release": ("A lease was released", "info"),
    "lease.expire": ("A lease expired", "info"),
    "reservation.create": ("Memory was reserved", "info"),
    "reservation.attribute": ("A reservation was given its program", "info"),
    "reservation.attribute_refused": ("The program of a reservation was refused", "info"),
    "reservation.renew": ("A reservation was renewed", "info"),
    "reservation.release": ("A reservation was released", "info"),
    "reservation.expire": ("A reservation expired", "info"),
    "workload.reserved": ("Memory was set aside for a workload", "info"),
    "workload.starting": ("A workload is starting", "info"),
    "workload.ready": ("A workload is ready", "info"),
    "workload.breached": ("A process escaped its workload", "critical"),
    "workload.stopping": ("A workload is stopping", "info"),
    "workload.stopped": ("A workload stopped", "info"),
    "workload.failed": ("A workload failed", "critical"),
    "workload.start_failed": ("A workload failed to start", "critical"),
    "drain.begin": ("A drain began", "info"),
    "drain.end": ("A drain ended", "info"),
    "optimise.reclaim": ("Optimise freed memory", "info"),
    "optimise.settings": ("Optimise settings changed", "info"),
    "ownership.settings": ("Ownership settings changed", "info"),
    "settings.advanced": ("Advanced settings changed", "info"),
    "level.warning": ("The guard saw memory pressure at warning", "warning"),
    "level.critical": ("The guard saw memory pressure at critical", "critical"),
    "level.normal": ("The guard saw memory pressure at normal", "good"),
    "recorder.dropped": ("Some records were lost", "info"),
    _OFF: ("The recorder was switched off", "info"),
}


def _titled(code: str) -> tuple[str, Tone]:
    known = _TITLES.get(code)
    if known:
        return known
    tone: Tone = "critical" if code.endswith(".failed") else "info"
    words = code.replace("_", " ").replace(".", " ").strip()
    return words[:1].upper() + words[1:], tone


def compressor_percent(sample: Sample) -> float | None:
    used, limit = sample.compressor_segments_used, sample.compressor_segments_limit
    if used is None or not limit:
        return sample.compressor_share
    return min(100.0, 100 * used / limit)


_PRESSURE_MARKS: Final[dict[PressureLevel, tuple[str, Tone]]] = {
    "normal": ("Memory pressure is normal again", "good"),
    "warning": ("Memory pressure rose to warning", "warning"),
    "critical": ("Memory pressure became critical", "critical"),
}


def _pressure_events(samples: Sequence[Sample]) -> list[Event]:
    events: list[Event] = []
    before = 0
    for sample in samples:
        if sample.pressure is None:
            continue
        level = _LEVELS.index(sample.pressure)
        if level > before or level == 0 < before:
            title, tone = _PRESSURE_MARKS[sample.pressure]
            events.append(Event(sample.at, f"pressure.{sample.pressure}", title, tone))
        before = level
    return events


def _compressor_events(samples: Sequence[Sample]) -> list[Event]:
    marks: tuple[tuple[float, str, str, Tone], ...] = (
        (COMPRESSOR_HIGH, "compressor.high", "Compressor segments are above 80%", "warning"),
        (COMPRESSOR_FULL, "compressor.full", "Compressor segments are above 95%", "critical"),
    )
    events: list[Event] = []
    marked: set[str] = set()
    for sample in samples:
        percent = compressor_percent(sample)
        if percent is None:
            continue
        for threshold, code, title, tone in marks:
            if percent >= threshold and code not in marked:
                marked.add(code)
                figures: dict[str, int | float] = {"compressor_percent": round(percent, 1)}
                events.append(Event(sample.at, code, title, tone, figures=figures))
            elif percent < threshold - HYSTERESIS:
                marked.discard(code)
    return events


def _swapfile_events(samples: Sequence[Sample]) -> list[Event]:
    """A mark when swap files appear, then each time their count doubled since the last mark."""
    events: list[Event] = []
    marked: int | None = None
    for sample in samples:
        count = sample.swapfiles
        if count is None:
            continue
        if marked is None or count == 0:
            marked = count
        elif count >= max(1, 2 * marked):
            figures: dict[str, int | float] = {"before": marked, "after": count}
            events.append(
                Event(sample.at, "swapfiles.grew", "Swap files grew", "warning", figures=figures)
            )
            marked = count
    return events


def _disk_events(samples: Sequence[Sample]) -> list[Event]:
    events: list[Event] = []
    low = False
    for sample in samples:
        free, total = sample.disk_free_bytes, sample.disk_total_bytes
        if free is None or not total:
            continue
        threshold = min(total * DISK_LOW_SHARE, DISK_LOW_BYTES)
        if free < threshold and not low:
            low = True
            figures: dict[str, int | float] = {"disk_free_bytes": free}
            events.append(
                Event(sample.at, "disk.low", "Free disk space is low", "warning", figures=figures)
            )
        elif free > threshold * DISK_REARM:
            low = False
    return events


def _refusing_events(run: Run) -> list[Event]:
    """Changes of ``refusing`` that no decision record tells of."""
    told: dict[str, list[float]] = {"guard.refuse": [], "guard.clear": []}
    for record in run.records:
        if isinstance(record, Decision) and record.event in told:
            told[record.event].append(record.at)
    for times in told.values():
        times.sort()
    events: list[Event] = []
    refusing = False
    for sample in run.samples:
        if sample.refusing is None or sample.refusing == refusing:
            continue
        refusing = sample.refusing
        code = "guard.refuse" if refusing else "guard.clear"
        times = told[code]
        near = bisect_left(times, sample.at - GUARD_DECISION_WITHIN_S)
        if near == len(times) or times[near] > sample.at + GUARD_DECISION_WITHIN_S:
            title, tone = _TITLES[code]
            reasons = sample.signals_refusing if refusing else ()
            events.append(Event(sample.at, code, title, tone, reasons=reasons))
    return events


_DONE: Final = {
    "refuse": "refused",
    "guard.refuse": "refused",
    "admission_denied": "refused",
    "ticket_refused": "refused",
    "admit": "admitted",
    "ticket_admitted": "admitted",
    "ticket_granted": "admitted",
    "deprioritise": "lower priority",
    "throttle": "slowed",
    "throttled": "slowed",
    "pause": "paused",
    "stop": "stopped",
    "resume": "resumed",
    "restore": "restored",
    "evict": "evicted",
    "eviction": "evicted",
}
"""What was done, by the code of an event or of a ``decision``."""


def _done(record: Decision) -> str | None:
    """The ``decision`` of the record, else what its event did; in the past tense if known."""
    if record.decision is None:
        return _DONE.get(record.event)
    return _DONE.get(record.decision.replace(" ", "_"), record.decision)


def _recorded_events(run: Run) -> list[Event]:
    events: list[Event] = []
    for record in run.records:
        if isinstance(record, Start):
            events.append(Event(record.at, "run.started", "The daemon started", "info"))
        elif isinstance(record, Stop):
            events.append(Event(record.at, "run.stopped", "The daemon stopped", "info"))
        elif isinstance(record, Decision):
            title, tone = _titled(record.event)
            events.append(
                Event(
                    record.at,
                    record.event,
                    title,
                    tone,
                    decision=_done(record),
                    reasons=record.reasons,
                    figures=dict(record.figures),
                )
            )
    return events


def run_events(run: Run, end: RunEnd) -> list[Event]:
    """What the run recorded and what its samples show, oldest first."""
    samples = run.samples
    events = [
        *_recorded_events(run),
        *_refusing_events(run),
        *_pressure_events(samples),
        *_compressor_events(samples),
        *_swapfile_events(samples),
        *_disk_events(samples),
    ]
    events.sort(key=lambda event: event.at)
    if end in ("computer", "daemon"):
        later = "The computer restarted" if end == "computer" else "The daemon started again"
        title = f"No clean end was recorded. {later} later"
        events.append(Event(run.last_at, "run.ended", title, "critical"))
    return events


def cap_events(events: Sequence[Event]) -> tuple[list[Event], int]:
    """Drop ``info`` first, then the oldest. Returns what is left and how many were dropped."""
    excess = max(0, len(events) - MAX_EVENTS)
    informative = [index for index, event in enumerate(events) if event.tone == "info"]
    gone = set(informative[:excess])
    kept = [event for index, event in enumerate(events) if index not in gone]
    return kept[max(0, len(kept) - MAX_EVENTS) :], excess


def spread(count: int, most: int) -> list[int]:
    """At most ``most`` indices of ``count``, evenly spread, with the first and last."""
    if count <= most:
        return list(range(count))
    if most < 2:
        return [count - 1][:most]
    return [round(step * (count - 1) / (most - 1)) for step in range(most)]


def _extremes(samples: Sequence[Sample], indices: range) -> set[int]:
    """The samples of a bucket that show its worst: least memory, fullest, most swap."""
    measures: tuple[Callable[[Sample], float | None], ...] = (
        lambda s: None if s.mem_available_bytes is None else -s.mem_available_bytes,
        compressor_percent,
        lambda s: s.swapfiles,
        lambda s: None if s.pressure is None else _LEVELS.index(s.pressure),
    )
    found: set[int] = set()
    for measure in measures:
        values = [(value, -i) for i in indices if (value := measure(samples[i])) is not None]
        if values:
            found.add(-max(values)[1])
    return found


def thin(samples: Sequence[Sample], limit: int) -> list[Sample]:
    """At most ``limit`` (6 or more) samples in order: first, last and each bucket's extremes."""
    if len(samples) <= limit:
        return list(samples)
    buckets = max(1, (limit - 2) // 4)
    inner = len(samples) - 2
    chosen = {0, len(samples) - 1}
    for bucket in range(buckets):
        indices = range(1 + bucket * inner // buckets, 1 + (bucket + 1) * inner // buckets)
        chosen |= _extremes(samples, indices)
    rest = [index for index in range(len(samples)) if index not in chosen]
    chosen.update(rest[i] for i in spread(len(rest), max(0, limit - len(chosen))))
    return [samples[index] for index in sorted(chosen)]
