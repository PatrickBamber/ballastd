"""The figures of the adaptive trial, from its raw files. Needs only the standard library."""

from __future__ import annotations

import json
import math
import random
import statistics
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Final

from benchmark.common import read_csv

DAYS: Final = 3
OOM_COST_S: Final = 600.0
SCENARIOS: Final = ("agents", "rotation", "batch", "growth", "shift")
FIXED: Final = ("off", "balanced", "aggressive", "tuned")
ADAPTIVE: Final = (
    "controller",
    "learner",
    "advisor",
    "learner-balanced",
    "controller-tuned",
    "learner-tuned",
)


def mean_cost(rows: Iterable[dict[str, Any]]) -> float:
    return statistics.fmean(row["cost_s"] for row in rows)


def compare(
    rows: Sequence[dict[str, Any]], one: str, other: str, oom_s: float = OOM_COST_S
) -> dict[str, float]:
    """``one / other`` over the same days, with a 95% interval from 4000 bootstrap samples of the
    seeds. All scenarios of a seed stay together. ``oom_s``: what one kill counts, in seconds."""

    def by_seed(name: str) -> dict[int, float]:
        seeds = sorted({row["seed"] for row in rows})
        return {
            seed: statistics.fmean(
                r["waited_s"] + oom_s * r["ooms"]
                for r in rows
                if r["policy"] == name and r["seed"] == seed
            )
            for seed in seeds
        }

    mine, theirs = by_seed(one), by_seed(other)
    seeds = list(mine)
    rng = random.Random(7)
    ratios = []
    for _ in range(4000):
        chosen = rng.choices(seeds, k=len(seeds))
        below = sum(theirs[s] for s in chosen)
        ratios.append(sum(mine[s] for s in chosen) / below if below else math.inf)
    ratios.sort()
    total = sum(theirs.values())
    return {
        "ratio": sum(mine.values()) / total if total else math.inf,
        "low": ratios[99],
        "high": ratios[3899],
    }


def summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Mean per day, and how much the seeds differ."""
    names = list(dict.fromkeys(row["policy"] for row in rows))
    metrics = [key for key in rows[0] if key not in ("policy", "scenario", "seed")]
    scenarios = list(dict.fromkeys(row["scenario"] for row in rows))
    found: dict[str, Any] = {}
    for name in names:
        mine = [row for row in rows if row["policy"] == name]
        found[name] = {metric: statistics.fmean(row[metric] for row in mine) for metric in metrics}
        per_seed = [mean_cost(r for r in mine if r["seed"] == s) for s in {r["seed"] for r in mine}]
        found[name]["cost_sd"] = statistics.stdev(per_seed)
        found[name]["cost_by_scenario"] = {
            s: mean_cost(r for r in mine if r["scenario"] == s) for s in scenarios
        }
    return found


def typed(rows: Iterable[dict[str, str]]) -> list[dict[str, Any]]:
    return [
        {
            key: value
            if key in ("policy", "scenario")
            else int(value)
            if key == "seed"
            else float(value)
            for key, value in row.items()
        }
        for row in rows
    ]


def cheapest(means: dict[str, Any], oom_s: float) -> str:
    """The best fixed arm if a kill counts ``oom_s`` seconds."""
    return min(
        (name for name in FIXED if name in means),
        key=lambda name: means[name]["waited_s"] + oom_s * means[name]["ooms"],
    )


def summarise(raw: Path) -> dict[str, Any]:
    """The public figures. The best fixed arm is chosen on the scored days themselves, which
    favours the fixed arms."""
    rows = typed(read_csv(raw / "adaptive.csv"))
    means = summary(rows)
    advice = json.loads((raw / "adaptive_advice.json").read_text())
    tuned = json.loads((raw / "adaptive_tuning.json").read_text())
    best = cheapest(means, OOM_COST_S)
    rivals: dict[str, str] = {name: best for name in ADAPTIVE if name in means}
    if "learner" in rivals and means["controller"]["cost_s"] < means[best]["cost_s"]:
        rivals["learner"] = "controller"
    found: dict[str, Any] = {
        "best_fixed": best,
        "days_per_policy": len({r["seed"] for r in rows}) * len(SCENARIOS) * DAYS,
        "policies": {
            name: {
                "cost_s_per_day": round(m["cost_s"]),
                "cost_sd_of_seeds": round(m["cost_sd"]),
                "waited_s_per_day": round(m["waited_s"]),
                "mean_of_p95_waits_s": round(m["wait_p95_s"]),
                "evictions_per_day": round(m["evicted"], 2),
                "stops_per_day": round(m["stops"], 2),
                "regretted_per_day": round(m["regretted"], 2),
                "ooms_per_day": round(m["ooms"], 3),
                "room_mean_gib": round(m["room_mean_gib"], 1),
                "below_floor_pct": round(m["tight_pct"], 2),
            }
            for name, m in means.items()
        },
        "by_scenario": {
            name: {scenario: round(cost) for scenario, cost in m["cost_by_scenario"].items()}
            for name, m in means.items()
        },
        "settings": {"tuned": tuned["best"], "advisor": advice["adopted"] or "none adopted"},
        "advisor": {
            "answers": len(advice["answers"]),
            "valid": sum(a["settings"] is not None for a in advice["answers"]),
            "seconds_max": round(max(a["seconds"] for a in advice["answers"]), 1),
        },
        "check_cost_s_per_day": {k: round(v) for k, v in advice["check_cost_s"].items()},
    }
    for name, other in rivals.items():
        ratio = compare(rows, name, other)
        found[name] = {
            "against": other,
            **{key: round(value, 3) for key, value in ratio.items()},
            "ooms_more_per_day": round(means[name]["ooms"] - means[other]["ooms"], 3),
            "decision_us_max": round(max(r["decision_us"] for r in rows if r["policy"] == name), 1),
            "state_bytes_max": round(max(r["state_bytes"] for r in rows if r["policy"] == name)),
            **{
                f"ratio_if_oom_{seconds}_s": round(
                    compare(rows, name, cheapest(means, seconds), float(seconds))["ratio"], 3
                )
                for seconds in (0, 1800, 3600)
            },
        }
    return found
