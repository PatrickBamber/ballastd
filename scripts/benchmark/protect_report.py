"""The figures of the ``protect`` suite, from its raw files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchmark.adaptive_report import DAYS, SCENARIOS, compare, typed
from benchmark.common import read_csv


def summarise(raw: Path) -> dict[str, Any]:
    rows = typed(read_csv(raw / "protect.csv"))
    tuning = json.loads((raw / "protect_tuning.json").read_text())
    names = list(dict.fromkeys(row["policy"] for row in rows))
    seeds = len({row["seed"] for row in rows})

    def mean(name: str, key: str) -> float:
        found = [row[key] for row in rows if row["policy"] == name]
        return float(sum(found) / len(found))

    ratio = compare(rows, "careful", "balanced")
    missed = mean("balanced", "missed_60_min")
    return {
        "days_per_policy": seeds * len(SCENARIOS) * DAYS,
        "careful_settings": {"careful": tuning["best"]},
        "policies": {
            name: {
                "stops_per_day": round(mean(name, "stops"), 2),
                "missed_within_5_min": round(mean(name, "missed_5_min"), 2),
                "missed_within_15_min": round(mean(name, "missed_15_min"), 2),
                "missed_within_60_min": round(mean(name, "missed_60_min"), 2),
                "waited_s_per_day": round(mean(name, "waited_s")),
                "evictions_per_day": round(mean(name, "evicted"), 2),
                "ooms_per_day": round(mean(name, "ooms"), 3),
                "room_mean_gib": round(mean(name, "room_mean_gib"), 1),
            }
            for name in names
        },
        "careful": {
            "missed_ratio": round(mean("careful", "missed_60_min") / missed, 3) if missed else None,
            "cost_ratio": round(ratio["ratio"], 3),
            "cost_high": round(ratio["high"], 3),
            "ooms_more_per_day": round(mean("careful", "ooms") - mean("balanced", "ooms"), 3),
        },
    }
