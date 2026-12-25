"""Who has to wait, and why. Pure."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence

from ballastd_coord.registry import Job

__all__ = ["family", "human", "memory_reason", "must_pause", "turn_reason"]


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


def _names(jobs: Iterable[Job]) -> str:
    return ", ".join(f"{job.name} ({job.id})" for job in jobs)


def turn_reason(jobs: Sequence[Job], mine: Job) -> str | None:
    """Why this job may not start yet because of a benchmark, or ``None``.

    A benchmark that waits holds back new batch jobs too, or it would never get its turn. What a
    job started itself never waits for that job, nor that job for it.
    """
    own = family(jobs, mine.id)
    others = [job for job in jobs if job.id not in own and mine.id not in family(jobs, job.id)]
    benchmarks = [job for job in others if job.kind == "benchmark"]
    if mine.kind == "latency":
        return None
    if mine.kind == "batch":
        inside = any(job.kind == "benchmark" and job.id in own for job in jobs)
        return (
            f"a benchmark has its turn: {_names(benchmarks)}" if benchmarks and not inside else None
        )
    first = [job for job in benchmarks if (job.since, job.id) < (mine.since, mine.id)]
    running = [job for job in benchmarks if job.state == "running"]
    if ahead := {job.id: job for job in (*running, *first)}:
        return f"another benchmark is first: {_names(ahead.values())}"
    if busy := [job for job in others if job.kind == "batch" and job.state == "running"]:
        return f"batch jobs still run: {_names(busy)}"
    return None


def must_pause(jobs: Sequence[Job], job_id: str) -> str | None:
    """Why a running batch job should pause at its checkpoint, or ``None``."""
    own = family(jobs, job_id)
    waiting = [
        job
        for job in jobs
        if job.kind == "benchmark" and job.id not in own and job_id not in family(jobs, job.id)
    ]
    return f"a benchmark has its turn: {_names(waiting)}" if waiting else None


def memory_reason(
    jobs: Iterable[Job], mine: Job, free: int, headroom: int, used: Callable[[int], int]
) -> str | None:
    """Why the memory that this job names does not fit now, or ``None``.

    What other jobs named and do not use yet is not free, although the system says so.
    """
    owed = sum(
        max(0, job.memory_bytes - used(job.pid))
        for job in jobs
        if job.id != mine.id and job.state != "waiting" and not job.held_by_ballastd
    )
    left = free - owed - headroom
    if mine.memory_bytes <= left:
        return None
    promised = f", {human(owed)} promised to other jobs" if owed else ""
    return (
        f"it needs {human(mine.memory_bytes)}, but {human(free)} are free{promised}, "
        f"and {human(headroom)} stay free"
    )
