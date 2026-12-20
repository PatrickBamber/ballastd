"""Workload lifecycle state machine.

::

    PENDING ──► EVICTING ──► STARTING ──► RUNNING ──► STOPPING ──► STOPPED
       │            │           │            │            │
       └────────────┴───────────┴────────────┴────────────┴──────► FAILED
    (PENDING/EVICTING may also be cancelled straight to STOPPED;
     STARTING may be asked to stop before it is RUNNING)

* ``PENDING``: admitted to the queue, holds no charge.
* ``EVICTING``: waiting for victims' releases to be *verified*; holds no charge.
* ``STARTING``: launched; holds its **full** declared charge.
* ``RUNNING``: holds ``max(0, charge - observed_usage)`` per domain.
* ``STOPPING``: stop requested; keeps its charge until release is verified.
* ``STOPPED`` / ``FAILED``: terminal. Leaving a *charged* state for a terminal
  state requires a verified release (enforced by the ledger, not here).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from ballastd.errors import InvalidTransition

__all__ = [
    "CHARGED_STATES",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "WorkloadState",
    "check_transition",
    "is_allowed",
]


class WorkloadState(StrEnum):
    PENDING = "pending"
    EVICTING = "evicting"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


_S = WorkloadState

TRANSITIONS: Mapping[WorkloadState, frozenset[WorkloadState]] = {
    _S.PENDING: frozenset({_S.EVICTING, _S.STARTING, _S.STOPPED, _S.FAILED}),
    _S.EVICTING: frozenset({_S.STARTING, _S.STOPPED, _S.FAILED}),
    _S.STARTING: frozenset({_S.RUNNING, _S.STOPPING, _S.FAILED}),
    _S.RUNNING: frozenset({_S.STOPPING, _S.FAILED}),
    _S.STOPPING: frozenset({_S.STOPPED, _S.FAILED}),
    _S.STOPPED: frozenset(),
    _S.FAILED: frozenset(),
}

#: States in which a workload holds a charge in the ledger.
CHARGED_STATES: frozenset[WorkloadState] = frozenset({_S.STARTING, _S.RUNNING, _S.STOPPING})

TERMINAL_STATES: frozenset[WorkloadState] = frozenset({_S.STOPPED, _S.FAILED})


def is_allowed(src: WorkloadState, dst: WorkloadState) -> bool:
    return dst in TRANSITIONS[src]


def check_transition(src: WorkloadState, dst: WorkloadState) -> None:
    if not is_allowed(src, dst):
        raise InvalidTransition(f"{src.value} -> {dst.value} is not an allowed transition")
