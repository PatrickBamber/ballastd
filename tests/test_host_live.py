"""``GET /host/live``: figures per platform, what is missing and why, sharing, the route."""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_args

import pytest
from fastapi import FastAPI

from ballastd.api import hostlive
from ballastd.api.auth import AuthConfig, Scope
from ballastd.api.hostlive import (
    HostLiveMonitor,
    HostSource,
    Recorded,
    host_source,
    register_host_live,
)
from ballastd.api.hostviews import (
    MAX_PROGRAMS,
    CompressorFigures,
    HostFigure,
    HostLiveResponse,
    ProgramView,
)
from ballastd.api.server import _require, install_error_handlers, install_gates
from ballastd.errors import ProbeError
from ballastd.orchestrator.swapwatch import SwapWatch
from ballastd.probes.protocol import (
    MemInfo,
    MemoryPressure,
    PressureStall,
    SwapCounters,
    SystemPressure,
)
from tests.asgi import AsgiClient

FIGURES = get_args(HostFigure)
READ, MUTATE = "r" * 24, "m" * 24
NOW = 1_000_000.0
GIB = 2**30
PRIVATE = "/home/somebody/private"


def mem(**changes: Any) -> MemInfo:
    values: dict[str, Any] = {
        "mem_total": 100 * GIB,
        "mem_available": 50 * GIB,
        "swap_total": 8 * GIB,
        "swap_free": 6 * GIB,
    }
    return MemInfo(**{**values, **changes})


def windows_mem(available: int = 50 * GIB, commit_available: int = 60 * GIB) -> MemInfo:
    return mem(
        mem_available=available,
        commit_limit=120 * GIB,
        commit_available=commit_available,
    )


def psi(some: float, full: float) -> MemoryPressure:
    def stall(avg10: float) -> PressureStall:
        return PressureStall(avg10=avg10, avg60=0.0, avg300=0.0, total_us=0)

    return MemoryPressure(some=stall(some), full=stall(full))


def fails() -> Any:
    raise ProbeError(PRIVATE)


def gives(value: Any) -> Callable[[], Any]:
    return lambda: value


PROGRAM = ProgramView(name="pytest", kind="test_runner", processes=3, rss_bytes=GIB)
COMPRESSOR = CompressorFigures(segments_used=10, segments_limit=100, percent=10.0, bytes=GIB)
FULL = Recorded(NOW, COMPRESSOR, 4, NOW - 30, (PROGRAM,))


def source(platform: str) -> HostSource:
    disk = gives((500 * GIB, 100 * GIB))
    swapped = gives(SwapCounters(in_bytes=0, out_bytes=0))
    if platform == "darwin":
        return HostSource(
            "darwin",
            meminfo=gives(mem(swap_on_demand=True)),
            disk=disk,
            swap_counters=swapped,
            system_pressure=gives(SystemPressure(level="warning", available_percent=20)),
        )
    if platform == "linux":
        return HostSource(
            "linux",
            meminfo=gives(mem()),
            disk=disk,
            swap_counters=swapped,
            psi=gives(psi(1.0, 0.0)),
        )
    if platform == "other":
        return HostSource("other")
    return HostSource("win32", meminfo=gives(windows_mem()), disk=disk)


def look(
    found: HostSource | None, recorded: Callable[[], Recorded | None] | None = None
) -> HostLiveResponse:
    monitor = HostLiveMonitor(found, recorded, clock=lambda: 0.0, wall=lambda: NOW)
    return asyncio.run(monitor.view())


def consistent(view: HostLiveResponse) -> None:
    assert set(view.missing) == {name for name in FIGURES if getattr(view, name) is None}


def test_macos() -> None:
    view = look(source("darwin"), gives(FULL))
    assert view.platform == "darwin"
    assert view.memory is not None
    assert view.memory.used_bytes == 50 * GIB
    assert view.swap is not None
    assert (view.swap.used_bytes, view.swap.out_bytes_per_s) == (2 * GIB, None)
    assert view.pressure is not None
    assert (view.pressure.level, view.pressure.basis) == ("warning", "system")
    assert (view.compressor, view.swapfiles) == (COMPRESSOR, 4)
    assert (view.programs, view.programs_at) == ((PROGRAM,), NOW - 30)
    assert view.missing == {"psi": "platform", "commit": "platform"}


def test_linux() -> None:
    view = look(source("linux"), gives(FULL))
    assert view.psi is not None
    assert view.psi.some_avg10 == 1.0
    assert view.pressure is not None
    assert (view.pressure.level, view.pressure.basis) == ("normal", "stall")
    assert view.disk is not None
    assert view.disk.free_bytes == 100 * GIB
    assert view.missing == {"commit": "platform", "compressor": "platform", "swapfiles": "platform"}


def test_windows() -> None:
    view = look(source("win32"))
    assert view.commit is not None
    assert view.commit.used_bytes == 60 * GIB
    assert view.pressure is not None
    assert (view.pressure.level, view.pressure.basis) == ("normal", "room")
    assert view.missing == {
        "psi": "platform",
        "swap": "platform",
        "compressor": "platform",
        "swapfiles": "platform",
        "programs": "not_measured",
    }


def test_unknown_system_is_not_made_up() -> None:
    view = look(HostSource("other"))
    consistent(view)
    assert view.missing["memory"] == "not_measured"
    assert "made_up" not in view.missing.values()


@pytest.mark.parametrize(
    ("memory", "reason"),
    [(mem(swap_total=0, swap_free=0), "failed"), (None, "failed")],
)
def test_macos_swap_that_was_not_read(memory: MemInfo | None, reason: str) -> None:
    read = fails if memory is None else gives(memory)
    view = look(HostSource("darwin", meminfo=read))
    assert view.swap is None
    assert view.missing["swap"] == reason


@pytest.mark.parametrize(("platform", "on_demand"), [("linux", False), ("darwin", True)])
def test_no_swap_is_zero(platform: Any, on_demand: bool) -> None:
    memory = mem(swap_total=0, swap_free=0, swap_on_demand=on_demand)
    view = look(HostSource(platform, meminfo=gives(memory)))
    assert view.swap is not None
    assert (view.swap.total_bytes, view.swap.used_bytes) == (0, 0)


def test_one_failed_read_hides_nothing_else() -> None:
    found = source("linux")
    view = look(HostSource("linux", found.meminfo, fails, fails, None, fails))
    consistent(view)
    assert view.memory is not None
    assert view.swap is not None
    assert view.swap.out_bytes_per_s is None
    assert view.pressure is not None
    assert view.pressure.basis == "room"
    assert view.missing["disk"] == "failed"
    assert view.missing["psi"] == "failed"


def test_failed_memory_on_windows() -> None:
    view = look(HostSource("win32", meminfo=fails))
    assert view.missing["memory"] == "failed"
    assert view.missing["commit"] == "failed"
    assert view.missing["swap"] == "platform"
    assert view.missing["pressure"] == "failed"


def test_macos_pressure_falls_back_to_room() -> None:
    memory = mem(mem_available=GIB, swap_on_demand=True)
    view = look(HostSource("darwin", meminfo=gives(memory), system_pressure=fails))
    assert view.pressure is not None
    assert (view.pressure.level, view.pressure.basis) == ("critical", "room")


def test_commit_limit_of_zero() -> None:
    memory = mem(commit_limit=0, commit_available=0)
    view = look(HostSource("win32", meminfo=gives(memory)))
    consistent(view)
    assert view.missing["commit"] == "failed"
    assert view.pressure is not None
    assert view.pressure.level == "normal"


@pytest.mark.parametrize(
    ("some", "full", "level"),
    [
        (9.9, 0.0, "normal"),
        (10.0, 0.0, "warning"),
        (39.9, 4.9, "warning"),
        (40.0, 0.0, "critical"),
        (0.0, 5.0, "critical"),
    ],
)
def test_stall_marks(some: float, full: float, level: str) -> None:
    view = look(HostSource("linux", meminfo=gives(mem()), psi=gives(psi(some, full))))
    assert view.pressure is not None
    assert view.pressure.level == level


@pytest.mark.parametrize(
    ("memory_percent", "commit_percent", "level"),
    [
        (10, 100, "normal"),
        (9, 100, "warning"),
        (4, 100, "warning"),
        (3, 100, "critical"),
        (100, 9, "warning"),
        (100, 3, "critical"),
    ],
)
def test_room_marks(memory_percent: int, commit_percent: int, level: str) -> None:
    memory = mem(
        mem_total=1000,
        mem_available=memory_percent * 10,
        swap_total=0,
        swap_free=0,
        commit_limit=1000,
        commit_available=commit_percent * 10,
    )
    view = look(HostSource("win32", meminfo=gives(memory)))
    assert view.pressure is not None
    assert view.pressure.level == level


RECORDED: dict[str, Callable[[], Recorded | None] | None] = {
    "absent": None,
    "nothing": gives(None),
    "fresh": gives(FULL),
    "old": gives(Recorded(NOW - 61, COMPRESSOR, 4, NOW - 121, (PROGRAM,))),
    "future": gives(Recorded(NOW + 6, COMPRESSOR, 4, NOW + 6, (PROGRAM,))),
    "raising": fails,
}


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32", "other"])
def test_every_missing_figure_has_one_reason(platform: str) -> None:
    full = source(platform)
    reads = ["meminfo", "disk", "swap_counters", "system_pressure", "psi"]
    states = ["ok", "failed", "absent"]
    for chosen in itertools.product(states, repeat=len(reads)):
        parts = {}
        for name, state in zip(reads, chosen, strict=True):
            read = getattr(full, name)
            parts[name] = None if state == "absent" else fails if state == "failed" else read
        for key, recorded in RECORDED.items():
            raw = hostlive._read_all(HostSource(full.platform, **parts), recorded)
            view = hostlive._view(full.platform, raw, SwapWatch(), NOW, 0)
            consistent(view)
            for figure in ("compressor", "swapfiles"):
                if platform != "darwin":
                    assert view.missing[figure] == "platform"
                elif key != "fresh":
                    assert view.missing[figure] == (
                        "failed" if key == "raising" else "not_measured"
                    )
            if key != "fresh":
                assert view.missing["programs"] == (
                    "failed" if key == "raising" else "not_measured"
                )
            assert PRIVATE not in view.model_dump_json()


@pytest.mark.parametrize(
    ("sample", "programs", "shown"),
    [(60, 120, True), (-5, -5, True), (61, 121, False), (-6, -6, False)],
)
def test_ages_of_recorded_figures(sample: int, programs: int, shown: bool) -> None:
    recorded = Recorded(NOW - sample, COMPRESSOR, 4, NOW - programs, (PROGRAM,))
    view = look(source("darwin"), gives(recorded))
    consistent(view)
    assert (view.swapfiles is not None) is shown
    assert (view.programs is not None) is shown
    assert (view.programs_at is not None) is (shown and programs > 0)


def test_programs_are_the_largest_and_none_is_a_measurement() -> None:
    many = tuple(
        ProgramView(name=f"p{n}", kind="other", processes=1, rss_bytes=n)
        for n in range(MAX_PROGRAMS + 3)
    )
    view = look(source("linux"), gives(Recorded(programs_at=NOW, programs=many)))
    assert view.programs is not None
    assert len(view.programs) == MAX_PROGRAMS
    assert view.programs[0].rss_bytes == MAX_PROGRAMS + 2
    empty = look(source("linux"), gives(Recorded(programs_at=NOW, programs=())))
    assert empty.programs == ()


def test_impossible_swapfile_count() -> None:
    view = look(source("darwin"), gives(Recorded(NOW, COMPRESSOR, -1)))
    consistent(view)
    assert view.compressor == COMPRESSOR
    assert view.missing["swapfiles"] == "failed"


@pytest.mark.parametrize("driver", ["fake", "demo"])
def test_made_up_host(driver: Any) -> None:
    assert host_source(driver) is None
    asked: list[int] = []

    def recorded() -> Recorded:
        asked.append(1)
        return FULL

    view = look(host_source(driver), recorded)
    assert view.missing == dict.fromkeys(FIGURES, "made_up")
    assert view.platform == "other"
    assert view.programs_at is None
    assert not asked
    consistent(view)


@dataclass
class Clock:
    now: float = 0.0

    def __call__(self) -> float:
        return self.now


def test_viewers_share_a_sample_and_the_swap_rate() -> None:
    clock = Clock()
    reads: list[float] = []

    def counters() -> SwapCounters:
        reads.append(clock.now)
        return SwapCounters(in_bytes=0, out_bytes=int(clock.now * 100))

    async def run() -> None:
        found = HostSource("linux", meminfo=gives(mem()), swap_counters=counters)
        monitor = HostLiveMonitor(found, clock=clock, wall=lambda: NOW + clock.now)

        async def rate() -> float | None:
            view = await monitor.view()
            assert view.swap is not None
            return view.swap.out_bytes_per_s

        first = await asyncio.gather(*(monitor.view() for _ in range(10)))
        assert len(reads) == 1
        assert all(view is first[0] for view in first)
        clock.now = 1.9
        assert await rate() is None
        assert len(reads) == 1
        clock.now = 2.0
        assert await rate() == pytest.approx(100.0)
        assert len(reads) == 2
        clock.now = 30.0
        assert await rate() is None
        clock.now = 34.0
        assert await rate() == pytest.approx(100.0)

    asyncio.run(run())


@dataclass(frozen=True)
class Usage:
    total: int = 500
    free: int = 100


def chosen(monkeypatch: pytest.MonkeyPatch, platform: str, **kwargs: Any) -> HostSource:
    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", platform)
        found = host_source("process", **kwargs)
    assert found is not None
    return found


@pytest.mark.parametrize(
    ("system", "platform"),
    [("darwin", "darwin"), ("linux", "linux"), ("win32", "win32"), ("freebsd", "other")],
)
def test_source_of_each_system(monkeypatch: pytest.MonkeyPatch, system: str, platform: str) -> None:
    assert chosen(monkeypatch, system).platform == platform


def test_disk_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def usage(path: str) -> Usage:
        asked.append(path)
        if path.startswith("/System"):
            raise FileNotFoundError(path)
        return Usage()

    for system, environ in (("darwin", {}), ("linux", {}), ("win32", {"SystemDrive": "C:"})):
        disk = chosen(monkeypatch, system, usage=usage, environ=environ).disk
        assert disk is not None
        assert disk() == (500, 100)
    assert asked == ["/System/Volumes/VM", "/", "/", "C:\\"]


@pytest.mark.parametrize("environ", [{}, {"SystemDrive": "C:\\x"}, {"SystemDrive": "\\\\a\\b"}])
def test_windows_without_a_system_drive(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str]
) -> None:
    found = chosen(monkeypatch, "win32", environ=environ, usage=lambda _: Usage())
    view = look(HostSource("win32", disk=found.disk))
    assert view.missing["disk"] == "failed"


def test_windows_probe_that_cannot_load(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
        raise OSError(PRIVATE)

    monkeypatch.setattr(hostlive, "WindowsMemoryProbe", broken)
    found = chosen(monkeypatch, "win32", environ={})
    view = look(found)
    assert view.missing["memory"] == "failed"


def test_route() -> None:
    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    app = FastAPI()
    app.state.auth = auth
    install_gates(app, auth)
    install_error_handlers(app)
    found = HostSource("linux", meminfo=fails, disk=fails)
    register_host_live(app, HostLiveMonitor(found, fails), _require(Scope.READ))

    async def run() -> None:
        client = AsgiClient(app)
        assert (await client.request("GET", "/host/live")).status == 401
        answer = await client.request("GET", "/host/live", token=READ)
        assert answer.status == 200
        assert answer.data["missing"]["memory"] == "failed"
        assert PRIVATE not in answer.body.decode()
        assert (await client.request("GET", "/host/live?x=1", token=READ)).status == 422
        assert (await client.request("GET", "/host/live?x=", token=READ)).status == 422
        assert (await client.request("POST", "/host/live", token=MUTATE)).status == 405

    asyncio.run(run())


def test_this_computer() -> None:
    view = look(host_source("process"))
    consistent(view)
    assert view.memory is not None
    assert 2**28 <= view.memory.total_bytes <= 2**50
    assert 0 < view.memory.available_bytes <= view.memory.total_bytes
    assert json.loads(view.model_dump_json())["platform"] == view.platform
