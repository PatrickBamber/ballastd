"""Which memory belongs to a reservation: resolving and separating its target.

A reservation may name the cgroup (or the single process) that will use its
memory (:data:`~ballastd.reservation.AttributionTarget`). Whatever the target
then uses is subtracted from what the reservation still owes, so attributing
the same bytes twice would hand out memory that does not exist. Targets are
therefore kept disjoint from every workload scope and from each other:

* :func:`conflict` refuses an overlapping target when it is requested;
* :func:`measurable` checks again on every sweep, because a container can start
  inside a reserved cgroup, or a process can move, long after that. A target
  that overlaps is left *unmeasured* and its reservation is held in full.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ballastd.errors import ProbeError, ReservationInvalid
from ballastd.lease import validate_cgroup_path
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.usage import CgroupOf, in_scope
from ballastd.reservation import AttributionTarget, CgroupTarget, PidTarget
from ballastd.topology import PoolId

__all__ = [
    "AttributedHold",
    "HostAttributor",
    "ReservationAttributor",
    "conflict",
    "measurable",
]


@dataclass(frozen=True, slots=True)
class AttributedHold:
    """An attributed reservation as a sweep sees it: where it holds, and for whom."""

    pool_id: PoolId
    target: AttributionTarget


@runtime_checkable
class ReservationAttributor(Protocol):
    """Turns a client's cgroup path or PID into a verified target (synchronous I/O)."""

    def resolve_cgroup(self, path: str) -> CgroupTarget: ...

    def resolve_pid(self, pid: int) -> PidTarget: ...

    def group_of_pid(self, pid: int) -> str | None: ...


class HostAttributor:
    """Resolves targets on this host; anything it cannot measure now is refused."""

    def __init__(self, cgroups: CgroupV2Probe) -> None:
        self._cgroups = cgroups

    def resolve_cgroup(self, path: str) -> CgroupTarget:
        try:
            group = validate_cgroup_path(path)
            self._cgroups.read_scope_memory(group)
        except (ProbeError, ValueError) as exc:
            raise ReservationInvalid(f"cannot measure cgroup {path!r}: {exc}") from exc
        return CgroupTarget(cgroup_path=group)

    def resolve_pid(self, pid: int) -> PidTarget:
        try:
            target = PidTarget(pid=pid, start_time_ticks=self._cgroups.read_start_time(pid))
            self._cgroups.read_process_usage(target.pid, target.start_time_ticks)
        except (ProbeError, ValueError) as exc:
            raise ReservationInvalid(f"cannot measure process {pid}: {exc}") from exc
        return target

    def group_of_pid(self, pid: int) -> str | None:
        return self._cgroups.group_of_pid(pid)


def _overlap(a: str, b: str) -> bool:
    return in_scope(a, b) or in_scope(b, a)


def conflict(
    target: AttributionTarget,
    group: str | None,
    workload_scopes: Iterable[str],
    others: Iterable[AttributionTarget],
) -> str | None:
    """Why ``target`` would count memory someone else already accounts for, if it would.

    ``group`` is the cgroup of a :class:`PidTarget`'s process (``None``: gone).
    """
    held = tuple(others)
    claims = {scope: f"workload scope {scope}" for scope in workload_scopes}
    for other in held:
        if isinstance(other, CgroupTarget):
            claims.setdefault(other.cgroup_path, f"{other.cgroup_path}, held by a reservation")
    if isinstance(target, CgroupTarget):
        path = target.cgroup_path
        clash = next((why for scope, why in claims.items() if _overlap(path, scope)), None)
        return None if clash is None else f"{path} overlaps {clash}"
    if any(isinstance(other, PidTarget) and other.pid == target.pid for other in held):
        return f"process {target.pid} already belongs to another reservation"
    clash = next(
        (why for scope, why in claims.items() if group is not None and in_scope(group, scope)),
        None,
    )
    return None if clash is None else f"process {target.pid} runs in {clash}"


def measurable(
    workload_scopes: Iterable[str], holds: Mapping[str, AttributedHold], group_of_pid: CgroupOf
) -> dict[str, AttributedHold]:
    """The holds whose target overlaps nothing else, so its usage may be attributed."""
    scopes = tuple(workload_scopes)
    out: dict[str, AttributedHold] = {}
    for rid, hold in holds.items():
        group = None
        if isinstance(hold.target, PidTarget):
            try:
                group = group_of_pid(hold.target.pid)
            except ProbeError:
                continue
        others = [h.target for other, h in holds.items() if other != rid]
        if conflict(hold.target, group, scopes, others) is None:
            out[rid] = hold
    return out
