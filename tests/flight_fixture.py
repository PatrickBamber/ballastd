"""A made-up recorder log: a 16 GiB Mac that stops without a word after about nine minutes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GIB = 2**30
TICKS = 108
"""Samples of the run that ends badly, one every five seconds."""
_SEGMENTS = 100_000


def boot_hash(boot_id: str) -> str:
    return hashlib.sha256(boot_id.encode()).hexdigest()[:16]


def _time(at: float) -> str | float:
    """As the writer writes it; a time that no writer could have stays a number."""
    if not 0 <= at < 2**32:
        return at
    text = datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def line(kind: str, at: float, boot_id: str | None = "old-boot", **fields: Any) -> str:
    """One line of the host log, without its newline."""
    record = {
        "v": 1,
        "kind": kind,
        "at": _time(at),
        "boot": None if boot_id is None else boot_hash(boot_id),
        "platform": "macos",
    }
    return json.dumps({**fields, **record})


def guard_line(kind: str, at: float, **fields: Any) -> str:
    """One line of the guard's log, without its newline."""
    return json.dumps({"at": at, "kind": kind, **fields})


def write_log(directory: Path, lines: Sequence[str], name: str = "host.jsonl") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes("".join(f"{each}\n" for each in lines).encode())
    return path


def _between(second: float, start: float, end: float, low: float, high: float) -> float:
    share = min(1.0, max(0.0, (second - start) / (end - start)))
    return low + (high - low) * share


def _processes(second: float) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = [
        {"name": "WindowServer", "count": 1, "rss_bytes": int(0.6 * GIB)}
    ]
    if second >= 60:
        llama = int(_between(second, 60, 180, 0.5, 6.0) * GIB)
        found.append({"name": "llama-server", "count": 1, "rss_bytes": llama})
    if second >= 150:
        found.append({"name": "limactl", "count": 3, "rss_bytes": int(4.1 * GIB)})
    if second >= 200:
        each = int(_between(second, 200, 300, 0.2, 1.02) * GIB)
        found.extend({"name": "pytest", "count": 8, "rss_bytes": each} for _ in range(5))
    if second >= 240:
        found.append({"name": "node", "count": 4, "rss_bytes": int(3.1 * GIB)})
    return found


def _sample(second: float) -> dict[str, Any]:
    pressure = "normal" if second < 270 else "warning" if second < 390 else "critical"
    available = _between(second, 60, 420, 9.0, 0.2)
    refusing = second >= 330
    return {
        "mem_total_bytes": 16 * GIB,
        "mem_available_bytes": int(available * GIB),
        "swap_total_bytes": int(_between(second, 250, 530, 0, 12) * GIB),
        "swap_used_bytes": int(_between(second, 250, 530, 0, 11) * GIB),
        "swapfiles": int(_between(second, 250, 530, 0, 12)),
        "compressor_segments_used": int(_between(second, 120, 500, 0.1, 1.0) * _SEGMENTS),
        "compressor_segments_limit": _SEGMENTS,
        "compressor_bytes": int(_between(second, 120, 500, 0.3, 1.5) * GIB),
        "disk_total_bytes": 460 * GIB,
        "disk_free_bytes": int(_between(second, 200, 535, 120, 23) * GIB),
        "pressure": pressure,
        "refusing": refusing,
        "signals_refusing": ["segments"] if refusing else [],
    }


_DECISIONS: dict[int, dict[str, Any]] = {
    330: {"event": "guard.refuse", "signals": ["segments"], "decision": "refuse"},
    360: {"event": "throttled", "signals": ["level"], "reason": "heavy"},
    400: {"event": "pause", "signals": ["swapfiles"]},
    450: {"event": "eviction", "reason": "memory is short on this Mac", "freed_bytes": 6 * GIB},
}


def _bad_run(start: float, boot_id: str) -> list[str]:
    lines = [line("start", start, boot_id, version="0.0.0")]
    for tick in range(TICKS):
        second = tick * 5
        lines.append(line("sample", start + second, boot_id, **_sample(second)))
        if second % 15 == 0:
            lines.append(line("programs", start + second, boot_id, processes=_processes(second)))
        if second in _DECISIONS:
            lines.append(line("decision", start + second + 1, boot_id, **_DECISIONS[second]))
    return lines


_GUARD: tuple[tuple[int, str, dict[str, Any]], ...] = (
    (340, "decision", {"event": "deprioritise", "program": "pytest", "pid": 4100}),
    (405, "decision", {"event": "pause", "program": "pytest", "pid": 4100}),
    (420, "decision", {"event": "resume", "program": "pytest", "pid": 4100}),
    (440, "ticket", {"event": "ticket_refused", "program": "pytest", "workers": 8}),
)


def panic_log(
    directory: Path,
    *,
    now: float,
    boot_id: str = "old-boot",
    gap_s: float = 300.0,
    clean_after: str | None = None,
    guard_log: bool = True,
) -> Path:
    """Write ``host.jsonl``: a run whose last record is ``gap_s`` before ``now``, then torn.

    ``clean_after`` is the boot id of a short run with a clean end that follows it.
    With ``guard_log``, ``guard-log.jsonl`` is written next to ``directory``, as the daemon does
    in its state directory.
    """
    start = now - gap_s - (TICKS - 1) * 5
    if guard_log:
        lines = [
            guard_line(kind, start + second, reason="memory is short", **fields)
            for second, kind, fields in _GUARD
        ]
        write_log(directory.parent, lines, "guard-log.jsonl")
    path = write_log(directory, _bad_run(start, boot_id))
    torn = line("sample", now - gap_s + 5, boot_id, **_sample(540))[:60]
    after = ""
    if clean_after is not None:
        lines = [
            line("start", now - 100, clean_after, version="0.0.0"),
            line("sample", now - 95, clean_after, **_sample(0)),
            line("stop", now - 90, clean_after),
        ]
        after = "\n" + "".join(f"{each}\n" for each in lines)
    with path.open("ab") as file:
        file.write((torn + after).encode())
    return path
