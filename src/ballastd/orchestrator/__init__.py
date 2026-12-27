"""Orchestration: eviction planning, thrash guard, startup gate, reaping, crash recovery.

Typical daemon startup::

    store, migration = open_store(state_dir / DB_FILENAME)   # migrate + validate, fail closed
    orchestrator, report = await recover(store=store, migration=migration, ...)
    reaper = Reaper(orchestrator)
"""

from __future__ import annotations

from ballastd.orchestrator.engine import (
    DrainFailure,
    DrainReport,
    Orchestrator,
    OrchestratorConfig,
    OrchestratorStatus,
    ReadinessCheck,
    ReserveResult,
    StartResult,
)
from ballastd.orchestrator.errors import (
    AdmissionTimeout,
    Draining,
    DrainNotApproved,
    EvictionFailed,
    EvictionNotApproved,
    InsufficientMemory,
    LeaseEvicted,
    OrchestratorError,
    OrchestratorInconsistent,
    QueuedBehind,
    RecentlyEvicted,
    RecoveryBlocked,
    ShuttingDown,
    StartFailed,
    ThrashDetected,
    UnknownSpec,
    WorkloadBusy,
)
from ballastd.orchestrator.liveness import (
    DriverLiveness,
    ProcessLiveness,
    ProcessStatus,
    ProcfsLiveness,
)
from ballastd.orchestrator.planner import (
    EvictionPlan,
    PoolPlan,
    VictimInfo,
    WorkloadPolicy,
    plan_eviction,
    plan_reservation,
    release_gain,
)
from ballastd.orchestrator.psi_guard import (
    ThrashGuard,
    ThrashThresholds,
    ThrashVerdict,
    evaluate,
    refault_rates,
)
from ballastd.orchestrator.reaper import ReapDecision, Reaper, ReapReason, ReapResult
from ballastd.orchestrator.recovery import (
    RecoveryAction,
    RecoveryOutcome,
    RecoveryReport,
    recover,
    restore_ledger,
)
from ballastd.orchestrator.sweep import ProbeSweepSource, SweepReading, SweepSource
from ballastd.orchestrator.verify import ReleaseCheck, ReleaseVerifier

__all__ = [
    "AdmissionTimeout",
    "DrainFailure",
    "DrainNotApproved",
    "DrainReport",
    "Draining",
    "DriverLiveness",
    "EvictionFailed",
    "EvictionNotApproved",
    "EvictionPlan",
    "InsufficientMemory",
    "LeaseEvicted",
    "Orchestrator",
    "OrchestratorConfig",
    "OrchestratorError",
    "OrchestratorInconsistent",
    "OrchestratorStatus",
    "PoolPlan",
    "ProbeSweepSource",
    "ProcessLiveness",
    "ProcessStatus",
    "ProcfsLiveness",
    "QueuedBehind",
    "ReadinessCheck",
    "ReapDecision",
    "ReapReason",
    "ReapResult",
    "Reaper",
    "RecentlyEvicted",
    "RecoveryAction",
    "RecoveryBlocked",
    "RecoveryOutcome",
    "RecoveryReport",
    "ReleaseCheck",
    "ReleaseVerifier",
    "ReserveResult",
    "ShuttingDown",
    "StartFailed",
    "StartResult",
    "SweepReading",
    "SweepSource",
    "ThrashDetected",
    "ThrashGuard",
    "ThrashThresholds",
    "ThrashVerdict",
    "UnknownSpec",
    "VictimInfo",
    "WorkloadBusy",
    "WorkloadPolicy",
    "evaluate",
    "plan_eviction",
    "plan_reservation",
    "recover",
    "refault_rates",
    "release_gain",
    "restore_ledger",
]
