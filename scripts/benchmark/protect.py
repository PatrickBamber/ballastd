"""Settings that hardly ever stop what somebody still wants: the simulator of ``adaptive``, chosen
by wrongful stops instead of by waiting.

A stop is wrongful here if its workload is needed again within an hour. Among all settings that
neither run out of memory more often nor let people wait longer than Balanced, ``careful`` is the
one with the fewest wrongful stops on days that are not scored.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import product
from pathlib import Path
from statistics import fmean
from typing import Any, Final

from benchmark.adaptive import Task, play_all
from benchmark.adaptive_report import SCENARIOS
from benchmark.common import now, record_run, write_csv, write_json

TUNING_SEEDS: Final = range(1000, 1008)
SCORED_SEEDS: Final = range(5000, 5020)
FIRST: Final = {
    "balanced_room_percent": 3.0,
    "balanced_pressure_s": 15.0,
    "cooldown_s": 30.0,
}
"""What the adaptive trial had found, by waiting alone."""
GRID: Final = tuple(
    {
        "balanced_room_percent": percent,
        "balanced_pressure_s": wait,
        "cooldown_s": pause,
        "protect_recent_s": spared,
    }
    for percent, wait, pause, spared in product(
        (0.5, 1.0, 2.0, 3.0, 6.0, 10.0),
        (15.0, 45.0, 180.0),
        (30.0, 120.0),
        (0.0, 1800.0, 3600.0, 7200.0, 14400.0),
    )
)
KEPT: Final = ("waited_s", "cost_s", "stops", "missed_60_min", "ooms")


def means(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, float]]:
    by_policy: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_policy.setdefault(row["policy"], []).append(row)
    return {
        name: {key: fmean(row[key] for row in found) for key in KEPT}
        for name, found in by_policy.items()
    }


def choose(figures: dict[str, dict[str, float]]) -> str:
    """The fewest wrongful stops among those that are nowhere worse than Balanced."""
    most = figures["balanced"]
    allowed = [
        name
        for name, each in figures.items()
        if each["ooms"] <= most["ooms"] and each["waited_s"] <= most["waited_s"]
    ]
    return min(allowed, key=lambda name: (figures[name]["missed_60_min"], figures[name]["cost_s"]))


def main(out: Path, *, workers: int = 6, quick: bool = False) -> None:
    started = now()
    tuning, scored = (range(1, 2), range(3, 6)) if quick else (TUNING_SEEDS, SCORED_SEEDS)
    named: dict[str, dict[str, float] | None] = {str(i): each for i, each in enumerate(GRID)}
    tasks: list[Task] = [
        (name, settings, scenario, seed)
        for name, settings in {"balanced": None, **named}.items()
        for scenario in SCENARIOS
        for seed in tuning
    ]
    figures = means(play_all(tasks, workers))
    best = choose(figures)
    settings = named.get(best)
    tried = [{"settings": named.get(name) or {}, **each} for name, each in figures.items()]
    write_json(out / "raw" / "protect_tuning.json", {"best": settings or {}, "tried": tried})
    arms: dict[str, dict[str, float] | None] = {
        "off": None,
        "balanced": None,
        "aggressive": None,
        "first": dict(FIRST),
        "first-protected": {**FIRST, "protect_recent_s": 3600.0},
        "balanced-protected": {"protect_recent_s": 3600.0},
        "careful": settings,
    }
    write_csv(
        out / "raw" / "protect.csv",
        play_all(
            [(n, s, kind, seed) for n, s in arms.items() for kind in SCENARIOS for seed in scored],
            workers,
        ),
    )
    record_run(out, "protect", started, quick=quick, scored_seeds=list(scored))
