"""Which job waits for which, and how those jobs ended. Only while the registry is locked.

A job that was submitted has an ID of 32 characters and a record. One of ``bcoord run`` has an ID
of 12, and is known by its file while it runs and by a short note of how it ended afterwards.

Everything that is not known counts against the start: a dependency without a note, a record or a
file that can be read never counts as one that succeeded.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Iterable, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Final

from ballastd_coord import filelock
from ballastd_coord.config import QueueSettings
from ballastd_coord.critical import MOST_IDS, Node, Plan, analyse, circle
from ballastd_coord.jobs import FINISHED, Jobs, Record, UnknownJob
from ballastd_coord.queuepolicy import Rules
from ballastd_coord.registry import Job, Registry
from ballastd_coord.rules import Places

__all__ = ["UNKNOWN", "DependencyError", "Graph"]

UNKNOWN: Final = "unknown"
_NEW: Final = "this job"
_SUBMITTED: Final = 32
_NAMED: Final = 3
_UNKNOWN_KEPT: Final = 512


class DependencyError(Exception):
    """The dependencies that were asked for cannot be."""


class Graph:
    """One look at all jobs."""

    def __init__(self, registry: Registry, grace_s: float) -> None:
        self._registry = registry
        self._store = None if filelock.on_windows() else Jobs(registry.directory, grace_s)
        self._ended = registry.ended()
        self.links = registry.links()
        """For each job the jobs that named it with ``--blocks``."""
        self.jobs: Sequence[Job] = ()
        self.refresh()

    def refresh(self) -> None:
        """Reads the jobs again, each with what blocks it at this moment: its own process may not
        have noticed yet, and a less important job would take the turn that is free for it now."""
        self.jobs = self._registry.jobs()
        self.jobs = [self._now(job) for job in self.jobs]

    def _now(self, job: Job) -> Job:
        links = self.links.get(job.node, ())
        if job.state != "waiting" or not (job.blocked_on or links):
            return job
        left = [each for each in job.blocked_on if self.state(each) != "succeeded"]
        found = tuple(dict.fromkeys((*left, *self.waiting_on(links))))
        ready_at = time.time() if job.blocked_on and not found else job.ready_at
        return replace(job, blocked_on=found, ready_at=ready_at)

    def _live(self, job_id: str) -> Job | None:
        return next((job for job in self.jobs if job.node == job_id), None)

    def _record(self, job_id: str) -> Record | None:
        if self._store is None or len(job_id) != _SUBMITTED:
            return None
        try:
            return self._store.settled(job_id)
        except UnknownJob:
            return None

    def canonical(self, job_id: str) -> str:
        """A submitted job also has an ID of ``bcoord run``, which stands for the same job."""
        for job in self.jobs:
            if job.id == job_id:
                return job.node
        return self._ended.get(job_id, {}).get("submitted") or job_id

    def state(self, job_id: str) -> str:
        """That of a record or of ``bcoord run``: one of ``FINISHED``, or it has not ended."""
        if len(job_id) == _SUBMITTED:
            record = self._record(job_id)
            return UNKNOWN if record is None else record.state
        job = self._live(job_id)
        return self._ended.get(job_id, {}).get("state", UNKNOWN) if job is None else job.state

    def _needs(self, job_id: str) -> set[str]:
        """What has to end before this job can. A job also waits for the ``bcoord run`` in it."""
        job = self._live(job_id)
        found = set(self.links.get(job_id, ()))
        if job is not None:
            found |= {*job.depends_on}
            found |= {each.id for each in self.jobs if each.parent == job.id and not each.submitted}
        elif (record := self._record(job_id)) is not None:
            found |= {*record.depends_on}
        return found

    def check(
        self, depends_on: Iterable[str], blocks: Iterable[str], *, parent: str = "", me: str = _NEW
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Both lists with the IDs that count, or :class:`DependencyError`. ``parent`` is the job
        that this one is started from, and that waits for it."""
        needed = tuple(dict.fromkeys(map(self.canonical, depends_on)))
        held = tuple(dict.fromkeys(map(self.canonical, blocks)))
        if me in needed or me in held:
            raise DependencyError("a job cannot depend on itself")
        for each in (*needed, *held):
            if self.state(each) == UNKNOWN:
                raise DependencyError(f"there is no job {each}, or it is no longer known")
        for each in held:
            if not self._can_be_held(each):
                raise DependencyError(f"job {each} has begun or ended, so nothing can block it")
            found = self._unsettled(self.links.get(each, ()))
            if len(self.waiting_on(found)) >= MOST_IDS or len(found) >= 2 * MOST_IDS:
                raise DependencyError(f"{MOST_IDS} jobs block job {each} already")
        above = self.canonical(parent) if parent else ""

        def needs(job_id: str) -> set[str]:
            also = {me} if job_id in held or job_id == above else set()
            return self._needs(job_id) | also

        if found := circle(needed, me, needs):
            chain = " -> ".join((me, *found))
            raise DependencyError(f"the jobs would wait for each other for ever: {chain}")
        return needed, held

    def _unsettled(self, job_ids: Iterable[str]) -> tuple[str, ...]:
        """All but those that succeeded, which hold nobody back any more. One that failed stays
        until the job that it blocked has seen it: that job may not start."""
        return tuple(each for each in job_ids if self.state(each) != "succeeded")

    def settle(self, job: Job, met: Collection[str]) -> None:
        """Forgets the blockers of a job that its own process counts as done, so that they do not
        take the place of new ones. If that cannot be written, they go another time."""
        found = self.links.get(job.node, ())
        left = tuple(each for each in found if each not in met)
        if left == found:
            return
        links = {**self.links, job.node: left}
        if not left:
            del links[job.node]
        with suppress(OSError):
            self._registry.write_links(links)
            self.links = links

    def _can_be_held(self, job_id: str) -> bool:
        job, record = self._live(job_id), self._record(job_id)
        if record is not None and (record.finished or record.started_at is not None):
            return False
        if job is None and any(each["submitted"] == job_id for each in self._ended.values()):
            return False
        return record is not None if job is None else job.state == "waiting"

    def link(self, job_id: str, blocks: Collection[str]) -> None:
        """Writes down that these jobs wait for this one, and forgets those that ended. One that is
        not known may be there all the same, if its file cannot be read now: only the oldest above
        a number are forgotten."""
        states = {each: self.state(each) for each in self.links}
        gone = [each for each, state in states.items() if state == UNKNOWN][:-_UNKNOWN_KEPT]
        links = {
            each: left
            for each, found in self.links.items()
            if states[each] not in FINISHED
            and each not in gone
            and (left := self._unsettled(found))
        }
        for each in blocks:
            links[each] = (*links.get(each, ()), job_id)
        self._registry.write_links(links)
        self.links = links

    def unlink(self, job_id: str) -> None:
        """Takes back what :meth:`link` wrote for a job that never came to be."""
        links = {
            each: tuple(other for other in found if other != job_id)
            for each, found in self.links.items()
        }
        links = {each: found for each, found in links.items() if found}
        if links != self.links:
            self._registry.write_links(links)
            self.links = links

    def needed(self, job: Job) -> tuple[str, ...]:
        """All that a job waits for, also what others declared."""
        return tuple(dict.fromkeys((*job.depends_on, *self.links.get(job.node, ()))))

    def unregistered(self) -> list[Job]:
        """Submitted jobs whose ``bcoord run`` is not on the list yet, in the same form."""
        if self._store is None:
            return []
        known = {job.node for job in self.jobs}
        return [
            Job(
                id=each.id,
                kind=each.kind,
                name=each.name,
                why=each.reason,
                memory_bytes=each.memory_bytes,
                thread=each.thread,
                run_id=each.run_id,
                since=each.submitted_at,
                priority=each.priority,
                estimate_s=each.estimate_s,
                tier=each.tier,
                depends_on=each.depends_on,
                blocks=each.blocks,
                blocked_on=self.waiting_on((*each.depends_on, *self.links.get(each.id, ()))),
                submitted=each.id,
            )
            for each in self._store.all()
            if each.id not in known and not each.finished and each.started_at is None
        ]

    def waiting_on(self, job_ids: Iterable[str]) -> tuple[str, ...]:
        """Those of these jobs that have not ended."""
        names = dict.fromkeys(job_ids)
        return tuple(each for each in names if self.state(each) not in FINISHED | {UNKNOWN})

    def verdict(
        self, needed: Iterable[str], met: set[str], *, allow_failed: bool
    ) -> tuple[tuple[str, ...], str]:
        """Those that have not ended, and why the job may never start, or nothing. ``met`` keeps
        those that count as done, as their notes and records are not kept for ever. One whose end
        nobody saw never counts: its command may still run."""
        enough = FINISHED - {"lost"} if allow_failed else {"succeeded"}
        pending, problem = [], ""
        for each in needed:
            if each in met:
                continue
            state = self.state(each)
            if state in enough:
                met.add(each)
            elif state == UNKNOWN:
                problem = problem or f"job {each}, which it depends on, ended and nobody saw how"
            elif state in FINISHED:
                problem = problem or f"job {each}, which it depends on, ended as {state}"
            else:
                pending.append(each)
        return tuple(pending), problem

    def names(self, job_ids: Sequence[str]) -> str:
        """For people: the first few with their names."""
        found = {job.node: job.name for job in self.jobs}
        shown = [f"{found[each]} ({each})" if each in found else each for each in job_ids[:_NAMED]]
        more = f" and {len(job_ids) - _NAMED} more" if len(job_ids) > _NAMED else ""
        return ", ".join(shown) + more

    def order(
        self, queue: QueueSettings, base: Rules, now: float, more: Sequence[Job] = ()
    ) -> tuple[Rules, Places | None]:
        """The critical-path order and rules that hold back whoever is behind, if any job uses it
        and it is not turned off. Else ``base``, and no order."""
        plan = self.plan(queue, more)
        if not (queue.critical_path and plan.in_play):
            return base, None
        places = plan.places(now, queue.ageing_s, queue.ageing_boost)
        return Rules("priority", base.ageing_s, base.backfill), places

    def plan(self, queue: QueueSettings, more: Sequence[Job] = ()) -> Plan:
        return analyse(
            [
                Node(
                    id=job.node,
                    tier=job.tier or queue.default_tier,
                    priority=job.priority,
                    estimate_s=job.estimate_s,
                    joined=job.joined,
                    depends_on=frozenset(job.blocked_on),
                    declared=bool(job.tier or job.depends_on),
                )
                for job in (*self.jobs, *more)
            ]
        )
