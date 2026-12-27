"""Which waiting job matters most: tiers, dependencies and the critical path. Pure.

The jobs that have not ended form a graph: an edge leads from a job to each job that waits for it.
From it follow, for every job:

* its *effective tier*: the highest of its own and of all jobs that wait for it, directly or not.
  So a small job that a critical one waits for is not left behind;
* its *length*: what is left of the longest chain that begins with it. Each job counts as 1, or as
  its estimate in seconds as soon as any linked job has one. A linked job without one then counts
  as the mean of the others;
* how many jobs it *unblocks*, directly or not.

The *critical path* is one chain: it begins with the job that has the highest effective tier, then
the greatest length, and goes on to the dependent that is first by the same rule. Ties go to the
job that waits longer, then to the smaller ID. Without dependencies there is none.

The *score* is a sum of points, and the highest goes first. The points for the tier are further
apart than all others together, so without ageing a job never passes one of a higher tier. After
the ageing window the score rises with every second and has no limit, so each job gets its turn.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Final

__all__ = [
    "DEFAULT_TIER",
    "MOST_IDS",
    "MOST_SECONDS",
    "TIERS",
    "Node",
    "Plan",
    "Standing",
    "analyse",
    "circle",
    "identifiers",
]

DEFAULT_TIER: Final = "normal"
TIERS: Final[Mapping[str, int]] = {
    "critical": 30_000,
    "high": 20_000,
    "normal": 10_000,
    "background": 0,
}
"""The points of each tier. ``--priority`` adds its own number, from -1000 to 1000."""
ON_PATH: Final = 4000
UNBLOCKS: Final = 2000
LONGEST: Final = 1000
"""For the longest chain that a job begins; a shorter one gets its part of that."""
MOST_COUNTED: Final = 900
"""One point for each job that it unblocks, up to this."""
MOST_IDS: Final = 32
MOST_SECONDS: Final = 31_536_000
"""The longest estimate, a year. The file of a job of an earlier build may hold more."""
_ID_RE: Final = re.compile(r"[0-9a-f]{12}|[0-9a-f]{32}")

Place = tuple[float, float, str]


def identifiers(texts: Iterable[str], most: int = MOST_IDS) -> tuple[str, ...]:
    """The job IDs in options such as ``a,b``, each once. ``ValueError`` if one is malformed."""
    found: dict[str, None] = {}
    for text in texts:
        for each in text.split(","):
            if _ID_RE.fullmatch(each) is None:
                raise ValueError(f"{each[:64]!r} is no job ID")
            found[each] = None
            if len(found) > most:
                raise ValueError(f"more than {most} job IDs")
    return tuple(found)


@dataclass(frozen=True, slots=True)
class Node:
    """A job that has not ended, as far as the order needs to know it."""

    id: str
    tier: str = DEFAULT_TIER
    priority: int = 0
    estimate_s: float = 0.0
    """0: its caller did not say."""
    joined: float = 0.0
    """Since when it waits for its turn."""
    depends_on: frozenset[str] = frozenset()
    declared: bool = False
    """Whether its caller named a tier or a dependency."""


@dataclass(frozen=True, slots=True)
class Standing:
    tier: str
    """The effective one."""
    length: float
    unblocks: int
    on_path: bool
    points: int
    """The score without ageing."""


@dataclass(frozen=True, slots=True)
class Plan:
    standings: Mapping[str, Standing]
    joined: Mapping[str, float]
    path: tuple[str, ...] = ()
    """The critical path, the job that has to end first at the front."""
    in_seconds: bool = False
    in_play: bool = False
    """Whether any job named a tier or a dependency. If not, this order has nothing to say."""

    def score(self, job_id: str, now: float, ageing_s: float, boost: float) -> float:
        """The points, and ``boost`` more for each second after ``ageing_s``. 0: no ageing."""
        points = self.standings[job_id].points
        late = max(0.0, now - self.joined[job_id]) - ageing_s
        return points + boost * late if ageing_s > 0 and late > 0 else float(points)

    def places(self, now: float, ageing_s: float, boost: float) -> dict[str, Place]:
        """A sort key for each job, the smallest goes first. No two are the same."""
        return {
            each: (-self.score(each, now, ageing_s, boost), self.joined[each], each)
            for each in self.standings
        }


def _dependents_first(nodes: Mapping[str, Node], dependents: Mapping[str, set[str]]) -> list[str]:
    """Every job after all that wait for it. Those of a circle, which only damaged files can hold,
    come last."""
    left = {each: len(found) for each, found in dependents.items()}
    order = sorted(each for each, count in left.items() if count == 0)
    for each in order:
        for needed in sorted(nodes[each].depends_on & left.keys()):
            left[needed] -= 1
            if left[needed] == 0:
                order.append(needed)
    done = set(order)
    return [*order, *sorted(each for each in nodes if each not in done)]


def _estimate(node: Node) -> float:
    return min(node.estimate_s, MOST_SECONDS) if node.estimate_s > 0 else 0.0


def analyse(jobs: Collection[Node]) -> Plan:
    """The same jobs give the same plan, whatever order they come in."""
    nodes = {node.id: node for node in jobs}
    dependents: dict[str, set[str]] = {each: set() for each in nodes}
    for node in nodes.values():
        for needed in node.depends_on & nodes.keys():
            dependents[needed].add(node.id)
    linked = {each for each, found in dependents.items() if found}
    linked |= {each for found in dependents.values() for each in found}
    said = sorted(filter(None, (_estimate(nodes[each]) for each in linked)))
    usual = math.fsum(said) / len(said) if said else 1.0
    lengths: dict[str, float] = {}
    behind: dict[str, set[str]] = {}
    tiers: dict[str, str] = {}
    for each in _dependents_first(nodes, dependents):
        known = [other for other in dependents[each] if other in lengths]
        own = (_estimate(nodes[each]) if said else 0.0) or usual
        lengths[each] = own + max((lengths[other] for other in known), default=0.0)
        behind[each] = set(known).union(*(behind[other] for other in known)) - {each}
        chosen = (nodes[each].tier, *(tiers[other] for other in known))
        tiers[each] = max(chosen, key=TIERS.__getitem__)

    def first(job_id: str) -> tuple[int, float, float, str]:
        return (-TIERS[tiers[job_id]], -lengths[job_id], nodes[job_id].joined, job_id)

    path: list[str] = []
    choice = {each for each in nodes if dependents[each]}
    while choice:
        path.append(min(choice, key=first))
        choice = dependents[path[-1]] - set(path)
    longest = max((lengths[each] for each in nodes if dependents[each]), default=1.0)

    def standing(node: Node) -> Standing:
        points = TIERS[tiers[node.id]] + node.priority
        if node.id in path:
            points += ON_PATH
        if dependents[node.id]:
            points += UNBLOCKS + round(LONGEST * lengths[node.id] / longest)
            points += min(MOST_COUNTED, len(behind[node.id]))
        return Standing(
            tiers[node.id], lengths[node.id], len(behind[node.id]), node.id in path, points
        )

    return Plan(
        standings={each: standing(node) for each, node in nodes.items()},
        joined={each: node.joined for each, node in nodes.items()},
        path=tuple(path),
        in_seconds=bool(said),
        in_play=bool(linked) or any(node.declared for node in nodes.values()),
    )


def circle(
    start: Iterable[str], goal: str, needs: Callable[[str], Iterable[str]]
) -> tuple[str, ...]:
    """The chain of dependencies that leads from ``start`` back to ``goal``, or nothing."""
    came: dict[str, str] = dict.fromkeys(sorted(start), "")
    queue = list(came)
    for each in queue:
        if each == goal:
            found = [each]
            while came[found[-1]]:
                found.append(came[found[-1]])
            return tuple(reversed(found))
        for needed in sorted(needs(each)):
            if needed not in came:
                came[needed] = each
                queue.append(needed)
    return ()
