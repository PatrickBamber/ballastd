"""Which memory belongs to a reservation: resolving and separating its target.

A reservation may name the cgroup (or the single process) that will use its
memory (:data:`~ballastd.reservation.AttributionTarget`). Whatever the target
then uses is subtracted from what the reservation still owes, so attributing
the same bytes twice would hand out memory that does not exist. Targets are
therefore kept disjoint from every workload scope and from each other:

* :func:`conflict` refuses an overlapping target when it is requested, whichever
  of the two was named first;
* :func:`measurable` checks again on every sweep, because a container can start
  inside a reserved cgroup, or a process can move, long after that. A target
  that overlaps is left *unmeasured* and its reservation is held in full.

Two reservations overlap only within one pool. Pools are physically separate
memory (what a unified-memory GPU or GTT uses belongs to the host pool), and a
sweep credits each reservation with its own pool's usage only, so one job may
have a reservation in each pool it uses. A workload scope overlaps in every pool.

Paths and PIDs are reused, so a target also carries the identity of the one
instance that was named (inode, start time): :func:`is_current` tells whether
the path or PID still leads to it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ballastd.errors import ProbeError, ReservationInvalid, ScopeGone
from ballastd.lease import validate_cgroup_path
from ballastd.probes.process_group import MemberGroup
from ballastd.probes.protocol import ScopeMemory, TargetProbe
from ballastd.probes.usage import in_scope
from ballastd.reservation import AttributionTarget, CgroupTarget, PidTarget
from ballastd.topology import PoolId

__all__ = [
    "AttributedHold",
    "Claim",
    "HostAttributor",
    "HostTargetProbe",
    "ReservationAttributor",
    "conflict",
    "group_of",
    "is_current",
    "measurable",
]


@dataclass(frozen=True, slots=True)
class AttributedHold:
    """An attributed reservation as a sweep sees it: where it holds, and for whom."""

    pool_id: PoolId
    target: AttributionTarget


@dataclass(frozen=True, slots=True)
class Claim:
    """A target and the cgroup its memory is charged to."""

    target: AttributionTarget
    group: str | None
    """The target's own cgroup, or the one its process is in now (``None``: it ended)."""
    pool_id: PoolId
    """The pool of the reservation that names the target."""


def is_current(target: AttributionTarget, probe: TargetProbe) -> bool:
    """Do the target's path or PID still lead to the instance that was named?

    Cgroup inodes and (PID, start time) pairs do not come back, so if this holds
    after a measurement, it held during the measurement as well.
    """
    if isinstance(target, CgroupTarget):
        return probe.read_cgroup_inode(target.cgroup_path) == target.cgroup_inode
    return probe.read_start_time(target.pid) == target.start_time_ticks


def group_of(target: AttributionTarget, probe: TargetProbe) -> str | None:
    """The cgroup to compare with others (``None``: the named process has ended).

    Any other failure raises :class:`~ballastd.errors.ProbeError`: what cannot be told has
    not ended, and its memory must not be credited.
    """
    if isinstance(target, CgroupTarget):
        return target.cgroup_path
    group = probe.group_of_pid(target.pid)
    try:
        return group if group is not None and is_current(target, probe) else None
    except ScopeGone:
        return None


@runtime_checkable
class ReservationAttributor(Protocol):
    """Turns a client's cgroup path or PID into a verified target (synchronous I/O)."""

    def resolve_cgroup(self, path: str) -> CgroupTarget: ...

    def resolve_pid(self, pid: int) -> PidTarget: ...

    def group_of(self, target: AttributionTarget) -> str | None: ...


class HostTargetProbe(TargetProbe, Protocol):
    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory: ...


class HostAttributor:
    """Resolves targets on this host; anything it cannot measure now is refused."""

    def __init__(self, cgroups: HostTargetProbe) -> None:
        self._cgroups = cgroups

    def resolve_cgroup(self, path: str) -> CgroupTarget:
        try:
            group = validate_cgroup_path(path)
            target = CgroupTarget(
                cgroup_path=group, cgroup_inode=self._cgroups.read_cgroup_inode(group)
            )
            self._cgroups.read_scope_memory(group)
            if not is_current(target, self._cgroups):
                raise ProbeError("it was replaced meanwhile")
        except (ProbeError, ValueError) as exc:
            raise ReservationInvalid(f"cannot measure cgroup {path!r}: {exc}") from exc
        return target

    def resolve_pid(self, pid: int) -> PidTarget:
        try:
            target = PidTarget(pid=pid, start_time_ticks=self._cgroups.read_start_time(pid))
            self._cgroups.read_process_usage(target.pid, target.start_time_ticks)
        except (ProbeError, ValueError) as exc:
            raise ReservationInvalid(f"cannot measure process {pid}: {exc}") from exc
        return target

    def group_of(self, target: AttributionTarget) -> str | None:
        try:
            return group_of(target, self._cgroups)
        except ProbeError as exc:
            raise ReservationInvalid(f"cannot tell what a reservation measures: {exc}") from exc


def _overlap(target: AttributionTarget, group: str | None, scope: str) -> bool:
    """Does ``target`` (now in cgroup ``group``) share memory with the cgroup ``scope``?"""
    if isinstance(group, MemberGroup):
        return group.overlaps(scope)
    if group is not None and in_scope(group, scope):
        return True
    # A cgroup covers its descendants; a process only itself.
    return isinstance(target, CgroupTarget) and in_scope(scope, target.cgroup_path)


def _same_memory(a: Claim, b: Claim) -> bool:
    """Could some memory be counted for both? Symmetric."""
    if a.pool_id != b.pool_id:
        return False
    if isinstance(b.target, CgroupTarget):
        return _overlap(a.target, a.group, b.target.cgroup_path)
    if isinstance(a.target, CgroupTarget):
        return _overlap(b.target, b.group, a.target.cgroup_path)
    return a.target == b.target


def _name(target: AttributionTarget) -> str:
    if isinstance(target, CgroupTarget):
        return target.cgroup_path
    return f"process {target.pid}"


def conflict(claim: Claim, workload_scopes: Iterable[str], others: Iterable[Claim]) -> str | None:
    """Why ``claim`` would count memory someone else already accounts for, if it would."""
    name = _name(claim.target)
    for scope in workload_scopes:
        if _overlap(claim.target, claim.group, scope):
            return f"{name} overlaps workload scope {scope}"
    for other in others:
        if _same_memory(claim, other):
            return f"{name} overlaps {_name(other.target)}, held by another reservation"
    return None


def measurable(
    workload_scopes: Iterable[str],
    holds: Mapping[str, AttributedHold],
    group_of_target: Callable[[AttributionTarget], str | None],
) -> dict[str, AttributedHold]:
    """The holds whose target overlaps nothing else, so its usage may be attributed."""
    scopes = tuple(workload_scopes)
    claims: dict[str, Claim] = {}
    for rid, hold in holds.items():
        try:
            claims[rid] = Claim(hold.target, group_of_target(hold.target), hold.pool_id)
        except ProbeError:  # not measured itself, so it cannot count anything twice
            continue
    return {
        rid: holds[rid]
        for rid, claim in claims.items()
        if conflict(claim, scopes, (c for other, c in claims.items() if other != rid)) is None
    }
