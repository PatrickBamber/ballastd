"""How full each memory pool is, and what could be said about it. Pure, for people only.

No decision of the daemon uses any of this: admission reads the ledger's headroom. Nothing
here changes a configuration, stops a workload or frees anything.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from ballastd.ledger import PoolHeadroom
from ballastd.topology import PoolId

__all__ = [
    "Advice",
    "AdviceKind",
    "AdvisedPool",
    "AdvisedWorkload",
    "Level",
    "SeenCache",
    "advise",
    "pool_level",
    "suggested_cache",
    "suggested_charge",
    "worst_level",
]

Level = Literal["roomy", "low", "settling", "over", "unknown"]
AdviceKind = Literal["oversized", "undersized", "settling", "cache", "floor", "over", "kv_cache"]

_GIB: Final = 2**30
_OBSERVED_S: Final = 600.0
_CACHE_WATCHED_S: Final = 24 * 3600.0
_CACHE_BUSY_READINGS: Final = 100
_CACHE_WORTH_SAYING: Final = _GIB
_ABOVE_WORTH_SAYING: Final = _GIB // 10
_SEVERITY: Final[tuple[Level, ...]] = ("roomy", "unknown", "settling", "low", "over")


def pool_level(headroom: PoolHeadroom, *, starting: bool, complete: bool) -> Level:
    """``starting``: a workload of this pool is STARTING. ``complete``: nothing was missing
    from the last measurement. While either says the figures are still moving, a pool below
    its floor is ``settling``, not ``over``."""
    free = headroom.headroom
    if free is None:
        return "unknown"
    if free < headroom.floor and (starting or not complete):
        return "settling"
    if free < 0:
        return "over"
    if free < headroom.floor or 10 * free < headroom.capacity:
        return "low"
    return "roomy"


def worst_level(levels: Iterable[Level]) -> Level:
    return max(levels, key=_SEVERITY.index, default="unknown")


def suggested_charge(peak: int) -> int:
    """A tenth above the most that was used, rounded up to a whole GiB."""
    return -(-peak * 11 // (10 * _GIB)) * _GIB


@dataclass(frozen=True, slots=True)
class AdvisedPool:
    headroom: PoolHeadroom
    level: Level
    graphics: bool = False
    cache: int | None = None


@dataclass(frozen=True, slots=True)
class SeenCache:
    """The KV cache of a vLLM server, over all the time it was watched at this size."""

    size: int
    conversation: int
    peak: int
    watched_s: float
    busy_readings: int
    least: int
    """What the blocks for ``max_requests`` take. With less, some models do not start."""
    max_requests: int


def suggested_cache(seen: SeenCache) -> int:
    """Twice the most that was seen, and room for one and a quarter of the longest
    conversation, and never less than a start needs, rounded up to a whole GiB."""
    needed = max(2 * seen.peak, seen.conversation * 5 // 4, seen.least * 9 // 8)
    return -(-needed // _GIB) * _GIB


@dataclass(frozen=True, slots=True)
class AdvisedWorkload:
    workload_id: str
    spec_name: str
    charges: Mapping[PoolId, int]
    running: bool = False
    starting: bool = False
    debt: Mapping[PoolId, int] = field(default_factory=dict)
    """What it still owes per pool."""
    peak: Mapping[PoolId, int] = field(default_factory=dict)
    """The most that was measured at one time per pool."""
    observed_s: float = 0.0
    """For how long it has been both running and measured."""
    fully_measured: bool = False
    """``peak`` misses nothing, so a smaller charge can be justified by it."""
    typical_start_s: float | None = None
    cache: SeenCache | None = None


@dataclass(frozen=True, slots=True)
class Advice:
    kind: AdviceKind
    reason: str
    workload_id: str | None = None
    spec_name: str | None = None
    pool: PoolId | None = None
    bytes: int | None = None
    """What it is about: the workload's charge in the pool, or the pool's amount."""
    suggested_bytes: int | None = None
    """For ``oversized`` and ``undersized``: the charge that would fit."""


def advise(
    pools: Iterable[AdvisedPool], workloads: Iterable[AdvisedWorkload]
) -> tuple[Advice, ...]:
    """The most pressing first: what is wrong, then what is going on, then what is good to know."""
    pools = tuple(pools)
    workloads = tuple(sorted(workloads, key=lambda w: w.workload_id))
    return (
        *(_over(p) for p in pools if p.level == "over"),
        *(a for w in workloads for a in _undersized(w)),
        *(_settling(w) for w in workloads if w.starting),
        *(a for w in workloads for a in _oversized(w)),
        *(a for w in workloads for a in _kv_cache(w)),
        *(_floor(p) for p in pools if p.level in ("low", "over", "settling") and p.headroom.floor),
        *(_cache(p) for p in pools if (p.cache or 0) >= _CACHE_WORTH_SAYING),
    )


def _size(amount: int) -> str:
    return f"{amount / _GIB:.1f}".removesuffix(".0")


def _duration(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"


def _memory(pool: AdvisedPool) -> str:
    return f"graphics memory ({pool.headroom.pool_id})" if pool.graphics else "memory"


def _over(pool: AdvisedPool) -> Advice:
    ph = pool.headroom
    assert ph.headroom is not None  # noqa: S101 - "over" is an observed pool
    assert ph.observed_available is not None  # noqa: S101
    promises = []
    if ph.debt > ph.release_credit:
        promises.append(f"{_size(ph.debt - ph.release_credit)} GiB is still promised to workloads")
    if ph.reservation_debt:
        promises.append(f"{_size(ph.reservation_debt)} GiB is held by reservations")
    available = ph.observed_available + max(0, ph.release_credit - ph.debt)
    return Advice(
        "over",
        f"{_size(-ph.headroom)} GiB too little {_memory(pool)}: {' and '.join(promises)}, "
        f"but only {_size(available)} GiB is free. "
        f"{_size(ph.other_used or 0)} GiB is unattributed",
        pool=ph.pool_id,
        bytes=-ph.headroom,
    )


def _undersized(workload: AdvisedWorkload) -> Iterable[Advice]:
    for pool, charge in sorted(workload.charges.items()):
        peak = workload.peak.get(pool, 0)
        if peak - charge < _ABOVE_WORTH_SAYING:
            continue
        suggested = suggested_charge(peak)
        yield Advice(
            "undersized",
            f"{workload.spec_name} used {_size(peak)} GiB, more than its {_size(charge)} GiB. "
            f"Set its size to {_size(suggested)} GiB",
            workload.workload_id,
            workload.spec_name,
            pool,
            charge,
            suggested,
        )


def _oversized(workload: AdvisedWorkload) -> Iterable[Advice]:
    if not (workload.running and workload.fully_measured and workload.observed_s >= _OBSERVED_S):
        return
    for pool, charge in sorted(workload.charges.items()):
        peak = workload.peak.get(pool, 0)
        if not peak:
            continue
        suggested = suggested_charge(peak)
        spare = charge - suggested
        if spare < 2 * _GIB or 10 * spare < charge:
            continue
        yield Advice(
            "oversized",
            f"{workload.spec_name} used at most {_size(peak)} of its {_size(charge)} GiB in "
            f"{_duration(workload.observed_s)}, so {_size(suggested)} GiB would be enough",
            workload.workload_id,
            workload.spec_name,
            pool,
            charge,
            suggested,
        )


def _settling(workload: AdvisedWorkload) -> Advice:
    pool = max(sorted(workload.charges), key=lambda p: workload.debt.get(p, 0))
    left, charge = workload.debt.get(pool, 0), workload.charges[pool]
    progress = (
        f"{_size(left)} of its {_size(charge)} GiB is not loaded yet"
        if left
        else "its memory is loaded"
    )
    typical = workload.typical_start_s
    usual = "" if typical is None else f". A start usually takes {_duration(typical)}"
    return Advice(
        "settling",
        f"{workload.spec_name} is still starting: {progress}{usual}",
        workload.workload_id,
        workload.spec_name,
        pool,
        left,
    )


def _kv_cache(workload: AdvisedWorkload) -> Iterable[Advice]:
    seen = workload.cache
    if seen is None or not workload.running:
        return
    if seen.watched_s < _CACHE_WATCHED_S or seen.busy_readings < _CACHE_BUSY_READINGS:
        return
    fits = suggested_cache(seen)
    if seen.size - fits < _GIB:
        return
    yield Advice(
        "kv_cache",
        f"{workload.spec_name} sets {_size(seen.size)} GiB aside for its KV cache. The most seen "
        f"in use was {seen.peak / _GIB:.2f} GiB, in readings over "
        f"{seen.watched_s / 3600:.0f} hours. "
        f"{_size(fits)} GiB leaves room for twice that and for one conversation of full length, "
        "but fewer long ones at once and less reuse of earlier prompts. Set "
        f"--kv-cache-memory-bytes {fits // _GIB}G; it applies at the next start, "
        f"which needs --max-num-seqs to be at most {seen.max_requests}",
        workload.workload_id,
        workload.spec_name,
        bytes=seen.size,
        suggested_bytes=fits,
    )


def _floor(pool: AdvisedPool) -> Advice:
    floor = pool.headroom.floor
    return Advice(
        "floor",
        f"{_size(floor)} GiB of {_memory(pool)} is always kept back so this computer stays usable",
        pool=pool.headroom.pool_id,
        bytes=floor,
    )


def _cache(pool: AdvisedPool) -> Advice:
    assert pool.cache is not None  # noqa: S101 - only said about a known cache
    return Advice(
        "cache",
        f"{_size(pool.cache)} GiB of file cache already counts as free. There is no need to "
        "clear it",
        pool=pool.headroom.pool_id,
        bytes=pool.cache,
    )
