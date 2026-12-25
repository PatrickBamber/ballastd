"""Would Auto Optimise do better if it adapted itself? A simulation with virtual time.

A made-up machine runs made-up days: people and agents use models, jobs reserve memory, and other
programs grow. Every policy sees exactly the same days. The settings, their ranges and the rule
for recent use are ballastd's own code; the machine around them is a model of it, and
``tests/test_adaptive_trial.py`` compares its stops with those of the real ``Optimiser``.
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import statistics
import time
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from itertools import pairwise, product
from pathlib import Path
from typing import Any, Final

from ballastd.autosettings import SETTINGS, AutoSettings
from ballastd.idlepolicy import IdleRules, IdleWorkload, RecentUse
from benchmark.common import now as clock
from benchmark.common import read_csv, record_run, write_csv, write_json

GIB: Final = 2**30
TICK_S: Final = 5
DAY_S: Final = 86400
DAYS: Final = 3
CAPACITY_GIB: Final = 120.0
FLOOR_GIB: Final = 8.0
REGRET_S: Final = 1800
LONGEST_WAIT_S: Final = 600.0
OOM_COST_S: Final = 600.0
TUNING_SEEDS: Final = range(1000, 1008)
CHECK_SEEDS: Final = range(2000, 2010)
SCORED_SEEDS: Final = range(3000, 3020)
SCENARIOS: Final = ("agents", "rotation", "batch", "growth", "shift")


@dataclass(frozen=True, slots=True)
class Model:
    """Sizes and load times are of the order that the production journal shows."""

    name: str
    gib: float
    load_s: float
    stop_s: float


CATALOGUE: Final = (
    Model("large", 40.0, 118.0, 3.0),
    Model("second", 32.0, 95.0, 3.0),
    Model("medium", 20.0, 60.0, 5.0),
    Model("speech", 10.0, 34.0, 15.0),
    Model("listen", 6.0, 4.0, 10.0),
)


@dataclass(frozen=True, slots=True)
class Need:
    """Somebody needs a model, or ``gib`` for a job, at a time and for a while."""

    at_s: int
    name: str
    lasts_s: int
    gib: float = 0.0


@dataclass(frozen=True, slots=True)
class Days:
    scenario: str
    seed: int
    needs: tuple[Need, ...]
    outside: tuple[float, ...]
    """GiB of all other programs, per tick."""


def _sessions(
    rng: random.Random, name: str, day: int, hours: tuple[float, float], typical: tuple[int, int]
) -> list[Need]:
    """``typical``: the median pause and the median length of a use, in seconds."""
    found = []
    gap_s, long_s = typical
    at = day * DAY_S + hours[0] * 3600 + rng.expovariate(1 / gap_s)
    while at < day * DAY_S + hours[1] * 3600:
        lasts = max(10, round(rng.lognormvariate(math.log(long_s), 0.8)))
        found.append(Need(round(at), name, lasts))
        at += lasts + rng.lognormvariate(math.log(gap_s), 0.9)
    return found


def _agents(rng: random.Random, day: int) -> list[Need]:
    return [
        *_sessions(rng, "large", day, (8, 23), (900, 240)),
        *_sessions(rng, "second", day, (9, 18), (3600, 180)),
        *_sessions(rng, "medium", day, (8, 20), (2700, 120)),
        *_sessions(rng, "speech", day, (8, 22), (2400, 60)),
        *_sessions(rng, "listen", day, (8, 22), (1800, 30)),
    ]


def _rotation(rng: random.Random, day: int) -> list[Need]:
    found: list[Need] = []
    hour = 7.0
    while hour < 23:
        long = rng.uniform(1.0, 3.0)
        for name in rng.sample([m.name for m in CATALOGUE], 2):
            found += _sessions(rng, name, day, (hour, min(24, hour + long)), (420, 180))
        hour += long
    return found


def _batch(rng: random.Random, day: int) -> list[Need]:
    found = [
        *_sessions(rng, "large", day, (8, 22), (1500, 200)),
        *_sessions(rng, "speech", day, (8, 22), (1700, 60)),
        *_sessions(rng, "medium", day, (10, 17), (5400, 300)),
    ]
    for _ in range(rng.randint(3, 6)):
        at = day * DAY_S + round(rng.uniform(1, 23) * 3600)
        found.append(Need(at, "", rng.randint(300, 3600), rng.uniform(15, 50)))
    return found


def _growth(rng: random.Random, day: int) -> list[Need]:
    return [
        *_sessions(rng, "large", day, (8, 23), (1800, 240)),
        *_sessions(rng, "second", day, (8, 20), (5400, 200)),
        *_sessions(rng, "speech", day, (8, 22), (3000, 60)),
    ]


_NEEDS: Final[dict[str, Callable[[random.Random, int], list[Need]]]] = {
    "agents": _agents,
    "rotation": _rotation,
    "batch": _batch,
    "growth": _growth,
}
_SHIFT: Final = ("agents", "batch", "growth")


def make_days(scenario: str, seed: int) -> Days:
    rng = random.Random(f"{scenario}-{seed}")
    needs: list[Need] = []
    ticks = DAYS * DAY_S // TICK_S
    outside = [0.0] * ticks
    for day in range(DAYS):
        kind = _SHIFT[day] if scenario == "shift" else scenario
        needs += _NEEDS[kind](rng, day)
        bumps = rng.randint(5, 9) if kind == "growth" else rng.randint(1, 3)
        highest = 45.0 if kind == "growth" else 15.0
        for _ in range(bumps):
            begin = round((day * DAY_S + rng.uniform(8, 22) * 3600) / TICK_S)
            rise = round(rng.uniform(120, 1800) / TICK_S)
            stay = round(rng.uniform(300, 5400) / TICK_S)
            top = rng.uniform(5, highest)
            for step in range(rise + stay):
                if begin + step < ticks:
                    outside[begin + step] += top * min(1.0, step / rise)
    base = rng.uniform(4, 10)
    needs.sort(key=lambda need: need.at_s)
    return Days(scenario, seed, tuple(needs), tuple(base + extra for extra in outside))


@dataclass(slots=True)
class Loaded:
    model: Model
    ready_at_s: float
    busy_until_s: float = 0.0
    used_s: float = 0.0
    """End of its last use."""


@dataclass(frozen=True, slots=True)
class Option:
    """An idle model that may be stopped."""

    name: str
    gib: float
    load_s: float
    idle_s: float


class Policy:
    """Fixed settings, exactly as ballastd has them now. The others change what they need to."""

    def __init__(self, name: str, settings: AutoSettings | None, mode: str = "balanced") -> None:
        self.name = name
        self.settings = settings
        aggressive = mode == "aggressive"
        found = settings or AutoSettings()
        self.percent = found.aggressive_room_percent if aggressive else found.balanced_room_percent
        self.pressure_s = found.aggressive_pressure_s if aggressive else found.balanced_pressure_s
        self.cooldown_s = found.cooldown_s
        self.stops = found.stops_per_pass

    @property
    def active(self) -> bool:
        return self.settings is not None

    def choose(self, options: Sequence[Option], gap_gib: float, room_gib: float) -> Option | None:
        del room_gib
        return min(
            options,
            key=lambda o: (o.gib < gap_gib, abs(o.gib - gap_gib), -o.idle_s),
            default=None,
        )

    def used(self, name: str, gap_s: float) -> None:
        """A model was needed again after ``gap_s`` without use."""

    def regretted(self) -> None:
        """What it stopped was needed again soon."""

    def short(self) -> None:
        """A start had to evict first, or memory nearly ran out."""

    def size_bytes(self) -> int:
        return len(json.dumps(self.state()).encode())

    def state(self) -> object:
        return []


class Controller(Policy):
    """Additive increase, multiplicative decrease of the share below which it acts. Shortage
    raises it slowly, a regretted stop halves it."""

    def __init__(self) -> None:
        super().__init__("controller", AutoSettings())
        self._limits = SETTINGS["balanced_room_percent"]

    def regretted(self) -> None:
        self.percent = max(self._limits.low, self.percent / 2)

    def short(self) -> None:
        self.percent = min(self._limits.high, self.percent + 2.0)

    def state(self) -> object:
        return [self.percent]


class Learner(Policy):
    """Learns, per model, how long the pauses between its uses are, in twelve counters that fade.
    It stops what is least likely to be missed, and nothing that probably will be."""

    BINS = 12
    SOON_S = 1800.0
    LIKELY = 0.5
    FADE = 0.97
    URGENT = 0.03

    def __init__(self) -> None:
        super().__init__("learner", AutoSettings(), "aggressive")
        self._pauses: dict[str, list[float]] = {}

    @staticmethod
    def _bin(seconds: float) -> int:
        return min(Learner.BINS - 1, max(0, int(math.log2(max(60.0, seconds) / 60))))

    def used(self, name: str, gap_s: float) -> None:
        counts = self._pauses.setdefault(name, [0.0] * self.BINS)
        for index in range(self.BINS):
            counts[index] *= self.FADE
        counts[self._bin(gap_s)] += 1

    def soon(self, name: str, idle_s: float) -> float:
        """How likely it is needed within ``SOON_S``, given that it is idle for ``idle_s``."""
        counts = self._pauses.get(name)
        if counts is None:
            return 0.5
        first, last = self._bin(idle_s), self._bin(idle_s + self.SOON_S)
        return (sum(counts[first : last + 1]) + 0.5) / (sum(counts[first:]) + 1)

    def choose(self, options: Sequence[Option], gap_gib: float, room_gib: float) -> Option | None:
        urgent = room_gib < self.URGENT * CAPACITY_GIB
        likely = {o.name: self.soon(o.name, o.idle_s) for o in options}
        left = [o for o in options if urgent or likely[o.name] <= self.LIKELY]
        return min(left, key=lambda o: (likely[o.name] * o.load_s, -o.gib), default=None)

    def state(self) -> object:
        return self._pauses


@dataclass(slots=True)
class Outcome:
    waited_s: float = 0.0
    waits: list[float] = field(default_factory=list)
    needs: int = 0
    loads: int = 0
    refused: int = 0
    evicted: int = 0
    stops: int = 0
    regretted: int = 0
    ooms: int = 0
    tight_ticks: int = 0
    room_sum: float = 0.0
    ticks: int = 0
    decisions: int = 0
    decided_s: float = 0.0
    state_bytes: int = 0
    log: list[tuple[int, str]] = field(default_factory=list)

    def figures(self) -> dict[str, float]:
        """Per day. ``cost_s`` is what the policies are compared by."""
        ordered = sorted(self.waits)
        p95 = ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else 0.0
        return {
            "cost_s": (self.waited_s + OOM_COST_S * self.ooms) / DAYS,
            "waited_s": self.waited_s / DAYS,
            "wait_p95_s": p95,
            "loads": self.loads / DAYS,
            "refused": self.refused / DAYS,
            "evicted": self.evicted / DAYS,
            "stops": self.stops / DAYS,
            "regretted": self.regretted / DAYS,
            "ooms": self.ooms / DAYS,
            "tight_pct": 100 * self.tight_ticks / self.ticks,
            "room_mean_gib": self.room_sum / self.ticks,
            "decision_us": 1e6 * self.decided_s / max(1, self.decisions),
            "state_bytes": float(self.state_bytes),
        }


class Machine:
    """One daemon with one pool of unified memory. What is in use is never stopped."""

    RULES = IdleRules(900.0)

    def __init__(self, days: Days, policy: Policy) -> None:
        self.days = days
        self.policy = policy
        self.models = {m.name: m for m in CATALOGUE}
        self.loaded: dict[str, Loaded] = {}
        self.jobs: list[tuple[float, float]] = []
        self.waiting: list[Need] = []
        self.uses: dict[str, list[int]] = {m.name: [] for m in CATALOGUE}
        self.last_use: dict[str, float] = {}
        self.stopped_at: dict[str, float] = {}
        self.low_since: int | None = None
        self.quiet_until = -math.inf
        self.settling_until = -math.inf
        self.out = Outcome()
        self._recent = RecentUse()

    def held(self) -> float:
        return sum(x.model.gib for x in self.loaded.values()) + sum(g for _, g in self.jobs)

    def room(self, outside: float) -> float:
        return CAPACITY_GIB - FLOOR_GIB - outside - self.held()

    def _unload(self, name: str, now: int) -> float:
        gone = self.loaded.pop(name)
        self.last_use[name] = max(gone.used_s, gone.busy_until_s if gone.busy_until_s < now else 0)
        return gone.model.stop_s

    def _idle(self, now: int) -> list[Loaded]:
        return [x for x in self.loaded.values() if x.ready_at_s <= now and x.busy_until_s <= now]

    def _serve(self, need: Need, now: int, outside: float) -> bool:
        waited = now - need.at_s
        size = need.gib if need.gib else self.models[need.name].gib
        found = self.loaded.get(need.name)
        if found is not None:
            begin = max(float(now), found.ready_at_s)
            self._note(need, begin - need.at_s, begin, found)
            return True
        delay = 0.0
        idle = sorted(self._idle(now), key=lambda x: x.busy_until_s)
        possible = self.room(outside) + sum(x.model.gib for x in idle)
        if possible < size:
            if waited < LONGEST_WAIT_S:
                return False
            self.out.refused += 1
            self.out.waited_s += LONGEST_WAIT_S
            self.out.waits.append(LONGEST_WAIT_S)
            self.out.needs += 1
            return True
        for victim in idle:
            if self.room(outside) >= size:
                break
            delay += self._unload(victim.model.name, now)
            self.out.evicted += 1
        if delay:
            self.policy.short()
        begin = now + delay
        if need.gib:
            self.jobs.append((begin + need.lasts_s, need.gib))
            self.out.needs += 1
            self.out.waited_s += begin - need.at_s
            self.out.waits.append(begin - need.at_s)
            return True
        model = self.models[need.name]
        begin += model.load_s
        self.loaded[need.name] = fresh = Loaded(model, begin)
        self.out.loads += 1
        self.settling_until = max(self.settling_until, begin)
        stopped = self.stopped_at.pop(need.name, None)
        if stopped is not None and need.at_s - stopped <= REGRET_S:
            self.out.regretted += 1
            self.policy.regretted()
        self._note(need, begin - need.at_s, begin, fresh)
        return True

    def _note(self, need: Need, waited: float, begin: float, where: Loaded) -> None:
        self.out.needs += 1
        self.out.waited_s += waited
        self.out.waits.append(waited)
        before = max(where.busy_until_s, self.last_use.get(need.name, 0.0))
        if before and need.at_s > before:
            self.policy.used(need.name, need.at_s - before)
        where.busy_until_s = max(where.busy_until_s, begin + need.lasts_s)
        where.used_s = where.busy_until_s
        self.last_use[need.name] = where.busy_until_s
        self.uses[need.name].append(round(where.busy_until_s))

    def options(self, now: int) -> list[Option]:
        """Idle for long enough, and not recently active: ballastd's own rule."""
        found = []
        for each in self._idle(now):
            since = max(each.busy_until_s, each.ready_at_s)
            if now - since < self.RULES.idle_after_s:
                continue
            uses = tuple(at * 10**9 for at in self.uses[each.model.name] if at <= now)[-100:]
            asked = IdleWorkload(
                each.model.name, self.RULES, now * 10**9, round(since * 10**9), uses
            )
            if self._recent.keep(asked) is None:
                m = each.model
                found.append(Option(m.name, m.gib, m.load_s, now - since))
        return found

    def _optimise(self, now: int, outside: float) -> None:
        policy = self.policy
        wanted = policy.percent / 100 * CAPACITY_GIB
        if now < self.settling_until or self.room(outside) >= wanted:
            self.low_since = None
            return
        if self.low_since is None:
            self.low_since = now
        if now - self.low_since < policy.pressure_s or now < self.quiet_until:
            return
        for _ in range(policy.stops):
            room = self.room(outside)
            if room >= wanted:
                break
            began = time.perf_counter()
            chosen = policy.choose(self.options(now), wanted - room, room)
            self.out.decided_s += time.perf_counter() - began
            self.out.decisions += 1
            if chosen is None:
                break
            self._unload(chosen.name, now)
            self.out.stops += 1
            self.out.log.append((now, chosen.name))
            self.stopped_at[chosen.name] = now
            self.quiet_until = now + policy.cooldown_s
            self.low_since = None

    def _pressure(self, now: int, outside: float) -> None:
        """If memory runs out, the system kills the largest model."""
        free = CAPACITY_GIB - outside - self.held()
        if free < 0 and self.loaded:
            largest = max(self.loaded.values(), key=lambda x: x.model.gib)
            self._unload(largest.model.name, now)
            self.out.ooms += 1
            self.policy.short()
        elif free < 0.02 * CAPACITY_GIB and now % 300 == 0:
            self.policy.short()

    def run(self) -> Outcome:
        needs = iter(self.days.needs)
        upcoming = next(needs, None)
        for tick, outside in enumerate(self.days.outside):
            now = tick * TICK_S
            if self.jobs:
                self.jobs = [job for job in self.jobs if job[0] > now]
            while upcoming is not None and upcoming.at_s <= now:
                self.waiting.append(upcoming)
                upcoming = next(needs, None)
            if self.waiting:
                self.waiting = [n for n in self.waiting if not self._serve(n, now, outside)]
            self._pressure(now, outside)
            if self.policy.active:
                self._optimise(now, outside)
            room = self.room(outside)
            self.out.room_sum += room
            self.out.tight_ticks += room < 0
        self.out.ticks = len(self.days.outside)
        self.out.state_bytes = self.policy.size_bytes()
        return self.out


def fixed(name: str, **changes: float) -> Policy:
    return Policy(name, AutoSettings.model_validate(changes))


GRID: Final = tuple(
    {
        "balanced_room_percent": percent,
        "balanced_pressure_s": wait,
        "cooldown_s": pause,
        "stops_per_pass": stops,
    }
    for percent, wait, pause, stops in product(
        (3.0, 6.0, 10.0, 15.0, 20.0, 30.0), (15.0, 45.0, 180.0), (30.0, 120.0), (1, 3)
    )
)


def make_policy(name: str, settings: dict[str, float] | None = None) -> Policy:
    if name == "off":
        return Policy("off", None)
    if name == "aggressive":
        return Policy("aggressive", AutoSettings(), "aggressive")
    if name == "controller":
        return Controller()
    if name == "learner":
        return Learner()
    return fixed(name, **(settings or {}))


Task = tuple[str, dict[str, float] | None, str, int]


def play(task: Task) -> dict[str, Any]:
    name, settings, scenario, seed = task
    figures = Machine(make_days(scenario, seed), make_policy(name, settings)).run().figures()
    return {"policy": name, "scenario": scenario, "seed": seed, **figures}


def play_all(tasks: Iterable[Task], workers: int) -> list[dict[str, Any]]:
    with ProcessPoolExecutor(workers) as pool:
        return list(pool.map(play, tasks, chunksize=4))


def mean_cost(rows: Iterable[dict[str, Any]]) -> float:
    return statistics.fmean(row["cost_s"] for row in rows)


def tune(
    workers: int, seeds: Iterable[int] = TUNING_SEEDS
) -> tuple[dict[str, float], list[dict[str, Any]]]:
    """The best fixed settings on days that are not used for the score."""
    tasks = [(str(i), g, s, d) for i, g in enumerate(GRID) for s in SCENARIOS for d in list(seeds)]
    rows = play_all(tasks, workers)
    costs = {
        str(i): mean_cost(row for row in rows if row["policy"] == str(i)) for i in range(len(GRID))
    }
    best = min(costs, key=lambda key: costs[key])
    return GRID[int(best)], [{"settings": GRID[int(k)], "cost_s": v} for k, v in costs.items()]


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


FIXED: Final = ("off", "balanced", "aggressive", "tuned")
ADAPTIVE: Final = ("controller", "learner", "advisor")
ASKED: Final = 5
SETTINGS_ASKED: Final = tuple(GRID[0])


def telemetry(seeds: Iterable[int]) -> dict[str, Any]:
    """What the advisor reads: totals of days with the default settings, no times and no texts."""
    played = [
        (days, Machine(days, make_policy("balanced")))
        for days in (make_days(scenario, seed) for scenario in SCENARIOS for seed in seeds)
    ]
    outcomes = [machine.run() for _, machine in played]
    models = {}
    for model in CATALOGUE:
        pauses: list[float] = []
        uses = 0
        for days, _ in played:
            mine = [need for need in days.needs if need.name == model.name]
            uses += len(mine)
            pauses += [
                max(0, later.at_s - need.at_s - need.lasts_s) for need, later in pairwise(mine)
            ]
        cuts = statistics.quantiles(pauses, n=10)
        models[model.name] = {
            "gib": model.gib,
            "load_s": model.load_s,
            "uses_per_day": round(uses / len(played) / DAYS, 1),
            "pause_s": {"p10": round(cuts[0]), "p50": round(cuts[4]), "p90": round(cuts[8])},
        }
    figures = [outcome.figures() for outcome in outcomes]
    keys = ("waited_s", "loads", "evicted", "stops", "regretted", "ooms", "room_mean_gib")
    return {
        "pool_gib": CAPACITY_GIB,
        "floor_gib": FLOOR_GIB,
        "idle_after_s": Machine.RULES.idle_after_s,
        "models": models,
        "settings": {key: SETTINGS[key].default for key in SETTINGS_ASKED},
        "per_day": {key: round(statistics.fmean(f[key] for f in figures), 2) for key in keys},
    }


def question(summary_of_days: dict[str, Any]) -> str:
    limits = {
        key: {"low": SETTINGS[key].low, "high": SETTINGS[key].high, "means": SETTINGS[key].help}
        for key in SETTINGS_ASKED
    }
    return (
        "A daemon manages the memory of one machine that runs AI models. If less than "
        "balanced_room_percent of the pool stays free for balanced_pressure_s, it stops an idle "
        "model, at most stops_per_pass, and then rests for cooldown_s. A stopped model that is "
        "needed again has to load again, and whoever needs it waits. If a start finds no room, "
        "idle models are evicted at once, which adds only seconds. If memory runs out, the system "
        f"kills a model, which counts as {OOM_COST_S:.0f} s of waiting. Choose the settings that "
        "keep the waiting and the kills lowest.\n\n"
        f"Settings and limits: {json.dumps(limits)}\n\n"
        f"Measured with the present settings: {json.dumps(summary_of_days)}\n\n"
        "Answer with one JSON object that has exactly these keys, and nothing else: "
        f"{', '.join(SETTINGS_ASKED)}."
    )


def proposal(text: str) -> dict[str, float] | None:
    """The settings in an answer. ``None`` if it is not one object with exactly these keys, or a
    value is out of its range: nothing is repaired."""
    found = re.search(r"\{[^{}]*\}", text)
    try:
        data = json.loads(found.group(0)) if found else None
        if not isinstance(data, dict) or set(data) != set(SETTINGS_ASKED):
            return None
        AutoSettings.model_validate(data)
    except ValueError:
        return None
    return dict(data)


def ask(model: str, text: str, seed: int) -> dict[str, Any]:
    """One short request to the model that is served anyway. It thinks not, to keep it short."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": 200,
        "temperature": 0.7,
        "seed": seed,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    request = urllib.request.Request(
        "http://127.0.0.1:8000/v1/chat/completions",
        json.dumps(body).encode(),
        {
            "Authorization": f"Bearer {os.environ['VLLM_PORT_KEY']}",
            "Content-Type": "application/json",
        },
    )
    began = time.monotonic()
    with urllib.request.urlopen(request, timeout=120) as answer:
        data = json.load(answer)
    said = data["choices"][0]["message"]["content"] or ""
    return {
        "seed": seed,
        "seconds": time.monotonic() - began,
        "prompt_tokens": data["usage"]["prompt_tokens"],
        "completion_tokens": data["usage"]["completion_tokens"],
        "answer": said,
        "settings": proposal(said),
    }


def advise(
    model: str, tuned: dict[str, float], seeds: tuple[range, range], workers: int
) -> tuple[dict[str, float] | None, dict[str, Any], list[dict[str, Any]]]:
    """Ask for settings and try every valid proposal on the check days. The best one is adopted
    only if it costs less there than the default settings."""
    tuning, check = seeds
    facts = telemetry(tuning)
    answers = [ask(model, question(facts), seed) for seed in range(ASKED)]
    arms: dict[str, dict[str, float]] = {
        f"proposal-{a['seed']}": a["settings"] for a in answers if a["settings"] is not None
    }
    tasks: list[Task] = [
        (name, settings, scenario, seed)
        for name, settings in {"balanced": None, "tuned": tuned, **arms}.items()
        for scenario in SCENARIOS
        for seed in check
    ]
    rows = play_all(tasks, workers)
    costs = {
        name: mean_cost(row for row in rows if row["policy"] == name)
        for name in ("balanced", "tuned", *arms)
    }
    best = min(arms, key=lambda name: costs[name], default=None)
    adopted = None if best is None or costs[best] >= costs["balanced"] else arms[best]
    record = {"telemetry": facts, "answers": answers, "check_cost_s": costs, "adopted": adopted}
    return adopted, record, rows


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


def summarise(raw: Path) -> dict[str, Any]:
    """The public figures. The best fixed arm is chosen on the scored days themselves, which
    favours the fixed arms."""
    rows = typed(read_csv(raw / "adaptive.csv"))
    means = summary(rows)
    advice = json.loads((raw / "adaptive_advice.json").read_text())
    tuned = json.loads((raw / "adaptive_tuning.json").read_text())
    best = min((name for name in FIXED if name in means), key=lambda name: means[name]["cost_s"])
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
                "wait_p95_s": round(m["wait_p95_s"]),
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
                    compare(rows, name, other, float(seconds))["ratio"], 3
                )
                for seconds in (0, 1800, 3600)
            },
        }
    return found


def main(out: Path, model: str, *, workers: int = 6, quick: bool = False) -> None:
    """Tune, ask the advisor, then score. A quick run uses seeds that belong to no set."""
    started = clock()
    tuning, check, scored = TUNING_SEEDS, CHECK_SEEDS, SCORED_SEEDS
    if quick:
        tuning, check, scored = range(1, 2), range(2, 3), range(3, 6)
    raw = out / "raw"
    best, tried = tune(workers, tuning)
    advised, record, checked = advise(model, best, (tuning, check), workers)
    arms: dict[str, dict[str, float] | None] = dict.fromkeys(
        ("off", "balanced", "aggressive", "controller", "learner")
    )
    arms["tuned"], arms["advisor"] = best, advised
    tasks: list[Task] = [
        (name, settings, scenario, seed)
        for name, settings in arms.items()
        for scenario in SCENARIOS
        for seed in scored
    ]
    write_json(raw / "adaptive_tuning.json", {"best": best, "tried": tried})
    write_json(raw / "adaptive_advice.json", record)
    write_csv(raw / "adaptive_check.csv", checked)
    write_csv(raw / "adaptive.csv", play_all(tasks, workers))
    record_run(out, "adaptive", started, model=model, quick=quick, scored_seeds=list(scored))
