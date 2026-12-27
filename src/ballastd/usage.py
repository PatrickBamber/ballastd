"""Is a workload in use? Decided from real signals only, never guessed. Pure.

The signals are what a model server reports (``[workloads.metrics]``: requests running or
waiting, tokens counted since its start) and the renewals of its lease. The counters only
grow, so a request that began and ended between two readings is still seen.

A workload is :class:`Idle` only after a whole ``idle_after`` without any of them. If its
server does not report requests *and* tokens, or did not lately, it is :class:`Unknown`.
Ollama is always unknown: it reports loaded models, but no requests.
"""

from __future__ import annotations

from collections.abc import Container
from dataclasses import dataclass, replace

from ballastd.metrics import OllamaReading, VllmReading

__all__ = ["Idle", "InUse", "Unknown", "Use", "UseTracker"]


@dataclass(frozen=True, slots=True)
class InUse:
    last_used_ns: int


@dataclass(frozen=True, slots=True)
class Idle:
    since_ns: int


@dataclass(frozen=True, slots=True)
class Unknown:
    reason: str


Use = InUse | Idle | Unknown

_Counters = tuple[float, float, frozenset[tuple[str, str, float]]]

NO_SIGNAL = "its server reports no requests and tokens"
NOT_READ = "its server did not answer"
NOT_LATELY = "its last figures are too old"

USES_KEPT = 100
_APART_NS = 60 * 1_000_000_000


@dataclass(frozen=True, slots=True)
class _Track:
    last_used_ns: int
    read_at_ns: int
    counters: _Counters | None = None
    problem: str | None = None
    uses_ns: tuple[int, ...] = ()
    quiet: bool = False
    """A reading without use came after the last of ``uses_ns``."""


class UseTracker:
    """What was observed of each workload, by id. Forgotten when the daemon stops, so that
    a workload has to be seen idle for the whole time again."""

    def __init__(self) -> None:
        self._tracks: dict[str, _Track] = {}

    def observe(
        self,
        workload_id: str,
        reading: VllmReading | OllamaReading | None,
        *,
        asked_at_ns: int,
        answered_at_ns: int,
    ) -> None:
        """Use counts from when the answer came, evidence of none only from the question.
        After an answer that was missing or incomplete the time starts again: a request or a
        restart of the server could have gone unseen."""
        before = self._tracks.get(workload_id)
        if not isinstance(reading, VllmReading):
            problem = NOT_READ if reading is None else NO_SIGNAL
            self._keep(workload_id, before, problem, asked_at_ns, answered_at_ns)
            return
        running, waiting = reading.running, reading.waiting
        generated, prompted = reading.generated_tokens, reading.prompt_tokens
        if running is None or waiting is None or generated is None or prompted is None:
            self._keep(workload_id, before, NO_SIGNAL, asked_at_ns, answered_at_ns)
            return
        counters = (generated, prompted, reading.counters)
        known = before is not None and before.problem is None and before.counters == counters
        busy = running > 0 or waiting > 0
        used = busy or not known
        counts = busy or _grew(before, generated, prompted)
        uses = () if before is None else before.uses_ns
        if counts:
            apart = before is None or before.quiet
            uses = _with_use(uses, answered_at_ns, apart=apart)
        self._tracks[workload_id] = _Track(
            last_used_ns=answered_at_ns if used or before is None else before.last_used_ns,
            read_at_ns=asked_at_ns if before is None else max(asked_at_ns, before.read_at_ns),
            counters=counters,
            uses_ns=uses,
            quiet=not counts,
        )

    def _keep(
        self, workload_id: str, before: _Track | None, problem: str, asked: int, answered: int
    ) -> None:
        if before is None:
            self._tracks[workload_id] = _Track(answered, asked, problem=problem)
        else:
            self._tracks[workload_id] = replace(before, problem=problem)

    def keep_only(self, workload_ids: Container[str]) -> None:
        self._tracks = {wid: t for wid, t in self._tracks.items() if wid in workload_ids}

    def seen(self, workload_id: str) -> bool:
        """Whether this workload has been observed at least once since it started."""
        return workload_id in self._tracks

    def uses(self, workload_id: str) -> tuple[int, ...]:
        """When each separate use of its server ended, oldest first, :data:`USES_KEPT` at most.
        Requests less than a minute apart are one use, and so is a long one. Neither a restart
        of the server nor the renewal of a lease is one: clients renew by themselves."""
        track = self._tracks.get(workload_id)
        return () if track is None else track.uses_ns

    def use(
        self,
        workload_id: str,
        *,
        lease_used_ns: int,
        idle_after_ns: int,
        read_since_ns: int,
    ) -> Use:
        """Only what was read proves that nothing ran, so the time counts up to the last
        reading, not up to now. A reading older than ``read_since_ns`` proves nothing."""
        track = self._tracks.get(workload_id)
        if track is None:
            return Unknown(NO_SIGNAL)
        if track.problem is not None:
            return Unknown(track.problem)
        if track.read_at_ns < read_since_ns:
            return Unknown(NOT_LATELY)
        last = max(track.last_used_ns, lease_used_ns)
        return Idle(last) if track.read_at_ns - last >= idle_after_ns else InUse(last)


def _grew(before: _Track | None, generated: float, prompted: float) -> bool:
    if before is None or before.counters is None:
        return False
    return generated > before.counters[0] or prompted > before.counters[1]


def _with_use(uses: tuple[int, ...], at_ns: int, *, apart: bool) -> tuple[int, ...]:
    same = bool(uses) and not (apart and at_ns - uses[-1] >= _APART_NS)
    return (*(uses[:-1] if same else uses), at_ns)[-USES_KEPT:]
