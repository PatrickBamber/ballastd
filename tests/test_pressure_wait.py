"""A request with ``wait_s`` waits for memory pressure to pass, and is never admitted under it."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.api.service import BallastService, _read_guard
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import ProbeError
from ballastd.headroom import GuardState
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    Draining,
    InsufficientMemory,
    Orchestrator,
    QueuedBehind,
    ShuttingDown,
    ThrashDetected,
    ThrashGuard,
    engine,
    psi_guard,
)
from ballastd.orchestrator.host_guard import AdmissionGuard, HostGuard
from ballastd.probes.protocol import HostPressure, RefaultCounters
from ballastd.queuepolicy import Rules
from ballastd.store import StateStore
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import parse, workload
from tests.test_headroom_api import Psi
from tests.test_host_guard import Programs, reading
from tests.test_host_guard_daemon import Mac
from tests.test_orchestrator_harness import (
    FAST,
    GIB,
    UMA,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)
from tests.test_reservations import assert_consistent, run

LONG_S = 30.0
"""A wait that no test sits out."""
SPARE_S = 1.5
"""How late a slow machine may be, and less than a second wait would take."""


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    made = make_store(tmp_path)
    yield made
    made.close()


class Verdict:
    reason = "a test says so"


class Gate:
    """A guard that a test opens and closes, and that notes how it is asked."""

    def __init__(self) -> None:
        self.refuses: Callable[[], bool] = lambda: True
        self.asked = 0
        self.together = 0
        self.most_together = 0
        self.hangs = False
        self.let_go = threading.Event()
        self._lock = threading.Lock()

    def require_admission_safe(self) -> object:
        with self._lock:
            self.asked += 1
            self.together += 1
            self.most_together = max(self.most_together, self.together)
        try:
            if self.hangs:
                self.let_go.wait(20)
            if self.refuses():
                raise ThrashDetected(Verdict())
            return None
        finally:
            with self._lock:
                self.together -= 1


class System:
    """What a real guard reads, of Linux or of macOS."""

    def __init__(self, kind: str) -> None:
        self.psi, self.mac = Psi(), Mac()
        self.guard: ThrashGuard | HostGuard = (
            ThrashGuard(self.psi, self.psi) if kind == "psi" else HostGuard(self.mac, Programs())
        )

    def set(self, state: str) -> None:
        self.psi.broken = state == "unreadable"
        self.psi.some = 90.0 if state == "pressed" else 0.0
        readings: dict[str, HostPressure | Exception] = {
            "calm": reading(),
            "pressed": reading(level="critical"),
            "unreadable": ProbeError("cannot run sysctl"),
        }
        self.mac.now = readings[state]


def orchestrator(
    store: StateStore, guard: AdmissionGuard, host: SimHost | None = None, **more: Any
) -> Orchestrator:
    specs = [spec(name, {"host": 40 * GIB}) for name in ("a", "b")]
    specs.append(spec("small", {"host": GIB}))
    orch = make_orchestrator(host or SimHost(UMA), store, specs, clock=time.monotonic_ns, **more)
    orch._guard = guard
    return orch


def ask(orch: Orchestrator, how: str, wait_s: float | None) -> Awaitable[Any]:
    if how == "acquire":
        return orch.acquire("small", "me", wait_s=wait_s)
    return orch.reserve(GIB, "me", ttl_s=60.0, wait_s=wait_s)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.002)


def waits(orch: Orchestrator, count: int) -> Callable[[], bool]:
    return lambda: len(orch._pressure.waiting) == count


def nothing_left(orch: Orchestrator) -> None:
    status = orch.status()
    assert not status.inflight
    assert not status.reserving
    assert orch.queue_state().waiting == ()
    assert orch._pressure.waiting == set()
    assert not orch._pressure.admission.locked()
    assert orch.ledger.locked_pools() == {}
    assert_consistent(orch)


systems = pytest.mark.parametrize("kind", ["psi", "macos"])
both = pytest.mark.parametrize("how", ["reserve", "acquire"])


@systems
@both
@pytest.mark.parametrize("wait_s", [None, 0.0])
@pytest.mark.parametrize("state", ["pressed", "unreadable"])
def test_without_a_wait_pressure_refuses_at_once(
    store: StateStore, kind: str, how: str, wait_s: float | None, state: str
) -> None:
    async def scenario() -> None:
        system = System(kind)
        orch = orchestrator(store, system.guard)
        system.set(state)
        with pytest.raises(ThrashDetected) as refused:
            await ask(orch, how, wait_s)
        assert refused.value.code == "memory_thrashing"
        assert orch.ledger.generation == 0
        assert store.list_workloads() == ()
        nothing_left(orch)

    run(scenario())


@systems
@both
@pytest.mark.parametrize("state", ["pressed", "unreadable"])
def test_it_is_admitted_once_the_pressure_has_passed(
    store: StateStore, kind: str, how: str, state: str
) -> None:
    async def scenario() -> None:
        system = System(kind)
        orch = orchestrator(store, system.guard)
        system.set(state)
        waiting = asyncio.ensure_future(ask(orch, how, LONG_S))
        await until(waits(orch, 1))
        assert len(orch.queue_state().waiting) == 1
        assert not orch.status().inflight | orch.status().reserving
        assert not waiting.done()
        system.set("calm")
        made = await asyncio.wait_for(waiting, 10)
        if how == "reserve":
            assert made.queue_wait_ns > 0
        nothing_left(orch)

    run(scenario())


@systems
@both
@pytest.mark.parametrize("state", ["pressed", "unreadable"])
def test_pressure_that_outlasts_the_wait_refuses(
    store: StateStore, kind: str, how: str, state: str
) -> None:
    async def scenario() -> None:
        system = System(kind)
        orch = orchestrator(store, system.guard)
        system.set(state)
        began = time.monotonic()
        with pytest.raises(ThrashDetected) as refused:
            await ask(orch, how, 0.2)
        assert 0.19 <= time.monotonic() - began < 0.2 + SPARE_S
        assert refused.value.code == "memory_thrashing"
        assert store.list_leases() == ()
        assert store.list_reservations() == ()
        nothing_left(orch)

    run(scenario())


@both
@pytest.mark.parametrize("hangs_from", ["the first look", "a later look"])
def test_a_guard_that_never_answers_refuses_when_the_wait_is_over(
    store: StateStore, how: str, hangs_from: str
) -> None:
    async def scenario() -> None:
        gate = Gate()
        gate.hangs = hangs_from == "the first look"
        orch = orchestrator(store, gate)
        began = time.monotonic()
        waiting = asyncio.ensure_future(ask(orch, how, 0.4))
        try:
            if not gate.hangs:
                await until(waits(orch, 1))
                gate.hangs = True
            with pytest.raises(ThrashDetected, match="could not be read in time"):
                await asyncio.wait_for(waiting, 10)
            assert 0.39 <= time.monotonic() - began < 0.4 + SPARE_S
        finally:
            gate.let_go.set()
        nothing_left(orch)

    run(scenario())


@both
def test_room_and_pressure_share_one_deadline(store: StateStore, how: str) -> None:
    async def scenario() -> None:
        gate = Gate()
        gate.refuses = lambda: False
        orch = orchestrator(store, gate)
        blocker = await orch.reserve(60 * GIB, "blocker", ttl_s=60.0)
        began = time.monotonic()
        waiting = asyncio.ensure_future(ask(orch, how, 2.0))
        await until(lambda: bool(orch._queue.asleep))
        await asyncio.sleep(1.7)
        gate.refuses = lambda: True
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        with pytest.raises(ThrashDetected):
            await waiting
        assert 1.99 <= time.monotonic() - began < 2.0 + SPARE_S
        nothing_left(orch)

    run(scenario())


@both
def test_no_room_after_the_pressure_is_told_as_no_room(store: StateStore, how: str) -> None:
    async def scenario() -> None:
        gate = Gate()
        gate.refuses = lambda: False
        orch = orchestrator(store, gate)
        await orch.reserve(60 * GIB, "blocker", ttl_s=60.0)
        gate.refuses = lambda: True
        waiting = asyncio.ensure_future(ask(orch, how, 0.6))
        await until(waits(orch, 1))
        gate.refuses = lambda: False
        with pytest.raises(InsufficientMemory):
            await waiting
        nothing_left(orch)

    run(scenario())


@pytest.mark.parametrize("policy", ["first_fit", "fifo"])
def test_after_the_pressure_they_go_on_in_order_and_only_as_far_as_they_fit(
    store: StateStore, policy: str
) -> None:
    async def scenario() -> None:
        gate = Gate()
        orch = orchestrator(store, gate)
        orch.set_queue_rules(Rules(policy))
        got: list[str] = []
        held: dict[str, str] = {}

        async def one(name: str) -> None:
            made = await orch.reserve(
                25 * GIB, name, ttl_s=60.0, wait_s=LONG_S, reservation_id=name
            )
            got.append(name)
            held[name] = made.reservation.reservation_id

        names = [f"job-{number}" for number in range(5)]
        tasks = []
        for number, name in enumerate(names):
            tasks.append(asyncio.ensure_future(one(name)))
            await until(waits(orch, number + 1))
        assert got == []
        gate.refuses = lambda: False
        await until(lambda: len(got) == 2)
        await until(lambda: names[2] not in orch._pressure.waiting and len(orch._queue.asleep) == 3)
        assert got == names[:2]
        assert (orch.ledger.pool_headroom("unified").headroom or 0) >= 0
        gate.refuses = lambda: True
        orch.release_reservation(held["job-0"], "job-0")
        await until(lambda: names[2] in orch._pressure.waiting)
        assert got == names[:2]
        gate.refuses = lambda: False
        await until(lambda: len(got) == 3)
        for number in range(1, len(names)):
            await until(lambda count=number: len(got) > count)  # type: ignore[misc]
            orch.release_reservation(held[got[number]], got[number])
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert sorted(got) == names
        if policy == "fifo":
            assert got == names
        nothing_left(orch)

    run(scenario())


def test_each_admission_has_a_verdict_from_after_the_one_before(store: StateStore) -> None:
    """All of them fit, but the first one brings the pressure back."""

    async def scenario() -> None:
        gate = Gate()
        orch = orchestrator(store, gate)
        tasks = []
        for number in range(6):
            tasks.append(
                asyncio.ensure_future(orch.reserve(GIB, f"job-{number}", ttl_s=60.0, wait_s=1.0))
            )
            await until(waits(orch, number + 1))
        gate.refuses = lambda: bool(orch.ledger.reservations())
        found = await asyncio.gather(*tasks, return_exceptions=True)
        assert not isinstance(found[0], BaseException)
        assert all(isinstance(each, ThrashDetected) for each in found[1:])
        assert [r.owner for r in store.list_reservations()] == ["job-0"]
        nothing_left(orch)

    run(scenario())


def test_all_that_wait_ask_the_guard_once_and_measure_nothing(store: StateStore) -> None:
    async def scenario() -> None:
        gate = Gate()
        orch = orchestrator(store, gate, config=replace(FAST, poll_interval_s=0.1))
        tasks = [
            asyncio.ensure_future(orch.reserve(GIB, f"job-{n}", ttl_s=60.0, wait_s=LONG_S))
            for n in range(12)
        ]
        await until(waits(orch, 12))
        asked, swept, began = gate.asked, orch.ledger.generation, time.monotonic()
        await asyncio.sleep(0.5)
        looks = (time.monotonic() - began) / 0.1
        assert 1 <= gate.asked - asked <= looks + 1
        assert orch.ledger.generation == swept
        assert gate.most_together == 1
        gate.refuses = lambda: False
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert [r.owner for r in store.list_reservations()].count("job-0") == 1
        nothing_left(orch)

    run(scenario())


def test_a_request_without_a_wait_does_not_pass_those_that_wait_in_order(
    store: StateStore,
) -> None:
    async def scenario() -> None:
        gate = Gate()
        orch = orchestrator(store, gate, config=replace(FAST, poll_interval_s=5.0))
        orch.set_queue_rules(Rules("fifo"))
        first = asyncio.ensure_future(orch.reserve(GIB, "first", ttl_s=60.0, wait_s=LONG_S))
        await until(waits(orch, 1))
        gate.refuses = lambda: False
        with pytest.raises(QueuedBehind):
            await orch.reserve(GIB, "late", ttl_s=60.0)
        first.cancel()
        with suppress(asyncio.CancelledError):
            await first
        nothing_left(orch)

    run(scenario())


@both
def test_who_is_cancelled_leaves_nothing_and_holds_up_nobody(store: StateStore, how: str) -> None:
    async def scenario() -> None:
        gate = Gate()
        orch = orchestrator(store, gate)
        orch.set_queue_rules(Rules("fifo"))
        gone = asyncio.ensure_future(ask(orch, how, LONG_S))
        await until(waits(orch, 1))
        next_one = asyncio.ensure_future(ask(orch, how, LONG_S))
        await until(waits(orch, 2))
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
        assert waits(orch, 1)()
        gate.refuses = lambda: False
        await asyncio.wait_for(next_one, 10)
        assert len(store.list_reservations()) + len(store.list_leases()) == 1
        nothing_left(orch)

    run(scenario())


@both
def test_a_drain_ends_the_wait(store: StateStore, how: str) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Gate(), config=replace(FAST, poll_interval_s=5.0))
        waiting = asyncio.ensure_future(ask(orch, how, LONG_S))
        await until(waits(orch, 1))
        await asyncio.wait_for(orch.drain_all(), 3)
        with pytest.raises(Draining):
            await waiting
        nothing_left(orch)

    run(scenario())


@both
@pytest.mark.parametrize("wait_s", [None, LONG_S])
def test_pressure_that_an_eviction_leaves_behind_is_waited_out(
    store: StateStore, how: str, wait_s: float | None
) -> None:
    async def scenario() -> None:
        gate, host = Gate(), SimHost(UMA)
        gate.refuses = lambda: False
        orch = orchestrator(store, gate, host)
        victim = (await orch.acquire("a", "old")).workload_id
        passed = False
        gate.refuses = lambda: bool(host.fake.stop_requests) and not passed
        waiting: asyncio.Future[Any] = asyncio.ensure_future(
            orch.acquire("b", "me", wait_s=wait_s)
            if how == "acquire"
            else orch.reserve(40 * GIB, "me", ttl_s=60.0, wait_s=wait_s)
        )
        if wait_s is None:
            with pytest.raises(ThrashDetected):
                await waiting
        else:
            await until(waits(orch, 1))
            status = orch.status()
            assert status.inflight | status.reserving
            passed = True
            assert (await asyncio.wait_for(waiting, 10)).evicted == (victim,)
        nothing_left(orch)

    run(scenario())


@pytest.mark.parametrize("passes", [True, False])
def test_a_workload_that_waits_for_its_start_waits_for_the_pressure_too(
    store: StateStore, passes: bool
) -> None:
    async def scenario() -> None:
        gate, host = Gate(), SimHost(UMA)
        gate.refuses = lambda: False
        opened = host.launch_gate["first"] = threading.Event()
        orch = orchestrator(store, gate, host)
        first = asyncio.ensure_future(orch.acquire("small", "me", workload_id="first"))
        await until(lambda: bool(orch.status().starting["unified"]))
        second = asyncio.ensure_future(
            orch.acquire("small", "me", workload_id="second", wait_s=LONG_S if passes else 0.5)
        )
        await until(lambda: store.get_lease_by_workload("second") is not None)
        gate.refuses = lambda: True
        opened.set()
        await first
        await until(waits(orch, 1))
        if passes:
            gate.refuses = lambda: False
            made = await asyncio.wait_for(second, 10)
            assert orch.ledger.entry(made.workload_id).state is WorkloadState.RUNNING
        else:
            with pytest.raises(ThrashDetected):
                await second
            assert [wid for wid, _, _ in host.fake.launched] == ["first"]
        nothing_left(orch)

    run(scenario())


@pytest.mark.parametrize("then", ["it passes", "it stays", "the sweep takes too long"])
def test_pressure_that_returns_in_the_last_sweep_before_a_start_prevents_it(
    store: StateStore, then: str
) -> None:
    async def scenario() -> None:
        gate, host = Gate(), SimHost(UMA)
        gate.refuses = lambda: False
        opened = host.launch_gate["first"] = threading.Event()
        orch = orchestrator(store, gate, host)
        first = asyncio.ensure_future(orch.acquire("small", "me", workload_id="first"))
        await until(lambda: bool(orch.status().starting["unified"]))
        wait_s = LONG_S if then == "it passes" else 1.0
        second = asyncio.ensure_future(
            orch.acquire("small", "me", workload_id="second", wait_s=wait_s)
        )
        await until(lambda: store.get_lease_by_workload("second") is not None)
        gate.refuses = lambda: True
        opened.set()
        await first
        await until(waits(orch, 1))
        real, returned = orch.sweep, False

        async def sweep(**more: Any) -> Any:
            nonlocal returned
            if asyncio.current_task() is second and not returned:
                returned = True
                if then == "the sweep takes too long":
                    await asyncio.sleep(5)
                else:
                    gate.refuses = lambda: True
            return await real(**more)

        orch.sweep = sweep  # type: ignore[method-assign]
        gate.refuses = lambda: False
        await until(lambda: returned and (second.done() or waits(orch, 1)()))
        assert [wid for wid, _, _ in host.fake.launched] == ["first"]
        if then == "it passes":
            gate.refuses = lambda: False
            made = await asyncio.wait_for(second, 10)
            assert orch.ledger.entry(made.workload_id).state is WorkloadState.RUNNING
        else:
            with pytest.raises(ThrashDetected):
                await asyncio.wait_for(second, 3)
            assert [wid for wid, _, _ in host.fake.launched] == ["first"]
        nothing_left(orch)

    run(scenario())


@both
def test_a_guard_that_hangs_is_asked_once_however_many_give_up(
    store: StateStore, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "LAST_LOOK_S", 0.1)
    monkeypatch.setattr(engine, "GUARD_LIMIT_S", 0.1)

    async def scenario() -> None:
        gate = Gate()
        gate.hangs = True
        gate.refuses = lambda: False
        orch = orchestrator(store, gate)
        try:
            for wait_s in (0.05, 0.05, None, 0.2):
                with pytest.raises(ThrashDetected, match="could not be read in time"):
                    await asyncio.wait_for(ask(orch, how, wait_s), 5)
                assert (gate.together, gate.asked) == (1, 1)
                assert not orch._pressure.admission.locked()
            found = await asyncio.gather(
                *(ask(orch, how, wait_s) for wait_s in (0.05, 0.3, None, None)),
                return_exceptions=True,
            )
            assert all(isinstance(each, ThrashDetected) for each in found)
            assert (gate.together, gate.asked) == (1, 1)
            nothing_left(orch)
            monkeypatch.setattr(engine, "LAST_LOOK_S", 5.0)
            waiting = asyncio.ensure_future(ask(orch, how, 5.0))
            await until(orch._pressure.admission.locked)
            assert (gate.together, gate.asked) == (1, 1)
            gate.hangs = False
        finally:
            gate.let_go.set()
        await asyncio.wait_for(waiting, 5)
        assert gate.asked >= 2, "a verdict from before the request is no verdict for it"
        assert gate.most_together == 1
        nothing_left(orch)

    run(scenario())


@both
@pytest.mark.parametrize(
    ("end", "wait_s"), [("shutdown", None), ("shutdown", LONG_S), ("drain", LONG_S)]
)
def test_a_guard_that_hangs_holds_up_no_end(
    store: StateStore, how: str, end: str, wait_s: float | None
) -> None:
    async def scenario() -> None:
        gate = Gate()
        gate.hangs = True
        orch = orchestrator(store, gate)
        waiting = asyncio.ensure_future(ask(orch, how, wait_s))
        try:
            await until(lambda: gate.together == 1)
            if end == "shutdown":
                orch.begin_shutdown()
                await asyncio.wait_for(orch.drain(), 1)
            else:
                assert (await asyncio.wait_for(orch.drain_all(), 1)).errors == ()
            with pytest.raises(ShuttingDown if end == "shutdown" else Draining):
                await asyncio.wait_for(waiting, 1)
            assert gate.together == 1
        finally:
            gate.let_go.set()
        nothing_left(orch)

    run(scenario())


@both
@pytest.mark.parametrize("late", ["the pressure passes", "the guard answers", "the sweep ends"])
def test_what_was_refused_until_its_deadline_gets_nothing_after_it(
    store: StateStore, how: str, late: str
) -> None:
    async def scenario() -> None:
        gate = Gate()
        pause = 5.0 if late == "the pressure passes" else 0.01
        orch = orchestrator(store, gate, config=replace(FAST, poll_interval_s=pause))
        real, began = orch.sweep, time.monotonic()

        def refuses() -> bool:
            if late == "the pressure passes":
                return time.monotonic() - began < 0.3
            if late == "the guard answers" and gate.asked > 1:
                time.sleep(0.6)
            return gate.asked == 1

        async def sweep(**more: Any) -> Any:
            if late == "the sweep ends" and gate.asked:
                await asyncio.sleep(0.6)
            return await real(**more)

        gate.refuses = refuses
        orch.sweep = sweep  # type: ignore[method-assign]
        with pytest.raises(ThrashDetected):
            await ask(orch, how, 0.3)
        assert 0.28 <= time.monotonic() - began < 0.3 + engine.LAST_LOOK_S
        await until(lambda: gate.together == 0)
        assert store.list_leases() == ()
        assert store.list_reservations() == ()
        nothing_left(orch)

    run(scenario())


@both
@pytest.mark.parametrize("late", ["the guard answers", "the sweep ends"])
def test_a_first_look_that_ends_after_the_deadline_admits_nobody(
    store: StateStore, how: str, late: str
) -> None:
    async def scenario() -> None:
        gate = Gate()
        orch = orchestrator(store, gate)
        real, began = orch.sweep, time.monotonic()

        def refuses() -> bool:
            if late == "the guard answers":
                time.sleep(0.35)
            return time.monotonic() - began < 0.25

        async def sweep(**more: Any) -> Any:
            if late == "the sweep ends":
                await asyncio.sleep(0.35)
            return await real(**more)

        gate.refuses = refuses
        orch.sweep = sweep  # type: ignore[method-assign]
        with pytest.raises(ThrashDetected) as refused:
            await ask(orch, how, 0.1)
        assert refused.value.code == "memory_thrashing"
        assert time.monotonic() - began >= 0.09
        await until(lambda: gate.together == 0)
        assert store.list_leases() == ()
        assert store.list_reservations() == ()
        nothing_left(orch)

    run(scenario())


@both
def test_requests_that_give_up_on_a_hung_sweep_leave_one_read_behind(
    store: StateStore, how: str
) -> None:
    async def scenario() -> None:
        workers = ThreadPoolExecutor(2)
        asyncio.get_running_loop().set_default_executor(workers)
        gate = Gate()
        gate.refuses = lambda: False
        orch = orchestrator(store, gate)
        real, let_go = orch._sweeper.read, threading.Event()
        begun: list[None] = []

        def read(workloads: Any, holds: Any = None) -> Any:
            begun.append(None)
            let_go.wait(20)
            return real(workloads, holds)

        orch._sweeper.read = read  # type: ignore[method-assign]
        try:
            for _ in range(3):
                with pytest.raises(ThrashDetected):
                    await asyncio.wait_for(ask(orch, how, 0.05), 5)
            assert len(begun) == 1
            assert await asyncio.wait_for(asyncio.to_thread(lambda: 1), 2) == 1
            assert orch.ledger.generation == 0
        finally:
            let_go.set()
        await asyncio.wait_for(orch.sweep(), 5)
        assert (len(begun), orch.ledger.generation) == (2, 1)
        assert await ask(orch, how, LONG_S)
        nothing_left(orch)

    run(scenario())


@both
def test_a_slow_first_look_that_ends_in_time_admits(store: StateStore, how: str) -> None:
    async def scenario() -> None:
        gate = Gate()

        def refuses() -> bool:
            time.sleep(0.2)
            return False

        gate.refuses = refuses
        orch = orchestrator(store, gate)
        assert await ask(orch, how, LONG_S)
        nothing_left(orch)

    run(scenario())


@both
def test_an_eviction_that_ends_after_the_deadline_admits_nobody(
    store: StateStore, how: str
) -> None:
    async def scenario() -> None:
        gate = Gate()
        gate.refuses = lambda: False
        orch = orchestrator(store, gate)
        await orch.acquire("a", "old")
        real = orch.stop_workload

        def stop(wid: str, final: WorkloadState) -> asyncio.Task[bool]:
            async def later() -> bool:
                await asyncio.sleep(1.2)
                return await real(wid, final)

            return asyncio.create_task(later())

        orch.stop_workload = stop  # type: ignore[method-assign]
        asked: Awaitable[Any] = (
            orch.acquire("b", "me", wait_s=1.0)
            if how == "acquire"
            else orch.reserve(40 * GIB, "me", ttl_s=60.0, wait_s=1.0)
        )
        with pytest.raises(ThrashDetected):
            await asked
        assert store.list_leases() == ()
        assert store.list_reservations() == ()
        nothing_left(orch)

    run(scenario())


@pytest.mark.parametrize("calm", [True, False])
def test_who_got_its_memory_in_time_may_start_after_its_wait(store: StateStore, calm: bool) -> None:
    async def scenario() -> None:
        gate, host = Gate(), SimHost(UMA)
        gate.refuses = lambda: False
        opened = host.launch_gate["first"] = threading.Event()
        orch = orchestrator(store, gate, host)
        first = asyncio.ensure_future(orch.acquire("small", "me", workload_id="first"))
        await until(lambda: bool(orch.status().starting["unified"]))
        began = time.monotonic()
        second = asyncio.ensure_future(
            orch.acquire("small", "me", workload_id="second", wait_s=1.0)
        )
        await until(lambda: store.get_lease_by_workload("second") is not None)
        assert time.monotonic() - began < 1.0
        await asyncio.sleep(1.1)
        gate.refuses = lambda: not calm
        opened.set()
        await first
        if calm:
            made = await asyncio.wait_for(second, 10)
            assert orch.ledger.entry(made.workload_id).state is WorkloadState.RUNNING
        else:
            with pytest.raises(ThrashDetected):
                await asyncio.wait_for(second, 10)
            assert [wid for wid, _, _ in host.fake.launched] == ["first"]
        nothing_left(orch)

    run(scenario())


class HungPsi(Psi):
    """Its refault counters answer only once a test lets go."""

    def __init__(self) -> None:
        super().__init__()
        self.let_go = threading.Event()
        self.reading = threading.Event()
        self.reads = 0
        self.count = 0

    def read_refaults(self) -> RefaultCounters:
        self.reading.set()
        self.let_go.wait(20)
        self.reads += 1
        return RefaultCounters(
            workingset_refault_file=self.count, workingset_refault_anon=0, pgmajfault=0
        )


class HungMac(Mac):
    def __init__(self) -> None:
        super().__init__()
        self.let_go = threading.Event()
        self.reading = threading.Event()

    def read_host_pressure(self, *, details: bool = True) -> HostPressure:
        self.reading.set()
        self.let_go.wait(20)
        return super().read_host_pressure(details=details)


def peek_threads() -> int:
    return sum(t.name == "ballastd-guard-peek" for t in threading.enumerate())


@systems
def test_status_reads_behind_a_hung_guard_hold_up_no_sweep(
    store: StateStore, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "GUARD_LIMIT_S", 0.1)
    monkeypatch.setattr(psi_guard, "PEEK_LIMIT_S", 1.0)

    async def scenario() -> None:
        workers = ThreadPoolExecutor(2)
        asyncio.get_running_loop().set_default_executor(workers)
        hung = HungPsi() if kind == "psi" else HungMac()
        guard: ThrashGuard | HostGuard = (
            ThrashGuard(hung, hung) if isinstance(hung, HungPsi) else HostGuard(hung, Programs())
        )
        orch = orchestrator(store, guard)
        components = cast(Components, SimpleNamespace(guard=guard))
        service = cast(
            BallastService,
            SimpleNamespace(
                runtime=SimpleNamespace(components=components), _host_psi=BallastService._host_psi
            ),
        )
        try:
            with pytest.raises(ThrashDetected, match="could not be read in time"):
                await ask(orch, "reserve", None)
            assert hung.reading.is_set()
            views = [asyncio.ensure_future(BallastService._psi(service)) for _ in range(8)]
            advice = asyncio.ensure_future(_read_guard(components))
            gone = asyncio.ensure_future(BallastService._psi(service))
            await until(lambda: peek_threads() == 1)
            gone.cancel()
            await asyncio.wait_for(orch.sweep(), 0.9)
            assert not hung.let_go.is_set()
            assert not any(view.done() for view in views)
            for view in await asyncio.wait_for(asyncio.gather(*views), 5):
                assert view.enabled
                assert view.thrashing is True
                assert "could not be read in time" in view.errors[0]
            assert (await advice).state is GuardState.UNREADABLE
            began = time.monotonic()
            assert (await BallastService._psi(service)).thrashing is True
            assert time.monotonic() - began < 0.5, "an overdue look is not waited for again"
            assert peek_threads() == 1
            await asyncio.wait_for(orch.sweep(), 5)
        finally:
            hung.let_go.set()
        await until(lambda: peek_threads() == 0)
        assert (await BallastService._psi(service)).thrashing is False
        nothing_left(orch)

    run(scenario())


@pytest.mark.parametrize("peeks", [False, True])
def test_a_peek_moves_no_baseline_also_if_it_answers_late(
    peeks: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psi_guard, "PEEK_LIMIT_S", 0.05)

    async def scenario() -> None:
        probe, now = HungPsi(), 0
        guard = ThrashGuard(probe, probe, clock=lambda: now)
        probe.let_go.set()
        guard.require_admission_safe()
        now, probe.count = 10 * 10**9, 400_000
        if peeks:
            probe.let_go.clear()
            assert (await guard.peek()).thrashing
            probe.let_go.set()
            await until(lambda: peek_threads() == 0)
            assert probe.reads == 2
            monkeypatch.setattr(psi_guard, "PEEK_LIMIT_S", 5.0)
            seen = (await guard.peek()).rates
            assert seen is not None
            assert seen.file_per_s == pytest.approx(40_000)
        now, probe.count = 11 * 10**9, 440_000
        rates = guard.check().rates
        assert rates is not None
        assert rates.interval_s == 11.0
        assert rates.file_per_s == pytest.approx(40_000)

    run(scenario())


def daemon(
    tmp_path: Path, system: System, scenario: Callable[[AsgiClient], Awaitable[None]]
) -> None:
    config = parse(tmp_path, workload("one", 4))

    def factory(config: DaemonConfig, _: DriverKind) -> Components:
        return replace(build_components(config, "fake"), guard=system.guard)

    async def go() -> None:
        app = create_app(ServerSettings(config=config, driver="fake"), components_factory=factory)
        async with running(app) as client:
            await scenario(client)

    asyncio.run(go())


BODIES: dict[str, dict[str, Any]] = {
    "/reservations": {"size": "1GiB", "owner": "someone"},
    "/leases": {"workload": "one", "owner": "someone"},
}
TOOLS = {"/reservations": "reserve_memory", "/leases": "acquire_lease"}


async def over(c: AsgiClient, surface: str, path: str, **more: Any) -> tuple[bool, str | None]:
    """Whether it was admitted, and else the code of the error, the same over HTTP and MCP."""
    body = {**BODIES[path], **more}
    if surface == "http":
        answer = await c.request("POST", path, body)
        assert answer.status in (201, 503)
        admitted, data = answer.status == 201, answer.data
    else:
        call = {"name": TOOLS[path], "arguments": body}
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        result = (await c.request("POST", "/mcp", message)).data["result"]
        admitted, data = not result.get("isError"), result["structuredContent"]
    return admitted, None if admitted else data["error"]["code"]


@systems
@pytest.mark.parametrize("surface", ["http", "mcp"])
@pytest.mark.parametrize("path", BODIES)
def test_http_and_mcp_wait_alike(tmp_path: Path, kind: str, surface: str, path: str) -> None:
    system = System(kind)
    refused = (False, "memory_thrashing")

    async def scenario(c: AsgiClient) -> None:
        for state in ("pressed", "unreadable"):
            system.set(state)
            assert await over(c, surface, path) == refused
            assert await over(c, surface, path, wait_s=0.0) == refused
            began = time.monotonic()
            assert await over(c, surface, path, wait_s=0.3) == refused
            assert 0.29 <= time.monotonic() - began < 0.3 + SPARE_S
        waiting = asyncio.ensure_future(over(c, surface, path, wait_s=LONG_S))
        async with asyncio.timeout(10):
            while not (await c.request("GET", "/status")).data.get("queue", {}).get("waiting"):
                await asyncio.sleep(0.01)
        assert not waiting.done()
        system.set("calm")
        assert await asyncio.wait_for(waiting, 10) == (True, None)

    daemon(tmp_path, system, scenario)


@pytest.mark.parametrize("path", BODIES)
def test_a_client_that_hangs_up_under_pressure_gets_nothing(tmp_path: Path, path: str) -> None:
    system = System("psi")

    async def scenario(c: AsgiClient) -> None:
        system.set("pressed")
        body = {**BODIES[path], "wait_s": LONG_S}
        waiting = asyncio.ensure_future(c.request("POST", path, body))
        await asyncio.sleep(0.1)
        assert not waiting.done()
        c.gone.set()
        await asyncio.wait({waiting}, timeout=10)
        assert waiting.done()
        c.gone.clear()
        system.set("calm")
        assert (await c.request("GET", path)).data == []

    daemon(tmp_path, system, scenario)
