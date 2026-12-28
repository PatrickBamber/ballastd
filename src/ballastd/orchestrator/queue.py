"""Requests that wait for memory or for the startup slot, and whose turn it is.

The order comes from :mod:`ballastd.queuepolicy`. This module holds what that needs from the
engine: who waits, since when, and what each owner holds. It decides nothing about memory: the
gates and the eviction plan are asked as before, but only for a request whose turn it is. It
lives on the event loop, and every answer is worked out in one synchronous step.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Final, Literal

from ballastd.queuepolicy import POLICIES, Rules, Share, Waiting, cleared, is_aged, ordered

__all__ = ["AdmissionQueue", "QueueState", "Stage", "Ticket"]

_NS: Final = 1_000_000_000
_FRESH_NS: Final = 10_000_000
"""How long an answer holds if nothing changed: ages grow without anything to notice it by."""
_OWNERS_KEPT: Final = 1024
_COMMIT: Final = ":commit"
"""What all room requests share while the commit limit is enforced. No pool has such a name."""

Stage = Literal["room", "start"]
"""``room``: waits for memory. ``start``: has its memory and waits for the startup slot."""


@dataclass(frozen=True, slots=True)
class Ticket:
    """One request in the queue."""

    id: str
    kind: Literal["workload", "reservation"]
    owner: str
    """The key for a fair share."""
    pools: frozenset[str]
    amount: int
    since_ns: int
    fits: Callable[[], bool] = field(repr=False, compare=False)
    """Whether it could go on now, as far as the last sweep tells."""
    name: str | None = None
    priority: int = 0
    estimate_s: float | None = None
    wait_s: float | None = None
    stage: Stage = "room"


@dataclass(frozen=True, slots=True)
class QueueState:
    """What people and other machines may know of the queue, the next one first."""

    rules: Rules
    waiting: tuple[tuple[Ticket, Waiting, bool], ...]
    """With whether it is its turn."""
    shares: Mapping[str, Share]
    passed: frozenset[str] = frozenset()
    """The ids of those that hold nobody up now."""


class AdmissionQueue:
    def __init__(
        self,
        clock: Callable[[], int],
        held: Callable[[], Mapping[str, int]],
        commit_room: Callable[[], int | None],
    ) -> None:
        self.rules = Rules()
        self.asleep: set[str] = set()
        """Requests that only wait, so they hold up nothing else in the daemon."""
        self._clock = clock
        self._held = held
        self._commit_room = commit_room
        """The most that the commit limit ever lets one request have. ``None``: not enforced."""
        self._tickets: dict[str, Ticket] = {}
        self._served: dict[str, int] = {}
        self._arrived = 0
        self._known: tuple[int, tuple[Waiting, ...], frozenset[str]] | None = None

    @property
    def holds_back(self) -> bool:
        """Whether the policy ever lets a request wait for another one."""
        return POLICIES[self.rules.policy].holds_back

    def configure(self, rules: Rules) -> None:
        self.rules = rules
        self.changed()

    def changed(self) -> None:
        """Something that an answer rests on is different now."""
        self._known = None

    def arrival_ns(self) -> int:
        """Now, but never the same twice: the clock of Windows moves in steps of 15 ms, and
        whoever came first must still be first."""
        self._arrived = max(self._clock(), self._arrived + 1)
        return self._arrived

    def join(self, ticket: Ticket) -> None:
        self._tickets[ticket.id] = ticket
        self.changed()

    def starts(self, ticket_id: str, fits: Callable[[], bool]) -> None:
        """It has its memory, and now waits for the startup slot. Its age stays."""
        ticket = self._tickets[ticket_id]
        self.join(replace(ticket, stage="start", fits=fits, wait_s=None))

    def leave(self, ticket_id: str) -> None:
        if self._tickets.pop(ticket_id, None) is not None:
            self.changed()

    def served(self, owner: str) -> None:
        """Something of this owner got its memory."""
        self._served.pop(owner, None)
        self._served[owner] = self._clock()
        if len(self._served) > _OWNERS_KEPT:
            del self._served[next(iter(self._served))]
        self.changed()

    def is_turn(self, ticket_id: str) -> bool:
        return not self.holds_back or ticket_id in self._answer()[2]

    def is_first(self, ticket_id: str, among: Collection[str]) -> bool:
        """Whether it came first of those ``among`` whose turn it is. One that left the queue
        to evict waits for nobody."""
        mine = self._tickets.get(ticket_id)
        if mine is None:
            return True
        return self.is_turn(ticket_id) and all(
            mine.since_ns <= other.since_ns
            for each in among
            if (other := self._tickets.get(each)) is not None and self.is_turn(each)
        )

    def ahead(self, ticket_id: str) -> int:
        """How many are ahead of it that need something it needs too."""
        order = self._answer()[1]
        mine = next(item for item in order if item.id == ticket_id)
        first = order[: order.index(mine)]
        return sum(not item.resources.isdisjoint(mine.resources) for item in first)

    def ages_in_s(self, ticket_id: str) -> float | None:
        """When its own age moves it forward, if that is still to come."""
        ticket = self._tickets.get(ticket_id)
        if ticket is None or not self.holds_back or self.rules.ageing_s <= 0:
            return None
        left = self.rules.ageing_s - (self._clock() - ticket.since_ns) / _NS
        return left + 2 * _FRESH_NS / _NS if left > 0 else None

    def state(self) -> QueueState:
        self.changed()
        _, order, turn = self._answer()
        waiting = tuple((self._tickets[item.id], item, item.id in turn) for item in order)
        passed = frozenset(item.id for item in order if self._passed(item))
        return QueueState(self.rules, waiting, self._shares(self._clock()), passed)

    def _passed(self, item: Waiting) -> bool:
        """Whether others go on past it, as :func:`cleared` has it."""
        most = self._commit_room()
        if not self.holds_back or (most is not None and self._hopeless(item.id, most)):
            return True
        aged = is_aged(item, self.rules)
        return self.rules.backfill and not aged and not self._tickets[item.id].fits()

    def _answer(self) -> tuple[int, tuple[Waiting, ...], frozenset[str]]:
        now = self._clock()
        if self._known is not None and 0 <= now - self._known[0] < _FRESH_NS:
            return self._known
        most = self._commit_room()
        commit = most is not None
        items = [self._waiting(ticket, now, commit) for ticket in self._tickets.values()]
        order = ordered(items, self.rules, self._shares(now))
        if most is not None:
            order = tuple(sorted(order, key=lambda item: self._hopeless(item.id, most)))
        turn = cleared(order, self.rules, lambda item: self._tickets[item.id].fits())
        self._known = (now, order, turn)
        return self._known

    def _hopeless(self, ticket_id: str, most: int) -> bool:
        """It needs more than the commit limit as it is now. It may wait for a larger page file,
        but behind all others, or it would hold them up for nothing."""
        ticket = self._tickets[ticket_id]
        return ticket.stage == "room" and ticket.amount > most

    def _waiting(self, ticket: Ticket, now: int, commit: bool) -> Waiting:
        waited = (now - ticket.since_ns) / _NS
        needs = {f"{ticket.stage}:{pool}" for pool in ticket.pools}
        if commit and ticket.stage == "room":
            needs.add(_COMMIT)
        return Waiting(
            id=ticket.id,
            owner=ticket.owner,
            waited_s=waited,
            amount=ticket.amount,
            priority=ticket.priority,
            estimate_s=ticket.estimate_s,
            gives_up_in_s=None if ticket.wait_s is None else max(0.0, ticket.wait_s - waited),
            resources=frozenset(needs),
        )

    def _shares(self, now: int) -> dict[str, Share]:
        if not POLICIES[self.rules.policy].uses_shares:
            return {}
        held = self._held()
        return {
            owner: Share(
                held.get(owner, 0),
                None if (at := self._served.get(owner)) is None else max(0, now - at) / _NS,
            )
            for owner in {*held, *(ticket.owner for ticket in self._tickets.values())}
        }
