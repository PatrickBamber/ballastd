"""PSI and file/anon refault thrash guard.

Admitting another memory-heavy workload while the host is already thrashing
only deepens the stall, even if the ledger's byte accounting says it fits. The
guard therefore consults two independent signals before any admission:

* **Pressure stall information** (``/proc/pressure/memory``): the ``some`` and
  ``full`` ``avg10``/``avg60``/``avg300`` percentages.
* **Working-set refault rates** (``/proc/vmstat``
  ``workingset_refault_file``/``workingset_refault_anon``): pages per second
  between two samples. A refault storm means recently evicted pages are being
  faulted straight back in, the classic page-cache thrash signature.

:func:`evaluate` is pure. :class:`ThrashGuard` wraps the probes, keeps the
refault baseline and is safe to call from worker threads. The guard gates
*admission only*: status reads, releases, reaping and eviction stops never
consult it, because they relieve pressure rather than add to it.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, fields
from typing import Generic, TypeVar

from ballastd.errors import BallastError
from ballastd.orchestrator.errors import ThrashDetected
from ballastd.probes.protocol import (
    MemoryPressure,
    PressureProbe,
    RefaultCounters,
    RefaultProbe,
)

__all__ = [
    "Peeks",
    "RefaultRates",
    "RefaultSample",
    "ThrashGuard",
    "ThrashSignal",
    "ThrashThresholds",
    "ThrashVerdict",
    "evaluate",
    "refault_rates",
]

_NS = 1_000_000_000
_V = TypeVar("_V")

PEEK_LIMIT_S = 5.0
"""How long a status read stays for a guard that does not answer."""


class Peeks(Generic[_V]):
    """Looks at a guard for people, never more than one at a time. For one event loop.

    A look cannot be interrupted, and it may wait for a lock that a hung admission holds. So it
    runs on a daemon thread of its own, never on the default executor, which the sweeps need.
    Whoever asks meanwhile shares it. After ``PEEK_LIMIT_S`` it has failed for all of them and,
    until it returns, for everybody who asks later: its answer would be an old one.
    """

    def __init__(self, look: Callable[[], _V], unread: Callable[[], _V]) -> None:
        self._look = look
        self._unread = unread
        """The verdict on a look that did not answer in time."""
        self._running: Future[_V] | None = None
        self._until = 0.0

    async def ask(self) -> _V:
        call = self._running
        if call is None or call.done():
            call = self._begin()
        left = self._until - time.monotonic()
        if left <= 0:
            return self._unread()
        answer = asyncio.wrap_future(call)
        try:
            await asyncio.wait({answer}, timeout=left)
            return answer.result() if answer.done() else self._unread()
        finally:
            answer.cancel()

    def _begin(self) -> Future[_V]:
        call: Future[_V] = Future()
        call.set_running_or_notify_cancel()

        def work() -> None:
            try:
                found = self._look()
            except BaseException as exc:  # noqa: BLE001
                call.set_exception(exc)
            else:
                call.set_result(found)

        threading.Thread(target=work, name="ballastd-guard-peek", daemon=True).start()
        self._running, self._until = call, time.monotonic() + PEEK_LIMIT_S
        return call


@dataclass(frozen=True, slots=True)
class ThrashThresholds:
    """Trip points; ``None`` disables a signal. A signal trips at ``value >= threshold``."""

    some_avg10: float | None = 50.0
    some_avg60: float | None = 30.0
    some_avg300: float | None = None
    full_avg10: float | None = 20.0
    full_avg60: float | None = 10.0
    full_avg300: float | None = None
    refault_file_per_s: float | None = 50_000.0
    """Pages per second (~200 MiB/s of 4 KiB pages)."""
    refault_anon_per_s: float | None = 25_000.0

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError(f"{f.name} must be a number or None")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{f.name} must be finite and non-negative")
            if f.name.startswith(("some_", "full_")) and value > 100:
                raise ValueError(f"{f.name} is a percentage (0-100)")


@dataclass(frozen=True, slots=True)
class RefaultSample:
    at_ns: int
    counters: RefaultCounters


@dataclass(frozen=True, slots=True)
class RefaultRates:
    file_per_s: float
    anon_per_s: float
    interval_s: float


@dataclass(frozen=True, slots=True)
class ThrashSignal:
    metric: str
    value: float
    threshold: float


@dataclass(frozen=True, slots=True)
class ThrashVerdict:
    signals: tuple[ThrashSignal, ...]
    pressure: MemoryPressure | None
    rates: RefaultRates | None
    errors: tuple[str, ...] = ()
    """Probe failures; with a fail-closed guard each one blocks admission."""
    fail_closed: bool = True

    @property
    def thrashing(self) -> bool:
        return bool(self.signals) or (self.fail_closed and bool(self.errors))

    @property
    def reason(self) -> str:
        parts = [f"{s.metric}={s.value:g} >= {s.threshold:g}" for s in self.signals]
        if self.fail_closed:
            parts.extend(f"probe unavailable: {e}" for e in self.errors)
        return "; ".join(parts) if parts else "no thrashing detected"


def refault_rates(previous: RefaultSample, current: RefaultSample) -> RefaultRates | None:
    """Per-second refault rates, or ``None`` if not computable (no time passed, counter reset)."""
    interval_ns = current.at_ns - previous.at_ns
    if interval_ns <= 0:
        return None
    d_file = current.counters.workingset_refault_file - previous.counters.workingset_refault_file
    d_anon = current.counters.workingset_refault_anon - previous.counters.workingset_refault_anon
    if d_file < 0 or d_anon < 0:
        return None
    seconds = interval_ns / _NS
    return RefaultRates(d_file / seconds, d_anon / seconds, seconds)


def evaluate(
    pressure: MemoryPressure | None,
    rates: RefaultRates | None,
    thresholds: ThrashThresholds,
    *,
    errors: tuple[str, ...] = (),
    fail_closed: bool = True,
) -> ThrashVerdict:
    """Pure verdict from one PSI reading and refault rates."""
    signals: list[ThrashSignal] = []

    def trip(metric: str, value: float, threshold: float | None) -> None:
        if threshold is not None and value >= threshold:
            signals.append(ThrashSignal(metric, value, threshold))

    if pressure is not None:
        for line_name in ("some", "full"):
            line = getattr(pressure, line_name)
            for window in ("avg10", "avg60", "avg300"):
                trip(
                    f"psi.{line_name}.{window}",
                    getattr(line, window),
                    getattr(thresholds, f"{line_name}_{window}"),
                )
    if rates is not None:
        trip("refault.file_per_s", rates.file_per_s, thresholds.refault_file_per_s)
        trip("refault.anon_per_s", rates.anon_per_s, thresholds.refault_anon_per_s)
    return ThrashVerdict(tuple(signals), pressure, rates, errors, fail_closed)


class ThrashGuard:
    """Stateful guard over injectable probes (thread-safe).

    The refault baseline advances only after ``min_rate_interval_s`` has
    elapsed, so rapid back-to-back checks reuse the last rate instead of
    dividing tiny deltas by tiny intervals. The very first check has no rate.
    ``fail_closed`` (default) treats an unreadable probe as thrashing.
    """

    def __init__(
        self,
        pressure: PressureProbe,
        refaults: RefaultProbe,
        thresholds: ThrashThresholds | None = None,
        *,
        clock: Callable[[], int] = time.monotonic_ns,
        min_rate_interval_s: float = 1.0,
        fail_closed: bool = True,
    ) -> None:
        if not math.isfinite(min_rate_interval_s) or min_rate_interval_s < 0:
            raise ValueError("min_rate_interval_s must be finite and non-negative")
        self._pressure = pressure
        self._refaults = refaults
        self.thresholds = thresholds or ThrashThresholds()
        self._clock = clock
        self._min_interval_ns = round(min_rate_interval_s * _NS)
        self._fail_closed = fail_closed
        self._baseline: RefaultSample | None = None
        self._rates: RefaultRates | None = None
        self._lock = threading.Lock()
        self._peeks = Peeks(lambda: self.check(peek=True), self._unread)

    async def peek(self) -> ThrashVerdict:
        """:meth:`check` with ``peek``, for status reads: a guard that hangs holds up nobody,
        and is told as one that cannot be read."""
        return await self._peeks.ask()

    @staticmethod
    def _unread() -> ThrashVerdict:
        return ThrashVerdict((), None, None, ("pressure: could not be read in time",))

    def check(self, *, peek: bool = False) -> ThrashVerdict:
        """``peek``: what an admission would be told now, without a trace: the baseline stays, so
        whoever only asks does not change the rate that the next admission sees."""
        errors: list[str] = []
        pressure: MemoryPressure | None = None
        try:
            pressure = self._pressure.read_memory_pressure()
        except (BallastError, OSError, ValueError) as exc:
            errors.append(f"pressure: {exc}")
        with self._lock:
            baseline, rates = self._baseline, self._rates
            try:
                sample = RefaultSample(self._clock(), self._refaults.read_refaults())
            except (BallastError, OSError, ValueError) as exc:
                errors.append(f"refaults: {exc}")
            else:
                baseline, rates = self._after(sample)
            if not peek:
                self._baseline, self._rates = baseline, rates
        return evaluate(
            pressure, rates, self.thresholds, errors=tuple(errors), fail_closed=self._fail_closed
        )

    def _after(self, sample: RefaultSample) -> tuple[RefaultSample, RefaultRates | None]:
        """The baseline and the rates once ``sample`` counts. A counter reset (or clock anomaly)
        invalidates the old ones."""
        base = self._baseline
        if base is None:
            return sample, self._rates
        if sample.at_ns - base.at_ns < self._min_interval_ns:
            return base, self._rates
        return sample, refault_rates(base, sample)

    def require_admission_safe(self) -> ThrashVerdict:
        """Raise :class:`ThrashDetected` if admitting more memory pressure is unsafe."""
        verdict = self.check()
        if verdict.thrashing:
            raise ThrashDetected(verdict)
        return verdict
