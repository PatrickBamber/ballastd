"""Deterministic eviction planning (pure; never mutates the ledger).

Given the charges of a target workload and the current
:class:`~ballastd.ledger.ChargeLedger`, compute which running workloads to
stop so that, on **every** pool the target charges::

    headroom(p) + Σ_{v ∈ victims} gain(v, p) >= floor(p) + charge(target, p)

``gain(v, p)`` is what verified release of ``v`` returns to pool ``p``: its
outstanding debt ``max(0, charge - usage)`` plus the release credit of its
observed usage, i.e. ``Σ_d max(charge(v, d), usage(v, d))`` over ``v``'s
domains in ``p``. The plan is an *estimate*; the admission gate is re-checked
against fresh observations after the victims' release is verified.

A victim never has a higher priority than the incoming work: a lower or equal priority
is allowed, a strictly higher one is not, however long it was idle.

Candidate order is total and input-order independent:

1. lowest ``priority`` first,
2. then oldest activity (longest idle) first,
3. then ``workload_id``.

Only RUNNING workloads that are evictable (not pinned), not the target, not
claimed by another eviction switch and sharing a short pool with the target are
eligible: STARTING, RESERVED and STOPPING workloads are never chosen. Of these,
those with a higher priority than the incoming work are left alone; an infeasible
plan names them in :attr:`EvictionPlan.outranked`. Victims
are taken greedily in candidate order until every deficit is covered, then
redundant victims are pruned in reverse order (most-preferred-to-keep first),
so a plan never stops a workload it does not need.

:func:`plan_reservation` plans a pool-level memory reservation the same way:
its "charge" is the reserved byte count on one pool. A reservation has no priority
of its own and counts as priority 0, the default.

An enforced commit limit (see :mod:`ballastd.ledger`) is one more deficit that victims
have to cover: a victim's gain for it is its release gain over all pools. Victims still
have to share a pool with the incoming work. A commit limit that had to be observed and was
not is a blocker like an unobserved pool: no eviction is planned, as none would make it known.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ballastd.ledger import COMMIT_UNOBSERVED, ChargeLedger, CommitHeadroom, LedgerEntry
from ballastd.lifecycle import WorkloadState
from ballastd.topology import DomainId, PoolId, Topology

__all__ = [
    "CommitPlan",
    "EvictionPlan",
    "PoolPlan",
    "VictimInfo",
    "WorkloadPolicy",
    "plan_eviction",
    "plan_reservation",
    "release_gain",
]


@dataclass(frozen=True, slots=True)
class WorkloadPolicy:
    """Eviction policy for a workload spec."""

    priority: int = 0
    """Lower priorities are evicted first. Work never evicts a strictly higher priority."""
    evictable: bool = True
    """``False`` pins the workload: it is never chosen as a victim."""


@dataclass(frozen=True, slots=True)
class VictimInfo:
    """Policy facts about a potential victim; memory facts come from the ledger.

    It is a victim only for incoming work of its own priority or a higher one.
    """

    workload_id: str
    priority: int = 0
    last_active_ns: int = 0
    """Last renewal (or arming) instant: smaller means idle for longer."""
    evictable: bool = True

    @property
    def sort_key(self) -> tuple[int, int, str]:
        return (self.priority, self.last_active_ns, self.workload_id)


@dataclass(frozen=True, slots=True)
class PoolPlan:
    pool_id: PoolId
    required: int
    """``floor + charge`` of the target on this pool."""
    headroom: int | None
    """Current headroom (``None``: the pool has not been observed)."""
    recovered: int
    """Bytes the planned victims return to this pool."""

    @property
    def projected(self) -> int | None:
        return None if self.headroom is None else self.headroom + self.recovered

    @property
    def satisfied(self) -> bool:
        return self.projected is not None and self.projected >= self.required


@dataclass(frozen=True, slots=True)
class CommitPlan:
    required: int
    """Commit floor + the whole charge of the target."""
    headroom: int
    recovered: int

    @property
    def projected(self) -> int:
        return self.headroom + self.recovered

    @property
    def satisfied(self) -> bool:
        return self.projected >= self.required


@dataclass(frozen=True, slots=True)
class EvictionPlan:
    """What admitting the incoming work would stop.

    ``priority`` is that of the incoming work. ``outranked`` names, sorted, the
    workloads of an infeasible plan that were left alone only because their
    priority is higher, and that hold memory of a pool which stays short. They
    are not in ``reasons``, which lists blockers that can pass by themselves.
    """

    workload_id: str | None
    victims: tuple[str, ...]
    pools: tuple[PoolPlan, ...]
    reasons: tuple[str, ...] = ()
    """Non-capacity blockers (unobserved or switch-locked pools, unobserved commit limit)."""
    priority: int = 0
    outranked: tuple[str, ...] = ()
    commit: CommitPlan | None = None
    """``None``: the commit limit is not observed or not enforced."""

    @property
    def feasible(self) -> bool:
        commit_ok = self.commit is None or self.commit.satisfied
        return not self.reasons and commit_ok and all(p.satisfied for p in self.pools)

    @property
    def needs_eviction(self) -> bool:
        return bool(self.victims)

    def priority_note(self) -> str | None:
        """Which workloads were left alone for their higher priority, or ``None``."""
        if not self.outranked:
            return None
        return (
            f"not evicted, as they have a higher priority than {self.priority}: "
            f"{', '.join(self.outranked)}"
        )

    def describe(self) -> str:
        parts = list(self.reasons)
        for p in self.pools:
            if not p.satisfied:
                if p.headroom is None:
                    parts.append(f"{p.pool_id}: unobserved")
                else:
                    parts.append(
                        f"{p.pool_id}: need {p.required} bytes, headroom {p.headroom}, "
                        f"evictable {p.recovered}"
                    )
        if self.commit is not None and not self.commit.satisfied:
            parts.append(
                f"commit limit (RAM + page file): need {self.commit.required} bytes, "
                f"headroom {self.commit.headroom}, evictable {self.commit.recovered}"
            )
        if (note := self.priority_note()) is not None:
            parts.append(note)
        if not parts:
            return "feasible" + (f", evicting {', '.join(self.victims)}" if self.victims else "")
        return "infeasible: " + "; ".join(parts)


def release_gain(topology: Topology, entry: LedgerEntry, pool_id: PoolId) -> int:
    """Headroom regained on ``pool_id`` once ``entry``'s release is verified."""
    return sum(
        max(charge, entry.usage.get(domain_id, 0))
        for domain_id, charge in entry.charges.items()
        if topology.pool_of(domain_id) == pool_id
    )


def _commit_gain(entry: LedgerEntry) -> int:
    """Commit regained once ``entry``'s release is verified."""
    return sum(max(charge, entry.usage.get(d, 0)) for d, charge in entry.charges.items())


def _commit_recovered(commit: CommitHeadroom, victims: Iterable[LedgerEntry]) -> int:
    """Commit that the release of ``victims`` returns. Their measured usage may include shared
    pages, so it is no more than what brings the whole limit back but for what others owe."""
    entries = tuple(victims)
    owed = sum(entry.debt(domain_id) for entry in entries for domain_id in entry.charges)
    most = commit.limit - commit.observed_available + owed
    return min(sum(map(_commit_gain, entries)), most)


def _gain(topology: Topology, entry: LedgerEntry, resource: PoolId | None) -> int:
    """``None`` stands for the commit limit."""
    return _commit_gain(entry) if resource is None else release_gain(topology, entry, resource)


def _required(topology: Topology, charges: Mapping[DomainId, int]) -> dict[PoolId, int]:
    per_pool = topology.aggregate_by_pool(charges)
    return {p: topology.pool(p).floor_bytes + c for p, c in sorted(per_pool.items())}


def plan_eviction(
    ledger: ChargeLedger,
    charges: Mapping[DomainId, int],
    candidates: Iterable[VictimInfo],
    *,
    workload_id: str | None = None,
    priority: int = 0,
) -> EvictionPlan:
    """Plan the victims needed to admit ``charges`` (dry run: nothing is mutated).

    ``workload_id`` names the target if it is already registered in the ledger
    (it is then never its own victim, and its own switch lock is ignored).
    ``priority`` is that of the target: no candidate above it is a victim.
    """
    required = _required(ledger.topology, charges)
    total = sum(charges.values())
    return _plan(ledger, required, candidates, workload_id, priority, charge=total)


def plan_reservation(
    ledger: ChargeLedger,
    pool_id: PoolId,
    nbytes: int,
    candidates: Iterable[VictimInfo],
    *,
    reservation_id: str | None = None,
    priority: int = 0,
) -> EvictionPlan:
    """Plan the victims needed to reserve ``nbytes`` on ``pool_id`` (dry run).

    ``reservation_id`` names the reservation if it already switches (its own
    switch lock is then ignored). A reservation counts as priority 0: no
    candidate above ``priority`` is a victim.
    """
    required = {pool_id: ledger.topology.pool(pool_id).floor_bytes + nbytes}
    return _plan(ledger, required, candidates, reservation_id, priority, charge=nbytes)


def _plan(
    ledger: ChargeLedger,
    required: Mapping[PoolId, int],
    candidates: Iterable[VictimInfo],
    workload_id: str | None,
    priority: int,
    *,
    charge: int,
) -> EvictionPlan:
    topology = ledger.topology
    headroom = {p: ledger.pool_headroom(p).headroom for p in required}

    reasons: list[str] = []
    locks = ledger.locked_pools(exclude=workload_id)
    reasons.extend(
        f"{p}: locked by eviction switch of {locks[p]}" for p in sorted(required) if p in locks
    )
    reasons.extend(f"{p}: unobserved" for p in sorted(required) if headroom[p] is None)
    if ledger.commit_unobserved(charge):
        reasons.append(COMMIT_UNOBSERVED)

    deficit: dict[PoolId | None, int] = {
        p: required[p] - h for p, h in headroom.items() if h is not None and h < required[p]
    }
    commit = ledger.commit_headroom()
    if commit is not None and not commit.enforced:
        commit = None
    if commit is not None and commit.headroom < commit.floor + charge:
        deficit[None] = commit.floor + charge - commit.headroom
    chosen: list[str] = []
    above: list[VictimInfo] = []
    if deficit and not reasons:
        eligible = _eligible(ledger, deficit, set(required), candidates, workload_id)
        above = [i for i in eligible if i.priority > priority]
        chosen = _choose(ledger, deficit, [i for i in eligible if i.priority <= priority])

    pools = tuple(
        PoolPlan(
            pool_id=p,
            required=required[p],
            headroom=headroom[p],
            recovered=sum(release_gain(topology, ledger.entry(v), p) for v in chosen),
        )
        for p in sorted(required)
    )
    short: list[PoolId | None] = [p.pool_id for p in pools if not p.satisfied]
    commit_plan = None
    if commit is not None:
        commit_plan = CommitPlan(
            required=commit.floor + charge,
            headroom=commit.headroom,
            recovered=_commit_recovered(commit, [ledger.entry(v) for v in chosen]),
        )
        if not commit_plan.satisfied:
            short.append(None)
    outranked = tuple(
        sorted(
            i.workload_id
            for i in above
            if any(_gain(topology, ledger.entry(i.workload_id), p) > 0 for p in short)
        )
    )
    return EvictionPlan(
        workload_id,
        tuple(chosen),
        pools,
        tuple(reasons),
        priority=priority,
        outranked=outranked,
        commit=commit_plan,
    )


def _eligible(
    ledger: ChargeLedger,
    deficit: Mapping[PoolId | None, int],
    pools: set[PoolId],
    candidates: Iterable[VictimInfo],
    target: str | None,
) -> list[VictimInfo]:
    claimed = ledger.claimed_victims()
    best: dict[str, VictimInfo] = {}
    for info in candidates:
        # Deduplicate deterministically: keep the most evictable reading of each id.
        prior = best.get(info.workload_id)
        if prior is None or (not info.evictable, info.sort_key) < (
            not prior.evictable,
            prior.sort_key,
        ):
            best[info.workload_id] = info
    entries = {e.workload_id: e for e in ledger.entries()}
    eligible = []
    for info in best.values():
        if not info.evictable or info.workload_id == target or info.workload_id in claimed:
            continue
        entry = entries.get(info.workload_id)
        if entry is None or entry.state is not WorkloadState.RUNNING:
            continue
        if not ledger.pools_of(entry.workload_id) & pools:
            continue
        if any(_gain(ledger.topology, entry, p) > 0 for p in deficit):
            eligible.append(info)
    eligible.sort(key=lambda i: i.sort_key)
    return eligible


def _choose(
    ledger: ChargeLedger,
    deficit: Mapping[PoolId | None, int],
    ordered: list[VictimInfo],
) -> list[str]:
    topology = ledger.topology
    gains = {
        i.workload_id: {p: _gain(topology, ledger.entry(i.workload_id), p) for p in deficit}
        for i in ordered
    }

    def covered(selection: list[str]) -> bool:
        return all(sum(gains[v][p] for v in selection) >= need for p, need in deficit.items())

    chosen: list[str] = []
    remaining = dict(deficit)
    for info in ordered:
        if all(r <= 0 for r in remaining.values()):
            break
        g = gains[info.workload_id]
        if any(g[p] > 0 and remaining[p] > 0 for p in remaining):
            chosen.append(info.workload_id)
            remaining = {p: r - g[p] for p, r in remaining.items()}
    if not covered(chosen):
        return chosen  # infeasible: report every eligible victim's contribution
    for victim in reversed(list(chosen)):
        trial = [v for v in chosen if v != victim]
        if covered(trial):
            chosen = trial
    return chosen
