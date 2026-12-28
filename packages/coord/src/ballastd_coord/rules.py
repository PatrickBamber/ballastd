"""Who has to wait, and why. Pure."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Final

from ballastd_coord.queuepolicy import Rules, Share, Waiting, cleared, ordered
from ballastd_coord.registry import Job

__all__ = [
    "arranged",
    "behind",
    "family",
    "human",
    "memory_reason",
    "must_pause",
    "queue_reason",
    "turn_reason",
    "upcoming",
]

Places = Mapping[str, tuple[float, float, str]]
"""The critical-path order: a sort key for :attr:`Job.node`, the smallest goes first."""

_NAMED: Final = 3
"""Of a long queue, this many jobs are named."""


def human(amount: int) -> str:
    return f"{amount / 2**30:.1f} GiB" if amount >= 2**30 else f"{amount / 2**20:.0f} MiB"


def family(jobs: Sequence[Job], job_id: str) -> set[str]:
    """This job and those that it was started from."""
    parents = {job.id: job.parent for job in jobs}
    found: set[str] = set()
    while job_id and job_id not in found:
        found.add(job_id)
        job_id = parents.get(job_id, "")
    return found


def behind(jobs: Sequence[Job], job_id: str) -> set[str]:
    """This job and all that cannot go on before it ended: those that it was started from, those
    that depend on it, and again what waits for them in the same way. Without dependencies this is
    :func:`family`. Whatever holds this job back must not be one of them.

    A job that submitted one which depends on this goes on by itself, so it is none of them."""
    known = {job.id: job for job in jobs}
    found: set[str] = set()
    left = [job_id]
    while left:
        each = left.pop()
        if not each or each in found:
            continue
        found.add(each)
        if (job := known.get(each)) is not None:
            left += [other.id for other in jobs if job.node in other.blocked_on]
            if not (job.submitted and job.blocked_on):
                left.append(job.parent)
    return found


def _names(jobs: Iterable[Job]) -> str:
    return ", ".join(f"{job.name} ({job.id})" for job in jobs)


def _parked(jobs: Sequence[Job], job: Job) -> bool:
    """Whether something that this job started, or that such a job depends on, pauses, or waits for
    its turn as a benchmark.

    The job is then taken to wait for it. Otherwise two scripts that each start a benchmark would
    wait for each other for ever.
    """
    return any(
        not other.blocked_on
        and (other.state == "paused" or (other.kind == "benchmark" and other.state == "waiting"))
        and job.id in behind(jobs, other.id)
        for other in jobs
        if other.id != job.id
    )


def _turn(job: Job, places: Places | None) -> tuple[float, float, str]:
    """The sort key of a benchmark: ``queue.policy`` has no say in its turn."""
    return places[job.node] if places else (0.0, job.joined, job.id)


def turn_reason(jobs: Sequence[Job], mine: Job, places: Places | None = None) -> str | None:
    """Why this job may not start yet because of a benchmark, or ``None``.

    A benchmark that waits holds back new batch jobs too, or it would never get its turn. But not
    what a running batch job starts: the benchmark waits for that job anyway. What a job started
    itself never waits for that job, nor that job for it. One that waits for a job that it depends
    on has no turn yet and holds back nobody: that job may be one of those. What such a job depends
    on counts as if it was started by whoever waits for it.
    """
    own = behind(jobs, mine.id)
    above = [job for job in jobs if job.id in own and job.id != mine.id and job.state != "waiting"]
    others = [job for job in jobs if job.id not in own and mine.id not in family(jobs, job.id)]
    benchmarks = [job for job in others if job.kind == "benchmark" and not job.blocked_on]
    running = [job for job in benchmarks if job.state == "running"]
    if mine.kind == "latency" or any(job.kind == "benchmark" for job in above):
        return None
    if mine.kind == "batch":
        inside = any(job.kind == "batch" and job.state == "running" for job in above)
        ahead = running if inside else benchmarks
        return f"a benchmark has its turn: {_names(ahead)}" if ahead else None
    first = [job for job in benchmarks if _turn(job, places) < _turn(mine, places)]
    if sooner := {job.id: job for job in (*running, *first)}:
        return f"another benchmark is first: {_names(sooner.values())}"
    busy = [job for job in others if job.kind == "batch" and job.state == "running"]
    if busy := [job for job in busy if not _parked(jobs, job)]:
        return f"batch jobs still run: {_names(busy)}"
    return None


def must_pause(jobs: Sequence[Job], job_id: str) -> str | None:
    """Why a running batch job should pause at its checkpoint, or ``None``. What belongs to a
    benchmark never pauses: the others wait for that benchmark."""
    own = family(jobs, job_id)
    if any(job.kind != "batch" for job in jobs if job.id in own):
        return None
    after = behind(jobs, job_id)
    if any(job.kind == "benchmark" and job.state != "waiting" for job in jobs if job.id in after):
        return None
    waiting = [
        job
        for job in jobs
        if job.kind == "benchmark"
        and not job.blocked_on
        and job.id not in own
        and job_id not in family(jobs, job.id)
    ]
    return f"a benchmark has its turn: {_names(waiting)}" if waiting else None


def _queued(jobs: Sequence[Job], job: Job) -> bool:
    """Whether a job has a place in the queue for memory. Not one that a job which has begun waits
    for, as it started it or something that depends on it: whoever is ahead may wait for the
    memory of that one. A
    benchmark has its own turn, and one that waits for a dependency has none yet."""
    after = behind(jobs, job.id) - {job.id}
    nested = any(each.id in after and each.state != "waiting" for each in jobs)
    ready = job.kind != "benchmark" and not job.blocked_on
    return job.memory_bytes > 0 and ready and not nested


def promised(jobs: Sequence[Job], mine: Job, began: Callable[[Job], bool]) -> int:
    """The memory of jobs that had their turn and whose ``ballast reserve`` is still on its way.

    ``began`` must have been asked before the figures of ballastd: a reservation that was made in
    between is then counted twice for one look, never left out. Without this the next job would
    take the same room for free, and the two would race for it outside the order."""
    return sum(
        job.memory_bytes
        for job in jobs
        if job.id != mine.id
        and job.state != "waiting"
        and job.memory_bytes
        and job.held_by_ballastd
        and not began(job)
    )


def unknown_to_ballastd(jobs: Sequence[Job], mine: Job, used: Callable[[int], int]) -> int:
    """The memory of jobs that began while ballastd did not answer, less what they use: it holds
    nothing for them, so its figures do not have this in them."""
    return sum(
        max(0, job.memory_bytes - used(job.pid))
        for job in jobs
        if job.id != mine.id
        and job.state != "waiting"
        and job.memory_bytes
        and not job.held_by_ballastd
    )


def arranged(
    jobs: Sequence[Job],
    waiting: Mapping[str, Job],
    queue: Rules,
    *,
    turns: Mapping[str, float],
    now: float,
    largest: int | None = None,
    places: Places | None = None,
) -> tuple[Waiting, ...]:
    """The waiting jobs, the next one first: by ``places`` if there are any, else by the policy.

    A job that needs more than ``largest``, all that there can ever be, goes behind all others: it
    may wait for more, but must not hold them up."""
    held: dict[str, int] = {}
    for job in jobs:
        if job.state != "waiting" and job.id not in waiting:
            held[job.thread] = held.get(job.thread, 0) + job.memory_bytes
    shares = {
        thread: Share(
            held.get(thread, 0), max(0.0, now - turns[thread]) if thread in turns else None
        )
        for thread in {*held, *turns}
    }
    items = [
        Waiting(
            id=job.id,
            owner=job.thread,
            waited_s=(waited := max(0.0, now - job.joined)),
            amount=job.memory_bytes,
            priority=job.priority,
            estimate_s=job.estimate_s or None,
            gives_up_in_s=max(0.0, job.longest_s - waited) if job.longest_s else None,
            resources=frozenset({"memory"}),
        )
        for job in waiting.values()
    ]
    if places is None:
        order = ordered(items, queue, shares)
    else:
        order = tuple(sorted(items, key=lambda item: places[waiting[item.id].node]))
    if largest is not None:
        order = tuple(sorted(order, key=lambda item: item.amount > largest))
    return order


def _lane(jobs: Sequence[Job], job: Job) -> int:
    """Which jobs get their turn first, as :func:`turn_reason` has it: what a benchmark that has
    begun waits for and ``latency``, which wait for nobody; what a running batch job waits for,
    which waits for a running benchmark only; the benchmarks; and the batch jobs that they hold
    back. A batch job that pauses does not take what it started with it."""
    after = behind(jobs, job.id) - {job.id}
    begun = {(each.kind, each.state) for each in jobs if each.id in after}
    if any(kind == "benchmark" and state != "waiting" for kind, state in begun):
        return 0
    if job.kind == "batch" and ("batch", "running") in begun:
        return 2
    return {"latency": 1, "benchmark": 3}.get(job.kind, 4)


def upcoming(
    jobs: Sequence[Job],
    ready: Sequence[Job],
    queue: Rules,
    *,
    turns: Mapping[str, float],
    now: float,
    largest: int | None = None,
    places: Places | None = None,
) -> list[Job]:
    """The jobs that wait for their turn, in the order in which they start. Only to be shown.

    Benchmarks go by :func:`_turn`, and jobs of one class that queue for memory as in
    :func:`queue_reason`. Others start together as soon as their class may, so before those."""
    lanes: dict[tuple[int, str, bool], list[Job]] = {}
    for job in ready:
        lanes.setdefault((_lane(jobs, job), job.kind, _queued(jobs, job)), []).append(job)
    found: list[Job] = []
    for (_, _, queued), lane in sorted(lanes.items()):
        if queued:
            waiting = {job.id: job for job in lane}
            order = arranged(
                jobs, waiting, queue, turns=turns, now=now, largest=largest, places=places
            )
            found += [waiting[item.id] for item in order]
        else:
            found += sorted(lane, key=lambda job: _turn(job, places))
    return found


def queue_reason(
    jobs: Sequence[Job],
    mine: Job,
    queue: Rules,
    *,
    turns: Mapping[str, float],
    now: float,
    fits: Callable[[Job], bool],
    largest: int | None = None,
    places: Places | None = None,
) -> str | None:
    """Why another job of the same class that waits for memory goes first, or ``None``."""
    if not _queued(jobs, mine):
        return None
    waiting = {
        job.id: job
        for job in jobs
        if job.id != mine.id
        and job.state == "waiting"
        and job.kind == mine.kind
        and _queued(jobs, job)
    }
    waiting[mine.id] = mine
    order = arranged(jobs, waiting, queue, turns=turns, now=now, largest=largest, places=places)
    if mine.id in cleared(order, queue, lambda item: fits(waiting[item.id])):
        return None
    ids = [item.id for item in order]
    ahead = [waiting[each] for each in ids[: ids.index(mine.id)]]
    more = f" and {len(ahead) - _NAMED} more" if len(ahead) > _NAMED else ""
    by = queue.policy if places is None else "critical path"
    return f"others are ahead ({by}): {_names(ahead[:_NAMED])}{more}"


def memory_reason(
    jobs: Iterable[Job], mine: Job, free: int, headroom: int, used: Callable[[int], int]
) -> str | None:
    """Why the memory that this job names does not fit now, or ``None``.

    What other jobs named and do not use yet is not free, although the system says so.
    """
    owed = sum(
        max(0, job.memory_bytes - used(job.pid))
        for job in jobs
        if job.id != mine.id and job.state != "waiting"
    )
    left = free - owed - headroom
    if mine.memory_bytes <= left:
        return None
    promised = f", {human(owed)} promised to other jobs" if owed else ""
    return (
        f"it needs {human(mine.memory_bytes)}, but {human(free)} are free{promised}, "
        f"and {human(headroom)} stay free"
    )
