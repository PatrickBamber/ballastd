"""Exception hierarchy.

Every error raised deliberately by ballastd derives from :class:`BallastError`
so callers (HTTP layer, CLI, MCP server) can map them to stable error codes.
Validation of untrusted input is *not* in this hierarchy: it surfaces as
:class:`pydantic.ValidationError` (HTTP 422 semantics).
"""

from __future__ import annotations


class BallastError(Exception):
    """Base class for all deliberate ballastd errors."""

    code: str = "ballast_error"


# -- lifecycle ---------------------------------------------------------------


class InvalidTransition(BallastError):
    code = "invalid_transition"


# -- ledger ------------------------------------------------------------------


class LedgerError(BallastError):
    code = "ledger_error"


class UnknownWorkload(LedgerError):
    code = "unknown_workload"


class DuplicateWorkload(LedgerError):
    code = "duplicate_workload"


class UnknownDomain(LedgerError):
    code = "unknown_domain"


class UnknownPool(LedgerError):
    code = "unknown_pool"


class AlreadyReleased(LedgerError):
    """A workload's release was already verified; memory is credited at most once."""

    code = "already_released"


class StaleObservation(LedgerError):
    """An observation older than the latest one for the same pool was offered."""

    code = "stale_observation"


class GateClosed(LedgerError):
    """The per-domain startup gate refused a STARTING transition."""

    code = "gate_closed"


# -- leases ------------------------------------------------------------------


class LeaseError(BallastError):
    code = "lease_error"


class LeaseOwnerMismatch(LeaseError):
    code = "lease_owner_mismatch"


class LeaseAlreadyBound(LeaseError):
    code = "lease_already_bound"


class LeaseAlreadyArmed(LeaseError):
    code = "lease_already_armed"


# -- state store -------------------------------------------------------------


class StateStoreError(BallastError):
    """Base for state store failures. The daemon must refuse to run on these."""

    code = "state_store_error"


class StateStoreMissing(StateStoreError):
    code = "state_store_missing"


class StateStoreExists(StateStoreError):
    code = "state_store_exists"


class StateStoreCorrupt(StateStoreError):
    code = "state_store_corrupt"


class StateStoreSchemaMismatch(StateStoreError):
    code = "state_store_schema_mismatch"
