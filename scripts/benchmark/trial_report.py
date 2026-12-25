"""The figures of the ``trial`` suite, from its raw files."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from statistics import median
from typing import Any

from benchmark.common import GIB, read_csv

Rows = Sequence[Mapping[str, str]]
WINDOWS = {"5_min": 30.0, "15_min": 90.0, "60_min": 360.0}
"""Real minutes, and the seconds of the trial they stand for."""


def _of(rows: Rows, arm: str, repeat: str) -> list[Mapping[str, str]]:
    return [row for row in rows if row["arm"] == arm and row["repeat"] == repeat]


def needed_after(stop: Mapping[str, str], requests: Rows) -> float | None:
    """Seconds until the next request for the model that was stopped, in the same run."""
    at = float(stop["at_s"])
    later = [
        float(row["at_s"]) - at
        for row in requests
        if row["model"] == stop["model"] and float(row["at_s"]) >= at
    ]
    return min(later, default=None)


def one(name: str, repeat: str, raw: Mapping[str, Rows]) -> dict[str, float]:
    requests, stops, samples, speech = (
        _of(raw[kind], name, repeat) for kind in ("requests", "stops", "samples", "speech")
    )
    again = [needed_after(stop, requests) for stop in stops]
    short = [int(row["short"]) for row in samples]
    return {
        "stops": len(stops),
        **{
            f"missed_{window}": sum(after is not None and after <= limit for after in again)
            for window, limit in WINDOWS.items()
        },
        "requests": len(requests),
        "waited_s": sum(float(row["waited_s"]) for row in requests),
        "loads": sum(row["loaded"] == "0" for row in requests),
        "refused": sum(row["error"] == "refused" for row in requests),
        "errors": sum(row["error"] not in ("", "refused") for row in [*requests, *speech]),
        "out_of_memory": max(short) - min(short),
        "without_room_s": 2 * sum(int(row["room_bytes"]) <= 0 for row in samples),
        "lowest_available_gib": min(int(row["available_bytes"]) for row in samples) / GIB,
        "speech_s": median(float(row["speech_s"]) for row in speech) if speech else 0.0,
    }


def summarise(raw: Path) -> dict[str, Any]:
    found: dict[str, Rows] = {}
    for kind in ("requests", "stops", "samples", "speech"):
        path = raw / f"trial_{kind}.csv"
        found[kind] = read_csv(path) if path.exists() else []
    names = list(dict.fromkeys(row["arm"] for row in found["requests"]))
    repeats = sorted({row["repeat"] for row in found["requests"]})
    runs = {name: [one(name, repeat, found) for repeat in repeats] for name in names}

    def total(name: str, key: str) -> float:
        return sum(run[key] for run in runs[name])

    def ratio(name: str, base: str, key: str) -> float | None:
        return round(total(name, key) / total(base, key), 3) if total(base, key) else None

    def against(name: str, base: str) -> dict[str, float | None]:
        return {
            "missed_ratio": ratio(name, base, "missed_60_min"),
            "waited_ratio": ratio(name, base, "waited_s"),
            "out_of_memory_more": total(name, "out_of_memory") - total(base, "out_of_memory"),
        }

    summed = [key for key in runs[names[0]][0] if key not in ("lowest_available_gib", "speech_s")]
    return {
        "runs_per_arm": len(repeats),
        "arms": {
            name: {
                **{key: round(total(name, key), 1) for key in summed},
                "lowest_available_gib": round(
                    min(r["lowest_available_gib"] for r in runs[name]), 1
                ),
                "speech_s_median": round(median(r["speech_s"] for r in runs[name]), 2),
            }
            for name in names
        },
        "each_run": {
            f"{name} {repeat}": {
                key: round(run[key], 1)
                for key in ("stops", "missed_60_min", "waited_s", "out_of_memory")
            }
            for name in names
            for repeat, run in zip(repeats, runs[name], strict=True)
        },
        "tuned": against("tuned", "default"),
        "guarded": against("guarded", "tuned"),
        "errors": sum(total(name, "errors") for name in names),
    }
