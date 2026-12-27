"""What this computer runs: the memory of processes, and ``ballast``."""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from typing import Final

from ballastd_coord import filelock
from ballastd_coord.platforms.base import output

__all__ = ["Ballast", "parse_family", "used_below"]

_BALLAST_TIMEOUT_S: Final = 45.0
"""``ballast`` starts a Python with many modules, which took about 20 s on a loaded Windows
computer. Its own ``--timeout`` bounds only the wait for the daemon. Giving up too early means that
memory is no longer reserved with ballastd, without a word."""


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
    """What the children of a process use, or 0 if that is not known. On Windows it is never
    known, and 0 keeps the whole promise of the job."""
    if filelock.on_windows():
        return 0
    text = output(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "rss="]) if pid > 0 else None
    return 0 if text is None else parse_family(text, pid)


class Ballast:
    """ballastd, through its own command, which finds the daemon and its token by itself."""

    def __init__(self) -> None:
        self.command = shutil.which("ballast")

    def status(self) -> dict[str, object] | None:
        """``None`` if ballastd is not installed, not running, or does not let this user look."""
        if self.command is None:
            return None
        text = output([self.command, "status", "--json", "--timeout", "5"], _BALLAST_TIMEOUT_S)
        if text is None:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
        return data if isinstance(data, dict) and isinstance(data.get("pools"), list) else None

    def reserve(self, amount: int, label: str, command: Sequence[str]) -> list[str]:
        """Holds the memory while ``command`` runs, and never stops anything else for it."""
        assert self.command is not None  # noqa: S101
        options = ["--no-evict", "--label", label]
        return [self.command, "reserve", str(amount), *options, "--", *command]
