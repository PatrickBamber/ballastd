"""The charge ledger: pure headroom accounting and the per-domain startup gate.

Headroom equation, per pool ``p``::

    headroom(p) = observed_available(p)
                + release_credit(p)
                - Σ_i Σ_{d ∈ domains(i), pool(d) = p} debt(i, d)

    debt(i, d) = charge(i, d)                              if state(i) = STARTING
               = max(0, charge(i, d) - observed_usage(i, d))  if state(i) ∈ {RUNNING, STOPPING}

Design decisions:

* Debt is computed per **(workload, domain)** and then summed per pool. Usage
  above the charge in one domain never offsets missing usage in another, which
  is conservative and avoids double counting when two domains share one pool
  (UMA).
* ``headroom`` is **never clamped**: a negative value is a visible overcommit.
* ``release_credit`` covers the window between a *verified* release and the
  next pool observation, which still reflects the released process's usage.
  The credit equals the released workload's last observed usage in that pool,
  is granted only if the pool's latest observation predates the verification,
  and is dropped as soon as a pool observation at or after the verification
  time is ingested. A workload can be released exactly once, so memory is
  credited at most once.
* A pool that has never been observed has unknown headroom; the gate fails
  closed on it.
* Callers must take a pool observation and the per-workload usage samples in
  the same probe sweep. The credit relies on the usage sample matching what
  the (possibly stale) pool observation already counted.

This module has no I/O and no clock: every time value is passed in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ballastd.errors import (
    AlreadyReleased,
    DuplicateWorkload,
    GateClosed,
    InvalidTransition,
    LedgerError,
    StaleObservation,
    UnknownWorkload,
)
from ballastd.lifecycle import (
    CHARGED_STATES,
    TERMINAL_STATES,
    WorkloadState,
    check_transition,
)
from ballastd.strict import MAX_BYTES
from ballastd.topology import DomainId, PoolId, Topology

__all__ = [
    "ChargeLedger",
    "GateDecision",
    "LedgerEntry",
    "PoolCheck",
    "PoolHeadroom",
    "PoolObservation",
    "ReleaseCredit",
]

_GATED_SOURCES = frozenset({WorkloadState.PENDING, WorkloadState.EVICTING})


def _check_bytes(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be int bytes, got {type(value).__name__}")
    if not 0 <= value <= MAX_BYTES:
        raise ValueError(f"{name} must be within [0, {MAX_BYTES}], got {value}")


def _frozen(mapping: Mapping[str, int]) -> Mapping[str, int]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    workload_id: str
    state: WorkloadState
    charges: Mapping[DomainId, int]
    usage: Mapping[DomainId, int] = field(default_factory=lambda: _frozen({}))

    def debt(self, domain_id: DomainId) -> int:
        """Outstanding bytes this workload may still claim in ``domain_id``."""
        charge = self.charges[domain_id]
        if self.state is WorkloadState.STARTING:
            return charge
        if self.state in CHARGED_STATES:
            return max(0, charge - self.usage.get(domain_id, 0))
        return 0


@dataclass(frozen=True, slots=True)
class PoolObservation:
    pool_id: PoolId
    available_bytes: int
    observed_at_ns: int


@dataclass(frozen=True, slots=True)
class ReleaseCredit:
    workload_id: str
    pool_id: PoolId
    bytes: int
    verified_at_ns: int


@dataclass(frozen=True, slots=True)
class PoolHeadroom:
    pool_id: PoolId
    observed_available: int | None
    release_credit: int
    debt: int

    @property
    def headroom(self) -> int | None:
        """Unclamped headroom; ``None`` when the pool has not been observed yet."""
        if self.observed_available is None:
            return None
        return self.observed_available + self.release_credit - self.debt


@dataclass(frozen=True, slots=True)
class PoolCheck:
    pool_id: PoolId
    domains: tuple[DomainId, ...]
    required: int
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


@dataclass(frozen=True, slots=True)
class GateDecision:
    workload_id: str
    checks: tuple[PoolCheck, ...]

    @property
    def allowed(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def blocking(self) -> tuple[PoolCheck, ...]:
        return tuple(c for c in self.checks if not c.ok)


class ChargeLedger:
    """In-memory, single-writer ledger. Callers serialise access (the daemon's event loop)."""

    def __init__(self, topology: Topology) -> None:
        self._topology = topology
        self._entries: dict[str, LedgerEntry] = {}
        self._finished: dict[str, WorkloadState] = {}
        self._observations: dict[PoolId, PoolObservation] = {}
        self._credits: list[ReleaseCredit] = []

    # -- read side ------------------------------------------------------------------

    @property
    def topology(self) -> Topology:
        return self._topology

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
        return tuple(self._credits)

    def observation(self, pool_id: PoolId) -> PoolObservation | None:
        self._topology.pool(pool_id)
        return self._observations.get(pool_id)

    def pool_headroom(self, pool_id: PoolId, *, exclude: str | None = None) -> PoolHeadroom:
        self._topology.pool(pool_id)
        obs = self._observations.get(pool_id)
        credit = sum(c.bytes for c in self._credits if c.pool_id == pool_id)
        debt = 0
        for entry in self._entries.values():
            if entry.workload_id == exclude or entry.state not in CHARGED_STATES:
                continue
            for domain_id in entry.charges:
                if self._topology.pool_of(domain_id) == pool_id:
                    debt += entry.debt(domain_id)
        return PoolHeadroom(
            pool_id=pool_id,
            observed_available=None if obs is None else obs.available_bytes,
            release_credit=credit,
            debt=debt,
        )

    def headroom(self) -> dict[PoolId, PoolHeadroom]:
        return {p: self.pool_headroom(p) for p in self._topology.pool_ids}

    def gate(self, workload_id: str) -> GateDecision:
        """Evaluate the per-domain startup gate for a PENDING/EVICTING workload.

        Every domain the workload charges is checked; domains sharing a pool are
        summed against that pool's headroom so shared memory is not counted twice.
        A domain with a zero charge still requires non-negative headroom.
        """
        entry = self.entry(workload_id)
        if entry.state not in _GATED_SOURCES:
            raise InvalidTransition(
                f"gate applies to pending/evicting workloads, {workload_id} is {entry.state.value}"
            )
        by_pool: dict[PoolId, list[DomainId]] = {}
        for domain_id in entry.charges:
            by_pool.setdefault(self._topology.pool_of(domain_id), []).append(domain_id)
        checks = tuple(
            PoolCheck(
                pool_id=pool_id,
                domains=tuple(sorted(domains)),
                required=sum(entry.charges[d] for d in domains),
                headroom=self.pool_headroom(pool_id, exclude=workload_id).headroom,
            )
            for pool_id, domains in sorted(by_pool.items())
        )
        return GateDecision(workload_id=workload_id, checks=checks)

    # -- write side -------------------------------------------------------------------

    def admit(self, workload_id: str, charges: Mapping[DomainId, int]) -> LedgerEntry:
        """Register a workload as PENDING with its declared per-domain charges."""
        if workload_id in self._entries or workload_id in self._finished:
            raise DuplicateWorkload(workload_id)
        if not charges:
            raise LedgerError(f"workload {workload_id} declares no charges")
        for domain_id, amount in charges.items():
            self._topology.pool_of(domain_id)
            _check_bytes(f"charge[{domain_id}]", amount)
        entry = LedgerEntry(workload_id, WorkloadState.PENDING, _frozen(charges))
        self._entries[workload_id] = entry
        return entry

    def transition(self, workload_id: str, dst: WorkloadState) -> LedgerEntry:
        """Apply an ungated, non-releasing lifecycle transition.

        * ``-> STARTING`` must go through :meth:`begin_start` (gated).
        * charged state ``-> STOPPED/FAILED`` must go through :meth:`verify_release`.
        """
        entry = self.entry(workload_id)
        check_transition(entry.state, dst)
        if dst is WorkloadState.STARTING:
            raise InvalidTransition("use begin_start(): STARTING is gated")
        if dst in TERMINAL_STATES:
            if entry.state in CHARGED_STATES:
                raise InvalidTransition(
                    f"{workload_id} holds a charge; use verify_release() to reach {dst.value}"
                )
            del self._entries[workload_id]
            self._finished[workload_id] = dst
            return LedgerEntry(workload_id, dst, entry.charges, entry.usage)
        updated = LedgerEntry(workload_id, dst, entry.charges, entry.usage)
        self._entries[workload_id] = updated
        return updated

    def begin_start(self, workload_id: str) -> GateDecision:
        """Move a gated workload to STARTING if, and only if, the gate allows it."""
        decision = self.gate(workload_id)
        if not decision.allowed:
            raise GateClosed(decision)
        entry = self._entries[workload_id]
        check_transition(entry.state, WorkloadState.STARTING)
        self._entries[workload_id] = LedgerEntry(
            workload_id, WorkloadState.STARTING, entry.charges, _frozen({})
        )
        return decision

    def record_usage(self, workload_id: str, usage: Mapping[DomainId, int]) -> LedgerEntry:
        """Replace the workload's latest observed per-domain usage (one probe sweep)."""
        entry = self.entry(workload_id)
        for domain_id, amount in usage.items():
            if domain_id not in entry.charges:
                raise LedgerError(f"{workload_id} has no charge in domain {domain_id!r}")
            _check_bytes(f"usage[{domain_id}]", amount)
        updated = LedgerEntry(workload_id, entry.state, entry.charges, _frozen(usage))
        self._entries[workload_id] = updated
        return updated

    def observe_pool(self, pool_id: PoolId, available_bytes: int, observed_at_ns: int) -> None:
        """Ingest a pool availability sample; drops credits it already reflects."""
        self._topology.pool(pool_id)
        _check_bytes("available_bytes", available_bytes)
        _check_bytes("observed_at_ns", observed_at_ns)
        previous = self._observations.get(pool_id)
        if previous is not None and observed_at_ns < previous.observed_at_ns:
            raise StaleObservation(
                f"{pool_id}: {observed_at_ns} is older than {previous.observed_at_ns}"
            )
        self._observations[pool_id] = PoolObservation(pool_id, available_bytes, observed_at_ns)
        self._credits = [
            c
            for c in self._credits
            if not (c.pool_id == pool_id and c.verified_at_ns <= observed_at_ns)
        ]

    def verify_release(
        self, workload_id: str, final_state: WorkloadState, verified_at_ns: int
    ) -> tuple[ReleaseCredit, ...]:
        """Record that a charged workload's memory has verifiably been released.

        Removes the workload's charge and, for each pool whose latest observation
        predates ``verified_at_ns``, credits the workload's last observed usage
        there. Calling this twice for the same workload raises
        :class:`AlreadyReleased`.
        """
        if workload_id in self._finished:
            raise AlreadyReleased(workload_id)
        entry = self.entry(workload_id)
        if final_state not in TERMINAL_STATES:
            raise InvalidTransition(f"release must end in a terminal state, not {final_state}")
        if entry.state not in CHARGED_STATES:
            raise InvalidTransition(
                f"{workload_id} is {entry.state.value}; it holds no charge to release"
            )
        check_transition(entry.state, final_state)
        _check_bytes("verified_at_ns", verified_at_ns)

        new_credits: list[ReleaseCredit] = []
        for pool_id, used in sorted(self._topology.aggregate_by_pool(entry.usage).items()):
            obs = self._observations.get(pool_id)
            if used > 0 and obs is not None and obs.observed_at_ns < verified_at_ns:
                new_credits.append(ReleaseCredit(workload_id, pool_id, used, verified_at_ns))
        del self._entries[workload_id]
        self._finished[workload_id] = final_state
        self._credits.extend(new_credits)
        return tuple(new_credits)

    # -- bulk helpers ---------------------------------------------------------------

    def observe_pools(self, samples: Iterable[PoolObservation]) -> None:
        for s in samples:
            self.observe_pool(s.pool_id, s.available_bytes, s.observed_at_ns)
