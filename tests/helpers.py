"""Shared builders and reference (oracle) implementations for ledger tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import CHARGED_STATES, FULL_CHARGE_STATES, LAUNCHED_STATES, WorkloadState
from ballastd.topology import Topology

GIB = 2**30
TIB = 2**40
BOOT_ID = "6f1c2c1e-0000-4000-8000-000000000001"

#: Realistic topologies for example-based tests.
UMA = Topology.unified(capacity_bytes=128 * GIB, floor_bytes=4 * GIB, gpu_domains=("gpu0",))
SPLIT = Topology.split(
    ram_bytes=64 * GIB,
    ram_floor_bytes=2 * GIB,
    vram={"gpu0": ("nvidia:0", 24 * GIB, 1 * GIB), "gpu1": ("amd:0", 16 * GIB, 1 * GIB)},
    gtt_domains={"gpu1-gtt": "amd:0"},
)

#: Very large pools for property tests, so arbitrary reservations can be built.
BIG_UMA = Topology.unified(capacity_bytes=1024 * TIB, floor_bytes=8 * GIB, gpu_domains=("gpu0",))
BIG_SPLIT = Topology.split(
    ram_bytes=1024 * TIB,
    ram_floor_bytes=8 * GIB,
    vram={"gpu0": ("nvidia:0", 1024 * TIB, 1 * GIB), "gpu1": ("amd:0", 1024 * TIB, 0)},
    gtt_domains={"gpu1-gtt": "amd:0"},
)
BIG_TOPOLOGIES = (BIG_UMA, BIG_SPLIT)


@dataclass(frozen=True)
class WorkloadFixture:
    workload_id: str
    state: WorkloadState
    charges: Mapping[str, int]
    usage: Mapping[str, int] = field(default_factory=dict)


def capacities(topology: Topology) -> dict[str, int]:
    return {p.id: p.capacity_bytes for p in topology.pools}


def build_ledger(
    topology: Topology,
    workloads: Sequence[WorkloadFixture],
    available: Mapping[str, int],
) -> ChargeLedger:
    """Construct a ledger in a given state via its public API only.

    Pools are first swept fully free (generation 1) so every reservation and
    start is admitted; workloads are driven to their target state; then a
    second sweep (generation 2) reports ``available`` and each launched
    workload's usage. Fixtures must respect "at most one STARTING per pool".
    """
    ledger = ChargeLedger(topology)
    ledger.apply_sweep(ProbeSweep(1, 0, capacities(topology)))
    for w in workloads:
        ledger.admit(w.workload_id, w.charges)
    # Launch RUNNING/STOPPING first (each passes through STARTING alone), then STARTING.
    order = sorted(workloads, key=lambda w: w.state is WorkloadState.STARTING)
    for w in order:
        if w.state is WorkloadState.EVICTING:
            raise ValueError("build EVICTING workloads with begin_eviction() explicitly")
        if w.state in CHARGED_STATES:
            ledger.reserve(w.workload_id)
        if w.state in LAUNCHED_STATES:
            ledger.begin_start(w.workload_id)
        if w.state in (WorkloadState.RUNNING, WorkloadState.STOPPING):
            ledger.transition(w.workload_id, WorkloadState.RUNNING)
        if w.state is WorkloadState.STOPPING:
            ledger.transition(w.workload_id, WorkloadState.STOPPING)
    usage = {w.workload_id: dict(w.usage) for w in workloads if w.state in LAUNCHED_STATES}
    ledger.apply_sweep(ProbeSweep(2, 10, available, usage))
    return ledger


def oracle_debt(topology: Topology, workloads: Sequence[WorkloadFixture]) -> dict[str, int]:
    """Reference implementation of Σ_i Σ_d debt(i, d), grouped by pool."""
    debt = dict.fromkeys(topology.pool_ids, 0)
    for w in workloads:
        if w.state not in CHARGED_STATES:
            continue
        for domain_id, charge in w.charges.items():
            if w.state in FULL_CHARGE_STATES:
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


def floors(topology: Topology) -> dict[str, int]:
    return {p.id: p.floor_bytes for p in topology.pools}
