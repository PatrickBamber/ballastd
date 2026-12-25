"""What became of an evicted workload's lease, and how soon its profile may push others out again.

Pure: the clock is an argument. Kept in memory only, so a restart of the daemon forgets it.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Final, Literal

__all__ = ["COOLED", "ENDED_BY_US", "OPERATOR", "Cause", "Evicted", "Evictions"]

_NS: Final = 1_000_000_000
COOLED: Final = "evicted"
"""Stopped for another workload or a reservation: only this starts a cooldown."""
ENDED_BY_US: Final = frozenset({COOLED, "operator_stop", "idle_reclaimed"})
_WHY: Final = {
    COOLED: "was stopped to free memory for other work",
    "operator_stop": "was stopped by the operator",
    "idle_reclaimed": "was stopped because it was idle and memory was needed",
}
_KEPT: Final = 512
_REMEMBERED_NS: Final = 3600 * _NS
_LONGEST_S: Final = 900.0


@dataclass(frozen=True, slots=True)
class Cause:
    """For whom a workload was stopped. Only what ``GET /status`` shows to anybody who may read:
    never an owner, a label or a lease."""

    kind: Literal["workload", "reservation", "operator"]
    id: str | None = None
    spec_name: str | None = None


OPERATOR: Final = Cause("operator")


@dataclass(frozen=True, slots=True)
class Evicted:
    """One workload that the daemon stopped although somebody held its lease."""

    workload_id: str
    spec_name: str
    lease_id: str
    reason: str
    at_ns: int
    """When its stop began, and once it has ended, when it ended."""
    cooldown_s: float
    cause: Cause | None = None

    def retry_after_s(self, now_ns: int) -> float | None:
        left = self.cooldown_s - (now_ns - self.at_ns) / _NS
        return left if left > 0 else None

    def describe(self) -> str:
        why = _WHY[self.reason]
        if self.reason == COOLED and self.cause is not None and self.cause.id is not None:
            why = f"was stopped to free memory for {self.cause.kind} {self.cause.id}"
        return f"{self.workload_id} {why}"


class Evictions:
    """The latest evictions, by lease and by profile."""

    def __init__(self, cooldown_s: float) -> None:
        self._cooldown_s = cooldown_s
        self._by_lease: OrderedDict[str, Evicted] = OrderedDict()
        self._last: dict[str, tuple[Evicted, int]] = {}
        """Per profile the latest one that cools, and how many came in a row."""

    def began(
        self,
        workload_id: str,
        spec_name: str,
        lease_id: str,
        reason: str,
        now_ns: int,
        *,
        cause: Cause | None = None,
    ) -> None:
        """Its stop begins. Asked again for the same lease (a retried stop) nothing changes,
        so the first cause stays."""
        if lease_id in self._by_lease:
            return
        cooldown = 0.0
        row = 1
        if reason == COOLED and self._cooldown_s > 0:
            before = self._last.get(spec_name)
            if before is not None and now_ns - before[0].at_ns < _REMEMBERED_NS:
                row = before[1] + 1
            cooldown = max(self._cooldown_s, _LONGEST_S)
            if row < 32:
                cooldown = min(self._cooldown_s * 2.0 ** (row - 1), cooldown)
        found = Evicted(workload_id, spec_name, lease_id, reason, now_ns, cooldown, cause)
        self._by_lease[lease_id] = found
        if cooldown:
            self._last[spec_name] = (found, row)
        while len(self._by_lease) > _KEPT:
            self._by_lease.popitem(last=False)

    def ended(self, workload_id: str, now_ns: int) -> None:
        """Its memory is free: the cooldown counts from now, not from the start of a slow stop."""
        for lease_id, found in self._by_lease.items():
            if found.workload_id == workload_id:
                done = replace(found, at_ns=now_ns)
                self._by_lease[lease_id] = done
                last = self._last.get(found.spec_name)
                if last is not None and last[0].lease_id == lease_id:
                    self._last[found.spec_name] = (done, last[1])
                return

    def of_lease(self, lease_id: str, now_ns: int) -> Evicted | None:
        found = self._by_lease.get(lease_id)
        return None if found is None or now_ns - found.at_ns > _REMEMBERED_NS else found

    def cooling(self, spec_name: str, now_ns: int) -> Evicted | None:
        """The eviction because of which a profile may not push others out now."""
        last = self._last.get(spec_name)
        return None if last is None or last[0].retry_after_s(now_ns) is None else last[0]
