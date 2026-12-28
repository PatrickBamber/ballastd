"""A drain that cannot wait for an admission under way fails, and that admission never succeeds."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig, DriverKind
from ballastd.drivers.demo import SyntheticHost
from ballastd.drivers.fake import FakeDriver
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import Orchestrator, ProbeSweepSource
from ballastd.orchestrator.errors import Draining, StartFailed
from ballastd.store import StateStore
from ballastd.workload import LaunchSpec
from tests.asgi import AsgiClient, running
from tests.test_api import make_config
from tests.test_orchestrator_harness import (
    FAST,
    GIB,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

BRIEF = dataclasses.replace(FAST, admission_timeout_s=0.1)
SPECS = [spec("held", {"host": 8 * GIB}), spec("old", {"host": 8 * GIB})]


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    with make_store(tmp_path) as made:
        yield made


async def until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.002)


@pytest.mark.parametrize("ending", ["clean", "unkillable"])
def test_a_launch_that_outlasts_a_drain_never_runs(store: StateStore, ending: str) -> None:
    host = SimHost(UMA)
    host.behaviour["held"] = ending
    gate = host.launch_gate["held"] = threading.Event()
    orch = make_orchestrator(host, store, SPECS, config=BRIEF)
    states: list[WorkloadState] = []

    async def scenario() -> None:
        old = await orch.acquire("old", "me", workload_id="old")
        kept = await orch.reserve(GIB, "me", ttl_s=60.0)
        held = asyncio.ensure_future(orch.acquire("held", "me", workload_id="held"))
        await until(lambda: "held" in orch.status().inflight)
        await until(lambda: orch.ledger.entry("held").state is WorkloadState.STARTING)
        lease = store.get_lease_by_workload("held")
        assert lease is not None

        report = await orch.drain_all(close=True)
        assert not report.ok
        assert [(e.kind, e.id, e.code, e.workload_id) for e in report.errors] == [
            ("lease", lease.lease_id, "workload_busy", "held")
        ]
        assert (report.released_leases, report.released_reservations) == ((), ())
        assert orch.ledger.entry("old").state is WorkloadState.RUNNING
        assert store.get_lease(old.lease.lease_id) is not None
        assert store.get_reservation(kept.reservation.reservation_id) is not None
        assert not orch.closing

        assert orch.status().draining
        with pytest.raises(Draining):
            await orch.reserve(GIB, "x", ttl_s=60.0)
        with pytest.raises(Draining):
            await orch.acquire("old", "x")

        gate.set()
        while not held.done():
            record = store.get_workload("held")
            assert record is not None
            states.append(record.state)
            await asyncio.sleep(0)
        assert WorkloadState.RUNNING not in states
        with pytest.raises(StartFailed, match="drain"):
            held.result()
        record = store.get_workload("held")
        assert record is not None
        if ending == "clean":
            assert record.state is WorkloadState.FAILED
        else:
            assert record.state is WorkloadState.STOPPING
            assert orch.ledger.entry("held").debt("host") == 8 * GIB
            host.release_children(host.process_of("held"))
        assert not orch.status().draining
        assert (await orch.drain_all(close=True)).ok
        assert orch.closing

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["launch", "reservation"])
def test_what_settles_after_the_deadline_is_too_late(store: StateStore, kind: str) -> None:
    """The drain polls rarely, so its next look comes long after the deadline."""
    config = dataclasses.replace(BRIEF, poll_interval_s=1.0)
    host = SimHost(UMA)
    gate = host.launch_gate["held"] = threading.Event()
    guard = SlowGuard()
    orch = Orchestrator(
        store=store,
        ledger=ChargeLedger(UMA),
        driver=host,
        sweeper=ProbeSweepSource(UMA, host.probe, host.probe, host.probe),
        cgroups=host.probe,
        specs=SPECS,
        boot_id=host.boot_id,
        guard=guard if kind == "reservation" else None,
        config=config,
        clock=ManualClock(),
    )
    states: list[WorkloadState] = []

    async def scenario() -> None:
        if kind == "launch":
            held = asyncio.ensure_future(orch.acquire("held", "me", workload_id="held"))
            await until(
                lambda: (
                    "held" in orch.status().inflight
                    and orch.ledger.entry("held").state is WorkloadState.STARTING
                )
            )
        else:
            held = asyncio.ensure_future(
                orch.reserve(GIB, "me", ttl_s=60.0, reservation_id="r")  # type: ignore[arg-type]
            )
            await until(guard.asked.is_set)
        began = time.monotonic()
        drain = asyncio.ensure_future(orch.drain_all(close=True))
        await asyncio.sleep(0.4)
        gate.set()
        guard.go.set()
        while not (held.done() and drain.done()):
            record = store.get_workload("held")
            if record is not None:
                states.append(record.state)
            await asyncio.sleep(0.001)
        assert time.monotonic() - began < 10
        report = drain.result()
        assert not report.ok
        assert [e.code for e in report.errors] == [
            "workload_busy" if kind == "launch" else "reservation_busy"
        ]
        assert not orch.closing
        assert WorkloadState.RUNNING not in states
        assert isinstance(held.exception(), StartFailed if kind == "launch" else Draining)
        assert store.list_leases() == ()
        assert store.list_reservations() == ()
        assert not orch.status().draining

    asyncio.run(scenario())


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("kind", ["launch", "reservation"])
def test_a_blocked_event_loop_does_not_change_what_was_in_time(
    store: StateStore, monkeypatch: pytest.MonkeyPatch, kind: str, late: bool
) -> None:
    """The loop hangs over the deadline: while the request settles, or right after it did."""
    config = dataclasses.replace(BRIEF, admission_timeout_s=0.3)
    host = SimHost(UMA)
    gate = host.launch_gate["held"] = threading.Event()
    guard = SlowGuard()
    orch = Orchestrator(
        store=store,
        ledger=ChargeLedger(UMA),
        driver=host,
        sweeper=ProbeSweepSource(UMA, host.probe, host.probe, host.probe),
        cgroups=host.probe,
        specs=SPECS,
        boot_id=host.boot_id,
        guard=guard if kind == "reservation" else None,
        config=config,
        clock=ManualClock(),
    )
    blocked: list[float] = []

    def block() -> None:
        blocked.append(time.monotonic())
        time.sleep(0.5)

    def hang() -> None:
        if late:
            block()
        else:
            asyncio.get_running_loop().call_soon(block)

    async def scenario() -> None:
        if kind == "launch":
            held = asyncio.ensure_future(orch.acquire("held", "me", workload_id="held"))
            await until(
                lambda: (
                    "held" in orch.status().inflight
                    and orch.ledger.entry("held").state is WorkloadState.STARTING
                )
            )
            bind = store.bind_lease

            def slow_bind(lease_id: str, *, owner: str, process: ProcessIdentity) -> object:
                hang()
                return bind(lease_id, owner=owner, process=process)

            monkeypatch.setattr(store, "bind_lease", slow_bind)
        else:
            held = asyncio.ensure_future(
                orch.reserve(GIB, "me", ttl_s=60.0, reservation_id="r")  # type: ignore[arg-type]
            )
            await until(guard.asked.is_set)
            monkeypatch.setattr(orch._queue, "leave", lambda _: hang())
        began = time.monotonic()
        drain = asyncio.ensure_future(orch.drain_all(close=True))
        await asyncio.sleep(0.01)
        gate.set()
        guard.go.set()
        report = await drain
        await asyncio.wait([held])
        assert blocked[0] - began < 0.3 < time.monotonic() - began
        codes = [e.code for e in report.errors]
        if late:
            assert codes == ["workload_busy" if kind == "launch" else "reservation_busy"]
            assert (report.released_leases, orch.closing) == ((), False)
            assert isinstance(held.exception(), StartFailed if kind == "launch" else Draining)
        else:
            assert (codes, orch.closing) == ([], True)
            assert len(report.released_leases) == (1 if kind == "launch" else 0)
        assert store.list_leases() == ()
        assert store.list_reservations() == ()
        assert not orch._cut_off

    asyncio.run(scenario())


class SlowGuard:
    """Holds an admission that has begun: every look but the first, until it is let go."""

    def __init__(self) -> None:
        self.go = threading.Event()
        self.asked = threading.Event()
        self.looks = 0

    def require_admission_safe(self) -> None:
        self.looks += 1
        if self.looks == 1:
            return
        self.asked.set()
        assert self.go.wait(10)


@pytest.mark.parametrize("kind", ["reservation", "workload"])
def test_an_admission_that_outlasts_a_drain_gets_nothing(store: StateStore, kind: str) -> None:
    host = SimHost(UMA)
    guard = SlowGuard()
    orch = Orchestrator(
        store=store,
        ledger=ChargeLedger(UMA),
        driver=host,
        sweeper=ProbeSweepSource(UMA, host.probe, host.probe, host.probe),
        cgroups=host.probe,
        specs=SPECS,
        boot_id=host.boot_id,
        guard=guard,
        config=BRIEF,
        clock=ManualClock(),
    )

    async def scenario() -> None:
        if kind == "reservation":
            held: asyncio.Future[object] = asyncio.ensure_future(
                orch.reserve(GIB, "me", ttl_s=60.0, reservation_id="r")
            )
        else:
            held = asyncio.ensure_future(orch.acquire("held", "me", workload_id="held"))
        await until(guard.asked.is_set)

        report = await orch.drain_all(close=True)
        (error,) = report.errors
        assert (error.kind, error.id) == (
            ("reservation", "r") if kind == "reservation" else ("lease", "held")
        )
        assert orch.status().draining

        guard.go.set()
        with pytest.raises(Draining):
            await held
        assert store.list_reservations() == ()
        assert store.list_leases() == ()
        assert orch.ledger.pool_headroom("unified").reserved == 0
        assert not host.fake.launched
        assert not orch.status().draining
        assert (await orch.reserve(GIB, "me", ttl_s=60.0)).reservation.bytes == GIB

    asyncio.run(scenario())


class HeldDriver(FakeDriver):
    def __init__(self, boot_id: str) -> None:
        super().__init__(boot_id=boot_id, exit_on_stop=True, unknown_is_gone=True)
        self.asked, self.go = threading.Event(), threading.Event()

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        self.asked.set()
        assert self.go.wait(10)
        return super().launch(workload_id, spec)


def test_the_daemon_is_not_ready_until_what_outlasted_the_drain_is_over(tmp_path: Path) -> None:
    drivers: list[HeldDriver] = []

    def components(config: DaemonConfig, kind: DriverKind) -> Components:
        made = build_components(config, kind)
        drivers.append(HeldDriver(made.boot_id))
        assert isinstance(made.sweeper, SyntheticHost)
        return dataclasses.replace(made, driver=drivers[0])

    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("GET", "/ready")).status == 200
        start = asyncio.ensure_future(
            c.request("POST", "/leases", {"workload": "small", "owner": "me"})
        )
        await until(drivers[0].asked.is_set)
        drained = await c.request("POST", "/drain", {"close": True})
        assert drained.data["ok"] is False
        assert [e["code"] for e in drained.data["errors"]] == ["workload_busy"]
        ready = await c.request("GET", "/ready")
        assert ready.status == 503
        assert ready.data["checks"]["admission"] == {"ok": False, "detail": "draining"}
        refused = await c.request("POST", "/reservations", {"owner": "x", "size": "1GiB"})
        assert refused.status >= 400

        drivers[0].go.set()
        failed = await start
        assert failed.status >= 400, failed.data
        assert (await c.request("GET", "/leases")).data == []
        assert (await c.request("GET", "/ready")).status == 200

    async def serve() -> None:
        config = make_config(tmp_path, admission_timeout_s=0.2)
        settings = ServerSettings(config=config, driver="fake")
        async with running(create_app(settings, components_factory=components)) as client:
            await scenario(client)

    asyncio.run(serve())
