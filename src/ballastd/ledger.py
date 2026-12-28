"""The charge ledger: pure headroom accounting, admission and startup gates.

This module implements the abstract machine of ``formal/BallastdLedger.tla``
for arbitrary topologies and byte counts.

Headroom equation, per physical pool ``p``::

    headroom(p) = observed_available(p)
                + release_credit(p)
                - Σ_i Σ_{d ∈ domains(i), pool(d) = p} debt(i, d)
                - Σ_{r, pool(r) = p} hold(r)

    debt(i, d) = charge(i, d)                                 if state(i) = RESERVED
               = max(0, charge(i, d) - observed_usage(i, d))  if state(i) ∈ {STARTING, RUNNING,
                                                                            STOPPING}
               = 0                                            otherwise

    hold(r) = max(0, bytes(r) - usage(r))   if r is active, attributed and measured
            = bytes(r)                      if r is active otherwise
            = 0                             while r still evicts

A launched workload, also while it is STARTING and its model loads, and an
attributed reservation owe only what is not used yet: what was allocated is
missing from ``observed_available`` and no longer owed, so nothing is counted
twice. Only measured usage counts. What was not measured stays owed, and
``begin_start`` forgets all usage, so the full charge is owed until the first
sweep measured the process. An unattributed (or not yet measured) one is held in
full. Its job's memory is then counted twice and ``headroom`` is a conservative
lower bound. Every gate uses ``headroom``; ``PoolHeadroom.observed_headroom``
omits reservations altogether and is telemetry only.

Gates (formal ``Admit`` and ``Start``):

* **Admission** (``reserve``): for every pool ``p`` the candidate charges,
  ``headroom(p) >= floor(p) + charge(candidate, p)``, where charges of domains
  sharing a pool are summed. No pool may be locked by another workload's
  eviction switch, and an evicting candidate's victims must all be verified
  released. On success the reservation is recorded in the same step.
* **Startup** (``begin_start``): the workload is RESERVED, no other workload is
  STARTING in any pool it charges (``OneStartup``), and every such pool still
  has ``headroom(p) >= floor(p)`` (its own reservation is already counted).

Observations (formal ``Observed``) arrive only as complete, atomic
:class:`ProbeSweep` values: availability for every pool plus usage for every
launched workload, from one instant, with a strictly increasing generation.
A sweep that is incomplete, refers to unknown workloads or is physically
impossible (``available + attributed usage > capacity``) is rejected whole.

Release credit (formal ``Verify``): when a launched workload's release is
verified, its usage *from the current sweep* is credited to each pool whose
current observation predates the verification. Because that usage and the
availability come from the same sweep and passed the capacity check, credit
can never push ``available + credit`` above physical capacity. Credits are
discarded when the next sweep is applied, and a workload can be released
exactly once, so memory is credited at most once.

Memory reservations (:mod:`ballastd.reservation`) are pool-level holds for
work ballastd does not launch. An *active* reservation owes ``hold(r)`` above
and is admitted by the same rule as a workload (``headroom(p) >= floor(p) +
bytes``, no switch lock held by anyone else). A reservation that must evict
first takes the pool's eviction switch exactly like an EVICTING workload (it
owes nothing yet, its victims move to STOPPING) and becomes active only once
every victim's release is verified.

Commit limit (Windows only; ``None`` elsewhere): every allocation, VRAM too, is charged
against RAM plus page files. Where a sweep reports it, all gates also need
``available - Σ debt - Σ hold >= floor + charge``, with debts and holds of every pool and
no release credit (freed commit counts from the next sweep). Where the guard is on, the host
has such a limit and a sweep does not report it, every non-zero charge is refused as
:data:`COMMIT_UNOBSERVED`, like a charge on a pool that was not observed. This can only refuse
more, so the invariants of the formal model still hold; the model itself leaves it out. It is
not a pool: it has no id and no charges of its own.

``headroom`` is never clamped: a negative value is a visible overcommit.
This module has no I/O and no clock: every time value is passed in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

from ballastd.errors import (
    AlreadyReleased,
    DuplicateWorkload,
    GateClosed,
    InvalidSweep,
    InvalidTransition,
    LedgerError,
    StaleObservation,
    SwitchLocked,
    UnknownDomain,
    UnknownReservation,
    UnknownWorkload,
    UnsatisfiableCharge,
)
from ballastd.lifecycle import (
    CHARGED_STATES,
    LAUNCHED_STATES,
    TERMINAL_STATES,
    WorkloadState,
    check_transition,
    require_state,
)
from ballastd.strict import MAX_BYTES, FrozenDict, freeze_mapping
from ballastd.topology import DomainId, PoolId, Topology

__all__ = [
    "COMMIT_UNOBSERVED",
    "ChargeLedger",
    "CommitCheck",
    "CommitGuard",
    "CommitHeadroom",
    "CommitReading",
    "GateDecision",
    "GateKind",
    "LedgerEntry",
    "PoolCheck",
    "PoolHeadroom",
    "PoolObservation",
    "ProbeSweep",
    "ReleaseCredit",
    "ReservationEntry",
]

COMMIT_UNOBSERVED = "commit unobserved"

_S = WorkloadState
_GATED_SOURCES = frozenset({_S.PENDING, _S.EVICTING})
_EVICTABLE = frozenset({_S.STARTING, _S.RUNNING, _S.STOPPING})


def _check_bytes(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be int bytes, got {type(value).__name__}")
    if not 0 <= value <= MAX_BYTES:
        raise ValueError(f"{name} must be within [0, {MAX_BYTES}], got {value}")
    return value


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    workload_id: str
    state: WorkloadState
    charges: Mapping[DomainId, int]
    usage: Mapping[DomainId, int] = field(default_factory=FrozenDict)
    victims: frozenset[str] = frozenset()
    """For an EVICTING candidate: the distinct workloads whose release it waits for."""

    def debt(self, domain_id: DomainId) -> int:
        """Outstanding bytes this workload may still claim in ``domain_id``."""
        charge = self.charges[domain_id]
        if self.state is _S.RESERVED:
            return charge
        if self.state in CHARGED_STATES:
            return max(0, charge - self.usage.get(domain_id, 0))
        return 0


@dataclass(frozen=True, slots=True)
class ReservationEntry:
    """A pool-level memory hold (see :mod:`ballastd.reservation`)."""

    reservation_id: str
    pool_id: PoolId
    bytes: int
    active: bool = True
    """``False`` while its eviction switch runs: it locks the pool but owes nothing yet."""
    victims: frozenset[str] = frozenset()
    """While switching: the workloads whose verified release it waits for."""
    attributed: bool = False
    """Its users' memory can be told apart (a cgroup or process was named)."""
    usage: int | None = None
    """Bytes its target used in the last sweep (``None``: not measured)."""

    def __post_init__(self) -> None:
        if self.usage is not None and not (self.attributed and self.active):
            raise LedgerError("only an active, attributed reservation has usage")

    @property
    def debt(self) -> int:
        """Bytes still owed: in full unless usage was measured (zero double-counting)."""
        if not self.active:
            return 0
        return max(0, self.bytes - (self.usage or 0))


@dataclass(frozen=True, slots=True)
class CommitReading:
    """The system's commit limit and what is left of it."""

    limit: int
    available: int

    def __post_init__(self) -> None:
        _check_bytes("commit limit", self.limit)
        _check_bytes("commit available", self.available)
        if self.available > self.limit:
            raise ValueError("commit available exceeds the commit limit")


@dataclass(frozen=True, slots=True)
class CommitGuard:
    """Whether admissions respect the commit limit, and how much of it they leave free."""

    enforced: bool = True
    floor_bytes: int = 2**30
    host_limited: bool = True
    """This host has a commit limit, so a sweep without a reading refuses every new charge.
    A ledger that once saw a reading takes the host to have one, whatever this says."""

    def __post_init__(self) -> None:
        _check_bytes("commit floor", self.floor_bytes)


@dataclass(frozen=True, slots=True)
class CommitHeadroom:
    limit: int
    floor: int
    observed_available: int
    debt: int
    """Outstanding workload charges of all pools."""
    reservation_debt: int
    """What active reservations of all pools still owe."""
    enforced: bool

    @property
    def headroom(self) -> int:
        """Unclamped: a negative value is a visible overcommit."""
        return self.observed_available - self.debt - self.reservation_debt

    @property
    def admissible(self) -> int:
        return self.headroom - self.floor


@dataclass(frozen=True, slots=True)
class CommitCheck:
    required: int
    headroom: int

    @property
    def ok(self) -> bool:
        return self.headroom >= self.required

    @property
    def shortfall(self) -> int:
        return max(0, self.required - self.headroom)


@dataclass(frozen=True, slots=True)
class ProbeSweep:
    """One atomic observation of the host.

    ``available`` must cover every pool; ``usage`` must cover every launched
    (STARTING/RUNNING/STOPPING) workload. Usage for workloads already released
    is accepted (the probe may have sampled before the release) but ignored,
    except for the physical capacity check.

    ``held`` is the measured usage of attributed reservations. It is optional
    evidence: a reservation missing from it stays held in full, and one
    released meanwhile is ignored.

    ``commit`` is ``None`` where the system has no commit limit or it could not be read.
    """

    generation: int
    observed_at_ns: int
    available: Mapping[PoolId, int]
    usage: Mapping[str, Mapping[DomainId, int]] = field(default_factory=FrozenDict)
    held: Mapping[str, int] = field(default_factory=FrozenDict)
    commit: CommitReading | None = None

    def __post_init__(self) -> None:
        if isinstance(self.generation, bool) or not isinstance(self.generation, int):
            raise TypeError("generation must be an int")
        if self.generation < 1:
            raise ValueError("generation must be >= 1")
        _check_bytes("observed_at_ns", self.observed_at_ns)
        for pool_id, amount in self.available.items():
            _check_bytes(f"available[{pool_id}]", amount)
        for wid, per_domain in self.usage.items():
            for domain_id, amount in per_domain.items():
                _check_bytes(f"usage[{wid}][{domain_id}]", amount)
        for rid, amount in self.held.items():
            _check_bytes(f"held[{rid}]", amount)
        object.__setattr__(self, "available", freeze_mapping(self.available))
        object.__setattr__(self, "held", freeze_mapping(self.held))
        object.__setattr__(
            self,
            "usage",
            FrozenDict({w: freeze_mapping(u) for w, u in self.usage.items()}),
        )


@dataclass(frozen=True, slots=True)
class PoolObservation:
    pool_id: PoolId
    available_bytes: int
    generation: int
    observed_at_ns: int


@dataclass(frozen=True, slots=True)
class ReleaseCredit:
    workload_id: str
    pool_id: PoolId
    bytes: int
    generation: int
    verified_at_ns: int


@dataclass(frozen=True, slots=True)
class PoolHeadroom:
    pool_id: PoolId
    floor: int
    observed_available: int | None
    release_credit: int
    debt: int
    """Outstanding workload charges."""
    reserved: int = 0
    """Nominal size of all active memory reservations."""
    capacity: int = 0
    """Physical size of the pool, from the topology."""
    attributed: int = 0
    """The part of ``reserved`` whose use can be measured (a cgroup or process is named)."""
    reserved_in_use: int = 0
    """The part of ``attributed`` its targets were measured to use already."""
    settling: int = 0
    """The part of ``debt`` owed by STARTING workloads."""
    workload_used: int = 0
    """Measured usage of the workloads (telemetry only)."""
    reservation_used: int = 0
    """Measured usage of the reservations, also beyond their size (telemetry only)."""

    def __post_init__(self) -> None:
        if not 0 <= self.reserved_in_use <= self.attributed <= self.reserved:
            raise LedgerError(f"{self.pool_id}: inconsistent reservation totals")

    @property
    def other_used(self) -> int | None:
        """What is neither available nor measured as ours (telemetry only)."""
        if self.observed_available is None:
            return None
        ours = self.workload_used + self.reservation_used
        return max(0, self.capacity - self.observed_available - ours)

    @property
    def reservation_debt(self) -> int:
        """What reservations still owe: all of ``reserved`` but what is measurably in use."""
        return self.reserved - self.reserved_in_use

    @property
    def unattributed(self) -> int:
        """The part of ``reserved`` whose use is unknown (counted twice once it is used)."""
        return self.reserved - self.attributed

    @property
    def observed_headroom(self) -> int | None:
        """Observed headroom after workload debt, before reservations (telemetry only).

        Never gate on this: it ignores what reservations may still allocate.
        """
        if self.observed_available is None:
            return None
        return self.observed_available + self.release_credit - self.debt

    @property
    def headroom(self) -> int | None:
        """What every gate uses: ``observed_headroom - reservation_debt``.

        Exact when every reservation is measured, else a lower bound. Unclamped;
        ``None`` when the pool has not been observed yet.
        """
        observed = self.observed_headroom
        return None if observed is None else observed - self.reservation_debt

    @property
    def admissible(self) -> int | None:
        """Largest new charge that fits without eviction (unclamped: negative = below floor)."""
        headroom = self.headroom
        return None if headroom is None else headroom - self.floor


@dataclass(frozen=True, slots=True)
class PoolCheck:
    pool_id: PoolId
    domains: tuple[DomainId, ...]
    required: int
    """Headroom needed: ``floor + charge`` for admission, ``floor`` for startup."""
    headroom: int | None

    @property
    def ok(self) -> bool:
        return self.headroom is not None and self.headroom >= self.required

    @property
    def shortfall(self) -> int | None:
        """Bytes still missing, or ``None`` if unknown (unobserved pool)."""
        if self.headroom is None:
            return None
        return max(0, self.required - self.headroom)


class GateKind:
    ADMISSION = "admission"
    STARTUP = "startup"
    RESERVATION = "reservation"


@dataclass(frozen=True, slots=True)
class GateDecision:
    workload_id: str
    kind: str
    checks: tuple[PoolCheck, ...]
    reasons: tuple[str, ...] = ()
    """Non-capacity blockers: switch locks, unverified victims, concurrent startups."""
    commit: CommitCheck | None = None
    """``None``: the commit limit is not observed or not enforced. If it had to be observed,
    ``reasons`` has :data:`COMMIT_UNOBSERVED`."""

    @property
    def allowed(self) -> bool:
        commit_ok = self.commit is None or self.commit.ok
        return not self.reasons and commit_ok and all(c.ok for c in self.checks)

    @property
    def blocking(self) -> tuple[PoolCheck, ...]:
        return tuple(c for c in self.checks if not c.ok)


class ChargeLedger:
    """In-memory, single-writer ledger. Callers serialise access (the daemon's event loop)."""

    def __init__(self, topology: Topology) -> None:
        self._topology = topology
        self._entries: dict[str, LedgerEntry] = {}
        self._finished: dict[str, WorkloadState] = {}
        self._reservations: dict[str, ReservationEntry] = {}
        self._observations: dict[PoolId, PoolObservation] = {}
        self._generation = 0
        self._observed_at_ns = 0
        self._credits: tuple[ReleaseCredit, ...] = ()
        self._commit_reading: CommitReading | None = None
        self._commit_seen = False
        self._commit_guard = CommitGuard(host_limited=False)

    # -- read side ------------------------------------------------------------------

    @property
    def topology(self) -> Topology:
        return self._topology

    @property
    def generation(self) -> int:
        """Generation of the last applied sweep (0 before the first)."""
        return self._generation

    def entry(self, workload_id: str) -> LedgerEntry:
        try:
            return self._entries[workload_id]
        except KeyError:
            raise UnknownWorkload(workload_id) from None

    def entries(self) -> tuple[LedgerEntry, ...]:
        return tuple(self._entries.values())

    def finished_state(self, workload_id: str) -> WorkloadState | None:
        return self._finished.get(workload_id)

    def credits(self) -> tuple[ReleaseCredit, ...]:
        return self._credits

    def pools_of(self, workload_id: str) -> frozenset[PoolId]:
        return frozenset(self._topology.pool_of(d) for d in self.entry(workload_id).charges)

    def pool_headroom(self, pool_id: PoolId) -> PoolHeadroom:
        pool = self._topology.pool(pool_id)
        obs = self._observations.get(pool_id)
        credit = sum(c.bytes for c in self._credits if c.pool_id == pool_id)
        if obs is not None and obs.available_bytes + credit > pool.capacity_bytes:
            # Unreachable by construction (sweep capacity check); fail closed if not.
            raise LedgerError(f"{pool_id}: available + release credit exceeds capacity")
        debt = settling = used = 0
        for entry in self._entries.values():
            if entry.state not in CHARGED_STATES:
                continue
            for domain_id in entry.charges:
                if self._topology.pool_of(domain_id) == pool_id:
                    owed = entry.debt(domain_id)
                    debt += owed
                    used += entry.usage.get(domain_id, 0)
                    if entry.state is _S.STARTING:
                        settling += owed
        active = [r for r in self._reservations.values() if r.pool_id == pool_id and r.active]
        return PoolHeadroom(
            pool_id=pool_id,
            floor=pool.floor_bytes,
            observed_available=None if obs is None else obs.available_bytes,
            release_credit=credit,
            debt=debt,
            reserved=sum(r.bytes for r in active),
            attributed=sum(r.bytes for r in active if r.attributed),
            reserved_in_use=sum(r.bytes - r.debt for r in active),
            capacity=pool.capacity_bytes,
            settling=settling,
            workload_used=used,
            reservation_used=sum(r.usage or 0 for r in active),
        )

    def headroom(self) -> dict[PoolId, PoolHeadroom]:
        return {p: self.pool_headroom(p) for p in self._topology.pool_ids}

    @property
    def commit_guard(self) -> CommitGuard:
        return self._commit_guard

    def set_commit_guard(self, guard: CommitGuard) -> None:
        self._commit_guard = guard

    def commit_unobserved(self, charge: int) -> bool:
        """Must ``charge`` wait for a reading of the commit limit?"""
        guard = self._commit_guard
        return (
            charge > 0
            and guard.enforced
            and self._commit_reading is None
            and (guard.host_limited or self._commit_seen)
        )

    def commit_headroom(self) -> CommitHeadroom | None:
        """``None`` if this system has no commit limit, or none was observed."""
        reading = self._commit_reading
        if reading is None:
            return None
        debt = sum(
            entry.debt(domain_id)
            for entry in self._entries.values()
            if entry.state in CHARGED_STATES
            for domain_id in entry.charges
        )
        return CommitHeadroom(
            limit=reading.limit,
            floor=self._commit_guard.floor_bytes,
            observed_available=reading.available,
            debt=debt,
            reservation_debt=sum(r.debt for r in self._reservations.values()),
            enforced=self._commit_guard.enforced,
        )

    def _commit_check(self, charge: int) -> CommitCheck | None:
        found = self.commit_headroom()
        if found is None or not found.enforced:
            return None
        return CommitCheck(found.floor + charge, found.headroom)

    def locked_pools(self, *, exclude: str | None = None) -> dict[PoolId, str]:
        """Pools owned by an eviction switch, mapped to the switching workload/reservation."""
        locks: dict[PoolId, str] = {}
        for entry in self._entries.values():
            if entry.state is _S.EVICTING and entry.workload_id != exclude:
                for domain_id in entry.charges:
                    locks.setdefault(self._topology.pool_of(domain_id), entry.workload_id)
        for res in self._reservations.values():
            if not res.active and res.reservation_id != exclude:
                locks.setdefault(res.pool_id, res.reservation_id)
        return locks

    def claimed_victims(self) -> frozenset[str]:
        """Workloads already being evicted by some switch (workload or reservation)."""
        claimed = {v for e in self._entries.values() for v in e.victims}
        claimed.update(v for r in self._reservations.values() for v in r.victims)
        return frozenset(claimed)

    def reservation(self, reservation_id: str) -> ReservationEntry:
        try:
            return self._reservations[reservation_id]
        except KeyError:
            raise UnknownReservation(reservation_id) from None

    def reservations(self) -> tuple[ReservationEntry, ...]:
        return tuple(self._reservations.values())

    def reservation_gate(self, reservation_id: str, pool_id: PoolId, nbytes: int) -> GateDecision:
        """Admission guard of a memory reservation: same rule as a workload's ``Admit``.

        ``headroom(pool) >= floor + nbytes``, the pool is not locked by another
        switch, and (if the reservation evicted first) every victim is verified released.
        """
        self._topology.pool(pool_id)
        _check_bytes("reservation bytes", nbytes)
        reasons: list[str] = []
        locks = self.locked_pools(exclude=reservation_id)
        if pool_id in locks:
            reasons.append(f"{pool_id}: locked by eviction switch of {locks[pool_id]}")
        prior = self._reservations.get(reservation_id)
        if prior is not None:
            pending = sorted(v for v in prior.victims if v not in self._finished)
            if pending:
                reasons.append(f"victims not verified released: {', '.join(pending)}")
        if self.commit_unobserved(nbytes):
            reasons.append(COMMIT_UNOBSERVED)
        ph = self.pool_headroom(pool_id)
        check = PoolCheck(pool_id, (), ph.floor + nbytes, ph.headroom)
        return GateDecision(
            reservation_id,
            GateKind.RESERVATION,
            (check,),
            tuple(reasons),
            self._commit_check(nbytes),
        )

    def starting_in(self, pool_id: PoolId) -> tuple[str, ...]:
        return tuple(
            e.workload_id
            for e in self._entries.values()
            if e.state is _S.STARTING
            and any(self._topology.pool_of(d) == pool_id for d in e.charges)
        )

    def admission_gate(self, workload_id: str) -> GateDecision:
        """Formal ``Admit`` guard for a PENDING/EVICTING workload."""
        entry = self.entry(workload_id)
        if entry.state not in _GATED_SOURCES:
            raise InvalidTransition(
                f"admission applies to pending/evicting workloads, {workload_id} is "
                f"{entry.state.value}"
            )
        reasons: list[str] = []
        locks = self.locked_pools(exclude=workload_id)
        for pool_id in sorted(self.pools_of(workload_id)):
            if pool_id in locks:
                reasons.append(f"{pool_id}: locked by eviction switch of {locks[pool_id]}")
        pending = sorted(v for v in entry.victims if v not in self._finished)
        if pending:
            reasons.append(f"victims not verified released: {', '.join(pending)}")
        charge = sum(entry.charges.values())
        if self.commit_unobserved(charge):
            reasons.append(COMMIT_UNOBSERVED)
        checks = self._checks(entry, include_charge=True)
        return GateDecision(
            workload_id,
            GateKind.ADMISSION,
            checks,
            tuple(reasons),
            self._commit_check(charge),
        )

    def startup_gate(self, workload_id: str) -> GateDecision:
        """Formal ``Start`` guard for a RESERVED workload."""
        entry = self.entry(workload_id)
        if entry.state is not _S.RESERVED:
            raise InvalidTransition(
                f"startup applies to reserved workloads, {workload_id} is {entry.state.value}"
            )
        reasons = [
            f"{pool_id}: {', '.join(others)} already starting"
            for pool_id in sorted(self.pools_of(workload_id))
            if (others := self.starting_in(pool_id))
        ]
        if self.commit_unobserved(sum(entry.charges.values())):
            reasons.append(COMMIT_UNOBSERVED)
        checks = self._checks(entry, include_charge=False)
        return GateDecision(
            workload_id, GateKind.STARTUP, checks, tuple(reasons), self._commit_check(0)
        )

    def _checks(self, entry: LedgerEntry, *, include_charge: bool) -> tuple[PoolCheck, ...]:
        by_pool: dict[PoolId, list[DomainId]] = {}
        for domain_id in entry.charges:
            by_pool.setdefault(self._topology.pool_of(domain_id), []).append(domain_id)
        checks = []
        for pool_id, domains in sorted(by_pool.items()):
            ph = self.pool_headroom(pool_id)
            charge = sum(entry.charges[d] for d in domains) if include_charge else 0
            checks.append(
                PoolCheck(
                    pool_id=pool_id,
                    domains=tuple(sorted(domains)),
                    required=ph.floor + charge,
                    headroom=ph.headroom,
                )
            )
        return tuple(checks)

    # -- write side: lifecycle --------------------------------------------------------

    def admit(self, workload_id: str, charges: Mapping[DomainId, int]) -> LedgerEntry:
        """Register a request as PENDING with its declared per-domain charges."""
        if workload_id in self._entries or workload_id in self._finished:
            raise DuplicateWorkload(workload_id)
        if not charges:
            raise LedgerError(f"workload {workload_id} declares no charges")
        for domain_id, amount in charges.items():
            self._topology.pool_of(domain_id)
            _check_bytes(f"charge[{domain_id}]", amount)
        for pool_id, total in self._topology.aggregate_by_pool(charges).items():
            pool = self._topology.pool(pool_id)
            if total > pool.capacity_bytes - pool.floor_bytes:
                raise UnsatisfiableCharge(
                    f"{workload_id} charges {total} bytes on {pool_id}; at most "
                    f"{pool.capacity_bytes - pool.floor_bytes} can ever be admitted"
                )
        entry = LedgerEntry(workload_id, _S.PENDING, freeze_mapping(dict(charges)))
        self._entries[workload_id] = entry
        return entry

    def restore(
        self, workload_id: str, state: WorkloadState, charges: Mapping[DomainId, int]
    ) -> LedgerEntry:
        """Formal ``Recover``: re-register a persisted, already-admitted workload.

        The charges are validated exactly as :meth:`admit` does, but the entry
        is placed directly in its persisted charged ``state`` without re-running
        the admission or startup gates (it was admitted before the crash).
        """
        if require_state(state) not in CHARGED_STATES:
            raise LedgerError(f"{workload_id} is {state.value}; only charged states are restored")
        pending = self.admit(workload_id, charges)
        entry = LedgerEntry(workload_id, state, pending.charges)
        self._entries[workload_id] = entry
        return entry

    def begin_eviction(self, workload_id: str, victims: Iterable[str]) -> LedgerEntry:
        """Formal ``BeginSwitch``: take the switch for the candidate's pools and stop victims.

        Only allowed when admission is blocked on capacity alone. Victims are
        deduplicated, must be launched, must share a pool with the candidate and
        must not already be claimed by another switch. Victims move to STOPPING.
        """
        entry = self.entry(workload_id)
        if entry.state is not _S.PENDING:
            raise InvalidTransition(f"{workload_id} is {entry.state.value}, not pending")
        targets = frozenset(victims)
        if not targets:
            raise LedgerError("an eviction switch needs at least one victim")
        locks = self.locked_pools(exclude=workload_id)
        mine = self.pools_of(workload_id)
        if clash := sorted(p for p in mine if p in locks):
            raise SwitchLocked(f"{workload_id}: pools {clash} are locked by another switch")
        decision = self.admission_gate(workload_id)
        if decision.allowed:
            raise InvalidTransition(f"{workload_id} can be admitted without eviction")
        if self.commit_unobserved(sum(entry.charges.values())):
            raise GateClosed(decision)
        self._claim_victims(workload_id, mine, targets)
        return self._replace(entry, state=_S.EVICTING, victims=targets)

    def _claim_victims(
        self, switch: str, pools: frozenset[PoolId], targets: frozenset[str]
    ) -> None:
        """Validate eviction victims, then move them to STOPPING (shared by both switches)."""
        claimed = self.claimed_victims()
        for victim in sorted(targets):
            ventry = self.entry(victim)
            if ventry.state not in _EVICTABLE:
                raise InvalidTransition(f"victim {victim} is {ventry.state.value}")
            if victim in claimed:
                raise SwitchLocked(f"victim {victim} already belongs to another switch")
            if not (self.pools_of(victim) & pools):
                raise LedgerError(f"victim {victim} shares no pool with {switch}")
        for victim in sorted(targets):
            ventry = self._entries[victim]
            if ventry.state is not _S.STOPPING:
                self._replace(ventry, state=_S.STOPPING)

    def reserve(self, workload_id: str) -> GateDecision:
        """Formal ``Admit``: atomically check the admission gate and record the reservation."""
        decision = self.admission_gate(workload_id)
        if not decision.allowed:
            raise GateClosed(decision)
        entry = self._entries[workload_id]
        check_transition(entry.state, _S.RESERVED)
        self._replace(entry, state=_S.RESERVED, usage=FrozenDict(), victims=frozenset())
        return decision

    def begin_start(self, workload_id: str) -> GateDecision:
        """Formal ``Start``: move a RESERVED workload to STARTING if the startup gate allows."""
        decision = self.startup_gate(workload_id)
        if not decision.allowed:
            raise GateClosed(decision)
        self._replace(self._entries[workload_id], state=_S.STARTING, usage=FrozenDict())
        return decision

    def transition(self, workload_id: str, dst: WorkloadState) -> LedgerEntry:
        """Apply an ungated lifecycle step.

        * ``-> EVICTING/RESERVED/STARTING`` must use ``begin_eviction``/``reserve``/``begin_start``.
        * launched state ``-> STOPPED/FAILED`` must use :meth:`verify_release`.
        * PENDING/EVICTING/RESERVED ``-> STOPPED/FAILED`` cancels: nothing was launched,
          so any reservation is simply dropped (formal ``Close``).
        """
        dst = require_state(dst, "dst")
        entry = self.entry(workload_id)
        check_transition(entry.state, dst)
        if dst in (_S.EVICTING, _S.RESERVED, _S.STARTING):
            raise InvalidTransition(f"{dst.value} is gated; use the dedicated method")
        if dst in TERMINAL_STATES:
            if entry.state in LAUNCHED_STATES:
                raise InvalidTransition(
                    f"{workload_id} may hold memory; use verify_release() to reach {dst.value}"
                )
            del self._entries[workload_id]
            self._finished[workload_id] = dst
            return LedgerEntry(workload_id, dst, entry.charges)
        return self._replace(entry, state=dst)

    def verify_release(
        self, workload_id: str, final_state: WorkloadState, verified_at_ns: int
    ) -> tuple[ReleaseCredit, ...]:
        """Formal ``Verify``: a launched workload's memory is verifiably released.

        Removes the workload's charge and, for each pool whose current
        observation predates ``verified_at_ns``, credits the workload's usage
        from that same sweep. A second call raises :class:`AlreadyReleased`.
        """
        final_state = require_state(final_state, "final_state")
        if workload_id in self._finished:
            raise AlreadyReleased(workload_id)
        entry = self.entry(workload_id)
        if final_state not in TERMINAL_STATES:
            raise InvalidTransition(f"release must end in a terminal state, not {final_state}")
        if entry.state not in LAUNCHED_STATES:
            raise InvalidTransition(
                f"{workload_id} is {entry.state.value}; nothing was launched to release"
            )
        check_transition(entry.state, final_state)
        _check_bytes("verified_at_ns", verified_at_ns)

        new_credits: list[ReleaseCredit] = []
        for pool_id, used in sorted(self._topology.aggregate_by_pool(entry.usage).items()):
            obs = self._observations.get(pool_id)
            if used > 0 and obs is not None and obs.observed_at_ns < verified_at_ns:
                new_credits.append(
                    ReleaseCredit(workload_id, pool_id, used, obs.generation, verified_at_ns)
                )
        del self._entries[workload_id]
        self._finished[workload_id] = final_state
        self._credits = (*self._credits, *new_credits)
        return tuple(new_credits)

    # -- write side: memory reservations ---------------------------------------------------

    def check_reservation(self, reservation_id: str, pool_id: PoolId, nbytes: int) -> None:
        """Validate a reservation's pool and size (``UnsatisfiableCharge`` if it can never fit)."""
        pool = self._topology.pool(pool_id)
        _check_bytes("reservation bytes", nbytes)
        if nbytes <= 0:
            raise LedgerError(f"reservation {reservation_id} must hold at least one byte")
        if nbytes > pool.capacity_bytes - pool.floor_bytes:
            raise UnsatisfiableCharge(
                f"reservation {reservation_id} asks {nbytes} bytes on {pool_id}; at most "
                f"{pool.capacity_bytes - pool.floor_bytes} can ever be reserved"
            )

    def _require_matching(self, reservation_id: str, pool_id: PoolId, nbytes: int) -> None:
        prior = self._reservations.get(reservation_id)
        if prior is None:
            return
        if prior.active:
            raise LedgerError(f"reservation {reservation_id} already exists")
        if (prior.pool_id, prior.bytes) != (pool_id, nbytes):
            raise LedgerError(f"reservation {reservation_id} switched for a different amount")

    def begin_reservation_eviction(
        self, reservation_id: str, pool_id: PoolId, nbytes: int, victims: Iterable[str]
    ) -> ReservationEntry:
        """``BeginSwitch`` for a reservation: lock ``pool_id`` and move victims to STOPPING.

        Same rules as :meth:`begin_eviction`: only when the reservation is blocked
        on capacity alone, with launched victims in that pool that no other switch
        claims. The switching reservation owes nothing until :meth:`reserve_memory`.
        """
        self.check_reservation(reservation_id, pool_id, nbytes)
        if reservation_id in self._reservations:
            raise LedgerError(f"reservation {reservation_id} already exists")
        targets = frozenset(victims)
        if not targets:
            raise LedgerError("an eviction switch needs at least one victim")
        locks = self.locked_pools(exclude=reservation_id)
        if pool_id in locks:
            raise SwitchLocked(f"{reservation_id}: pool {pool_id} is locked by another switch")
        decision = self.reservation_gate(reservation_id, pool_id, nbytes)
        if decision.allowed:
            raise InvalidTransition(f"{reservation_id} can be reserved without eviction")
        if self.commit_unobserved(nbytes):
            raise GateClosed(decision)
        self._claim_victims(reservation_id, frozenset({pool_id}), targets)
        entry = ReservationEntry(reservation_id, pool_id, nbytes, active=False, victims=targets)
        self._reservations[reservation_id] = entry
        return entry

    def reserve_memory(
        self, reservation_id: str, pool_id: PoolId, nbytes: int, *, attributed: bool = False
    ) -> GateDecision:
        """Atomically check the reservation gate and record the active reservation.

        It owes its full size until a sweep measured its target (if any).
        """
        self.check_reservation(reservation_id, pool_id, nbytes)
        self._require_matching(reservation_id, pool_id, nbytes)
        decision = self.reservation_gate(reservation_id, pool_id, nbytes)
        if not decision.allowed:
            raise GateClosed(decision)
        self._reservations[reservation_id] = ReservationEntry(
            reservation_id, pool_id, nbytes, attributed=attributed
        )
        return decision

    def attribute_reservation(self, reservation_id: str) -> ReservationEntry:
        """An active reservation now has a target; the next sweep may measure it."""
        entry = self.reservation(reservation_id)
        if not entry.active:
            raise LedgerError(f"reservation {reservation_id} is not active yet")
        updated = replace(entry, attributed=True)
        self._reservations[reservation_id] = updated
        return updated

    def restore_reservation(
        self, reservation_id: str, pool_id: PoolId, nbytes: int, *, attributed: bool = False
    ) -> ReservationEntry:
        """Recovery: re-register a persisted, already-admitted reservation (no gate)."""
        self.check_reservation(reservation_id, pool_id, nbytes)
        if reservation_id in self._reservations:
            raise LedgerError(f"reservation {reservation_id} already exists")
        entry = ReservationEntry(reservation_id, pool_id, nbytes, attributed=attributed)
        self._reservations[reservation_id] = entry
        return entry

    def cancel_reservation(self, reservation_id: str) -> ReservationEntry:
        """Drop a reservation (released, expired or an abandoned switch); frees its pool."""
        entry = self.reservation(reservation_id)
        del self._reservations[reservation_id]
        return entry

    # -- write side: observations -------------------------------------------------------

    def apply_sweep(self, sweep: ProbeSweep) -> None:
        """Validate a complete sweep, then replace all observations atomically."""
        launched, attributed = self._validate_sweep(sweep)
        held = self._credible_holds(sweep, attributed)
        # All checks passed: commit atomically.
        self._generation = sweep.generation
        self._observed_at_ns = sweep.observed_at_ns
        self._observations = {
            p: PoolObservation(p, sweep.available[p], sweep.generation, sweep.observed_at_ns)
            for p in self._topology.pool_ids
        }
        for wid in launched:
            self._replace(self._entries[wid], usage=sweep.usage[wid])
        self._reservations = {
            rid: replace(r, usage=held.get(rid)) for rid, r in self._reservations.items()
        }
        self._credits = ()
        self._commit_reading = sweep.commit
        self._commit_seen = self._commit_seen or sweep.commit is not None

    @property
    def observed_at_ns(self) -> int | None:
        """When the last applied sweep was taken (``None`` before the first)."""
        return self._observed_at_ns if self._generation else None

    def _credible_holds(
        self, sweep: ProbeSweep, attributed: Mapping[PoolId, int]
    ) -> dict[str, int]:
        """Measured usage of the reservations this sweep may lower the hold of.

        A target is chosen by a client, so an implausible figure must neither
        create headroom nor fail the sweep: if a pool's reservations would push
        ``available + usage`` above its capacity, none of them is measured.
        """
        by_pool: dict[PoolId, dict[str, int]] = {}
        for rid, amount in sweep.held.items():
            entry = self._reservations.get(rid)
            if entry is not None and entry.active and entry.attributed:
                by_pool.setdefault(entry.pool_id, {})[rid] = amount
        held: dict[str, int] = {}
        for pool_id, usage in by_pool.items():
            used = sweep.available[pool_id] + attributed[pool_id] + sum(usage.values())
            if used <= self._topology.pool(pool_id).capacity_bytes:
                held.update(usage)
        return held

    def _validate_sweep(self, sweep: ProbeSweep) -> tuple[set[str], dict[PoolId, int]]:
        """Reject a stale, incomplete or physically impossible sweep.

        Returns the launched ids and the usage attributed to workloads per pool.
        """
        if not isinstance(sweep, ProbeSweep):
            raise TypeError("apply_sweep expects a ProbeSweep")
        if sweep.generation <= self._generation:
            raise StaleObservation(
                f"generation {sweep.generation} is not newer than {self._generation}"
            )
        if sweep.observed_at_ns < self._observed_at_ns:
            raise StaleObservation(
                f"sweep observed at {sweep.observed_at_ns} precedes {self._observed_at_ns}"
            )
        pools = set(self._topology.pool_ids)
        if set(sweep.available) != pools:
            raise InvalidSweep(
                f"sweep must observe exactly pools {sorted(pools)}, got {sorted(sweep.available)}"
            )
        launched = {e.workload_id for e in self._entries.values() if e.state in LAUNCHED_STATES}
        if missing := sorted(launched - set(sweep.usage)):
            raise InvalidSweep(f"sweep lacks usage for launched workloads {missing}")
        attributed = dict.fromkeys(pools, 0)
        for wid, per_domain in sweep.usage.items():
            if wid in self._entries:
                entry = self._entries[wid]
                if entry.state not in LAUNCHED_STATES:
                    raise InvalidSweep(f"{wid} is {entry.state.value}; it has no process")
                if extra := sorted(set(per_domain) - set(entry.charges)):
                    raise InvalidSweep(f"{wid} has no charge in domains {extra}")
            elif wid not in self._finished:
                raise InvalidSweep(f"sweep reports unknown workload {wid}")
            for domain_id, amount in per_domain.items():
                try:
                    attributed[self._topology.pool_of(domain_id)] += amount
                except UnknownDomain:
                    raise InvalidSweep(f"unknown domain {domain_id!r}") from None
        self._check_capacity(sweep, attributed)
        return launched, attributed

    def _check_capacity(self, sweep: ProbeSweep, attributed: Mapping[PoolId, int]) -> None:
        for pool_id in sorted(attributed):
            capacity = self._topology.pool(pool_id).capacity_bytes
            if sweep.available[pool_id] + attributed[pool_id] > capacity:
                raise InvalidSweep(
                    f"{pool_id}: available {sweep.available[pool_id]} + attributed usage "
                    f"{attributed[pool_id]} exceeds capacity {capacity}"
                )

    # -- helpers ------------------------------------------------------------------------

    def _replace(
        self,
        entry: LedgerEntry,
        *,
        state: WorkloadState | None = None,
        usage: Mapping[DomainId, int] | None = None,
        victims: frozenset[str] | None = None,
    ) -> LedgerEntry:
        updated = LedgerEntry(
            entry.workload_id,
            entry.state if state is None else state,
            entry.charges,
            entry.usage if usage is None else freeze_mapping(usage),
            entry.victims if victims is None else victims,
        )
        self._entries[entry.workload_id] = updated
        return updated
