"""What runs, what is next and what waits for another job, for people and agents.

It is built from the same functions that decide whose turn it is, so it shows the order that counts.
It decides nothing itself.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from ballastd_coord import rules
from ballastd_coord.config import Config
from ballastd_coord.dependencies import Graph
from ballastd_coord.queuepolicy import Rules
from ballastd_coord.registry import Job, LinksUnreadable, Registry
from ballastd_coord.runner import largest, rules_of

__all__ = ["lines", "overview"]

Json = dict[str, Any]


def overview(config: Config, registry: Registry, status: Mapping[str, object] | None) -> Json:
    """Takes the lock of the registry. Without readable links it says so and names no order."""
    with registry.locked():
        try:
            graph = Graph(registry, config.jobs.grace_s)
        except LinksUnreadable as exc:
            return {
                "problem": str(exc),
                "order": None,
                "benchmark_order": None,
                "critical_path": None,
                "running": [],
                "queued": [],
                "blocked": [],
            }
        base = rules_of(config.queue, registry, status)
        return _view(graph, config, base, turns=registry.turns(), status=status)


def _view(
    graph: Graph,
    config: Config,
    base: Rules,
    *,
    turns: Mapping[str, float],
    status: Mapping[str, object] | None,
) -> Json:
    queue, now, more = config.queue, time.time(), graph.unregistered()
    jobs = [*graph.jobs, *more]
    plan = graph.plan(queue, more)
    order, places = graph.order(queue, base, now, more)
    ready = [job for job in jobs if job.state == "waiting" and not job.blocked_on]
    most = None if status is None else largest(status)
    upcoming = rules.upcoming(jobs, ready, order, turns=turns, now=now, largest=most, places=places)

    def shown(job: Job) -> Json:
        standing, waits = plan.standings[job.node], job in ready
        score = float(standing.points)
        if waits:
            score = plan.score(job.node, now, queue.ageing_s, queue.ageing_boost)
        return {
            "id": job.node,
            "name": job.name,
            "class": job.kind,
            "thread": job.thread,
            "state": job.state,
            "tier": job.tier or queue.default_tier,
            "effective_tier": standing.tier,
            "priority": job.priority,
            "score": round(score, 1),
            "on_critical_path": standing.on_path,
            "unblocks": standing.unblocks,
            "estimate_s": job.estimate_s or None,
            "memory_bytes": job.memory_bytes,
            "depends_on": list(job.depends_on),
            "blocks": list(job.blocks),
            "waited_s": round(max(0.0, now - job.joined), 1) if waits else None,
            "why": job.why,
        }

    names = {job.node: job.name for job in jobs}
    return {
        "problem": None,
        "order": base.policy if places is None else "critical_path",
        "benchmark_order": "arrival" if places is None else "critical_path",
        "critical_path": {
            "enabled": queue.critical_path,
            "in_force": places is not None,
            "current": plan.path[0] if plan.path else None,
            "jobs": list(plan.path),
            "length": round(plan.standings[plan.path[0]].length, 3) if plan.path else 0,
            "unit": "seconds" if plan.in_seconds else "jobs",
        },
        "running": [shown(job) for job in jobs if job.state != "waiting"],
        "queued": [
            {"position": number, **shown(job)} for number, job in enumerate(upcoming, start=1)
        ],
        "blocked": [
            {
                **shown(job),
                "waiting_on": [
                    {"id": each, "name": names.get(each, ""), "state": graph.state(each)}
                    for each in job.blocked_on
                ],
            }
            for job in jobs
            if job.blocked_on
        ],
    }


def lines(found: Json) -> list[str]:
    """The same for people."""
    if found["problem"]:
        return [f"problem: {found['problem']}"]
    names = {
        each["id"]: f"{each['name']} ({each['id']})"
        for part in ("running", "queued", "blocked")
        for each in found[part]
    }
    path = found["critical_path"]
    way = " -> ".join(names.get(each, each) for each in path["jobs"])
    said = [
        f"order: {found['order'].replace('_', ' ')}"
        + (", benchmarks by arrival" if found["benchmark_order"] == "arrival" else ""),
        f"critical path: {way or 'none, as no job waits for another'}"
        + (f" ({path['length']:g} {path['unit']})" if way else ""),
    ]
    for each in found["running"]:
        said.append(f"{each['state']}: {names[each['id']]}, {_rank(each)}")
    for each in found["queued"]:
        why = f": {each['why']}" if each["why"] else ""
        said.append(f"queued {each['position']}: {names[each['id']]}, {_rank(each)}{why}")
    for each in found["blocked"]:
        on = ", ".join(
            f"{names.get(one['id'], one['id'])}, {one['state']}" for one in each["waiting_on"]
        )
        said.append(f"blocked: {names[each['id']]}, {_rank(each)}: waits for {on}")
    if not names:
        said.append("jobs: none")
    return said


def _rank(each: Json) -> str:
    raised = each["effective_tier"]
    tier = each["tier"] if raised == each["tier"] else f"{each['tier']} raised to {raised}"
    marked = ", on the critical path" if each["on_critical_path"] else ""
    return f"{each['class']}, {tier}, score {each['score']:g}{marked}"
