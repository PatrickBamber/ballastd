"""What each arm would have stopped in the days that ``observe.py`` recorded.

The shadow mode of ballastd itself decides on the records, so that all arms, also those thought
of later, see the same days.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from statistics import median
from typing import Any, Final

from ballastd.autosettings import AutoSettings
from ballastd.shadow import Rule, Shadow, Sight
from benchmark.common import write_json

_NS: Final = 1_000_000_000
GAP_S: Final = 11.0
HOURS: Final = (0, 1, 2, 4)


def rules() -> list[Rule]:
    """The real ones, and *always-low*: as if the memory were short all the time, which shows how
    good the choice of the moment is even on a machine that has room."""
    found = [
        Rule("balanced", AutoSettings()),
        Rule("aggressive", AutoSettings(), "aggressive"),
    ]
    late = {"balanced_pressure_s": 15.0, "cooldown_s": 30.0}
    for name, percent in (("tuned", 3.0), ("careful", 0.5), ("always-low", 50.0)):
        for hours in HOURS:
            values = {"balanced_room_percent": percent, "protect_recent_s": 3600.0 * hours, **late}
            label = f"{name}, protect {hours} h" if hours else name
            found.append(Rule(label, AutoSettings.model_validate(values)))
    return found


def records(path: Path) -> Iterator[dict[str, Any]]:
    """The last line may be half written while the recorder still runs."""
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            yield json.loads(line)
        except ValueError:
            continue


def sights(record: dict[str, Any]) -> list[Sight]:
    found = []
    for each in record["workloads"]:
        if each["state"] not in ("running", "starting"):
            continue
        used = each["last_used_s"]
        frees: dict[str, int] = {}
        charges = each.get("charges", {})
        for domain in {**charges, **each["usage"]}:
            pool = record["domains"][domain]
            held = max(charges.get(domain, 0), each["usage"].get(domain, 0))
            frees[pool] = frees.get(pool, 0) + held
        found.append(
            Sight(
                workload_id=each["id"],
                spec_name=each["name"],
                last_used_ns=None if used is None else round((record["at"] - used) * _NS),
                reclaimable=each["use"] == "idle" and each["reclaimable"],
                frees=frees,
                start_s=each["start_s"],
            )
        )
    return found


def summarise(raw: Path) -> dict[str, Any]:
    shadow = Shadow(rules(), longest_gap_s=GAP_S)
    samples = failed = 0
    rooms: list[float] = []
    pauses: dict[str, list[float]] = {}
    known: dict[str, float] = {}
    for record in records(raw / "observed.jsonl"):
        samples += 1
        if "error" in record:
            failed += 1
            shadow.broke()
            continue
        seen = sights(record)
        fresh = record["age_s"] is not None and record["age_s"] <= GAP_S
        usable = fresh and not record["failed"] and not record["busy"]
        shadow.note(
            round(record["at"] * _NS),
            {name: (each["capacity"], each["room"]) for name, each in record["pools"].items()},
            seen,
            settled=usable,
        )
        rooms += [
            each["room"] / each["capacity"] * 100
            for each in record["pools"].values()
            if each["room"] is not None
        ]
        for each in seen:
            if each.last_used_ns is None:
                continue
            last = each.last_used_ns / _NS
            before = known.get(each.workload_id, last)
            if last - before > 60:
                pauses.setdefault(each.spec_name, []).append(last - before)
            known[each.workload_id] = max(last, before)
    days = shadow.watched_s / 86400
    return {
        "hours": round(shadow.watched_s / 3600, 1),
        "samples": samples,
        "failed_samples": failed,
        "room_pct": {
            "lowest": round(min(rooms), 1),
            "median": round(median(rooms), 1),
            "highest": round(max(rooms), 1),
        }
        if rooms
        else None,
        "pauses": {
            name: {
                "over_1_min": len(found),
                "over_15_min": sum(s >= 900 for s in found),
                "over_1_h": sum(s >= 3600 for s in found),
                "over_4_h": sum(s >= 14400 for s in found),
                "longest_min": round(max(found) / 60),
            }
            for name, found in pauses.items()
        },
        "arms": {
            arm.rule.name: {
                "stops": arm.stops,
                "needed_in_5_min": arm.missed[300],
                "needed_in_15_min": arm.missed[900],
                "needed_in_60_min": arm.missed[3600],
                "missed_per_day": round(arm.missed[3600] / days, 2) if days else None,
                "waited_s_per_day": round(arm.waited_s / days) if days else None,
                "without_room_s": round(arm.without_room_s),
            }
            for arm in shadow.arms
        },
    }


def main(out: Path) -> None:
    """Judge what was recorded so far. Can be repeated while the recorder runs."""
    write_json(out / "raw" / "shadow.json", summarise(out / "raw"))
