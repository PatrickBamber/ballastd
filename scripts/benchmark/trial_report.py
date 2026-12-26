"""The figures of the ``trial`` and ``standin`` suites, from their raw files."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import comb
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


def sign_test(better: int, worse: int) -> float:
    """How often chance alone gives at least so many pairs in favour. 1 if no pair differs."""
    pairs = better + worse
    return sum(comb(pairs, k) for k in range(better, pairs + 1)) / float(2**pairs)


def summarise(raw: Path, suite: str = "trial") -> dict[str, Any]:
    found: dict[str, Rows] = {}
    for kind in ("requests", "stops", "samples", "speech"):
        path = raw / f"{suite}_{kind}.csv"
        found[kind] = read_csv(path) if path.exists() else []
    names = [n for n in dict.fromkeys(row["arm"] for row in found["requests"]) if n != "none"]
    runs = {
        name: {
            repeat: one(name, repeat, found)
            for repeat in dict.fromkeys(
                row["repeat"] for row in found["requests"] if row["arm"] == name
            )
        }
        for name in names
    }

    def total(name: str, key: str) -> float:
        return sum(run[key] for run in runs[name].values())

    def against(name: str, base: str) -> dict[str, float | None]:
        """Over the blocks that both arms had."""
        both = [repeat for repeat in runs.get(name, {}) if repeat in runs.get(base, {})]

        def shared(arm: str, key: str) -> float:
            return sum(runs[arm][repeat][key] for repeat in both)

        def ratio(key: str) -> float | None:
            return round(shared(name, key) / shared(base, key), 3) if shared(base, key) else None

        fewer = sum(
            runs[name][each]["missed_60_min"] < runs[base][each]["missed_60_min"] for each in both
        )
        more = sum(
            runs[name][each]["missed_60_min"] > runs[base][each]["missed_60_min"] for each in both
        )
        return {
            "blocks": len(both),
            "fewer": fewer,
            "more": more,
            "chance": round(sign_test(fewer, more), 4),
            "missed_ratio": ratio("missed_60_min"),
            "waited_ratio": ratio("waited_s"),
            "out_of_memory_more": shared(name, "out_of_memory") - shared(base, "out_of_memory"),
        }

    waits = [r for r in found["requests"] if r["arm"] == "none"]
    first = next(iter(runs[names[0]].values()))
    summed = [key for key in first if key not in ("lowest_available_gib", "speech_s")]
    return {
        "arms": {
            name: {
                "blocks": len(runs[name]),
                **{key: round(total(name, key), 1) for key in summed},
                "lowest_available_gib": round(
                    min(r["lowest_available_gib"] for r in runs[name].values()), 1
                ),
                **(
                    {
                        "speech_s_median": round(
                            median(r["speech_s"] for r in runs[name].values()), 2
                        )
                    }
                    if found["speech"]
                    else {}
                ),
            }
            for name in names
        },
        **({"switch_s": {row["model"]: float(row["waited_s"]) for row in waits}} if waits else {}),
        "tuned": against("tuned", "default"),
        "guarded": against("guarded", "tuned"),
        "errors": sum(total(name, "errors") for name in names)
        + sum(row["error"] not in ("", "refused") for row in waits),
    }
