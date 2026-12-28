"""The loop that looks at a Mac: a look that hangs holds up no end, and is never made twice."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from ballastd.api.runtime import Components, DaemonRuntime, ServerSettings, build_components
from ballastd.config import DaemonConfig, DriverKind
from ballastd.orchestrator.host_guard import HostGuard
from ballastd.probes.protocol import HostPressure, ProgramUsage
from ballastd.telemetry import TelemetryLog, read_records
from tests.test_dashboard_api import parse, workload
from tests.test_host_guard import Programs, reading
from tests.test_host_guard_daemon import Mac

S = 10**9
HANGS_S = 6.0
"""How long a call hangs that nobody lets go."""
PROMPT_S = 3.0
"""An end that did not wait for it, also on a slow machine."""


class Hang:
    """Blocks its caller while it is closed, and notes who came."""

    def __init__(self) -> None:
        self.closed = True
        self.threads: list[threading.Thread] = []
        self.entered = threading.Event()
        self.let_go = threading.Event()

    def __call__(self) -> None:
        self.threads.append(threading.current_thread())
        if self.closed:
            self.entered.set()
            self.let_go.wait(HANGS_S)


@pytest.fixture
def hang() -> Iterator[Hang]:
    made = Hang()
    yield made
    made.let_go.set()
    for thread in made.threads:
        thread.join(HANGS_S)


class HangingMac(Mac):
    def __init__(self, hang: Hang) -> None:
        super().__init__()
        self.hang = hang

    def read_host_pressure(self, *, details: bool = True) -> HostPressure:
        self.hang()
        return super().read_host_pressure(details=details)


class HangingPrograms(Programs):
    def __init__(self, hang: Hang) -> None:
        super().__init__()
        self.hang = hang

    def read_programs(self, managed: Collection[int] = ()) -> tuple[ProgramUsage, ...]:
        self.hang()
        return super().read_programs(managed)


def daemon(tmp_path: Path, guard: HostGuard) -> DaemonRuntime:
    """It keeps a crash log, as with ``process``, though nothing in it is real."""

    def factory(config: DaemonConfig, _: DriverKind) -> Components:
        return replace(build_components(config, "fake"), guard=guard)

    config = parse(tmp_path, workload("one", 4))
    return DaemonRuntime(ServerSettings(config=config, driver="process"), factory)


def sampler(tmp_path: Path, guard: HostGuard) -> DaemonRuntime:
    """Not started, so that only the test looks at the host. It keeps no crash log."""
    runtime = daemon(tmp_path, guard)
    runtime.components = runtime._factory(runtime.config, "fake")
    runtime._know_managed = lambda guard: None  # type: ignore[method-assign]
    return runtime


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def kinds(tmp_path: Path) -> list[object]:
    return [r["kind"] for r in read_records(tmp_path / "state" / "telemetry")]


def assert_left_behind(hang: Hang, began: float) -> None:
    assert time.monotonic() - began < PROMPT_S
    assert not hang.let_go.is_set()
    assert len(hang.threads) == 1
    assert hang.threads[0].is_alive()
    assert hang.threads[0].daemon


def test_a_cancelled_look_that_hangs_holds_up_no_end(tmp_path: Path, hang: Hang) -> None:
    async def scenario() -> float:
        runtime = sampler(tmp_path, HostGuard(HangingMac(hang)))
        look = asyncio.create_task(runtime._look_at_host())
        await until(hang.entered.is_set)
        began = time.monotonic()
        look.cancel()
        with pytest.raises(asyncio.CancelledError):
            await look
        return began

    assert_left_behind(hang, asyncio.run(scenario()))


@pytest.mark.parametrize("what", ["pressure", "programs"])
def test_the_daemon_ends_while_a_look_hangs_and_its_log_says_so(
    tmp_path: Path, hang: Hang, what: str
) -> None:
    mac = HangingMac(hang) if what == "pressure" else Mac()
    programs = HangingPrograms(hang) if what == "programs" else Programs()

    async def scenario() -> float:
        runtime = daemon(tmp_path, HostGuard(mac, programs))
        await runtime.start()
        await until(hang.entered.is_set)
        began = time.monotonic()
        await runtime.stop()
        return began

    assert_left_behind(hang, asyncio.run(scenario()))
    assert kinds(tmp_path)[-1] == "stop"


def test_the_daemon_ends_while_a_write_of_the_crash_log_hangs(
    tmp_path: Path, hang: Hang, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def write(*_: object) -> None:
        hang()

    monkeypatch.setattr(TelemetryLog, "_write", write)

    async def scenario() -> float:
        runtime = daemon(tmp_path, HostGuard(Mac(), Programs()))
        await runtime.start()
        await until(hang.entered.is_set)
        began = time.monotonic()
        runtime._end_by = began + 0.2
        await runtime.stop()
        assert runtime._store is None
        return began

    assert_left_behind(hang, asyncio.run(scenario()))
    assert "the crash log could not be ended" in caplog.text


def test_looks_that_are_given_up_leave_one_call_behind(tmp_path: Path, hang: Hang) -> None:
    async def scenario() -> None:
        mac = HangingMac(hang)
        runtime = sampler(tmp_path, HostGuard(mac))
        for _ in range(5):
            look = asyncio.create_task(runtime._look_at_host())
            await until(hang.entered.is_set)
            await asyncio.sleep(0.02)
            look.cancel()
            with pytest.raises(asyncio.CancelledError):
                await look
        waiting = [asyncio.create_task(runtime._look_at_host()) for _ in range(3)]
        await asyncio.sleep(0.1)
        assert len(hang.threads) == 1
        mac.now = reading(level="critical")
        hang.closed = False
        hang.let_go.set()
        assert await asyncio.wait_for(asyncio.gather(*waiting), 5) == [True] * 3
        assert len(hang.threads) == 4, "each that still waits gets a look of its own"

    asyncio.run(scenario())


def test_a_look_that_fails_is_told_and_the_next_one_is_made(tmp_path: Path) -> None:
    async def scenario() -> None:
        mac = Mac()
        runtime = sampler(tmp_path, HostGuard(mac))
        mac.now = RuntimeError("a test says so")
        with pytest.raises(RuntimeError, match="a test says so"):
            await runtime._look_at_host()
        mac.now = reading()
        assert await runtime._look_at_host() is False

    asyncio.run(scenario())


def test_a_look_still_moves_the_base_of_the_rate_and_is_recorded(tmp_path: Path) -> None:
    now, mac = 0, Mac()
    guard = HostGuard(mac, clock=lambda: now)

    async def scenario() -> None:
        nonlocal now
        runtime = daemon(tmp_path, guard)
        mac.now = reading(swapped_out_bytes=100)
        await runtime.start()
        await until(lambda: "sample" in kinds(tmp_path))
        assert guard._base == (0, 100)
        now, mac.now = 2 * S, reading(swapped_out_bytes=700)
        await guard.peek()
        assert guard._base == (0, 100), "a peek remembers nothing"
        await runtime._look_at_host()
        assert guard._base == (2 * S, 700)
        assert guard._rate == pytest.approx(300)
        await runtime.stop()

    asyncio.run(scenario())
    assert kinds(tmp_path).count("sample") == 2
