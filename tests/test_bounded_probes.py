"""A probe that never returns, or that failed while work waited: nothing starts, nothing hangs."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ballastd.advancedsettings import AdvancedSettings
from ballastd.api.runtime import DaemonRuntime, ServerSettings
from ballastd.api.server import create_app
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.errors import BallastError, ProbeError
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import Orchestrator
from ballastd.orchestrator.bounded import Bounded, BoundedSensor, BoundedSweeps
from ballastd.probes.protocol import MemInfo
from ballastd.store.lock import StateDirLock
from tests.asgi import running
from tests.ports import free_port
from tests.test_api import make_config
from tests.test_orchestrator_harness import GIB, UMA, SimHost, make_orchestrator, make_store, spec

LIMIT_S = 0.3


class Hang:
    """Stands in for a driver call that returns only when the test lets it."""

    def __init__(self) -> None:
        self.on = False
        self.calls = 0
        self.let_go = threading.Event()

    def __call__(self) -> None:
        if self.on:
            self.calls += 1
            self.let_go.wait(60)


@pytest.fixture
def hang() -> Iterator[Hang]:
    found = Hang()
    yield found
    found.let_go.set()


def probe_threads() -> int:
    return sum(each.name == "ballastd-probe" for each in threading.enumerate())


async def until(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


async def refused(work: Awaitable[Any]) -> str:
    with pytest.raises(BallastError) as found:
        await work
    return type(found.value).__name__


def test_a_call_that_hangs_is_given_up_and_none_begins_beside_it(hang: Hang) -> None:
    before = probe_threads()
    calls = Bounded("the probe", LIMIT_S)
    hang.on = True
    began = time.monotonic()
    with pytest.raises(ProbeError, match="did not return within"):
        calls.call(hang)
    assert LIMIT_S - 0.05 <= time.monotonic() - began < 5
    for _ in range(20):
        with pytest.raises(ProbeError, match="still hangs"):
            calls.call(hang)
    assert hang.calls == 1
    assert probe_threads() == before + 1
    hang.let_go.set()
    until_s = time.monotonic() + 5
    while probe_threads() > before and time.monotonic() < until_s:
        time.sleep(0.01)
    assert calls.call(lambda: 7) == 7


def test_what_a_call_raises_comes_through() -> None:
    def broken() -> None:
        raise ProbeError("no figures")

    with pytest.raises(ProbeError, match="no figures"):
        Bounded("the probe", 5).call(broken)


@pytest.mark.parametrize("seconds", [0.0, -1.0, float("inf"), float("nan")])
def test_a_limit_is_a_time(seconds: float) -> None:
    with pytest.raises(ValueError, match="positive and finite"):
        Bounded("the probe", seconds)


def test_a_second_caller_waits_for_its_turn_and_reads_anew(hang: Hang) -> None:
    calls = Bounded("the probe", 5)
    inside, got = threading.Event(), []

    def slow() -> str:
        inside.set()
        hang.let_go.wait(5)
        return "old"

    first = threading.Thread(target=lambda: got.append(calls.call(slow)))
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=lambda: got.append(calls.call(lambda: "new")))
    second.start()
    hang.let_go.set()
    first.join(5)
    second.join(5)
    assert got == ["old", "new"]


def test_a_caller_that_waited_for_its_turn_gets_all_of_its_time() -> None:
    calls = Bounded("the probe", 1.0)
    inside = threading.Event()

    def slow() -> None:
        inside.set()
        time.sleep(0.8)

    first = threading.Thread(target=calls.call, args=(slow,))
    first.start()
    assert inside.wait(5)

    def second() -> int:
        time.sleep(0.5)
        return 7

    assert calls.call(second) == 7
    assert calls.call(lambda: 8) == 8
    first.join(5)


def test_the_end_of_the_daemon_ends_every_wait(hang: Hang) -> None:
    calls = Bounded("the probe", 60)
    hang.on = True
    said: list[str] = []

    def ask() -> None:
        try:
            calls.call(hang)
        except ProbeError as exc:
            said.append(str(exc))

    waiting = [threading.Thread(target=ask) for _ in range(3)]
    for each in waiting:
        each.start()
    until_s = time.monotonic() + 5
    while not hang.calls and time.monotonic() < until_s:
        time.sleep(0.01)
    calls.close()
    for each in waiting:
        each.join(5)
    assert len(said) == 3
    assert hang.calls == 1
    with pytest.raises(ProbeError):
        calls.call(lambda: 7)


@pytest.mark.parametrize("fails_at", [2, 3])
@pytest.mark.parametrize("asked", ["reserve", "acquire"])
def test_nothing_goes_on_if_the_probe_failed_while_the_guard_looked(
    tmp_path: Path, asked: str, fails_at: int
) -> None:
    host = SimHost(UMA)
    specs = [spec(name, {"host": 40 * GIB}) for name in ("a", "b")]
    orch = make_orchestrator(host, make_store(tmp_path), specs)

    async def scenario() -> None:
        victim = (await orch.acquire("a", "me")).workload_id
        looked, real = orch._check_admission, host.probe.read_meminfo
        looks: list[float] = []

        def broken() -> MemInfo:
            raise ProbeError("no figures")

        async def look() -> None:
            await looked()
            looks.append(time.monotonic())
            if len(looks) != fails_at:
                return
            host.probe.read_meminfo = broken  # type: ignore[method-assign]
            with pytest.raises(ProbeError):
                await orch.sweep()
            host.probe.read_meminfo = real  # type: ignore[method-assign]

        orch._check_admission = look  # type: ignore[method-assign]
        request: Awaitable[Any] = (
            orch.acquire("b", "me")
            if asked == "acquire"
            else orch.reserve(40 * GIB, "me", ttl_s=60.0)
        )
        assert await refused(request) == "ProbeError"
        assert len(looks) == fails_at
        assert orch.reservation_counts.created == 0
        entry = orch.store.get_workload(victim)
        assert entry is not None
        left_alone = entry.state is WorkloadState.RUNNING
        assert left_alone is (fails_at == 2)
        assert len(host.fake.launched) == 1
        orch.store.close()

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_a_sensor_that_hangs_does_not_know(hang: Hang) -> None:
    class Sensor:
        direct = True

        def busy(self) -> bool | None:
            hang()
            return True

    sensor = BoundedSensor(Sensor(), LIMIT_S)
    assert sensor.busy() is True
    hang.on = True
    assert sensor.busy() is None
    sensor.configure(AdvancedSettings(probe_timeout_s=2.0))
    assert sensor.direct


def hanging(tmp_path: Path, hang: Hang) -> tuple[Orchestrator, SimHost]:
    host = SimHost(UMA)
    orch = make_orchestrator(
        host, make_store(tmp_path), [spec("w", {"host": 8 * GIB}), spec("x", {"host": GIB})]
    )
    orch._sweeper = BoundedSweeps(orch._sweeper, LIMIT_S)
    real = host.probe.read_meminfo

    def read() -> MemInfo:
        hang()
        return real()

    host.probe.read_meminfo = read  # type: ignore[method-assign]
    return orch, host


def test_a_probe_that_hangs_holds_nobody_up(tmp_path: Path, hang: Hang) -> None:
    async def scenario() -> None:
        orch, _ = hanging(tmp_path, hang)
        held = await orch.acquire("w", "me")
        hang.on = True
        async with asyncio.timeout(10):
            assert await refused(orch.sweep()) == "ProbeError"
            assert "did not return" in (orch.last_sweep_error or "")
            assert await refused(orch.acquire("x", "me")) == "ProbeError"
            assert await refused(orch.reserve(GIB, "me", ttl_s=60.0)) == "ProbeError"
            record = await orch.release(held.lease.lease_id, "me")
            assert record.state is WorkloadState.STOPPING
            report = await orch.drain_all()
            assert [each.code for each in report.errors] == ["release_unverified"]
            orch.begin_shutdown()
            await orch.drain()
        assert orch.ledger.entry(held.workload_id).state is WorkloadState.STOPPING
        assert hang.calls == 1
        orch.store.close()

    asyncio.run(scenario())


def test_late_figures_are_thrown_away_and_the_memory_comes_back_later(
    tmp_path: Path, hang: Hang
) -> None:
    async def scenario() -> None:
        orch, _ = hanging(tmp_path, hang)
        held = await orch.acquire("w", "me")
        good = orch.ledger.observed_at_ns
        hang.on = True
        assert await refused(orch.sweep()) == "ProbeError"
        await orch.release(held.lease.lease_id, "me")
        hang.on = False
        hang.let_go.set()
        await until(lambda: probe_threads() == 0)
        assert orch.ledger.observed_at_ns == good
        assert await orch.stop_workload(held.workload_id, WorkloadState.STOPPED)
        assert orch.last_sweep_error is None
        orch.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("fails", [False, True])
def test_waiting_work_starts_only_on_fresh_figures(tmp_path: Path, fails: bool) -> None:
    """``b`` has its memory and waits for ``a`` to become ready. Meanwhile the probe dies."""

    async def scenario() -> None:
        host, ready = SimHost(UMA), threading.Event()
        orch = make_orchestrator(
            host,
            make_store(tmp_path),
            [spec("a", {"host": GIB}, startup_timeout_s=30.0), spec("b", {"host": 8 * GIB})],
            readiness=lambda wid, _: ready.is_set() or wid.startswith("b"),
        )

        def states() -> set[str]:
            return {each.state.value for each in orch.ledger.entries()}

        first = asyncio.ensure_future(orch.acquire("a", "me"))
        await until(lambda: "starting" in states())
        second = asyncio.ensure_future(orch.acquire("b", "me"))
        await until(lambda: "reserved" in states())
        await asyncio.sleep(0.02)
        reads = [0]
        real = host.probe.read_meminfo

        def read() -> MemInfo:
            reads[0] += 1
            if fails:
                raise ProbeError("meminfo cannot be read")
            return real()

        host.probe.read_meminfo = read  # type: ignore[method-assign]
        ready.set()
        await first
        if fails:
            assert await refused(second) == "ProbeError"
        else:
            await second
        launched = [wid.split("-")[0] for wid, _, _ in host.fake.launched]
        assert launched == (["a"] if fails else ["a", "b"])
        assert reads[0] > 0
        assert "reserved" not in states()
        orch.store.close()

    asyncio.run(scenario())


def test_a_sweep_that_failed_before_the_start_is_repeated(tmp_path: Path) -> None:
    """Without any wait: the figures of the admission are good, but a later look failed."""

    async def scenario() -> None:
        host = SimHost(UMA)
        orch = make_orchestrator(host, make_store(tmp_path), [spec("w", {"host": GIB})])
        real = orch._try_reserve

        def reserve(request: Any) -> Any:
            lease = real(request)

            def broken() -> MemInfo:
                raise ProbeError("meminfo cannot be read")

            host.probe.read_meminfo = broken  # type: ignore[method-assign]
            orch._last_sweep_error = "ProbeError: meminfo cannot be read"
            return lease

        orch._try_reserve = reserve  # type: ignore[assignment,method-assign]
        assert await refused(orch.acquire("w", "me")) == "ProbeError"
        assert host.fake.launched == []
        orch.store.close()

    asyncio.run(scenario())


def test_the_daemon_bounds_its_sweeps_and_a_change_applies(tmp_path: Path, hang: Hang) -> None:
    async def scenario() -> None:
        config = make_config(tmp_path, driver="fake").model_copy(
            update={"advanced": AdvancedSettings(probe_timeout_s=600.0)}
        )
        app = create_app(ServerSettings(config=config, driver="fake"))
        async with running(app) as client:
            runtime: DaemonRuntime = app.state.runtime
            assert runtime.components is not None
            sweeper = runtime.components.sweeper
            real = sweeper.read
            reads = 0

            def read(*args: Any) -> Any:
                nonlocal reads
                hang()
                found = real(*args)
                reads += 1
                return found

            sweeper.read = read  # type: ignore[assignment,method-assign]
            changed = await client.request("POST", "/settings/advanced", {"probe_timeout_s": 1.0})
            assert changed.status == 200
            # A read that began before the change keeps its limit of 600 s, so it must not hang.
            # Reads take turns: the second one to end from here began after the change.
            before = reads
            await until(lambda: reads >= before + 2)
            hang.on = True
            await until(lambda: runtime.orchestrator.last_sweep_error is not None)
            ready = await client.request("GET", "/ready")
            assert ready.status == 503
            assert "did not return within 1 s" in ready.data["checks"]["probe_sweep"]["detail"]

    asyncio.run(asyncio.wait_for(scenario(), 60))


def test_a_stop_that_never_ends_does_not_keep_the_daemon(tmp_path: Path, hang: Hang) -> None:
    async def scenario() -> None:
        config = make_config(tmp_path).model_copy(
            update={"advanced": AdvancedSettings(shutdown_timeout_s=1.0)}
        )
        runtime = DaemonRuntime(ServerSettings(config=config, driver="fake"))
        await runtime.start()
        real = runtime.orchestrator.driver.launch

        def launch(*args: Any) -> Any:
            hang()
            return real(*args)

        runtime.orchestrator.driver.launch = launch  # type: ignore[assignment,method-assign]
        hang.on = True
        started = asyncio.ensure_future(runtime.orchestrator.acquire("small", "me"))
        await until(lambda: hang.calls == 1)
        began = time.monotonic()
        await runtime.stop()
        assert time.monotonic() - began < 10
        with pytest.raises(BallastError):
            StateDirLock.acquire(Path(config.state_dir))
        hang.let_go.set()
        await asyncio.wait({started})
        await runtime.stop()
        StateDirLock.acquire(Path(config.state_dir)).release()

    asyncio.run(asyncio.wait_for(scenario(), 60))


_DAEMON = """
import sys, time
from pathlib import Path
from ballastd.cli import main
from ballastd.drivers.demo import SyntheticHost
from ballastd.drivers.fake import FakeDriver

flag, name = Path(sys.argv.pop(1)), sys.argv.pop(1)
where = SyntheticHost if name == "read" else FakeDriver
real = getattr(where, name)

def hangs(self, *args):
    while flag.exists():
        time.sleep(0.05)
    return real(self, *args)

setattr(where, name, hangs)
main()
"""

_CONFIG = """
state_dir = "state"
[daemon]
driver = "fake"
sweep_interval_s = 0.1
[advanced]
probe_timeout_s = 300.0
shutdown_timeout_s = 3.0
[topology]
pools = [{ id = "unified", kind = "unified", capacity_bytes = "64GiB", floor_bytes = "4GiB" }]
domains = [{ id = "host", kind = "host", pool = "unified" }]
[[workloads]]
name = "w"
charges = { host = "1GiB" }
launch = { argv = ["/usr/bin/true"] }
"""


@pytest.mark.parametrize("hanging", ["read", "launch", "request_stop"])
def test_a_real_daemon_ends_although_a_call_never_returns(tmp_path: Path, hanging: str) -> None:
    config, flag, log = tmp_path / "ballastd.toml", tmp_path / "hang", tmp_path / "log"
    config.write_text(_CONFIG)
    port = free_port()
    argv = [sys.executable, "-c", _DAEMON, str(flag), hanging, "serve", "--config", str(config)]
    windows = sys.platform == "win32"
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with log.open("wb") as out:
        daemon = subprocess.Popen(  # noqa: S603
            [*argv, "--fake", "--port", str(port)],
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
    try:
        client = BallastClient(f"http://127.0.0.1:{port}", timeout=20)
        deadline = time.monotonic() + 30
        while True:
            assert daemon.poll() is None, log.read_text()
            assert time.monotonic() < deadline, log.read_text()
            try:
                if client.request("GET", "/ready").status == 200:
                    break
            except DaemonUnreachable:
                pass
            time.sleep(0.1)
        asked = {"workload": "w", "owner": "me"}
        if hanging == "launch":
            flag.touch()
            with pytest.raises(DaemonUnreachable):
                client.call("POST", "/leases", asked, timeout=1)
        else:
            lease = client.call("POST", "/leases", asked)["lease"]
            flag.touch()
            path = f"/leases/{lease['lease_id']}"
            answer = client.call("DELETE", path, {"owner": "me", "wait": False})
            assert answer["state"] == "stopping"
            time.sleep(0.5)
        daemon.send_signal(
            getattr(signal, "CTRL_BREAK_EVENT") if windows else signal.SIGTERM  # noqa: B009
        )
        daemon.wait(timeout=25)
        assert flag.exists()
    finally:
        daemon.kill()
        daemon.wait()
        flag.unlink(missing_ok=True)
