"""Workload lifecycle state machine (mirrors ``formal/BallastdLedger.tla``).

::

    PENDING ──► EVICTING ──► RESERVED ──► STARTING ──► RUNNING ──► STOPPING ──► STOPPED
       │  └───────────────────►┘ │            │            │            │
       └─────────┴───────────────┴────────────┴────────────┴────────────┴─────► FAILED

* ``PENDING``: requested; holds no charge and no lease.
* ``EVICTING``: owns an eviction *switch* (formal ``stopping``/``verified``):
  waits for its victims' releases to be verified; holds no charge.
* ``RESERVED``: admitted (formal ``admitted``). Admission checked
  ``headroom >= floor + charge`` atomically and recorded the reservation; the
  workload holds its **full** charge and a live, armed lease.
* ``STARTING``: launched and loading; holds ``max(0, charge - observed_usage)``
  per domain, the full charge until it was measured. At most one per pool.
* ``RUNNING``: holds ``max(0, charge - observed_usage)`` per domain.
* ``STOPPING``: stop requested; keeps its charge until release is verified.
* ``STOPPED`` / ``FAILED``: terminal. Leaving a *launched* state for a terminal
  state requires a verified release (enforced by the ledger).

Every public function rejects anything that is not a :class:`WorkloadState`
member: ``WorkloadState`` is a ``StrEnum``, so a raw ``"starting"`` compares
equal to a member and would otherwise slip through equality-based checks.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from ballastd.errors import InvalidTransition

__all__ = [
    "CHARGED_STATES",
    "FULL_CHARGE_STATES",
    "LAUNCHED_STATES",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "WorkloadState",
    "check_transition",
    "is_allowed",
    "require_state",
]


class WorkloadState(StrEnum):
    PENDING = "pending"
    EVICTING = "evicting"
    RESERVED = "reserved"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


_S = WorkloadState

TRANSITIONS: Mapping[WorkloadState, frozenset[WorkloadState]] = {
    _S.PENDING: frozenset({_S.EVICTING, _S.RESERVED, _S.STOPPED, _S.FAILED}),
    _S.EVICTING: frozenset({_S.RESERVED, _S.STOPPED, _S.FAILED}),
    _S.RESERVED: frozenset({_S.STARTING, _S.STOPPED, _S.FAILED}),
    _S.STARTING: frozenset({_S.RUNNING, _S.STOPPING, _S.FAILED}),
    _S.RUNNING: frozenset({_S.STOPPING, _S.FAILED}),
    _S.STOPPING: frozenset({_S.STOPPED, _S.FAILED}),
    _S.STOPPED: frozenset(),
    _S.FAILED: frozenset(),
}

#: States in which a workload holds a charge (and a live lease).
CHARGED_STATES: frozenset[WorkloadState] = frozenset(
    {_S.RESERVED, _S.STARTING, _S.RUNNING, _S.STOPPING}
)

#: Charged states whose debt is the full charge regardless of observed usage: nothing was
#: launched, so nothing can have been used.
FULL_CHARGE_STATES: frozenset[WorkloadState] = frozenset({_S.RESERVED})

#: States with a (possibly) live process: release must be verified, usage is observed.
LAUNCHED_STATES: frozenset[WorkloadState] = frozenset({_S.STARTING, _S.RUNNING, _S.STOPPING})

TERMINAL_STATES: frozenset[WorkloadState] = frozenset({_S.STOPPED, _S.FAILED})


def require_state(value: object, name: str = "state") -> WorkloadState:
    """Return ``value`` if it is a ``WorkloadState`` member; raise ``TypeError`` otherwise."""
    if type(value) is not WorkloadState:
        raise TypeError(f"{name} must be a WorkloadState member, got {value!r}")
    return value


def is_allowed(src: WorkloadState, dst: WorkloadState) -> bool:
    return require_state(dst, "dst") in TRANSITIONS[require_state(src, "src")]


def check_transition(src: WorkloadState, dst: WorkloadState) -> None:
    if not is_allowed(src, dst):
        raise InvalidTransition(f"{src.value} -> {dst.value} is not an allowed transition")
