"""The programs of a macOS host that use memory, by name, from ``ps``.

Only the command name is ever asked for (``comm``), never the arguments. A process can
still write what it likes there, so every name goes through :func:`safe_name` before it is
shown or logged.
"""

from __future__ import annotations

import getpass
import os
import re
import socket
import subprocess
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final

from ballastd.errors import ProbeError
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.macos_uma import Runner, run_tool
from ballastd.probes.protocol import ProgramUsage

__all__ = ["REDACTED", "ProcessRow", "ProgramList", "parse_programs", "safe_name"]

REDACTED: Final = "[redacted]"
_LONGEST: Final = 48
_PS: Final = ("/bin/ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "rss=")
_COMM: Final = ("-o", "comm=")

_SEPARATOR_RE: Final = re.compile(r"[/\\]")
_OPTION_RE: Final = re.compile(r"(?:^|\s)--?[A-Za-z0-9]")
_SECRET_RES: Final = tuple(
    re.compile(pattern)
    for pattern in (
        r"@",
        r"(?<![0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9])",
        r":[^:]*:",
        r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}",
        r"(?<![A-Za-z0-9])(?=[A-Fa-f]*[0-9])[0-9A-Fa-f]{16,}(?![A-Za-z0-9])",
        r"(?<![0-9])[0-9]{12,}",
        r"(?<![A-Za-z0-9+])(?=[A-Za-z+]*[0-9])(?=[0-9+]*[A-Za-z])[A-Za-z0-9+]{20,}",
        r"(?<![A-Za-z0-9+_-])(?=[A-Za-z0-9+_-]*?[0-9])(?=[A-Za-z0-9+_-]*?[a-z])"
        r"(?=[A-Za-z0-9+_-]*?[A-Z])[A-Za-z0-9+_-]{24,}",
        r"(?<![A-Za-z0-9])(?:sk|ghp|gho|ghs|hf|xox[abpr]|github_pat)[-_][A-Za-z0-9_-]{8,}",
    )
)


@lru_cache(maxsize=1)
def _own_names() -> frozenset[str]:
    """User and host names of this machine. ``gethostname`` asks no DNS server."""
    found: set[str] = set()
    with suppress(OSError, KeyError, ImportError):
        found.add(getpass.getuser())
    with suppress(OSError, RuntimeError):
        found.add(Path.home().name)
    with suppress(OSError):
        host = socket.gethostname()
        found |= {host, host.partition(".")[0]}
    return frozenset(name for name in found if len(name) > 1)


def safe_name(text: str, private: Collection[str] | None = None) -> str:
    """The program name in ``text`` (a command name or a path), or :data:`REDACTED` if it
    could say something personal or secret. ``private`` are words that must not appear; by
    default the user and host names of this machine.

    Only the last part of a path is kept. A process title such as ``name: detail`` keeps
    ``name``. Printable characters only, at most 48 of them. The checks run before the name is
    cut.
    """
    shown = "".join(c for c in text if c.isprintable()).strip().removeprefix("-")
    if "=" in shown or _OPTION_RE.search(shown):
        return REDACTED
    title, colon, _ = shown.partition(": ")
    if colon and not _SEPARATOR_RE.search(title):
        name = title.strip()
    else:
        name = _SEPARATOR_RE.split(shown)[-1].partition(": ")[0].strip()
    words = _own_names() if private is None else private
    if (
        not name
        or any(pattern.search(name) for pattern in _SECRET_RES)
        or any(
            re.search(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", name, re.IGNORECASE)
            for word in words
            if word
        )
    ):
        return REDACTED
    return name[:_LONGEST].rstrip()


@dataclass(frozen=True, slots=True)
class ProcessRow:
    pid: int
    parent: int
    group: int
    rss_bytes: int
    command: str


def parse_programs(text: str) -> tuple[ProcessRow, ...]:
    """``pid ppid pgid rss command`` lines; ``rss`` is in KiB. The command may hold spaces, and
    a process may have given itself an empty one."""
    rows: dict[int, ProcessRow] = {}
    with reading("ps"):
        for line in text.splitlines():
            if not line.strip():
                continue
            pid, parent, group, rss, *command = line.split(maxsplit=4)
            row = ProcessRow(
                count(pid),
                count(parent),
                count(group),
                count(rss) * 1024,
                "".join(command).rstrip(),
            )
            if row.pid in rows:
                raise ValueError("duplicate pid")
            rows[row.pid] = row
        if not rows:
            raise ValueError("no processes")
    return tuple(rows.values())


def _excluded(rows: tuple[ProcessRow, ...], own: int, managed: Collection[int]) -> set[int]:
    """``own``, what ``managed`` names by process or group, and everything those started."""
    children: dict[int, list[int]] = {}
    for row in rows:
        children.setdefault(row.parent, []).append(row.pid)
    waiting = [own, *(r.pid for r in rows if r.pid in managed or r.group in managed)]
    found: set[int] = set()
    while waiting:
        pid = waiting.pop()
        if pid not in found:
            found.add(pid)
            waiting.extend(children.get(pid, ()))
    return found


class ProgramList:
    """``ProgramProbe`` of macOS. Processes are added up by the name that is shown, but those
    whose name is hidden only with others of the very same command."""

    def __init__(self, runner: Runner = subprocess.run, *, own_pid: int | None = None) -> None:
        self._runner = runner
        self._own_pid = os.getpid() if own_pid is None else own_pid

    def read_programs(self, managed: Collection[int] = ()) -> tuple[ProgramUsage, ...]:
        done = run_tool([*_PS, *_COMM], self._runner)
        if done.returncode != 0:
            raise ProbeError(f"ps exited with {done.returncode}")
        rows = parse_programs(done.stdout)
        left_out = _excluded(rows, self._own_pid, managed)
        totals: dict[tuple[str, str], tuple[int, int]] = {}
        for row in rows:
            if row.pid in left_out:
                continue
            name = safe_name(row.command)
            key = (name, row.command if name == REDACTED else "")
            size, processes = totals.get(key, (0, 0))
            totals[key] = (size + row.rss_bytes, processes + 1)
        return tuple(
            ProgramUsage(name=name, rss_bytes=size, processes=processes)
            for (name, _), (size, processes) in sorted(
                totals.items(), key=lambda item: (-item[1][0], item[0])
            )
        )
