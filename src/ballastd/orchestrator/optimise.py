"""``ballast optimise``: give back the memory of workloads that nothing uses.

A plan names the workloads that are :class:`~ballastd.usage.Idle` and may be reclaimed. It
stops nothing. Applying it asks the server of each one again and, in the same synchronous
step that reads the answer, either begins the ordinary verified stop or skips the workload.
So a workload used since the plan is never stopped. What remains is a request that arrives
after the server answered and before the signal: ballastd is not in the path of requests.

An idle workload is offered although somebody holds its lease: memory that nothing uses helps
nobody. Two things hold it back: it is pinned, with ``reclaim_idle = false`` or
``evictable = false``, or the :class:`~ballastd.idlepolicy.OptimisePolicy`
says so, by default because it was used several times lately.
"""

from __future__ import annotations

import asyncio
import secrets
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal

from ballastd.audit import audit
from ballastd.autosettings import AutoSettings
from ballastd.errors import UnknownPlan
from ballastd.idlepolicy import (
    IdleRules,
    IdleWorkload,
    NeverOffer,
    OptimisePolicy,
    RecentUse,
)
from ballastd.lease import Lease
from ballastd.lifecycle import WorkloadState
from ballastd.metrics import MetricsSource, Reading, VllmReading, read_metrics
from ballastd.orchestrator.cachewatch import CacheWatch
from ballastd.orchestrator.engine import Orchestrator
from ballastd.orchestrator.planner import release_gain
from ballastd.store.sqlite import WorkloadRecord
from ballastd.topology import PoolId
from ballastd.usage import Idle, InUse, Unknown, Use, UseTracker

__all__ = [
    "Applied",
    "AutoMode",
    "Candidate",
    "Kept",
    "KeptCode",
    "OptimisePlan",
    "Optimiser",
    "metrics_sources",
]

_PLANS: Final = 32

_NS: Final = 1_000_000_000

AutoMode = Literal["off", "balanced", "aggressive"]

Reader = Callable[[MetricsSource, float], Reading | None]

KeptCode = Literal["in_use", "unknown", "pinned", "recently_used", "busy"]
"""Why a workload stays, for programs; the reason says it for people."""


@dataclass(frozen=True, slots=True)
class Candidate:
    """An idle workload that the plan would stop."""

    workload_id: str
    lease_id: str
    since_ns: int
    """When it was last used. Another time when the plan is applied means use since then."""
    idle_s: float
    frees: Mapping[PoolId, int]

    @property
    def identity(self) -> tuple[str, str, int]:
        return self.workload_id, self.lease_id, self.since_ns


@dataclass(frozen=True, slots=True)
class Kept:
    """A running workload that stays, and why."""

    workload_id: str
    reason: str
    code: KeptCode


_Refusal = tuple[KeptCode, str]


@dataclass(frozen=True, slots=True)
class OptimisePlan:
    plan_id: str | None
    """``None`` if there is nothing to stop."""
    candidates: tuple[Candidate, ...]
    kept: tuple[Kept, ...]
    expires_in_s: float = 0.0

    @property
    def frees(self) -> Mapping[PoolId, int]:
        total: dict[PoolId, int] = {}
        for candidate in self.candidates:
            for pool, amount in candidate.frees.items():
                total[pool] = total.get(pool, 0) + amount
        return total


@dataclass(frozen=True, slots=True)
class Applied:
    stopped: tuple[str, ...] = ()
    skipped: tuple[Kept, ...] = ()
    failed: tuple[Kept, ...] = ()
    """Told to stop, but the release of the memory is not proven yet."""


@dataclass(frozen=True, slots=True)
class _Stored:
    plan: OptimisePlan
    expires_at_ns: int


@dataclass(slots=True)
class _Stop:
    candidate: Candidate
    task: asyncio.Task[bool] | None = None
    skipped: _Refusal | None = field(default=None)


def metrics_sources(orchestrator: Orchestrator) -> dict[str, MetricsSource]:
    """Where each running workload, by id, reports its figures."""
    sources = {}
    for entry in orchestrator.ledger.entries():
        record = orchestrator.store.get_workload(entry.workload_id)
        spec = None if record is None else orchestrator.specs.get(record.spec_name)
        if entry.state is WorkloadState.RUNNING and spec is not None and spec.metrics:
            sources[entry.workload_id] = spec.metrics
    return sources


class Optimiser:
    def __init__(
        self,
        orchestrator: Orchestrator,
        rules: Mapping[str, IdleRules],
        *,
        idle_after_s: float,
        policy: OptimisePolicy | None = None,
        read: Reader = read_metrics,
        max_age_s: float = 11,
        settings: AutoSettings | None = None,
    ) -> None:
        self.settings = settings or AutoSettings()
        self.auto_mode: AutoMode = "off"
        self.auto_history: list[str] = []
        self._pressure: dict[PoolId, int] = {}
        self._revision = self._last_sample = 0
        self._stopped_at: int | None = None
        self._max_age = max_age_s
        self._orch = orchestrator
        self.cache = CacheWatch(orchestrator.store, longest_gap_s=60)
        self._rules = dict(rules)
        self._default = IdleRules(idle_after_s)
        self._policy = RecentUse() if policy is None else policy
        self._read = read
        self._tracker = UseTracker()
        self._plans: OrderedDict[str, _Stored] = OrderedDict()
        shortest = min(p.idle_after_s for p in (*rules.values(), self._default))
        self.interval_s = max(0.1, min(15.0, shortest / 4))
        """Between two readings of each server."""

    async def observe(self) -> None:
        """Read every server once."""
        sources = metrics_sources(self._orch)
        self._tracker.keep_only(sources)
        self.cache.keep_only(sources)
        await asyncio.gather(*(self._observe(wid, source) for wid, source in sources.items()))

    async def _observe(self, workload_id: str, source: MetricsSource) -> int:
        asked = self._orch.now_ns()
        reading = await asyncio.to_thread(self._read, source, self.settings.answer_timeout_s)
        self._tracker.observe(
            workload_id, reading, asked_at_ns=asked, answered_at_ns=self._orch.now_ns()
        )
        if isinstance(reading, VllmReading) or reading is None:
            self._orch.history.counted(workload_id, reading, self._orch.now_ns())
        self.cache.note(workload_id, reading, self._orch.now_ns())
        return asked

    def awaiting_first_reading(self) -> bool:
        """A running server with metrics that has not been read since it started."""
        return any(not self._tracker.seen(wid) for wid in metrics_sources(self._orch))

    def use(self, workload_id: str, record: WorkloadRecord | None = None) -> Use | None:
        """``None`` unless it is running. ``record``: its row, if the caller has just read it."""
        found = self._running(workload_id, record)
        return None if found is None else self._use_lately(*found)

    def _use_lately(self, record: WorkloadRecord, lease: Lease) -> Use:
        longest_s = 3 * self.interval_s + self.settings.answer_timeout_s
        lately = self._orch.now_ns() - round(longest_s * _NS)
        return self._use(record, lease, read_since_ns=lately)

    def protection(
        self, workload_id: str, idle: Idle, record: WorkloadRecord | None = None
    ) -> str | None:
        """Why it stays although it is idle; ``None`` if ``apply`` may stop it."""
        held = self._held_back(workload_id, idle, record)
        return None if held is None else held[1]

    def _held_back(
        self, workload_id: str, idle: Idle, record: WorkloadRecord | None = None
    ) -> _Refusal | None:
        record = self._orch.store.get_workload(workload_id) if record is None else record
        name = "" if record is None else record.spec_name
        rules = self._rules_of(name)
        if not rules.evictable:
            return "pinned", "idle, but pinned (evictable = false)"
        if not rules.reclaim:
            return "pinned", "idle, but pinned (reclaim_idle = false)"
        uses = self._tracker.uses(workload_id)
        found = IdleWorkload(name, rules, self._orch.now_ns(), idle.since_ns, uses)
        reason = self._policy.keep(found)
        if reason is None:
            return None
        off = isinstance(self._policy, NeverOffer)
        return "pinned" if off else "recently_used", f"idle, but {reason}"

    def set_auto(self, mode: AutoMode) -> None:
        if mode != self.auto_mode:
            self.auto_mode = mode
            self._pressure.clear()
            self._revision += 1

    def configure(self, settings: AutoSettings) -> None:
        """Pressure is measured anew, and a pass under way begins no further stop."""
        if settings != self.settings:
            self.settings = settings
            self._pressure.clear()
            self._revision += 1

    def allow_age(self, max_age_s: float) -> None:
        """How old a sweep may be, after the time between two of them changed."""
        self._max_age = max_age_s

    def _rest(self) -> None:
        """The pause counts from the end of a stop: a slow one must not use it up."""
        self._stopped_at = self._orch.now_ns()
        self._pressure.clear()

    def _cooling(self) -> bool:
        if self._stopped_at is None:
            return False
        return self._orch.now_ns() < self._stopped_at + round(self.settings.cooldown_s * _NS)

    def _shortfalls(self) -> dict[PoolId, int]:
        if self.auto_mode == "off" or self._orch.closing:
            return {}
        age = self._orch.sweep_age_s()
        if age is None or age > self._max_age or self._orch.last_sweep_error:
            return {}
        st = self._orch.status()
        if (
            st.draining
            or st.inconsistent
            or st.unverified
            or st.inflight
            or st.stopping
            or st.reserving
            or any(st.starting.values())
        ):
            return {}
        wanted = {
            pool: self.settings.room(self.auto_mode, ph.capacity)
            for pool, ph in st.headroom.items()
        }
        return {
            pool: wanted[pool] - room
            for pool, ph in st.headroom.items()
            if (room := ph.admissible) is not None and room < wanted[pool]
        }

    def sample_pressure(self) -> None:
        """A failed, missing or healthy sample breaks the run of pressure for that pool."""
        now = self._orch.now_ns()
        if now - self._last_sample > self._max_age * _NS:
            self._pressure.clear()
        self._last_sample = now
        self._pressure = {p: self._pressure.get(p, now) for p in self._shortfalls()}

    async def automatic(self) -> None:
        """Verified stops for one pool, one after the other, at most ``stops_per_pass``. Neither
        creates nor consumes a manual plan."""
        mode = self.auto_mode
        if not self._pressure or mode == "off" or self._cooling():
            return
        revision, wait = self._revision, round(self.settings.pressure_s(mode) * _NS)
        for pool, since in sorted(self._pressure.items()):
            if self._last_sample - since < wait:
                continue

            def held(pool: PoolId = pool, since: int = since) -> bool:
                return self._pressure.get(pool) == since and not self._cooling()

            done = 0
            low_s = (self._orch.now_ns() - since) / _NS
            while done < self.settings.stops_per_pass:
                candidate = self._best(pool)
                if candidate is None:
                    break

                def still_low(pool: PoolId = pool, first: bool = done == 0) -> bool:
                    current = revision == self._revision and pool in self._shortfalls()
                    return current and (not first or held())

                if not await self._stop_one(candidate, pool, mode, low_s, still_low):
                    return
                done += 1
                if revision != self._revision:
                    return
            if done:
                return

    def _best(self, pool: PoolId) -> Candidate | None:
        """The idle workload that closes the gap of this pool with the least left over."""
        gap = self._shortfalls().get(pool)
        choices = [c for c in self._options()[0] if c.frees.get(pool, 0)]
        if gap is None or not choices:
            return None

        def rank(c: Candidate) -> tuple[bool, int, float]:
            gain = c.frees[pool]
            return gain < gap, abs(gain - gap), -c.idle_s

        return min(choices, key=rank)

    async def _stop_one(
        self,
        candidate: Candidate,
        pool: PoolId,
        mode: AutoMode,
        low_s: float,
        guard: Callable[[], bool],
    ) -> bool:
        """Whether its memory is proven to be free again."""
        stop = await self._stop(candidate, f"auto-{mode}", guard=guard)
        if stop.task is None:
            return False
        self._rest()
        ok = await asyncio.shield(stop.task)
        self._rest()
        outcome = "release verified" if ok else "release unverified, charge held"
        self.auto_history.insert(
            0,
            f"{mode} · {pool} below target for {low_s:.0f}s · "
            f"{candidate.workload_id} idle for {candidate.idle_s:.0f}s · {outcome}",
        )
        del self.auto_history[10:]
        return ok

    def _options(self) -> tuple[list[Candidate], list[Kept]]:
        now = self._orch.now_ns()
        candidates, kept = [], []
        for entry in self._orch.ledger.entries():
            wid = entry.workload_id
            found = self._running(wid)
            if found is None:
                continue
            lease, use = found[1], self._use_lately(*found)
            refusal = self._refusal(wid, use)
            if refusal is not None or not isinstance(use, Idle):
                code, reason = refusal or ("in_use", "in use")
                kept.append(Kept(wid, reason, code))
                continue
            topology = self._orch.ledger.topology
            gains = {p: release_gain(topology, entry, p) for p in topology.pool_ids}
            frees = {p: gain for p, gain in gains.items() if gain}
            idle_s = max(0, now - use.since_ns) / _NS
            candidates.append(Candidate(wid, lease.lease_id, use.since_ns, idle_s, frees))
        return candidates, kept

    def plan(self) -> OptimisePlan:
        """Names what is idle now. Changes nothing but the list of plans that can be applied."""
        now = self._orch.now_ns()
        candidates, kept = self._options()
        self._drop_expired(now)
        plan_id, expires_at = self._ticket(candidates, now) if candidates else (None, now)
        left = (expires_at - now) / _NS
        plan = OptimisePlan(plan_id, tuple(candidates), tuple(kept), left)
        if plan_id is not None:
            self._plans[plan_id] = _Stored(plan, expires_at)
            while len(self._plans) > _PLANS:
                self._plans.popitem(last=False)
        return plan

    def _ticket(self, candidates: list[Candidate], now_ns: int) -> tuple[str, int]:
        """Id and end of the plan. While half of its time is left the same proposal keeps both,
        so that asking often pushes out nobody's plan and prolongs none."""
        lifetime = round(self.settings.plan_lifetime_s * _NS)
        proposal = [c.identity for c in candidates]
        for plan_id, stored in self._plans.items():
            same = [c.identity for c in stored.plan.candidates] == proposal
            if same and stored.expires_at_ns - now_ns >= lifetime / 2:
                return plan_id, stored.expires_at_ns
        return f"opt-{secrets.token_hex(8)}", now_ns + lifetime

    async def apply(self, plan_id: str) -> Applied:
        """Stop what the plan names and is still idle. A plan can be applied once."""
        self._drop_expired(self._orch.now_ns())
        stored = self._plans.pop(plan_id, None)
        if stored is None:
            raise UnknownPlan(
                f"{plan_id} is not a current plan: it expired, was applied, or the daemon restarted"
            )
        stops = await asyncio.gather(*(self._stop(c, plan_id) for c in stored.plan.candidates))
        begun = [(s.candidate.workload_id, s.task) for s in stops if s.task is not None]
        done = await asyncio.gather(*(asyncio.shield(task) for _, task in begun))
        results = [(wid, ok) for (wid, _), ok in zip(begun, done, strict=True)]
        unverified = self._orch.status().unverified
        return Applied(
            stopped=tuple(wid for wid, ok in results if ok),
            skipped=tuple(
                Kept(s.candidate.workload_id, s.skipped[1], s.skipped[0])
                for s in stops
                if s.skipped is not None
            ),
            failed=tuple(
                Kept(wid, unverified.get(wid, "release could not be verified"), "busy")
                for wid, ok in results
                if not ok
            ),
        )

    async def _stop(
        self, candidate: Candidate, plan_id: str, *, guard: Callable[[], bool] | None = None
    ) -> _Stop:
        wid = candidate.workload_id
        source = metrics_sources(self._orch).get(wid)
        asked = None if source is None else await self._observe(wid, source)
        refusal = self._still_refused(candidate, asked)
        if guard is not None and not guard():
            return _Stop(candidate, skipped=("busy", "automatic reclaim no longer needed"))
        task = (
            None
            if refusal
            else self._orch.begin_reap(wid, WorkloadState.STOPPED, reason="idle_reclaimed")
        )
        if task is None:
            return _Stop(candidate, skipped=refusal or ("busy", "it is starting or stopping"))
        audit(
            "optimise.reclaim",
            plan_id=plan_id,
            workload_id=wid,
            lease_id=candidate.lease_id,
            planned_idle_s=candidate.idle_s,
        )
        return _Stop(candidate, task)

    def _still_refused(self, candidate: Candidate, asked_at_ns: int | None) -> _Refusal | None:
        """Synchronous with the stop that follows, so nothing changes in between."""
        found = self._running(candidate.workload_id)
        if found is None or found[1].lease_id != candidate.lease_id or asked_at_ns is None:
            return "busy", "it is no longer running"
        if self._orch.closing or self._orch.status().draining:
            return "busy", "the daemon is draining or stopping"
        use = self._use(*found, read_since_ns=asked_at_ns)
        if isinstance(use, Idle) and use.since_ns != candidate.since_ns:
            return "in_use", "used since the plan"
        return self._refusal(candidate.workload_id, use)

    def _running(
        self, workload_id: str, record: WorkloadRecord | None = None
    ) -> tuple[WorkloadRecord, Lease] | None:
        store = self._orch.store
        record = store.get_workload(workload_id) if record is None else record
        if record is None or record.state is not WorkloadState.RUNNING:
            return None
        if self._orch.is_busy(workload_id):
            return None
        lease = store.get_lease_by_workload(workload_id)
        return None if lease is None else (record, lease)

    def _rules_of(self, spec_name: str) -> IdleRules:
        return self._rules.get(spec_name, self._default)

    def _use(self, record: WorkloadRecord, lease: Lease, *, read_since_ns: int) -> Use:
        used = lease.last_renewed_at_ns or lease.armed_at_ns or lease.created_at_ns
        return self._tracker.use(
            lease.workload_id,
            lease_used_ns=used,
            idle_after_ns=round(self._rules_of(record.spec_name).idle_after_s * _NS),
            read_since_ns=read_since_ns,
        )

    def _refusal(self, workload_id: str, use: Use) -> _Refusal | None:
        match use:
            case InUse():
                return "in_use", "in use"
            case Unknown(reason):
                return "unknown", f"not known to be idle: {reason}"
            case Idle():
                return self._held_back(workload_id, use)

    def _drop_expired(self, now_ns: int) -> None:
        for plan_id in [p for p, stored in self._plans.items() if stored.expires_at_ns <= now_ns]:
            del self._plans[plan_id]
