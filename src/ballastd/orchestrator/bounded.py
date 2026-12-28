"""A time limit for reads of the host that may never return.

A call into a GPU driver or a file of the kernel cannot be interrupted. Whoever waits for one
without a limit waits as long as the driver hangs, and so does everybody who waits for them.
"""

from __future__ import annotations

import asyncio
import contextvars
import math
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from typing import Final, Generic, TypeVar, cast

from ballastd.advancedsettings import AdvancedSettings
from ballastd.errors import ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.orchestrator.attribution import AttributedHold
from ballastd.orchestrator.quickwatch import LoadSensor
from ballastd.orchestrator.sweep import SweepReading, SweepSource

__all__ = ["Bounded", "BoundedSensor", "BoundedSweeps", "DaemonCalls"]

_T = TypeVar("_T")
_NO_HOLDS: Final[Mapping[str, AttributedHold]] = {}


class _Call(Generic[_T]):
    """One call, and what became of it."""

    def __init__(self, work: Callable[[], _T]) -> None:
        self._work = work
        self.ended = threading.Event()
        self.answered = threading.Event()
        self._result: list[_T] = []
        self._error: BaseException | None = None

    def run(self) -> None:
        try:
            self._result.append(self._work())
        except BaseException as exc:  # noqa: BLE001 - raised again where it is waited for
            self._error = exc
        finally:
            self.ended.set()
            self.answered.set()

    def result(self) -> _T:
        if self._error is not None:
            raise self._error
        return self._result[0]


class Bounded:
    """Makes one call at a time, and gives each no more than ``timeout_s``.

    A call that takes longer is given up: :class:`~ballastd.errors.ProbeError`, and what it
    returns later is thrown away. Until it does return no other one begins, and each attempt
    fails at once, so there is never more than one thread that hangs. That is a daemon thread:
    neither the event loop nor the interpreter waits for it at the end. The time of a call
    begins with its turn, so a caller that had to wait for another one gets all of it.

    :meth:`close` ends every wait at once, now and later: whoever waits is a thread that the end
    of the process would wait for.
    """

    def __init__(self, what: str, timeout_s: float) -> None:
        self._what = what
        self._turn = threading.Lock()
        self._given_up: threading.Event | None = None
        self._answered: threading.Event | None = None
        self._closed = False
        self.timeout_s = timeout_s

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    @timeout_s.setter
    def timeout_s(self, seconds: float) -> None:
        if not (math.isfinite(seconds) and seconds > 0):
            raise ValueError("a time limit must be positive and finite")
        self._timeout_s = seconds

    def close(self) -> None:
        self._closed = True
        if self._answered is not None:
            self._answered.set()

    def call(self, work: Callable[[], _T]) -> _T:
        limit = self._timeout_s
        if not self._turn.acquire(timeout=limit):
            raise ProbeError(f"{self._what} did not get its turn within {limit:g} s")
        try:
            if self._given_up is not None and not self._given_up.is_set():
                raise ProbeError(f"{self._what} still hangs, so it is not tried again yet")
            self._given_up = None
            call = _Call(work)
            self._answered = call.answered
            if self._closed:
                raise ProbeError(f"{self._what} is over: the daemon ends")
            threading.Thread(target=call.run, name="ballastd-probe", daemon=True).start()
            call.answered.wait(limit)
            if not call.ended.is_set():
                self._given_up = call.ended
                if self._closed:
                    raise ProbeError(f"{self._what} was given up: the daemon ends")
                raise ProbeError(f"{self._what} did not return within {limit:g} s")
            return call.result()
        finally:
            self._turn.release()


class DaemonCalls:
    """Awaits blocking calls, one at a time, each on a daemon thread. For one event loop.

    A call has no time limit, but whoever awaits it can be cancelled at once, and neither the
    loop nor the interpreter waits for its thread at the end, unlike one of the default executor.
    A call that was left behind still counts: until it returns, no other one begins.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._running: Future[object] | None = None

    async def run(self, work: Callable[[], _T]) -> _T:
        while (before := self._running) is not None and not before.done():
            ended = asyncio.wrap_future(before)
            try:
                await asyncio.wait({ended})
            finally:
                if not ended.cancel():
                    ended.exception()  # its own caller was told, or is gone
        call: Future[_T] = Future()
        call.set_running_or_notify_cancel()

        def make() -> None:
            try:
                found = work()
            except BaseException as exc:  # noqa: BLE001 - raised again where it is awaited
                call.set_exception(exc)
            else:
                call.set_result(found)

        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(make,), name=self._name, daemon=True).start()
        self._running = cast("Future[object]", call)
        return await asyncio.wrap_future(call)


class BoundedSweeps:
    """A sweep source whose readings have a time limit (``probe_timeout_s``)."""

    def __init__(self, source: SweepSource, timeout_s: float) -> None:
        self._source = source
        self._calls = Bounded("reading the memory of this host", timeout_s)

    def configure(self, settings: AdvancedSettings) -> None:
        self._calls.timeout_s = settings.probe_timeout_s

    def close(self) -> None:
        self._calls.close()

    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] = _NO_HOLDS,
    ) -> SweepReading:
        return self._calls.call(lambda: self._source.read(workloads, holds))


class BoundedSensor:
    """A load sensor that does not know (``None``) when its reading takes too long."""

    def __init__(self, sensor: LoadSensor, timeout_s: float) -> None:
        self._sensor = sensor
        self._calls = Bounded("asking the GPUs whether they work", timeout_s)

    def configure(self, settings: AdvancedSettings) -> None:
        self._calls.timeout_s = settings.probe_timeout_s

    def close(self) -> None:
        self._calls.close()

    @property
    def direct(self) -> bool:
        return self._sensor.direct

    def busy(self) -> bool | None:
        try:
            return self._calls.call(self._sensor.busy)
        except ProbeError:
            return None
