"""Timing that ``ballast bench`` and the harness in ``scripts/benchmark`` share."""

from __future__ import annotations

import random
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from ballastd.client import BallastClient

__all__ = ["Call", "TimedAnswer", "milliseconds", "timed_requests"]

Call = tuple[str, str, object]
"""Method, path and body."""


@dataclass(frozen=True, slots=True)
class TimedAnswer:
    method: str
    path: str
    status: int
    ms: float


def milliseconds(since: float) -> float:
    return round((time.perf_counter() - since) * 1000, 3)


def timed_requests(
    client: BallastClient, calls: Sequence[Call], times: int, order: random.Random
) -> Iterator[TimedAnswer]:
    """Each call ``times`` times in a shuffled order, one at a time, a new connection each.

    An answer other than 200 ends the run without a result.
    """
    batch = list(calls) * times
    order.shuffle(batch)
    for method, path, body in batch:
        begun = time.perf_counter()
        answer = client.request(method, path, body)
        ms = milliseconds(begun)
        if answer.status != 200:
            raise RuntimeError(f"{method} {path} answered {answer.status}")
        yield TimedAnswer(method, path, answer.status, ms)
