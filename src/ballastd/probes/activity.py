"""How busy the host is: CPU time and network bytes, as counters since boot.

Shown in the web GUI only; no admission decision uses them. Linux only: what cannot be
read is ``None``, and the GUI then leaves it out.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["HostCounters", "read_host_counters"]


@dataclass(frozen=True, slots=True)
class HostCounters:
    cpu_total: int | None = None
    """Clock ticks of all CPUs together."""
    cpu_idle: int | None = None
    """The part of them spent idle or waiting for a disk."""
    net_received: int | None = None
    """Bytes of all hardware network interfaces."""
    net_sent: int | None = None


def read_host_counters(root: Path = Path("/")) -> HostCounters:
    total, idle = _cpu(root / "proc/stat")
    received, sent = _network(root)
    return HostCounters(total, idle, received, sent)


def _cpu(path: Path) -> tuple[int | None, int | None]:
    """``user`` and ``nice`` already contain guest time, so only the first eight count."""
    try:
        name, *fields = path.read_text("ascii").split("\n", 1)[0].split()
        ticks = [int(field) for field in fields[:8]]
    except (OSError, ValueError):
        return None, None
    if name != "cpu" or len(ticks) < 5:
        return None, None
    return sum(ticks), ticks[3] + ticks[4]


def _network(root: Path) -> tuple[int | None, int | None]:
    """Bridges, tunnels and loopback carry the same bytes again, so they do not count."""
    received = sent = 0
    found = False
    try:
        for line in (root / "proc/net/dev").read_text("ascii").splitlines()[2:]:
            name, _, figures = line.partition(":")
            if (root / "sys/class/net" / name.strip() / "device").exists():
                fields = figures.split()
                received += int(fields[0])
                sent += int(fields[8])
                found = True
    except (OSError, ValueError, IndexError):
        return None, None
    return (received, sent) if found else (None, None)
