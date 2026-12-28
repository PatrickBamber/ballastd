"""Who may start a guarded launch: places, their queue and what is set aside for each.

No I/O; time, the settings, the level and the host are passed in.
"""

from __future__ import annotations

import math
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from ballastd.guard.model import HostReading, Level, ProcessKey, TreeKind
from ballastd.guard.settings import GuardSettings
from ballastd.guard.wire import TicketAnswer, TicketRequest, TicketView

__all__ = ["WAITER_LOST_S", "Ticket", "TicketBook", "Verdict"]

WAITER_LOST_S: Final = 5.0
_MOST_WAITERS: Final = 256
_MOST_TICKETS: Final = 1024
_NS: Final = 1_000_000_000


def _new_id() -> str:
    return f"grd-{secrets.token_hex(8)}"


@dataclass(slots=True)
class Ticket:
    ticket_id: str
    waiter: str
    program: str | None
    kind: TreeKind
    workers: int | None
    memory_bytes: int
    created_ns: int
    seen_ns: int
    target: ProcessKey | None = None
    used_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class Verdict:
    """The answer, and whether it is news worth a line in the log."""

    answer: TicketAnswer
    ticket: Ticket | None = None
    event: str | None = None


class TicketBook:
    def __init__(self, new_id: Callable[[], str] = _new_id) -> None:
        self.tickets: dict[str, Ticket] = {}
        self._waiters: dict[str, int] = {}
        """Waiter to when it was last heard of, in the order of arrival."""
        self._new_id = new_id

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    def targets(self) -> Mapping[ProcessKey, str]:
        return {
            each.target: each.ticket_id for each in self.tickets.values() if each.target is not None
        }

    def expire(self, now_ns: int, settings: GuardSettings) -> tuple[Ticket, ...]:
        """Ends the tickets that were not renewed and drops the silent waiters."""
        for waiter, seen in list(self._waiters.items()):
            if now_ns - seen > WAITER_LOST_S * _NS:
                del self._waiters[waiter]
        ended = tuple(
            each
            for each in self.tickets.values()
            if now_ns - each.seen_ns > settings.ticket_ttl_s * _NS
        )
        for each in ended:
            del self.tickets[each.ticket_id]
        return ended

    def touch(self, now_ns: int) -> None:
        """After the computer slept: nobody lost a place by that."""
        for ticket in self.tickets.values():
            ticket.seen_ns = now_ns
        for waiter in self._waiters:
            self._waiters[waiter] = now_ns

    def end(self, ticket_id: str) -> Ticket | None:
        return self.tickets.pop(ticket_id, None)

    def request(
        self,
        request: TicketRequest,
        *,
        now_ns: int,
        settings: GuardSettings,
        level: Level | None,
        reading: HostReading | None,
        owed: int,
    ) -> Verdict:
        """``level`` is ``None`` when the pressure is not known."""
        self.expire(now_ns, settings)
        for ticket in self.tickets.values():
            if ticket.waiter == request.waiter:
                ticket.seen_ns = now_ns
                view = self.view(ticket, now_ns, paused=False)
                answer = TicketAnswer(admitted=True, ticket=view, ttl_s=settings.ticket_ttl_s)
                return Verdict(answer, ticket)
        workers = None if request.workers is None else min(request.workers, settings.max_workers)
        if not settings.enabled or not settings.admission:
            return self._unchecked(request, workers, now_ns, settings)
        if level is None:
            reading = None
        if reading is not None:
            least = request.memory_bytes or settings.worker_bytes
            budget = _budget(reading, settings)
            if least > budget:
                self._waiters.pop(request.waiter, None)
                return self._refused(
                    f"it needs {_size(least)}, more than the {_size(budget)} that guarded "
                    "launches may take together",
                    settings,
                )
        known = request.waiter in self._waiters
        if known or (request.waiting and len(self._waiters) < _MOST_WAITERS):
            self._waiters[request.waiter] = now_ns
        queue = list(self._waiters)
        position = queue.index(request.waiter) + 1 if request.waiter in queue else len(queue) + 1
        if position > 1:
            found: str | tuple[int | None, int] = "others are waiting before it"
        elif reading is None or level is None:
            found = self._blind(request, workers, settings)
        else:
            found = self._fit(request, workers, settings, level=level, reading=reading, owed=owed)
        if isinstance(found, str):
            if not request.waiting:
                self._waiters.pop(request.waiter, None)
            answer = TicketAnswer(
                admitted=False, reason=found, position=position, ttl_s=settings.ticket_ttl_s
            )
            return Verdict(answer, event=None if known else "ticket_waiting")
        self._waiters.pop(request.waiter, None)
        return self._admit(request, found[0], found[1], now_ns, settings)

    def _unchecked(
        self,
        request: TicketRequest,
        workers: int | None,
        now_ns: int,
        settings: GuardSettings,
    ) -> Verdict:
        """Admission is off: only the workers are capped."""
        self._waiters.pop(request.waiter, None)
        if len(self.tickets) >= _MOST_TICKETS:
            return self._refused("too many launches are recorded", settings)
        memory = request.memory_bytes or (workers or 1) * settings.worker_bytes
        return self._admit(request, workers, memory, now_ns, settings)

    def _blind(
        self, request: TicketRequest, workers: int | None, settings: GuardSettings
    ) -> str | tuple[int | None, int]:
        """Without a reading one launch runs at a time."""
        if self.tickets:
            return "the memory pressure is not known, so one launch runs at a time"
        if workers is not None:
            workers = min(workers, settings.max_workers_total)
        return workers, request.memory_bytes or (workers or 1) * settings.worker_bytes

    def _fit(
        self,
        request: TicketRequest,
        workers: int | None,
        settings: GuardSettings,
        *,
        level: Level,
        reading: HostReading,
        owed: int,
    ) -> str | tuple[int | None, int]:
        """Why it has to wait, or the workers and memory it gets."""
        if level is not Level.NORMAL:
            return f"memory pressure is {level.name.lower()}"
        if len(self.tickets) >= settings.max_guarded:
            return f"{len(self.tickets)} guarded launches are running"
        running = self.tickets.values()
        committed = sum(max(each.memory_bytes, each.used_bytes or 0) for each in running)
        pending = sum(max(0, each.memory_bytes - (each.used_bytes or 0)) for each in running)
        warning = math.ceil(reading.total * settings.warning_available_percent / 100)
        room = min(
            _budget(reading, settings) - committed, reading.available - pending - owed - warning
        )
        if workers is not None:
            workers = min(
                workers, settings.max_workers_total - sum(each.workers or 0 for each in running)
            )
            if workers < 1:
                return "all workers are in use"
            if request.memory_bytes is None:
                workers = max(1, min(workers, room // settings.worker_bytes))
        memory = request.memory_bytes or (workers or 1) * settings.worker_bytes
        if memory > room:
            return f"there is not enough memory for {_size(memory)}"
        return workers, memory

    def _refused(self, reason: str, settings: GuardSettings) -> Verdict:
        answer = TicketAnswer(admitted=False, reason=reason, ttl_s=settings.ticket_ttl_s)
        return Verdict(answer, event="ticket_refused")

    def _admit(
        self,
        request: TicketRequest,
        workers: int | None,
        memory: int,
        now_ns: int,
        settings: GuardSettings,
    ) -> Verdict:
        ticket = Ticket(
            self._new_id(),
            request.waiter,
            request.program,
            request.kind,
            workers,
            memory,
            now_ns,
            now_ns,
        )
        self.tickets[ticket.ticket_id] = ticket
        answer = TicketAnswer(
            admitted=True,
            ticket=self.view(ticket, now_ns, paused=False),
            ttl_s=settings.ticket_ttl_s,
        )
        return Verdict(answer, ticket, "ticket_granted")

    def view(self, ticket: Ticket, now_ns: int, *, paused: bool) -> TicketView:
        return TicketView(
            ticket_id=ticket.ticket_id,
            program=ticket.program,
            kind=ticket.kind,
            workers=ticket.workers,
            memory_bytes=ticket.memory_bytes,
            used_bytes=ticket.used_bytes,
            pid=None if ticket.target is None else ticket.target.pid,
            age_s=max(0.0, (now_ns - ticket.created_ns) / _NS),
            paused=paused,
        )


def _budget(reading: HostReading, settings: GuardSettings) -> int:
    return int(reading.total * settings.memory_budget_percent / 100)


def _size(value: int) -> str:
    return f"{value / 2**30:.1f} GiB"
