"""What became of an evicted workload's lease, and how soon its profile may push others out again.

Pure: the clock is an argument. Kept in memory only, so a restart of the daemon forgets it.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, replace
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
    ended: bool = False
    owner: str = field(default="", repr=False)
    """Who held the lease, only to check who asks: never shown."""

    def retry_after_s(self, now_ns: int) -> float | None:
        """While it is still stopping, the whole cooldown is ahead."""
        if not self.ended:
            return self.cooldown_s or None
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
        """Per profile the one that cools longest, and how many came in a row."""

    def began(
        self,
        workload_id: str,
        spec_name: str,
        lease_id: str,
        reason: str,
        now_ns: int,
        *,
        owner: str,
        cause: Cause | None = None,
    ) -> None:
        """Its stop begins. Asked again for the same lease (a retried stop) nothing changes,
        so the first cause stays. Instances of a profile that stop together count as one."""
        if lease_id in self._by_lease:
            return
        cooldown = 0.0
        row = 1
        if reason == COOLED and self._cooldown_s > 0:
            before = self._last.get(spec_name)
            if before is not None and not before[0].ended:
                row = before[1]
            elif before is not None and now_ns - before[0].at_ns < _REMEMBERED_NS:
                row = before[1] + 1
            cooldown = max(self._cooldown_s, _LONGEST_S)
            if row < 32:
                cooldown = min(self._cooldown_s * 2.0 ** (row - 1), cooldown)
        found = Evicted(
            workload_id, spec_name, lease_id, reason, now_ns, cooldown, cause, owner=owner
        )
        self._by_lease[lease_id] = found
        if cooldown:
            self._last[spec_name] = (found, row)
        self._forget()

    def _forget(self) -> None:
        """The oldest go first, but never one that is still stopping: its end is awaited."""
        excess = len(self._by_lease) - _KEPT
        if excess > 0:
            over = [lease_id for lease_id, found in self._by_lease.items() if found.ended]
            for lease_id in over[:excess]:
                del self._by_lease[lease_id]

    def ended(self, workload_id: str, now_ns: int) -> None:
        """Its memory is free: the cooldown counts from now, not from the start of a slow stop."""
        for lease_id, found in self._by_lease.items():
            if found.workload_id == workload_id:
                done = replace(found, at_ns=now_ns, ended=True)
                self._by_lease[lease_id] = done
                if done.cooldown_s:
                    others = (
                        other
                        for other in self._by_lease.values()
                        if other.spec_name == done.spec_name
                        and other.cooldown_s
                        and not other.ended
                    )
                    row = self._last[done.spec_name][1]
                    self._last[done.spec_name] = (next(others, done), row)
                self._forget()
                return

    def of_lease(self, lease_id: str, now_ns: int) -> Evicted | None:
        found = self._by_lease.get(lease_id)
        if found is None or (found.ended and now_ns - found.at_ns > _REMEMBERED_NS):
            return None
        return found

    def cooling(self, spec_name: str, now_ns: int) -> Evicted | None:
        """The eviction because of which a profile may not push others out now."""
        last = self._last.get(spec_name)
        return None if last is None or last[0].retry_after_s(now_ns) is None else last[0]
