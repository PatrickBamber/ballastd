"""The macOS guard and its settings in a running daemon: HTTP, MCP, CLI, configuration, log."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd.advancedsettings import SETTINGS, AdvancedSettings, AdvancedSettingsChange
from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.audit import listen
from ballastd.cli import _human_status, main
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import ProbeError
from ballastd.orchestrator.host_guard import HostGuard
from ballastd.probes.protocol import HostPressure, ProgramUsage
from ballastd.reservation import CgroupTarget, PidTarget
from ballastd.telemetry import read_records
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import parse, workload
from tests.test_host_guard import Programs, reading

PATH = "/settings/advanced"
DOCS = Path(__file__).parents[1] / "docs/reference/advanced-settings.md"


class Mac:
    """The pressure of a Mac that a test changes."""

    def __init__(self) -> None:
        self.now: HostPressure | Exception = reading()
        self.asked: list[bool] = []

    def read_host_pressure(self, *, details: bool = True) -> HostPressure:
        self.asked.append(details)
        if isinstance(self.now, Exception):
            raise self.now
        return self.now


class Processes:
    """Every process ID is that of a process."""

    def resolve_cgroup(self, path: str) -> CgroupTarget:
        raise AssertionError(path)

    def resolve_pid(self, pid: int) -> PidTarget:
        return PidTarget(pid=pid, start_time_ticks=1)

    def group_of(self, target: object) -> str | None:
        return None


def daemon(
    tmp_path: Path,
    mac: Mac,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    *,
    advanced: dict[str, Any] | None = None,
    driver: DriverKind = "fake",
    programs: Programs | None = None,
) -> None:
    config = parse(tmp_path, workload("one", 4), advanced=advanced or {})

    def factory(config: DaemonConfig, _: DriverKind) -> Components:
        guard = HostGuard(mac, programs or Programs(), config.advanced)
        return replace(build_components(config, "fake"), guard=guard, attributor=Processes())

    async def run() -> None:
        app = create_app(ServerSettings(config=config, driver=driver), components_factory=factory)
        async with running(app) as client:
            await scenario(client)

    asyncio.run(run())


async def reserve(c: AsgiClient) -> Any:
    return await c.request("POST", "/reservations", {"size": "1GiB", "owner": "cli-someone"})


def test_pressure_refuses_leases_reservations_and_plans_but_no_release(tmp_path: Path) -> None:
    mac = Mac()

    async def scenario(c: AsgiClient) -> None:
        held = (await reserve(c)).data
        mac.now = reading(level="critical", segments_used=1_000_000, swapfiles=12)
        refused = await reserve(c)
        assert refused.status == 503
        assert refused.data["error"]["code"] == "memory_thrashing"
        assert "compressor segments in use 100%" in refused.data["error"]["message"]
        lease = await c.request("POST", "/leases", {"workload": "one", "owner": "someone"})
        assert lease.status == 503
        plan = (await c.request("POST", "/plan", {"workload": "one"})).data
        assert plan["feasible"] is False
        assert plan["thrashing"] is True
        status = (await c.request("GET", "/status")).data
        assert status["psi"]["enabled"] is True
        assert status["psi"]["level"] == "critical"
        assert status["pressure_guard"]["refusing"] is True
        name = held.get("reservation_id") or held["reservation"]["reservation_id"]
        freed = await c.request("DELETE", f"/reservations/{name}", {"owner": "cli-someone"})
        assert freed.status == 200
        mac.now = reading()
        assert (await reserve(c)).status in (200, 201)

    daemon(tmp_path, mac, scenario)


def test_only_the_crash_log_asks_for_figures_that_decide_nothing(tmp_path: Path) -> None:
    mac = Mac()
    mac.now = reading(mem_available=5 * 2**30, compressor_bytes=2**30)

    async def scenario(c: AsgiClient) -> None:
        while True not in mac.asked:
            await asyncio.sleep(0.01)
        mac.asked.clear()
        assert (await reserve(c)).status in (200, 201)
        assert (await c.request("GET", "/status")).status == 200
        assert mac.asked == [False, False, False]

    daemon(tmp_path, mac, scenario, driver="process")
    samples = [r for r in read_records(tmp_path / "state" / "telemetry") if r["kind"] == "sample"]
    assert samples[0]["mem_available_bytes"] == 5 * 2**30
    assert samples[0]["compressor_bytes"] == 2**30


def test_an_unreadable_mac_refuses_and_says_so(tmp_path: Path) -> None:
    mac = Mac()

    async def scenario(c: AsgiClient) -> None:
        mac.now = ProbeError("cannot run /usr/sbin/sysctl")
        assert (await reserve(c)).status == 503
        guard = (await c.request("GET", "/status")).data["pressure_guard"]
        assert guard["signals"][0]["state"] == "error"
        mac.now = reading(swap_used=None, errors={"swap": "malformed"})
        assert "malformed" in (await reserve(c)).data["error"]["message"]

    daemon(tmp_path, mac, scenario)


def test_a_change_applies_at_once_over_http_and_mcp(tmp_path: Path) -> None:
    mac = Mac()
    mac.now = reading(level="warning", vm_free=9 * 2**30)

    async def scenario(c: AsgiClient) -> None:
        assert (await reserve(c)).status == 503
        done = await c.request("POST", PATH, {"macos_refuse_at_warning": False})
        assert done.status == 200
        assert (await reserve(c)).status in (200, 201)
        call = {"name": "set_advanced_settings", "arguments": {"macos_vm_free_bytes": 10 * 2**30}}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        result = (await c.request("POST", "/mcp", body)).data["result"]
        assert not result.get("isError")
        assert "free disk space for swap" in (await reserve(c)).data["error"]["message"]
        assert (await c.request("POST", PATH, {"macos_guard": False})).status == 200
        assert (await reserve(c)).status in (200, 201)
        assert (await c.request("GET", "/status")).data["pressure_guard"]["enforced"] is False

    daemon(tmp_path, mac, scenario)


def test_limits_of_the_file_and_saved_ones_hold_from_the_first_admission(tmp_path: Path) -> None:
    mac = Mac()
    mac.now = reading(swapfiles=3)

    async def refused(c: AsgiClient) -> None:
        assert (await reserve(c)).status == 503
        assert (await c.request("POST", PATH, {"macos_swapfiles": 4})).status == 200

    async def admitted(c: AsgiClient) -> None:
        assert (await reserve(c)).status in (200, 201)
        rows = (await c.request("GET", PATH)).data["settings"]
        row = next(r for r in rows if r["name"] == "macos_swapfiles")
        assert (row["value"], row["source"], row["fallback"]) == (4, "saved", 3)

    daemon(tmp_path, mac, refused, advanced={"macos_swapfiles": 3})
    daemon(tmp_path, mac, admitted, advanced={"macos_swapfiles": 3})


def test_every_row_goes_round_at_both_ends_of_its_range_and_not_beyond(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for name, each in SETTINGS.items():
            if each.unit in ("choice", "folder"):
                continue
            ends = (False, True) if each.unit == "switch" else (each.low, each.high)
            for value in ends:
                done = await c.request("POST", PATH, {name: value})
                assert done.status == 200, name
                row = next(r for r in done.data["settings"] if r["name"] == name)
                assert row["value"] == value
                assert row["unit"] == each.unit
            if each.unit != "switch":
                for beyond in (each.low - 1, each.high + 1):
                    assert (await c.request("POST", PATH, {name: beyond})).status == 422, name
            assert (await c.request("POST", PATH, {name: None})).status == 200

    daemon(tmp_path, Mac(), scenario)


def test_models_and_rows_name_the_same_settings_with_the_same_defaults() -> None:
    assert set(AdvancedSettingsChange.model_fields) == set(SETTINGS)
    assert AdvancedSettings().model_dump() == {n: s.default for n, s in SETTINGS.items()}
    with pytest.raises(ValidationError):
        AdvancedSettings.model_validate({"macos_segments_percent": 101.0})


def test_the_reference_has_a_row_for_every_setting() -> None:
    text = DOCS.read_text(encoding="utf-8")
    for name in SETTINGS:
        assert re.search(rf"^\| `{name}` \|", text, re.MULTILINE), name


def test_the_cli_takes_numbers_shares_and_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    def call(_: BallastClient, method: str, path: str, body: Any = None) -> Any:
        sent.append(body)
        return {
            "settings": [
                {
                    "name": name,
                    "value": each.default,
                    "minimum": each.low,
                    "maximum": each.high,
                    "unit": each.unit,
                    "choices": each.choices,
                    "source": "default",
                }
                for name, each in SETTINGS.items()
            ],
            "problem": None,
        }

    monkeypatch.setattr(BallastClient, "call", call)

    def ballast(*args: str) -> tuple[int, str]:
        done = CliRunner().invoke(main, ["advanced", *args, "--url", "http://127.0.0.1:1"])
        return done.exit_code, done.output

    changes = ("macos_segments_percent=62.5", "macos_swapfiles=4", "macos_vm_free_bytes=16GiB")
    code, shown = ballast("set", *changes, "heavy_watch=on", "telemetry_interval_s=5")
    assert code == 0
    assert sent[-1] == {
        "macos_segments_percent": 62.5,
        "macos_swapfiles": 4,
        "macos_vm_free_bytes": 16 * 2**30,
        "heavy_watch": True,
        "telemetry_interval_s": 5,
    }
    assert "60%" in shown
    assert "100MiB" in shown
    for bad in ("macos_segments_percent=101", "macos_swapfiles=1.5", "macos_swapfiles=many"):
        assert ballast("set", bad)[0] == 2


def test_status_in_words(tmp_path: Path) -> None:
    mac = Mac()

    async def scenario(c: AsgiClient) -> None:
        calm = _human_status((await c.request("GET", "/status")).data)
        assert "pressure guard: macOS, on" in calm
        assert "compressor segments in use: 10.0%, refuses from 60.0% [ok]" in calm
        assert "free disk space for swap: 24.00GiB, refuses below 8.00GiB [ok]" in calm
        assert "guard disabled" not in calm
        mac.now = reading(level="critical")
        assert "REFUSING new work: macOS reports memory pressure (critical)" in _human_status(
            (await c.request("GET", "/status")).data
        )

    daemon(tmp_path, mac, scenario)


def test_the_crash_log_has_the_figures_and_the_refusal_and_no_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac = Mac()
    monkeypatch.setattr("ballastd.api.runtime.concrete_cgroup_parent", lambda _: "/ballast")

    async def scenario(c: AsgiClient) -> None:
        mac.now = reading(level="critical")
        for _ in range(3):
            assert (await reserve(c)).status == 503
        mac.now = reading()
        assert (await reserve(c)).status in (200, 201)

    daemon(tmp_path, mac, scenario, advanced={"telemetry_interval_s": 1.0}, driver="process")
    files = list(tmp_path.rglob("host*.jsonl"))
    assert files
    records = read_records(files[0].parent)
    kinds = [r["kind"] for r in records]
    assert (kinds[0], kinds[-1]) == ("start", "stop")
    assert "sample" in kinds
    refusals = [r for r in records if r.get("event") == "guard.refuse"]
    assert len(refusals) == 1
    assert "cli-someone" not in json.dumps(records)
    assert "cli-someone" not in files[0].read_text(encoding="utf-8")


def test_each_refusal_by_the_cap_of_programs_is_told_and_so_is_its_end(tmp_path: Path) -> None:
    mac = Mac()
    big = ProgramUsage(name="llama-server", rss_bytes=12 * 2**30, processes=1)
    small = ProgramUsage(name="vim", rss_bytes=1, processes=1)
    others = Programs(big)
    told: list[tuple[str, object]] = []

    async def scenario(c: AsgiClient) -> None:
        for found, refused in ((big, True), (big, True), (small, False), (big, True)):
            others.programs = (found,)
            assert ((await reserve(c)).status == 503) is refused

    def heard(event: str, fields: Mapping[str, object]) -> None:
        if event.startswith("guard."):
            told.append((event, fields.get("signals")))

    stop = listen(heard)
    try:
        limits = {"heavy_watch": True, "heavy_enforce": True, "telemetry_interval_s": 3600}
        daemon(tmp_path, mac, scenario, advanced=limits, programs=others)
    finally:
        stop()
    assert told == [
        ("guard.refuse", "processes"),
        ("guard.clear", None),
        ("guard.refuse", "processes"),
    ]


def test_a_process_that_was_just_reserved_is_no_other_program(tmp_path: Path) -> None:
    others = Programs(ProgramUsage(name="vim", rss_bytes=1, processes=1))

    async def scenario(c: AsgiClient) -> None:
        body = {"size": "1GiB", "owner": "cli-someone", "pid": 4242}
        made = await c.request("POST", "/reservations", body)
        assert made.status in (200, 201)
        await reserve(c)
        assert others.managed == {4242}

    limits = {"heavy_watch": True, "telemetry_interval_s": 3600}
    daemon(tmp_path, Mac(), scenario, advanced=limits, programs=others)
