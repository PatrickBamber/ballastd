"""What each arm would have stopped in the days that ``observe.py`` recorded.

The shadow mode of ballastd itself decides on the records, so that all arms, also those thought
of later, see the same days.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any, Final

from ballastd.autosettings import AutoSettings
from ballastd.shadow import WINDOWS_S, Rule, Shadow, ShadowStop, Sight
from benchmark.common import GIB, write_json

_NS: Final = 1_000_000_000
GAP_S: Final = 11.0
HOURS: Final = (0, 1, 2, 4)
USES: Final = ("in_use", "idle", "unknown")


def rules() -> list[Rule]:
    """The real ones, and *always-low*: as if the memory were short all the time, which shows how
    good the choice of the moment is even on a machine that has room."""
    found = [
        Rule("balanced", AutoSettings()),
        Rule("aggressive", AutoSettings(), "aggressive"),
    ]
    for hours in HOURS[1:]:
        protected = AutoSettings(protect_recent_s=3600.0 * hours)
        found.append(Rule(f"balanced, protect {hours} h", protected))
        found.append(Rule(f"aggressive, protect {hours} h", protected, "aggressive"))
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


def utc(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")


def gib(bytes_: float | None) -> float | None:
    return None if bytes_ is None else round(bytes_ / GIB, 2)


def stop_made(
    stop: ShadowStop, pool: dict[str, Any], end_ns: int
) -> dict[str, str | float | bool | None]:
    """A flag is ``None`` if the record ends before its window does and nobody came."""
    watched_s = (end_ns - stop.at_ns) / _NS
    after = stop.needed_after_s
    within = {
        window: True
        if stop.missed(window)
        else False
        if after is not None or watched_s >= window
        else None
        for window in WINDOWS_S
    }
    return {
        "time": utc(stop.at_ns / _NS),
        "workload": stop.spec_name,
        "reason": stop.reason,
        "pool": stop.pool,
        "room_gib": gib(stop.room_bytes),
        "recorded_room_gib": gib(pool["room"]),
        "available_gib": gib(pool.get("available")),
        "wanted_gib": gib(stop.wanted_bytes),
        "frees_gib": gib(stop.frees_bytes),
        "low_s": round(stop.low_s),
        "idle_min": round(stop.idle_s / 60, 1),
        "used_again_min": None if after is None else round(after / 60, 1),
        **{f"used_again_within_{window // 60}_min": found for window, found in within.items()},
        "watched_after_min": round(watched_s / 60, 1),
        "judged_60_min": within[3600] is not None,
    }


@dataclass
class Below:
    """How long the recorded room of one pool was below one limit."""

    percent: float
    total_s: float = 0.0
    longest_s: float = 0.0
    since: float | None = None
    last: float = 0.0

    def note(self, at: float, below: bool, whole: bool) -> None:
        if not below:
            self.since = None
            return
        if self.since is None or not whole:
            self.since = at
        else:
            self.total_s += at - self.last
        self.last = at
        self.longest_s = max(self.longest_s, at - self.since)


@dataclass
class Pool:
    capacity: int = 0
    floor: int | None = None
    available: list[int] = field(default_factory=list)
    rooms: list[int] = field(default_factory=list)
    held_back: list[int] = field(default_factory=list)
    below: dict[float, Below] = field(default_factory=dict)


@dataclass
class Use:
    samples: int = 0
    states: dict[str, int] = field(default_factory=lambda: dict.fromkeys(USES, 0))
    reclaimable: int = 0
    changes: int = 0
    last_known: str | None = None
    usage: list[int] = field(default_factory=list)

    def note(self, each: dict[str, Any]) -> None:
        state = each["use"] if each["use"] in USES else "unknown"
        self.samples += 1
        self.states[state] += 1
        self.reclaimable += state == "idle" and bool(each["reclaimable"])
        if state != "unknown":
            self.changes += self.last_known not in (None, state)
            self.last_known = state
        if each["usage"]:
            self.usage.append(sum(each["usage"].values()))


class Figures:
    """What the record itself says, whatever any arm does with it."""

    def __init__(self, arms: list[Rule]) -> None:
        self.limits = {(rule.mode, rule.settings.percent(rule.mode)): rule for rule in arms}
        self.pools: dict[str, Pool] = {}
        self.uses: dict[str, Use] = {}
        self.first: float | None = None
        self.last: float | None = None
        self.longest_gap_s = 0.0

    def seen(self, at: float) -> None:
        if self.first is None:
            self.first = at
        if self.last is not None:
            self.longest_gap_s = max(self.longest_gap_s, at - self.last)
        self.last = at

    def broke(self) -> None:
        for pool in self.pools.values():
            for below in pool.below.values():
                below.since = None

    def note(self, record: dict[str, Any], whole: bool, usable: bool) -> None:
        for name, each in record["pools"].items():
            pool = self.pools.setdefault(name, Pool())
            room, available, floor = each["room"], each.get("available"), each.get("floor")
            pool.capacity, pool.floor = each["capacity"], floor
            if available is not None:
                pool.available.append(available)
            if room is not None:
                pool.rooms.append(room)
                if available is not None and floor is not None:
                    pool.held_back.append(available - floor - room)
            for (mode, percent), rule in self.limits.items():
                limit = rule.settings.room(mode, pool.capacity)
                below = pool.below.setdefault(percent, Below(percent))
                low = usable and room is not None and room < limit
                below.note(record["at"], low, whole)
        for each in record["workloads"]:
            self.uses.setdefault(each["name"], Use()).note(each)

    def summary(self) -> dict[str, Any]:
        return {
            "record": {
                "start": None if self.first is None else utc(self.first),
                "end": None if self.last is None else utc(self.last),
                "longest_gap_s": round(self.longest_gap_s, 1),
            },
            "pools": {
                name: {
                    "capacity_gib": gib(pool.capacity),
                    "floor_gib": gib(pool.floor),
                    "available_min_gib": gib(min(pool.available, default=None)),
                    "available_median_gib": gib(median(pool.available) if pool.available else None),
                    "available_max_gib": gib(max(pool.available, default=None)),
                    "room_min_gib": gib(min(pool.rooms, default=None)),
                    "held_back_max_gib": gib(max(pool.held_back, default=None)),
                }
                for name, pool in self.pools.items()
            },
            "below_limit": {
                f"{name}, below {percent:g} %": {
                    "total_s": round(below.total_s),
                    "longest_s": round(below.longest_s),
                }
                for name, pool in self.pools.items()
                for percent, below in sorted(pool.below.items())
            },
            "use": {
                name: {
                    "changes": use.changes,
                    **{
                        f"{state}_pct": round(count / use.samples * 100, 1)
                        for state, count in use.states.items()
                    },
                    "reclaimable_pct": round(use.reclaimable / use.samples * 100, 1),
                    "usage_min_gib": gib(min(use.usage, default=None)),
                    "usage_max_gib": gib(max(use.usage, default=None)),
                }
                for name, use in self.uses.items()
            },
        }


def summarise(raw: Path, hours: float | None = None) -> dict[str, Any]:
    """``hours``: leave out what was recorded later than this after the first record."""
    arms = rules()
    shadow = Shadow(arms, longest_gap_s=GAP_S)
    figures = Figures(arms)
    stops: list[tuple[ShadowStop, dict[str, Any]]] = []
    samples = failed = 0
    rooms: list[float] = []
    pauses: dict[str, list[float]] = {}
    known: dict[str, float] = {}
    for record in records(raw / "observed.jsonl"):
        if (
            hours is not None
            and figures.first is not None
            and record["at"] - figures.first > hours * 3600
        ):
            break
        previous = figures.last
        figures.seen(record["at"])
        samples += 1
        if "error" in record:
            failed += 1
            shadow.broke()
            figures.broke()
            continue
        seen = sights(record)
        fresh = record["age_s"] is not None and record["age_s"] <= GAP_S
        usable = fresh and not record["failed"] and not record["busy"]
        whole = previous is not None and 0 <= record["at"] - previous <= GAP_S
        figures.note(record, whole, usable)
        stops += [
            (stop, record["pools"][stop.pool])
            for stop in shadow.note(
                round(record["at"] * _NS),
                {name: (each["capacity"], each["room"]) for name, each in record["pools"].items()},
                seen,
                settled=usable,
            )
        ]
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
    end_ns = round((figures.last or 0.0) * _NS)
    made: dict[str, list[dict[str, str | float | bool | None]]] = {
        arm.rule.name: [] for arm in shadow.arms
    }
    for stop, pool in stops:
        made[stop.arm].append(stop_made(stop, pool, end_ns))
    return {
        "hours": round(shadow.watched_s / 3600, 1),
        "hours_limit": hours,
        **figures.summary(),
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
                "not_judged_in_60_min": sum(
                    not each["judged_60_min"] for each in made[arm.rule.name]
                ),
                "stops_made": made[arm.rule.name],
            }
            for arm in shadow.arms
        },
    }


def main(out: Path, hours: float | None = None) -> None:
    """Judge what was recorded so far. Can be repeated while the recorder runs."""
    write_json(out / "raw" / "shadow.json", summarise(out / "raw", hours))
