"""Live headroom in a running daemon: HTTP, settings, guards, MCP, links and CLI."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from click.testing import CliRunner, Result

from ballastd.advancedsettings import SETTINGS
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.cli import main
from ballastd.client import ApiResponse, BallastClient
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import ProbeError
from ballastd.ledger import CommitReading
from ballastd.link_scope import operation
from ballastd.orchestrator.host_guard import HostGuard
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.orchestrator.swapwatch import SwapState
from ballastd.orchestrator.sweep import SweepReading
from ballastd.probes.protocol import (
    MemoryPressure,
    PressureLevel,
    PressureStall,
    ProgramUsage,
    RefaultCounters,
    SystemPressure,
)
from tests.asgi import AsgiClient, running
from tests.test_host_guard import Programs, reading
from tests.test_host_guard_daemon import Mac

GIB = 2**30
MIB = 2**20
READ = "r" * 24
MUTATE = "m" * 24
OWNER = "cli-someone"
TOOL = "get_headroom_recommendation"
SETTINGS_PATH = "/settings/advanced"
PARAMS = ("per_worker_mib", "reserve_mib", "max_recommended_slots")

Scenario = Callable[[AsgiClient], Awaitable[None]]


class Host:
    """What the sweeps observe, which a test changes."""

    def __init__(self) -> None:
        self.available = 8 * GIB
        self.commit: CommitReading | None = None
        self.fail: str | None = None
        self.reads = 0
        self.pools: tuple[str, ...] = ("unified",)

    def read(self, workloads: Mapping[str, Any], holds: Mapping[str, Any] | None = None) -> Any:
        self.reads += 1
        if self.fail is not None:
            raise ProbeError(self.fail)
        return SweepReading(
            dict.fromkeys(self.pools, self.available),
            {w: {} for w in workloads},
            commit=self.commit,
        )


def make_config(
    tmp_path: Path,
    *,
    advanced: dict[str, Any] | None = None,
    daemon: dict[str, Any] | None = None,
    kind: str = "unified",
) -> DaemonConfig:
    pool: dict[str, Any] = {
        "id": "unified",
        "kind": kind,
        "capacity_bytes": "16GiB",
        "floor_bytes": "1GiB",
    }
    domain: dict[str, Any] = {"id": "host", "kind": "host", "pool": "unified"}
    if kind == "vram":
        pool["device"] = "nvidia:0"
        domain = {"id": "gpu0", "kind": "device", "pool": "unified"}
    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {
                "driver": "fake",
                "sweep_interval_s": 0.05,
                "reap_interval_s": 0.05,
                **(daemon or {}),
            },
            "advanced": advanced or {},
            "topology": {"pools": [pool], "domains": [domain]},
        }
    )


def run(
    tmp_path: Path,
    scenario: Scenario,
    *,
    host: Host | None = None,
    auth: AuthConfig | None = None,
    wired: Callable[[Components, DaemonConfig], Components] | None = None,
    **config: Any,
) -> None:
    observed = host or Host()

    def factory(found: DaemonConfig, _: DriverKind) -> Components:
        components = replace(build_components(found, "fake"), sweeper=observed)
        return components if wired is None else wired(components, found)

    settings = ServerSettings(
        config=make_config(tmp_path, **config), driver="fake", auth=auth or AuthConfig()
    )

    async def body() -> None:
        async with running(create_app(settings, components_factory=factory)) as client:
            await scenario(client)

    asyncio.run(body())


async def swept(host: Host) -> None:
    """Wait until a sweep that began after this call has been applied."""
    wanted = host.reads + 3
    async with asyncio.timeout(10):
        while host.reads < wanted:
            await asyncio.sleep(0.01)


async def headroom(c: AsgiClient, **params: object) -> dict[str, Any]:
    path = f"/headroom?{urlencode(params)}" if params else "/headroom"
    found = await c.request("GET", path)
    assert found.status == 200, found.data
    data: dict[str, Any] = found.data
    return data


async def reserve(c: AsgiClient, size: str = "2GiB") -> str:
    made = await c.request("POST", "/reservations", {"size": size, "owner": OWNER})
    assert made.status in (200, 201), made.data
    name: str = made.data["reservation"]["reservation_id"]
    return name


async def change(c: AsgiClient, **values: object) -> None:
    done = await c.request("POST", SETTINGS_PATH, values)
    assert done.status == 200, done.data


def brief(found: Mapping[str, Any]) -> tuple[str, str, int, int]:
    return (
        found["limiting_factor"],
        found["scale_action"],
        found["recommended_additional_workers"],
        found["safe_total_concurrency"],
    )


def timeless(found: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in found.items() if k != "observed_age_s"}


async def tool(c: AsgiClient, arguments: dict[str, Any]) -> dict[str, Any]:
    params = {"name": TOOL, "arguments": arguments}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    reply = await c.request("POST", "/mcp", body)
    assert reply.status == 200, reply.data
    result: dict[str, Any] = reply.data["result"]
    return result


def test_the_defaults_and_the_whole_answer(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        found = await headroom(c)
        assert found.pop("observed_age_s") >= 0
        assert found.pop("reason")
        assert found == {
            "recommended_additional_workers": 6,
            "safe_total_concurrency": 6,
            "available_headroom_mib": 6144,
            "shortfall_mib": 0,
            "limiting_factor": "memory",
            "scale_action": "scale_up",
            "active_workers": 0,
            "pool": "unified",
            "per_worker_mib": 1024,
            "reserve_mib": 1024,
            "max_recommended_slots": 16,
        }

    run(tmp_path, scenario)


def test_each_override_holds_for_its_answer_only(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        wide = await headroom(c, per_worker_mib=2048)
        assert (wide["per_worker_mib"], wide["recommended_additional_workers"]) == (2048, 3)
        bare = await headroom(c, reserve_mib=0)
        assert (bare["reserve_mib"], bare["recommended_additional_workers"]) == (0, 7)
        few = await headroom(c, max_recommended_slots=2)
        assert brief(few) == ("max_slots_cap", "scale_up", 2, 2)
        assert few["max_recommended_slots"] == 2
        every = await headroom(c, per_worker_mib=16, reserve_mib=0, max_recommended_slots=1024)
        assert every["recommended_additional_workers"] == 448
        assert (await headroom(c, per_worker_mib="0000002048"))["per_worker_mib"] == 2048
        assert brief(await headroom(c)) == ("memory", "scale_up", 6, 6)

    run(tmp_path, scenario)


def test_reservations_are_the_active_workers(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        held = await reserve(c)
        found = await headroom(c)
        assert brief(found) == ("active_reservations", "scale_up", 4, 5)
        assert found["active_workers"] == 1
        await c.request("DELETE", f"/reservations/{held}", {"owner": OWNER})
        assert brief(await headroom(c)) == ("memory", "scale_up", 6, 6)

    run(tmp_path, scenario)


def test_a_proven_shortage_but_not_reservations_alone_sheds(tmp_path: Path) -> None:
    host = Host()

    async def scenario(c: AsgiClient) -> None:
        await reserve(c)
        host.available = 2 * GIB
        await swept(host)
        found = await headroom(c)
        assert (found["scale_action"], found["safe_total_concurrency"]) == ("hold", 1)
        assert found["shortfall_mib"] == 0
        host.available = 512 * MIB
        await swept(host)
        found = await headroom(c)
        assert (found["scale_action"], found["safe_total_concurrency"]) == ("scale_down", 0)
        assert found["shortfall_mib"] == 512
        assert found["recommended_additional_workers"] == 0

    run(tmp_path, scenario, host=host)


def test_the_commit_limit_and_its_switch(tmp_path: Path) -> None:
    host = Host()
    host.commit = CommitReading(64 * GIB, 4 * GIB)

    async def scenario(c: AsgiClient) -> None:
        assert brief(await headroom(c)) == ("commit_limit", "scale_up", 3, 3)
        await change(c, commit_guard=False)
        assert brief(await headroom(c)) == ("memory", "scale_up", 6, 6)
        await change(c, commit_guard=True, commit_floor_bytes=GIB)
        await reserve(c, "1GiB")
        host.commit = CommitReading(64 * GIB, 512 * MIB)
        await swept(host)
        found = await headroom(c)
        assert (found["scale_action"], found["shortfall_mib"]) == ("scale_down", 512)

    run(tmp_path, scenario, host=host, advanced={"commit_floor_bytes": 0})


def test_the_rows_of_the_settings(tmp_path: Path) -> None:
    wanted = {
        "headroom_per_worker_mib": (1024, 16, 1048576),
        "headroom_reserve_mib": (1024, 0, 1048576),
        "headroom_max_recommended_slots": (16, 1, 1024),
        "headroom_swapout_mib_per_s": (32, 0, 1048576),
    }
    for name, (default, low, high) in wanted.items():
        row = SETTINGS[name]
        assert (row.default, row.low, row.high, row.unit) == (default, low, high, "count"), name
    names = list(SETTINGS)
    first = names.index("headroom_per_worker_mib")
    assert names[first : first + 4] == list(wanted)


def test_each_settings_change_takes_effect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(c: AsgiClient) -> None:
        await change(c, headroom_per_worker_mib=2048)
        assert (await headroom(c))["recommended_additional_workers"] == 3
        await change(c, headroom_per_worker_mib=None, headroom_reserve_mib=0)
        assert (await headroom(c))["recommended_additional_workers"] == 7
        await change(c, headroom_reserve_mib=None, headroom_max_recommended_slots=2)
        assert brief(await headroom(c)) == ("max_slots_cap", "scale_up", 2, 2)
        await change(c, headroom_max_recommended_slots=None)
        orch = c.app.state.runtime.orchestrator
        state = SwapState(8 * GIB, GIB, 0.0, 40.0 * MIB)
        monkeypatch.setattr(type(orch), "swap", property(lambda _: state))
        assert brief(await headroom(c)) == ("swap", "hold", 0, 0)
        await change(c, headroom_swapout_mib_per_s=64)
        assert brief(await headroom(c)) == ("memory", "scale_up", 6, 6)
        await change(c, headroom_swapout_mib_per_s=0)
        assert brief(await headroom(c)) == ("memory", "scale_up", 6, 6)

    run(tmp_path, scenario)


def test_the_settings_of_the_file_hold_from_the_start(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        found = await headroom(c)
        assert (found["per_worker_mib"], found["recommended_additional_workers"]) == (3072, 2)

    run(tmp_path, scenario, advanced={"headroom_per_worker_mib": 3072})


BAD = ["-1", "1.5", "1e3", " 16", "16 ", "", "abc", "+16", "0x10", "1_000", "\u0661\u0666"]
BAD += ["\uff11\uff16", "true", "12345678901", "00000000016"]
OUT_OF_RANGE = [
    ("per_worker_mib", "0"),
    ("per_worker_mib", "15"),
    ("per_worker_mib", "1048577"),
    ("reserve_mib", "1048577"),
    ("max_recommended_slots", "0"),
    ("max_recommended_slots", "1025"),
]


def refused_at(found: Any, name: str) -> None:
    assert found.status == 422, found.data
    error = found.data["error"]
    assert error["code"] == "validation_error"
    assert ["query", name] in [list(d["loc"]) for d in error["details"]]


def test_each_bad_query_is_refused_where_it_is(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        cases = [(name, value) for name in PARAMS for value in BAD] + OUT_OF_RANGE
        for name, value in cases:
            refused_at(await c.request("GET", f"/headroom?{urlencode({name: value})}"), name)
        for name in ("bogus", "swapout_mib_per_s", "pool"):
            refused_at(await c.request("GET", f"/headroom?{name}=1"), name)
        for name in PARAMS:
            refused_at(await c.request("GET", f"/headroom?{name}=64&{name}=64"), name)

    run(tmp_path, scenario)


def test_tokens_guard_the_route(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("GET", "/headroom")).status == 401
        assert (await c.request("GET", "/headroom", token="w" * 24)).status == 401
        assert (await c.request("GET", "/headroom?bogus=1")).status == 401
        assert (await c.request("GET", "/headroom", token=READ)).status == 200
        assert (await c.request("GET", "/headroom", token=MUTATE)).status == 200

    run(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


def test_asking_reads_without_a_sweep_and_changes_nothing(tmp_path: Path) -> None:
    host = Host()

    async def scenario(c: AsgiClient) -> None:
        await asyncio.sleep(0.5)
        before = host.reads
        first = await headroom(c)
        for _ in range(20):
            assert timeless(await headroom(c)) == timeless(first)
        assert host.reads == before
        assert (await c.request("GET", "/reservations")).data == []
        assert (await c.request("GET", "/leases")).data == []

    run(tmp_path, scenario, host=host, daemon={"sweep_interval_s": 600.0})


def guarded(guard: HostGuard | ThrashGuard) -> Callable[[Components, DaemonConfig], Components]:
    return lambda components, _: replace(components, guard=guard)


def mac_guard(mac: Mac, programs: Programs) -> Callable[[Components, DaemonConfig], Components]:
    def wired(components: Components, config: DaemonConfig) -> Components:
        return replace(components, guard=HostGuard(mac, programs, config.advanced))

    return wired


def test_the_guard_of_macos(tmp_path: Path) -> None:
    mac = Mac()
    calm = reading()
    limit = calm.segments_limit
    cases: list[tuple[Any, str, str]] = [
        (calm, "active_reservations", "scale_up"),
        (reading(level="warning"), "memory_pressure", "hold"),
        (reading(level="warning", swapfiles=1000), "memory_pressure", "hold"),
        (reading(level="critical"), "memory_pressure", "scale_down"),
        (reading(segments_used=limit), "memory_pressure", "hold"),
        (reading(swapfiles=1000), "swap", "hold"),
        (reading(vm_free=0), "swap", "hold"),
        (ProbeError("cannot run sysctl"), "telemetry_unavailable", "hold"),
    ]

    async def scenario(c: AsgiClient) -> None:
        await reserve(c)
        for now, factor, action in cases:
            mac.now = now
            found = await headroom(c)
            assert (found["limiting_factor"], found["scale_action"]) == (factor, action), now
        mac.now = reading(level="warning")
        assert "memory pressure" in (await headroom(c))["reason"]
        await change(c, macos_refuse_at_critical=False, macos_refuse_at_warning=False)
        mac.now = reading(level="critical", swapfiles=1000)
        found = await headroom(c)
        assert (found["limiting_factor"], found["scale_action"]) == ("swap", "hold")
        await change(c, macos_guard=False)
        found = await headroom(c)
        assert (found["scale_action"], found["limiting_factor"]) == (
            "scale_up",
            "active_reservations",
        )

    run(tmp_path, scenario, wired=mac_guard(mac, Programs()))


def test_other_heavy_programs_are_the_guard(tmp_path: Path) -> None:
    mac = Mac()
    total = reading().mem_total
    programs = Programs(ProgramUsage(name="other", rss_bytes=total, processes=2))

    async def scenario(c: AsgiClient) -> None:
        assert brief(await headroom(c)) == ("guard_active", "hold", 0, 0)

    run(
        tmp_path,
        scenario,
        wired=mac_guard(mac, programs),
        advanced={"heavy_watch": True, "heavy_enforce": True},
    )


class Psi:
    def __init__(self) -> None:
        self.some = 0.0
        self.full = 0.0
        self.broken = False

    def read_memory_pressure(self) -> MemoryPressure:
        if self.broken:
            raise ProbeError("cannot read pressure")

        def line(value: float) -> PressureStall:
            return PressureStall(avg10=value, avg60=0.0, avg300=0.0, total_us=0)

        return MemoryPressure(some=line(self.some), full=line(self.full))

    def read_refaults(self) -> RefaultCounters:
        return RefaultCounters(workingset_refault_anon=0, workingset_refault_file=0, pgmajfault=0)


def test_the_thrash_guard(tmp_path: Path) -> None:
    psi = Psi()

    async def scenario(c: AsgiClient) -> None:
        await reserve(c)
        assert (await headroom(c))["scale_action"] == "scale_up"
        psi.some = 90.0
        assert brief(await headroom(c)) == ("memory_pressure", "hold", 0, 1)
        psi.full = 90.0
        assert brief(await headroom(c)) == ("memory_pressure", "scale_down", 0, 0)
        psi.broken = True
        assert brief(await headroom(c)) == ("telemetry_unavailable", "hold", 0, 1)

    run(tmp_path, scenario, wired=guarded(ThrashGuard(psi, psi)))


class Refaults(Psi):
    count = 0

    def read_refaults(self) -> RefaultCounters:
        return RefaultCounters(
            workingset_refault_anon=0, workingset_refault_file=self.count, pgmajfault=0
        )


@pytest.mark.parametrize("asked", [False, True])
def test_asking_does_not_change_what_the_next_admission_is_told(
    tmp_path: Path, asked: bool
) -> None:
    psi, now = Refaults(), [0]
    guard = ThrashGuard(psi, psi, clock=lambda: now[0])

    async def scenario(c: AsgiClient) -> None:
        guard.check()
        now[0], psi.count = 10**9, 120_000
        if asked:
            assert brief(await headroom(c)) == ("memory_pressure", "hold", 0, 0)
        now[0] = 2 * 10**9
        made = await c.request("POST", "/reservations", {"size": "1GiB", "owner": OWNER})
        assert (made.status, made.data["error"]["code"]) == (503, "memory_thrashing")

    run(tmp_path, scenario, wired=guarded(guard))


def test_a_look_at_the_guard_of_macos_keeps_the_base_of_its_rate() -> None:
    mac, now = Mac(), [0]
    guard = HostGuard(mac, Programs(), clock=lambda: now[0])

    def swapouts(*, peek: bool) -> tuple[str, float | None]:
        found = next(s for s in guard.check(peek=peek).signals if s.name == "swapouts")
        return found.state, found.value

    mac.now = reading(swapped_out_bytes=0)
    assert swapouts(peek=True) == ("unknown", None)
    assert swapouts(peek=False) == ("unknown", None)
    now[0], mac.now = 10**9, reading(swapped_out_bytes=240 * MIB)
    assert swapouts(peek=True) == ("refusing", 240 * MIB)
    now[0] = 2 * 10**9
    assert swapouts(peek=True) == ("refusing", 120 * MIB)
    assert swapouts(peek=False) == ("refusing", 120 * MIB)


@pytest.mark.parametrize("full", [0.0, 90.0])
def test_the_errors_of_a_guard_are_not_quoted(tmp_path: Path, full: float) -> None:
    class Broken(Psi):
        def read_refaults(self) -> RefaultCounters:
            raise ProbeError("cannot read /private/counters")

    psi = Broken()
    psi.full = full

    async def scenario(c: AsgiClient) -> None:
        found = await headroom(c)
        assert found["recommended_additional_workers"] == 0
        assert "private" not in found["reason"]
        assert ("psi.full.avg10=90" in found["reason"]) == bool(full)

    run(tmp_path, scenario, wired=guarded(ThrashGuard(psi, psi)))


def test_the_errors_of_the_guard_of_macos_are_not_quoted(tmp_path: Path) -> None:
    mac = Mac()
    mac.now = reading(level=None, errors={"level": "cannot read /private/level"})

    async def scenario(c: AsgiClient) -> None:
        found = await headroom(c)
        assert brief(found) == ("telemetry_unavailable", "hold", 0, 0)
        assert "memory pressure: cannot be read" in found["reason"]
        assert "private" not in found["reason"]

    run(tmp_path, scenario, wired=mac_guard(mac, Programs()))


class System:
    def __init__(self) -> None:
        self.level: PressureLevel | None = "normal"
        self.entered = threading.Event()
        self.go = threading.Event()
        self.go.set()

    def read_system_pressure(self) -> SystemPressure:
        self.entered.set()
        assert self.go.wait(10)
        if self.level is None:
            raise ProbeError("no pressure level")
        return SystemPressure(level=self.level, available_percent=50)


def pressured(system: System) -> Callable[[Components, DaemonConfig], Components]:
    return lambda components, _: replace(components, pressure=system)


def test_the_pressure_the_system_reports(tmp_path: Path) -> None:
    system = System()

    async def scenario(c: AsgiClient) -> None:
        await reserve(c)
        assert (await headroom(c))["scale_action"] == "scale_up"
        system.level = "warning"
        assert brief(await headroom(c)) == ("memory_pressure", "hold", 0, 1)
        system.level = "critical"
        assert brief(await headroom(c)) == ("memory_pressure", "scale_down", 0, 0)
        system.level = None
        assert brief(await headroom(c)) == ("telemetry_unavailable", "hold", 0, 1)

    run(tmp_path, scenario, wired=pressured(system))


def test_the_ledger_is_read_after_the_guard_answered(tmp_path: Path) -> None:
    system = System()

    async def scenario(c: AsgiClient) -> None:
        system.go.clear()
        asked = asyncio.create_task(headroom(c))
        assert await asyncio.to_thread(system.entered.wait, 10)
        await reserve(c)
        system.go.set()
        assert (await asked)["active_workers"] == 1

    run(tmp_path, scenario, wired=pressured(system))


def test_no_components_is_an_unreadable_guard(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        runtime = c.app.state.runtime
        kept = runtime.components
        runtime.components = None
        try:
            assert brief(await headroom(c)) == ("telemetry_unavailable", "hold", 0, 0)
        finally:
            runtime.components = kept

    run(tmp_path, scenario)


def unknown(found: Mapping[str, Any]) -> None:
    assert brief(found)[:3] == ("telemetry_unavailable", "hold", 0)
    assert found["available_headroom_mib"] is None
    assert found["shortfall_mib"] == 0


def test_a_failed_sweep_is_unknown_and_shows_no_path(tmp_path: Path) -> None:
    host = Host()
    secret = tmp_path / "private" / "meminfo"

    async def scenario(c: AsgiClient) -> None:
        host.fail = f"cannot read {secret}"
        await swept(host)
        found = await headroom(c)
        unknown(found)
        assert str(secret) not in found["reason"]
        assert str(tmp_path) not in found["reason"]
        host.fail = None
        await swept(host)
        assert (await headroom(c))["scale_action"] == "scale_up"

    run(tmp_path, scenario, host=host)


@pytest.mark.parametrize("age", [None, 1e9])
def test_a_stale_or_missing_sweep_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age: float | None
) -> None:
    async def scenario(c: AsgiClient) -> None:
        orch = c.app.state.runtime.orchestrator
        monkeypatch.setattr(orch, "sweep_age_s", lambda: age)
        found = await headroom(c)
        unknown(found)
        assert found["observed_age_s"] == age

    run(tmp_path, scenario)


def test_the_age_that_is_judged_is_the_age_that_is_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        runtime = c.app.state.runtime
        limit = runtime.sweep_max_age_s
        ages = iter([limit - 0.001, limit + 0.001, limit + 0.002])
        monkeypatch.setattr(runtime.orchestrator, "sweep_age_s", lambda: next(ages))
        found = await headroom(c)
        assert (found["scale_action"], found["observed_age_s"] <= limit) == ("scale_up", True)

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    ("changes", "factor"),
    [
        ({"inconsistent": "a row does not fit"}, "telemetry_unavailable"),
        ({"draining": True}, "admission_closed"),
    ],
)
def test_an_inconsistent_store_and_a_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], factor: str
) -> None:
    async def scenario(c: AsgiClient) -> None:
        orch = c.app.state.runtime.orchestrator
        real = orch.status
        monkeypatch.setattr(orch, "status", lambda: replace(real(), **changes))
        assert brief(await headroom(c)) == (factor, "hold", 0, 0)

    run(tmp_path, scenario)


def test_a_switch_holds_the_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(c: AsgiClient) -> None:
        ledger = c.app.state.runtime.orchestrator.ledger
        monkeypatch.setattr(ledger, "locked_pools", lambda **_: {"unified": "x"})
        assert brief(await headroom(c)) == ("active_reservations", "hold", 0, 0)

    run(tmp_path, scenario)


def test_a_closed_daemon(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("POST", "/drain", {"close": True})).status == 200
        found = await headroom(c)
        assert brief(found) == ("admission_closed", "hold", 0, 0)
        assert re.search("clos|drain", found["reason"])

    run(tmp_path, scenario)


def test_a_host_of_vram_only_never_scales_up(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        found = await headroom(c)
        unknown(found)
        assert "no host memory pool" in found["reason"]

    run(tmp_path, scenario, kind="vram")


def test_the_mcp_tool_answers_like_http(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        await reserve(c)
        for arguments in ({}, {"per_worker_mib": 2048, "reserve_mib": 0}):
            result = await tool(c, arguments)
            assert not result.get("isError"), result
            over_http = await headroom(c, **arguments)
            assert timeless(result["structuredContent"]) == timeless(over_http)
        for bad in (
            {"bogus": 1},
            {"per_worker_mib": "2048"},
            {"per_worker_mib": 15},
            {"reserve_mib": -1},
            {"max_recommended_slots": 1.5},
            {"max_recommended_slots": True},
        ):
            assert (await tool(c, bad)).get("isError") is True, bad

    run(tmp_path, scenario)


def test_the_tool_is_listed_after_get_status_for_read_tokens(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        tools = (await c.request("POST", "/mcp", body, token=READ)).data["result"]["tools"]
        names = [t["name"] for t in tools]
        assert names[names.index("get_status") + 1] == TOOL
        found = tools[names.index(TOOL)]
        assert set(found["inputSchema"]["properties"]) == set(PARAMS)
        assert found["annotations"]["readOnlyHint"] is True
        for word in ("reserve_memory", "scale_action", "active_workers"):
            assert word in found["description"]
        call = {"name": TOOL, "arguments": {}}
        body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call}
        result = (await c.request("POST", "/mcp", body, token=READ)).data["result"]
        assert not result.get("isError")

    run(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


def test_no_link_carries_the_route() -> None:
    assert operation("GET", "/headroom") is None
    assert operation("POST", "/headroom") is None


def cli(
    c: AsgiClient, monkeypatch: pytest.MonkeyPatch
) -> tuple[Callable[..., Awaitable[Result]], list[str]]:
    loop = asyncio.get_running_loop()
    sent: list[str] = []

    def request(
        _: BallastClient, method: str, path: str, body: object = None, **__: object
    ) -> ApiResponse:
        sent.append(f"{method} {path}")
        answered = asyncio.run_coroutine_threadsafe(c.request(method, path, body), loop)
        found = answered.result(20)
        return ApiResponse(found.status, found.data)

    monkeypatch.setattr(BallastClient, "request", request)

    async def invoke(*args: str) -> Result:
        command = ["headroom", *args, "--url", "http://127.0.0.1:1"]
        return await asyncio.to_thread(CliRunner().invoke, main, command)

    return invoke, sent


def test_the_cli_in_words_and_as_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host()

    async def scenario(c: AsgiClient) -> None:
        ballast, sent = cli(c, monkeypatch)
        done = await ballast("--json")
        assert done.exit_code == 0, done.output
        assert sent == ["GET /headroom"]
        assert timeless(json.loads(done.stdout)) == timeless(await headroom(c))
        done = await ballast()
        assert done.exit_code == 0, done.output
        first = done.output.splitlines()[0]
        assert re.search("scale[ _-]up", first, re.IGNORECASE)
        assert re.search(r"\b6\b", first)
        assert (await headroom(c))["reason"] in done.output
        sent.clear()
        done = await ballast("--per-worker-mib", "2048", "--json")
        assert json.loads(done.stdout)["recommended_additional_workers"] == 3
        assert sent == ["GET /headroom?per_worker_mib=2048"]
        done = await ballast("--reserve-mib", "0", "--max-recommended-slots", "2", "--json")
        found = json.loads(done.stdout)
        assert (found["reserve_mib"], found["max_recommended_slots"]) == (0, 2)
        assert "per_worker_mib" not in sent[-1]
        host.available = 512 * MIB
        await swept(host)
        done = await ballast()
        assert done.exit_code == 0, done.output
        assert re.search("scale[ _-]down", done.output.splitlines()[0], re.IGNORECASE)

    run(tmp_path, scenario, host=host)


@pytest.mark.parametrize(
    "args",
    [
        ["--per-worker-mib", "15"],
        ["--per-worker-mib", "1048577"],
        ["--reserve-mib", "-1"],
        ["--reserve-mib", "1.5"],
        ["--max-recommended-slots", "0"],
        ["--max-recommended-slots", "many"],
    ],
)
def test_the_cli_refuses_a_bad_value_itself(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def request(*_: object, **__: object) -> ApiResponse:
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(BallastClient, "request", request)
    done = CliRunner().invoke(main, ["headroom", *args, "--json", "--url", "http://127.0.0.1:1"])
    assert done.exit_code == 2, done.output
    assert json.loads(done.stdout)["error"]["code"] == "invalid_argument"
    done = CliRunner().invoke(main, ["headroom", *args, "--url", "http://127.0.0.1:1"])
    assert done.exit_code == 2
