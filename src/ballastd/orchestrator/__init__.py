"""Orchestration: eviction planning, thrash guard, startup gate, reaping, crash recovery.

Typical daemon startup::

    store, migration = open_store(state_dir / DB_FILENAME)   # migrate + validate, fail closed
    orchestrator, report = await recover(store=store, migration=migration, ...)
    reaper = Reaper(orchestrator)
"""

from __future__ import annotations

from ballastd.orchestrator.engine import (
    Orchestrator,
    OrchestratorConfig,
    OrchestratorStatus,
    ReadinessCheck,
    StartResult,
)
from ballastd.orchestrator.errors import (
    AdmissionTimeout,
    EvictionFailed,
    InsufficientMemory,
    OrchestratorError,
    OrchestratorInconsistent,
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
    "DriverLiveness",
    "EvictionFailed",
    "EvictionPlan",
    "InsufficientMemory",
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
    "ReadinessCheck",
    "ReapDecision",
    "ReapReason",
    "ReapResult",
    "Reaper",
    "RecoveryAction",
    "RecoveryBlocked",
    "RecoveryOutcome",
    "RecoveryReport",
    "ReleaseCheck",
    "ReleaseVerifier",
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
    "recover",
    "refault_rates",
    "release_gain",
    "restore_ledger",
]
