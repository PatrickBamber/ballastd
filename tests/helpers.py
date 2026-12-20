"""Shared builders and reference (oracle) implementations for ledger tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import CHARGED_STATES, WorkloadState
from ballastd.strict import MAX_BYTES
from ballastd.topology import Topology

GIB = 2**30

UMA = Topology.unified(capacity_bytes=128 * GIB, gpu_domains=("gpu0",))
SPLIT = Topology.split(
    ram_bytes=64 * GIB,
    vram={"gpu0": ("nvidia:0", 24 * GIB), "gpu1": ("amd:0", 16 * GIB)},
    gtt_domains={"gpu1-gtt": "amd:0"},
)
TOPOLOGIES = (UMA, SPLIT)


@dataclass(frozen=True)
class WorkloadFixture:
    workload_id: str
    state: WorkloadState
    charges: Mapping[str, int]
    usage: Mapping[str, int] = field(default_factory=dict)


def build_ledger(
    topology: Topology,
    workloads: Sequence[WorkloadFixture],
    available: Mapping[str, int],
    *,
    observed_at_ns: int = 10,
) -> ChargeLedger:
    """Construct a ledger in an arbitrary state via its public API only.

    Pools are first observed with maximal availability so every gate opens,
    then the real availability is observed afterwards.
    """
    ledger = ChargeLedger(topology)
    for pool_id in topology.pool_ids:
        ledger.observe_pool(pool_id, MAX_BYTES // 2, 0)
    for w in workloads:
        ledger.admit(w.workload_id, w.charges)
        if w.state is WorkloadState.EVICTING:
            ledger.transition(w.workload_id, WorkloadState.EVICTING)
        if w.state in CHARGED_STATES:
            ledger.begin_start(w.workload_id)
            if w.state in (WorkloadState.RUNNING, WorkloadState.STOPPING):
                ledger.transition(w.workload_id, WorkloadState.RUNNING)
            if w.state is WorkloadState.STOPPING:
                ledger.transition(w.workload_id, WorkloadState.STOPPING)
            if w.usage:
                ledger.record_usage(w.workload_id, w.usage)
    for pool_id, amount in available.items():
        ledger.observe_pool(pool_id, amount, observed_at_ns)
    return ledger


def oracle_debt(topology: Topology, workloads: Sequence[WorkloadFixture]) -> dict[str, int]:
    """Reference implementation of Σ_i Σ_d debt(i, d), grouped by pool."""
    debt = dict.fromkeys(topology.pool_ids, 0)
    for w in workloads:
        if w.state not in CHARGED_STATES:
            continue
        for domain_id, charge in w.charges.items():
            if w.state is WorkloadState.STARTING:
                owed = charge
            else:
                owed = max(0, charge - w.usage.get(domain_id, 0))
            debt[topology.pool_of(domain_id)] += owed
    return debt


def oracle_headroom(
    topology: Topology,
    workloads: Sequence[WorkloadFixture],
    available: Mapping[str, int],
    release_credits: Mapping[str, int] | None = None,
) -> dict[str, int]:
    debt = oracle_debt(topology, workloads)
    granted = release_credits or {}
    return {p: available[p] + granted.get(p, 0) - debt[p] for p in topology.pool_ids}
