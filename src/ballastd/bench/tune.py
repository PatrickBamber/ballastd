"""From a benchmark to a proposal. Pure: it reads nothing and changes nothing.

A proposal is only ever more careful than what is in force: it asks for a longer interval between
sweeps and for more free memory, never for less. What it cannot change itself, the safety floor of
a pool, is advice with the line for ``ballastd.toml``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field

from ballastd.advancedsettings import SETTINGS, AdvancedSettings, AdvancedSettingsChange
from ballastd.bench.result import BenchResult, Machine, PoolSpan, RunId
from ballastd.config import DaemonConfig
from ballastd.errors import BenchResultUnusable
from ballastd.strict import ByteCount, Identifier, StrictModel

__all__ = [
    "Advice",
    "Change",
    "Kept",
    "PoolNow",
    "TunePlan",
    "configured_pools",
    "pools_now",
    "propose",
]

_MIB = 2**20
_LATE_CLOCK = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class PoolNow:
    """What is configured for a pool."""

    floor: int
    largest: int
    """What the workload that charges it most charges. ballastd does not start with a floor that
    leaves less than this."""


def pools_now(
    floors: Mapping[str, int],
    pool_of: Mapping[str, str],
    workloads: Iterable[Mapping[str, int]],
) -> dict[str, PoolNow]:
    """From the floor of each pool, the pool of each domain and the charges of each workload."""
    largest = dict.fromkeys(floors, 0)
    for charges in workloads:
        total = dict.fromkeys(floors, 0)
        for domain, size in charges.items():
            total[pool_of[domain]] += size
        largest = {pool: max(size, total[pool]) for pool, size in largest.items()}
    return {pool: PoolNow(floor, largest[pool]) for pool, floor in floors.items()}


def configured_pools(config: DaemonConfig) -> dict[str, PoolNow]:
    return pools_now(
        {pool.id: pool.floor_bytes for pool in config.topology.pools},
        {domain.id: domain.pool for domain in config.topology.domains},
        (workload.charges for workload in config.workloads),
    )


class Change(StrictModel):
    """One setting that ``--apply`` changes."""

    name: Literal["sweep_interval_s", "commit_floor_bytes"]
    unit: Literal["seconds", "bytes"]
    current: int | float
    proposed: int | float
    why: str


class Advice(StrictModel):
    """A safety floor that only a person changes, in ``ballastd.toml``."""

    pool: Identifier
    current: ByteCount | None
    proposed: ByteCount
    why: str
    line: str


class Kept(StrictModel):
    name: str
    why: str


class TunePlan(StrictModel):
    plan_id: str
    """Stands for exactly these changes. Applying it is refused if they are others by then."""
    run_id: RunId
    changes: Annotated[tuple[Change, ...], Field(strict=False)] = ()
    advice: Annotated[tuple[Advice, ...], Field(strict=False)] = ()
    kept: Annotated[tuple[Kept, ...], Field(strict=False)] = ()

    def change(self) -> AdvancedSettingsChange:
        return AdvancedSettingsChange.model_validate({c.name: c.proposed for c in self.changes})


def _mib(size: int) -> str:
    return f"{size / _MIB:.0f} MiB"


def _enough_more(current: float, proposed: float, settings: AdvancedSettings) -> bool:
    return proposed > current * (1 + settings.tune_min_change_percent / 100)


def _sweep(result: BenchResult, now: AdvancedSettings) -> Change | Kept:
    """From the median: other programs that are busy meanwhile stretch the highest values."""
    name = "sweep_interval_s"
    found = result.figure("sweep")
    if found is None or found.count < now.tune_min_samples:
        return Kept(name=name, why="not measured often enough")
    share = now.tune_sweep_percent / 100
    most = min(now.tune_sweep_max_s, float(SETTINGS[name].high))
    needed = found.p50_ms / 1000 / share
    proposed = min(math.ceil(min(needed, most) * 10) / 10, most)
    cost = f"a look at the memory takes {found.p50_ms:g} ms (median)"
    if not _enough_more(now.sweep_interval_s, proposed, now):
        used = found.p50_ms / 10 / now.sweep_interval_s
        return Kept(name=name, why=f"{cost}, {used:.2g}% of the time between two")
    return Change(
        name="sweep_interval_s",
        unit="seconds",
        current=now.sweep_interval_s,
        proposed=proposed,
        why=f"{cost}; this keeps it near {now.tune_sweep_percent:g}% of the time"
        + ("" if needed <= most else f", as far as tune_sweep_max_s allows ({needed:g} s)"),
    )


def _room(swing: int, capacity: int, least: int, settings: AdvancedSettings) -> int:
    """What to leave free, given how much the available memory moved by itself."""
    from ballastd.hostsetup import floor_for_swing  # noqa: PLC0415

    return floor_for_swing(
        swing,
        capacity,
        least=least,
        factor=settings.tune_swing_factor,
        spare=settings.tune_spare_bytes,
        most_percent=settings.tune_floor_max_percent,
    )


def _commit(result: BenchResult, now: AdvancedSettings) -> Change | Kept | None:
    name = "commit_floor_bytes"
    span = result.commit
    if span is None:
        return None
    if span.samples < now.tune_min_samples:
        return Kept(name=name, why="not measured often enough")
    if not now.commit_guard:
        return Kept(name=name, why="commit_guard is off")
    high = int(SETTINGS[name].high)
    proposed = min(_room(span.swing, span.capacity_bytes, 0, now), high)
    moved = f"the free commit moved by {_mib(span.swing)} during the benchmark"
    if not _enough_more(now.commit_floor_bytes, proposed, now):
        return Kept(name=name, why=f"{moved}, and what is set covers that")
    return Change(
        name="commit_floor_bytes",
        unit="bytes",
        current=now.commit_floor_bytes,
        proposed=proposed,
        why=moved,
    )


def _floor(
    span: PoolSpan, pool: PoolNow | None, now: AdvancedSettings, system: str
) -> Advice | Kept:
    from ballastd.hostsetup import recommend_floor_of  # noqa: PLC0415

    name = f"floor_bytes of {span.pool}"
    if span.samples < now.tune_min_samples:
        return Kept(name=name, why="not measured often enough")
    least = recommend_floor_of(span.kind, span.capacity_bytes, system)
    wanted = _room(span.swing, span.capacity_bytes, least, now)
    moved = f"free memory moved by {_mib(span.swing)} during the benchmark"
    current = None if pool is None else pool.floor
    proposed = wanted
    if pool is not None:
        if not _enough_more(pool.floor, wanted, now):
            return Kept(name=name, why=f"{moved}, and what is set covers that")
        proposed = min(wanted, span.capacity_bytes - pool.largest)
        if not _enough_more(pool.floor, proposed, now):
            why = f"{moved}, but the largest workload leaves no room for {_mib(wanted)}"
            return Kept(name=name, why=why)
    if proposed < wanted:
        moved += f"; the largest workload leaves no room for {_mib(wanted)}"
    return Advice(
        pool=span.pool,
        current=current,
        proposed=proposed,
        why=moved,
        line=f"floor_bytes = {proposed}",
    )


def _check(result: BenchResult, now: AdvancedSettings, here: Machine, at: datetime) -> None:
    if result.machine != here:
        raise BenchResultUnusable(
            "the benchmark ran on another kind of machine: run `ballast bench` here"
        )
    age = at - result.started_at
    if age > timedelta(days=now.tune_max_age_days):
        raise BenchResultUnusable(
            f"the benchmark is older than {now.tune_max_age_days} days: run `ballast bench` again"
        )
    if age < -_LATE_CLOCK:
        raise BenchResultUnusable("the benchmark is dated in the future")


def propose(
    result: BenchResult,
    settings: AdvancedSettings,
    pools: Mapping[str, PoolNow],
    *,
    here: Machine,
    at: datetime,
) -> TunePlan:
    """What ``result`` says about ``settings`` and the configured ``pools`` of this machine.

    Raises :class:`~ballastd.errors.BenchResultUnusable` if it is too old or not from here.
    """
    _check(result, settings, here, at)
    found: list[Change | Advice | Kept | None] = [
        _sweep(result, settings),
        _commit(result, settings),
        *(
            _floor(span, pools.get(span.pool), settings, result.machine.system.lower())
            if span.pool in pools or not pools
            else Kept(name=f"floor_bytes of {span.pool}", why="no such pool is configured")
            for span in result.pools
        ),
    ]
    changes = tuple(each for each in found if isinstance(each, Change))
    said = json.dumps([result.run_id, [[c.name, c.current, c.proposed] for c in changes]])
    return TunePlan(
        plan_id=f"tune-{hashlib.sha256(said.encode()).hexdigest()[:16]}",
        run_id=result.run_id,
        changes=changes,
        advice=tuple(each for each in found if isinstance(each, Advice)),
        kept=tuple(each for each in found if isinstance(each, Kept)),
    )
