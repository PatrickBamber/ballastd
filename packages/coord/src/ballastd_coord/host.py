"""What this computer offers: free memory, priorities, ``systemd`` scopes, ``ballast``."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Final

__all__ = [
    "Ballast",
    "free_memory",
    "lower_priority",
    "own_scope",
    "scope_prefix",
    "set_weight",
    "used_below",
]

_TIMEOUT_S: Final = 10.0
_PAGES: Final = ("Pages free", "Pages inactive", "Pages speculative")


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(  # noqa: S603
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None


def parse_vm_stat(text: str) -> int | None:
    """Free, inactive and speculative pages: what macOS can hand out without swapping much."""
    page = re.search(r"page size of (\d+) bytes", text)
    counts = [re.search(rf"^{name}:\s+(\d+)\.", text, re.MULTILINE) for name in _PAGES]
    if page is None or any(count is None for count in counts):
        return None
    return int(page[1]) * sum(int(count[1]) for count in counts if count is not None)


def free_memory() -> int | None:
    """What the system says is available, in bytes."""
    if sys.platform == "darwin":
        done = _run(["/usr/bin/vm_stat"])
        return None if done is None or done.returncode else parse_vm_stat(done.stdout)
    try:
        text = Path("/proc/meminfo").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    found = re.search(r"^MemAvailable:\s+(\d+) kB$", text, re.MULTILINE)
    return None if found is None else int(found[1]) * 1024


def parse_family(text: str, root: int) -> int:
    """The largest resident memory among the descendants of ``root`` in a list of
    ``pid ppid rss``, in bytes. Not the sum: they can share pages."""
    parents: dict[int, int] = {}
    sizes: dict[int, int] = {}
    for line in text.splitlines():
        cells = line.split()
        if len(cells) == 3 and all(cell.isdigit() for cell in cells):
            pid, parent, kib = map(int, cells)
            parents[pid], sizes[pid] = parent, kib
    largest = 0
    for pid, kib in sizes.items():
        seen: set[int] = set()
        above = parents[pid]
        while above in parents and above != root and above not in seen:
            seen.add(above)
            above = parents[above]
        if above == root:
            largest = max(largest, kib)
    return largest * 1024


def used_below(pid: int) -> int:
    """What the children of a process use, or 0 if that is not known."""
    done = _run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "rss="]) if pid > 0 else None
    return 0 if done is None or done.returncode else parse_family(done.stdout, pid)


def _properties(weight: int, cpus: float | None) -> list[str]:
    options = ["-p", f"CPUWeight={weight}"]
    return options if cpus is None else [*options, "-p", f"CPUQuota={round(cpus * 100)}%"]


def scope_prefix(weight: int, cpus: float | None = None) -> list[str] | None:
    """What to put before a command so that it runs in a scope with this weight.

    ``None`` without a systemd user session that may set it. That is tried with ``true`` first,
    as a failure later could not be told from one of the command.
    """
    if not sys.platform.startswith("linux") or shutil.which("systemd-run") is None:
        return None
    base = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    for options in ([*base, "--expand-environment=no"], base):
        argv = [*options, *_properties(weight, cpus)]
        done = _run([*argv, "--", "true"])
        if done is not None and done.returncode == 0:
            return [*argv, f"--unit=bcoord-{uuid.uuid4().hex}", "--"]
    return None


def own_scope() -> str | None:
    """The scope that ``ballast reserve`` made for this process, if it did."""
    try:
        text = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    name = text.strip().rpartition("/")[2]
    return name if re.fullmatch(r"ballast-reserve-[0-9a-f]+\.scope", name) else None


def set_weight(scope: str, weight: int, cpus: float | None) -> bool:
    options = [option for option in _properties(weight, cpus) if option != "-p"]
    done = _run(["systemctl", "--user", "set-property", "--runtime", scope, *options])
    return done is not None and done.returncode == 0


class Ballast:
    """ballastd, through its own command, which finds the daemon and its token by itself."""

    def __init__(self) -> None:
        self.command = shutil.which("ballast")

    def status(self) -> dict[str, object] | None:
        """``None`` if ballastd is not installed, not running, or does not let this user look."""
        if self.command is None:
            return None
        done = _run([self.command, "status", "--json", "--timeout", "5"])
        if done is None or done.returncode:
            return None
        try:
            data = json.loads(done.stdout)
        except ValueError:
            return None
        return data if isinstance(data, dict) and isinstance(data.get("pools"), list) else None

    def reserve(self, amount: int, label: str, command: Sequence[str]) -> list[str]:
        """Holds the memory while ``command`` runs, and never stops anything else for it."""
        assert self.command is not None  # noqa: S101
        options = ["--no-evict", "--label", label]
        return [self.command, "reserve", str(amount), *options, "--", *command]


def lower_priority() -> None:
    """``nice 19``. Lower than that is not possible, and higher needs root."""
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except OSError:
        return
