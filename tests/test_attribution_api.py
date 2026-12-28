"""Attributed reservations, browser protection and sweep telemetry over HTTP, MCP and CLI."""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import ballastd.cli as cli_module
from ballastd import hostos, transientscope
from ballastd.api.auth import AuthConfig, browser_refusal
from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.cli import main
from ballastd.config import DaemonConfig, DriverKind
from ballastd.drivers.fake import FakeDriver
from ballastd.errors import BenchFailed, ProbeError
from ballastd.hostos import local_boot_id
from ballastd.orchestrator.attribution import HostAttributor
from ballastd.probes import CgroupV2Probe
from tests.asgi import AsgiClient, running
from tests.test_api import MUTATE, READ, make_config, run_app
from tests.test_clientconf import (
    STATUS,
    Stub,
    _pool_status,
    _reservation,
    _status_with,
    stub,
    xdg,
)
from tests.test_orchestrator_harness import BOOT, OTHER_BOOT
from tests.test_unified_usage import GIB, JOB, SPARK, SparkHost, spark

__all__ = ["spark", "stub", "xdg"]  # fixtures

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs a shell script")
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd scopes")

Scenario = Callable[[AsgiClient], Awaitable[None]]


def run_spark(tmp_path: Path, spark: SparkHost, scenario: Scenario, **daemon: Any) -> None:
    """The real app on the simulated Spark (only the workload driver is fake)."""

    def components(_config: DaemonConfig, _driver: DriverKind) -> Components:
        return Components(
            FakeDriver(boot_id=BOOT),
            spark.sweeper(),
            spark.groups,
            BOOT,
            attributor=HostAttributor(spark.groups),
        )

    config = make_config(tmp_path)
    config = config.model_copy(
        update={"topology": SPARK, "daemon": config.daemon.model_copy(update=daemon)}
    )
    settings = ServerSettings(config=config, driver="fake")

    async def go() -> None:
        async with running(create_app(settings, components_factory=components)) as client:
            await scenario(client)

    asyncio.run(go())


async def fresh_pool(c: AsgiClient) -> dict[str, Any]:
    """The pool after a new sweep (planning takes one)."""
    await c.request("POST", "/plan", {"workload": "small"})
    (pool,) = (await c.request("GET", "/status")).data["pools"]
    assert isinstance(pool, dict)
    return pool


# -- attribution over HTTP and MCP -------------------------------------------------------------


def test_attribution_removes_the_double_count(tmp_path: Path, spark: SparkHost) -> None:
    async def scenario(c: AsgiClient) -> None:
        body = {"bytes": 40 * GIB, "owner": "me"}
        made = (await c.request("POST", "/reservations", body)).data["reservation"]
        rid = made["reservation_id"]
        assert (made["attribution"], made["usage_bytes"]) == ("unattributed", None)
        assert made["debt_bytes"] == 40 * GIB
        spark.set(JOB, anon=10 * GIB, gpu=20 * GIB)
        pool = await fresh_pool(c)
        assert pool["observed_available_bytes"] == spark.free()
        assert pool["reservation_debt_bytes"] == 40 * GIB
        assert pool["unattributed_reserved_bytes"] == 40 * GIB

        named = await c.request(
            "POST",
            f"/reservations/{rid}/attribution",
            {"owner": "me", "cgroup": JOB, "boot_id": BOOT},
        )
        assert named.status == 200, named.data
        assert (named.data["attribution"], named.data["cgroup"]) == ("cgroup", JOB)
        pool = await fresh_pool(c)
        assert pool["reserved_bytes"] == 40 * GIB
        assert pool["reservation_debt_bytes"] == 10 * GIB
        assert pool["unattributed_reserved_bytes"] == 0
        assert pool["headroom_bytes"] == spark.free() - 10 * GIB
        assert (
            pool["observed_headroom_bytes"] - pool["reservation_debt_bytes"]
            == (pool["headroom_bytes"])
        )
        assert pool["admissible_bytes"] == pool["headroom_bytes"] - pool["floor_bytes"]
        (listed,) = (await c.request("GET", "/reservations")).data
        assert (listed["usage_bytes"], listed["debt_bytes"]) == (30 * GIB, 10 * GIB)

    run_spark(tmp_path, spark, scenario)


def test_target_at_creation_over_http_and_mcp(tmp_path: Path, spark: SparkHost) -> None:
    pid = spark.set(JOB, gpu=2 * GIB).pid

    async def scenario(c: AsgiClient) -> None:
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "reserve_memory",
                "arguments": {"size": "3GiB", "owner": "me", "pid": pid},
            },
        }
        reply = (await c.request("POST", "/mcp", call)).data["result"]
        assert not reply["isError"], reply
        made = reply["structuredContent"]["reservation"]
        assert (made["attribution"], made["pid"], made["cgroup"]) == ("pid", pid, None)
        assert (await fresh_pool(c))["reservation_debt_bytes"] == GIB
        twice = await c.request(
            "POST", "/reservations", {"bytes": GIB, "owner": "you", "cgroup": JOB}
        )
        assert twice.status == 422  # it holds the process reserved above
        assert "counted twice" in twice.data["error"]["message"]
        elsewhere = await c.request(
            "POST",
            "/reservations",
            {"bytes": GIB, "owner": "me", "cgroup": JOB, "boot_id": OTHER_BOOT},
        )
        assert elsewhere.status == 422
        assert elsewhere.data["error"]["code"] == "invalid_reservation"

    run_spark(tmp_path, spark, scenario)


@pytest.mark.parametrize(
    "extra",
    [
        {"cgroup": "/a", "pid": 1},
        {"cgroup": "relative"},
        {"cgroup": "/a/../b"},
        {"cgroup": "/"},
        {"pid": 0},
        {"pid": "12"},
        {"pid": True},
        {"boot_id": "nope", "pid": 1},
        {"pids": [1]},
    ],
)
def test_malformed_targets_are_rejected(tmp_path: Path, extra: dict[str, Any]) -> None:
    async def scenario(c: AsgiClient) -> None:
        create = await c.request("POST", "/reservations", {"bytes": 1, "owner": "o", **extra})
        assert create.status == 422, create.data
        later = await c.request("POST", "/reservations/x/attribution", {"owner": "o", **extra})
        assert later.status == 422, later.data
        nothing = await c.request("POST", "/reservations/x/attribution", {"owner": "o"})
        assert nothing.status == 422

    run_app(tmp_path, scenario)


def test_a_host_that_cannot_measure_says_so(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        body = {"bytes": GIB, "owner": "o"}
        refused = await c.request("POST", "/reservations", {**body, "cgroup": "/x"})
        assert refused.status == 422
        assert "cannot measure" in refused.data["error"]["message"]
        assert (await c.request("GET", "/reservations")).data == []

    run_app(tmp_path, scenario)


def test_attribution_needs_the_mutate_scope(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        path, body = "/reservations/x/attribution", {"owner": "o", "pid": 1}
        assert (await c.request("POST", path, body)).status == 401
        assert (await c.request("POST", path, body, token=READ)).status == 403
        assert (await c.request("POST", path, body, token=MUTATE)).status in {404, 422}

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


@pytest.mark.linux
def test_process_daemon_measures_unified_memory(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config = config.model_copy(
        update={"daemon": config.daemon.model_copy(update={"cgroup_parent": "/ballast"})}
    )
    assert config.topology.is_unified
    parts = build_components(config, "process")
    assert parts.attributor is not None
    assert getattr(parts.sweeper, "_shared_gpus", None) is not None


# -- requests a web page could cause -----------------------------------------------------------

MUTATING = [
    ("POST", "/drain", {}),
    ("POST", "/leases", {"workload": "small", "owner": "o"}),
    ("POST", "/leases/x/renew", {"owner": "o"}),
    ("DELETE", "/leases/x", {"owner": "o"}),
    ("POST", "/workloads/x/stop", {}),
    ("POST", "/profiles/small/activate", {"owner": "o"}),
    ("POST", "/reservations", {"bytes": 1, "owner": "o"}),
    ("POST", "/mcp/session", {"boot_id": "that of this host"}),
    ("POST", "/mcp/reservations", {"session": "0" * 32, "request": {"bytes": 1, "owner": "o"}}),
    ("POST", "/reservations/x/renew", {"owner": "o"}),
    ("POST", "/reservations/x/attribution", {"owner": "o", "pid": 1}),
    ("DELETE", "/reservations/x", {"owner": "o"}),
    ("POST", "/plan", {"workload": "small"}),
    ("POST", "/optimise/plan", {}),
    ("POST", "/optimise/auto", {"mode": "balanced"}),
    ("POST", "/optimise/settings", {"cooldown_s": 60}),
    ("POST", "/settings/advanced", {"commit_guard": True}),
    ("POST", "/optimise/apply", {"plan_id": "opt-x"}),
    ("POST", "/bench", {}),
    ("POST", "/tune/plan", {}),
    (
        "POST",
        "/tune/apply",
        {"run_id": "bench-20260101T000000Z-00000000", "plan_id": "tune-0000000000000000"},
    ),
    ("POST", "/ownership", {"detect": True}),
    ("POST", "/placement", {"environment": "local", "workload": "small"}),
    ("POST", f"/environments/{'a' * 64}/drain", {}),
    ("DELETE", f"/environments/{'a' * 64}/leases", {"owner": "o"}),
    ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}),
    ("POST", "/sign-in", {}),
    ("POST", "/sign-in/claim", {}),
    ("POST", "/sign-in/redeem", {}),
    ("POST", "/sign-in/end", {}),
    ("POST", "/sign-in/x/approve", {"number": "000000"}),
    ("DELETE", "/sign-in/x", {}),
    ("POST", "/phone-pairing", {"access": "read"}),
    ("DELETE", "/phone-pairing/x", {}),
    ("POST", "/links/invitation", {"host": "127.0.0.1", "port": 1}),
    ("DELETE", "/links/invitation", {}),
    ("POST", "/links/targets", {"invitation": "x", "name": "x"}),
    ("DELETE", f"/links/targets/{'a' * 64}", {}),
    ("POST", f"/links/dashboards/{'a' * 64}/approve", {"access": "read"}),
    ("POST", f"/links/dashboards/{'a' * 64}/refuse", {}),
    ("DELETE", f"/links/dashboards/{'a' * 64}", {}),
    ("POST", f"/links/targets/{'a' * 64}/share-back", {"access": "read"}),
    ("DELETE", f"/links/machines/{'a' * 64}", {}),
    ("POST", "/links/preferences", {"machine": "local", "preference": "normal"}),
    ("POST", "/links/introductions", {"a": "a" * 64, "b": "b" * 64}),
    ("POST", f"/links/proposals/p-{'a' * 16}/approve", {}),
    ("POST", f"/links/proposals/p-{'a' * 16}/refuse", {}),
    ("POST", "/settings/guard", {"max_guarded": 1}),
    ("POST", "/guard/tickets", {"waiter": "a" * 32}),
    ("POST", f"/guard/tickets/grd-{'a' * 16}/renew", {}),
    ("DELETE", f"/guard/tickets/grd-{'a' * 16}", {}),
]


def test_the_list_above_is_complete(tmp_path: Path) -> None:
    settings = ServerSettings(
        config=make_config(tmp_path), driver="fake", links_dir=tmp_path / "links"
    )
    app = create_app(settings)
    routes = {
        (method, getattr(route, "path", ""))
        for route in app.routes
        for method in getattr(route, "methods", None) or ()
    } | {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()  # also those of included routers
        for method in methods
    }
    routes = {(m, p) for m, p in routes if m not in {"GET", "HEAD", "OPTIONS"}}

    def matches(path: str, template: str) -> bool:
        a, b = path.split("/"), template.split("/")
        return len(a) == len(b) and all(
            y.startswith("{") or x == y for x, y in zip(a, b, strict=True)
        )

    uncovered = {
        (m, t) for m, t in routes if not any(m == mm and matches(p, t) for mm, p, _ in MUTATING)
    }
    assert {t for _, t in uncovered} <= {"/mcp"}  # /mcp itself answers 405 to other methods


@pytest.mark.parametrize("with_auth", [False, True])
def test_foreign_pages_cannot_change_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_auth: bool
) -> None:
    """``/mcp/session`` answers until its caller hangs up, so that caller has left already."""

    async def no_benchmark(*_: object) -> None:
        raise BenchFailed("not in this test")

    monkeypatch.setattr("ballastd.api.bench.Benchmarks.run", no_benchmark)
    for name in ("HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "user"))
    token = MUTATE if with_auth else None
    boot_id = local_boot_id()
    assert boot_id is not None
    requests = [
        (method, path, {"boot_id": boot_id} if path == "/mcp/session" else body)
        for method, path, body in MUTATING
    ]
    reached = {"/mcp/session": 200, "/mcp/reservations": 409}

    async def scenario(c: AsgiClient) -> None:
        leaving = AsgiClient(c.app)
        leaving.gone.set()
        for method, path, body in requests:
            for origin in (
                "https://evil.example",
                "null",
                "http://127.0.0.1.evil.example",
                "http://[",
            ):
                r = await c.request(method, path, body, token=token, headers={"origin": origin})
                assert (r.status, r.data["error"]["code"]) == (403, "forbidden"), (path, origin)
        assert (await c.request("GET", "/leases", token=token)).data == []
        for method, path, body in requests:
            caller = leaving if path == "/mcp/session" else c
            rebound = await caller.request(
                method, path, body, token=token, headers={"host": "evil.example:7433"}
            )
            # Any name may reach a daemon that asks for a token (e.g. through a proxy).
            assert (rebound.status == 403) is (not with_auth), path
            if with_auth and path in reached:
                assert rebound.status == reached[path], (path, rebound.body)

    auth = AuthConfig.from_tokens(mutate=[MUTATE]) if with_auth else None
    run_app(tmp_path, scenario, auth=auth)


def test_local_clients_are_unaffected(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for headers in (
            {},
            {"host": "127.0.0.1:7433"},
            {"host": "localhost"},
            {"host": "[::1]:7433"},
            {"host": "localhost:7433", "origin": "http://localhost:3000"},
        ):
            assert (await c.request("POST", "/drain", {}, headers=headers)).status == 200, headers
        c.server = ("/run/ballastd.sock", None)  # no browser can open a Unix socket
        assert (await c.request("POST", "/drain", {}, headers={"host": "ballast"})).status == 200
        evil = {"origin": "https://evil.example"}
        assert (await c.request("POST", "/drain", {}, headers=evil)).status == 403

    run_app(tmp_path, scenario)


def test_authentication_is_checked_first(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        headers = {"origin": "https://evil.example"}
        assert (await c.request("POST", "/drain", {}, headers=headers)).status == 401

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(mutate=[MUTATE]))


def test_browser_refusal_reasons() -> None:
    assert browser_refusal(None, None, auth_enabled=False, over_tcp=True) is None
    why = browser_refusal(None, "evil.example", auth_enabled=False, over_tcp=True)
    assert why is not None
    assert why.startswith("host not allowed: ")
    assert browser_refusal(None, "[::1", auth_enabled=False, over_tcp=True) == why


# -- sweep telemetry -----------------------------------------------------------------------------


def test_status_reports_sweep_age_and_error(tmp_path: Path, spark: SparkHost) -> None:
    async def scenario(c: AsgiClient) -> None:
        good = (await c.request("GET", "/status")).data
        assert good["last_sweep_at"].endswith("+00:00")
        assert 0 <= good["last_sweep_age_s"] < 5
        assert good["last_sweep_error"] is None
        assert good["sweep_stale"] is False

        def broken() -> Any:
            raise ProbeError("meminfo unreadable")

        spark.linux.read_meminfo = broken  # type: ignore[method-assign]
        for _ in range(400):
            await asyncio.sleep(0.01)
            bad = (await c.request("GET", "/status")).data
            if bad["last_sweep_error"]:
                break
        assert bad["last_sweep_error"] == "ProbeError: meminfo unreadable"
        assert bad["last_sweep_age_s"] >= good["last_sweep_age_s"]
        assert bad["pools"] == good["pools"]  # the last good figures, now marked as such

    run_spark(tmp_path, spark, scenario)


def test_status_and_ready_follow_the_sweeps_of_requests(tmp_path: Path, spark: SparkHost) -> None:
    """Age and error describe the same sweep, whether the loop or a request made it."""

    async def scenario(c: AsgiClient) -> None:
        good = (spark.proc / "meminfo").read_text()

        async def after_plan() -> tuple[dict[str, Any], Any]:
            await c.request("POST", "/plan", {"workload": "small"})  # sweeps, as admission does
            status = (await c.request("GET", "/status")).data
            return status, (await c.request("GET", "/ready")).data["checks"]["probe_sweep"]

        (spark.proc / "meminfo").write_text("junk")
        status, check = await after_plan()
        assert status["last_sweep_error"].startswith("ProbeError: ")
        assert (check["ok"], check["detail"]) == (False, status["last_sweep_error"])
        (spark.proc / "meminfo").write_text(good)
        status, check = await after_plan()
        assert status["last_sweep_error"] is None
        assert status["last_sweep_age_s"] < 5
        assert check["ok"]

    run_spark(tmp_path, spark, scenario, sweep_interval_s=3600.0)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"last_sweep_age_s": 1.0, "last_sweep_at": "T", "sweep_stale": False}, None),
        ({}, None),  # an older daemon
        (
            {"last_sweep_age_s": 90.0, "last_sweep_at": "T", "sweep_stale": True},
            "SWEEP STALE: figures above were observed 90.0s ago (T)",
        ),
        (
            {"last_sweep_age_s": 7.0, "last_sweep_at": "T", "last_sweep_error": "ProbeError: x"},
            "SWEEP FAILING: ProbeError: x; figures above were observed 7.0s ago (T)",
        ),
        ({"sweep_stale": True}, "SWEEP STALE: figures above were observed never"),
    ],
)
def test_cli_status_sweep_line(
    xdg: Path, stub: Stub, fields: dict[str, Any], expected: str | None
) -> None:
    stub.routes[("GET", "/status")] = (200, {**_status_with(), **fields})
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
    result = CliRunner().invoke(main, ["status", "--url", stub.url])
    assert result.exit_code == 0, result.output
    lines = [x.strip() for x in result.output.splitlines() if "SWEEP" in x]
    assert lines == ([] if expected is None else [expected])


def test_cli_status_has_no_warning_when_everything_is_attributed(xdg: Path, stub: Stub) -> None:
    pool = _pool_status(12, 48) | {
        "headroom_bytes": 46 * GIB,
        "reservation_debt_bytes": 2 * GIB,
        "unattributed_reserved_bytes": 0,
    }
    seen = _reservation() | {
        "attribution": "cgroup", "cgroup": JOB, "usage_bytes": 10 * GIB, "debt_bytes": 2 * GIB,
    }  # fmt: skip
    stub.routes[("GET", "/status")] = (200, _status_with(pool) | {"reservations": [seen]})
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
    out = CliRunner().invoke(main, ["status", "--url", stub.url]).output
    assert "reserved=12.00GiB" in out
    assert "reservation_debt=2.00GiB" in out
    assert "conservative" not in out
    assert "UNATTRIBUTED" not in out
    stub.routes[("GET", "/reservations")] = (200, [seen, _reservation("rsv-2")])
    out = CliRunner().invoke(main, ["reservations", "--url", stub.url]).output
    assert f"cgroup={JOB} used=10.00GiB still_held=2.00GiB" in out
    assert "UNATTRIBUTED (held in full)" in out


# -- ballast reserve -- CMD ------------------------------------------------------------------------


def _reserve_routes(stub: Stub, attribution: tuple[int, Any] = (200, {})) -> None:
    stub.routes[("POST", "/reservations")] = (201, {"reservation": _reservation(), "evicted": []})
    stub.routes[("POST", "/reservations/rsv-1/attribution")] = attribution
    stub.routes[("DELETE", "/reservations/rsv-1")] = (200, _reservation())


def _fake_systemd_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """A ``systemd-run`` that logs its options and execs the command, like ``--scope``."""
    log = tmp_path / "scopes.log"
    tool = tmp_path / "bin" / "systemd-run"
    tool.parent.mkdir()
    tool.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n{body}\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:/usr/bin:/bin")
    monkeypatch.setenv("BALLAST_SCOPE", "1")
    return log


EXEC = 'while [ "$1" != "--" ]; do shift; done; shift; exec "$@"'


@linux_only
def test_reserve_attributes_its_command(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _fake_systemd_run(tmp_path, monkeypatch, EXEC)
    units: list[str] = []

    def entered(_pid: int, unit: str, _running: Callable[[], bool]) -> str:
        units.append(unit)
        return JOB

    monkeypatch.setattr(cli_module, "wait_for_scope", entered)
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    _reserve_routes(stub)
    out = tmp_path / "out"
    script = "import sys; open(sys.argv[1], 'w').write(sys.argv[2]); raise SystemExit(5)"
    result = CliRunner().invoke(
        main,
        ["reserve", "12GiB", "--url", stub.url, "--owner", "me", "--",
         sys.executable, "-c", script, str(out), "$HOME; a b"],
    )  # fmt: skip
    assert result.exit_code == 5, result.output  # the command's own
    assert out.read_text() == "$HOME; a b"  # argv is passed on, never interpreted
    assert f"attributed rsv-1 to {JOB}" in result.stderr
    assert "unattributed" not in result.stderr
    (sent,) = [b for m, p, _, b in stub.seen if p.endswith("/attribution")]
    assert sent == {"owner": "me", "cgroup": JOB, "boot_id": BOOT}
    real = log.read_text().splitlines()[-1]
    assert f"--unit={units[0]}" in real
    assert "--user --scope" in real


@posix_only
@pytest.mark.parametrize(
    ("scope", "why"),
    [
        ("1", "this host's boot id cannot be read"),
        ("0", "no scope requested"),
    ],
)
def test_reserve_without_a_target_says_it_is_held_in_full(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str, why: str
) -> None:
    _fake_systemd_run(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setenv("BALLAST_SCOPE", scope)
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: None)
    _reserve_routes(stub)
    result = CliRunner().invoke(main, ["reserve", "1GiB", "--url", stub.url, "--", "true"])
    assert result.exit_code == 0, result.output  # the command still ran
    assert f"rsv-1 is unattributed ({why}" in result.stderr
    assert "held in full" in result.stderr
    assert not [p for _, p in stub.calls() if p.endswith("/attribution")]


@posix_only
def test_reserve_without_a_scope_names_the_process(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_systemd_run(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    monkeypatch.setattr(hostos, "has_host_pids", lambda: True)
    _reserve_routes(stub)
    out = tmp_path / "pid"
    script = "import os, sys; open(sys.argv[1], 'w').write(str(os.getpid()))"
    result = CliRunner().invoke(
        main,
        ["reserve", "1GiB", "--url", stub.url, "--owner", "me", "--wait", "5", "--",
         sys.executable, "-c", script, str(out)],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    pid = int(out.read_text())
    (sent,) = [b for _, p, _, b in stub.seen if p.endswith("/attribution")]
    assert sent == {"owner": "me", "pid": pid, "boot_id": BOOT}
    assert f"attributed rsv-1 to process {pid}" in result.stderr
    assert stub.decisions()[0][3]["wait_s"] == 5


@posix_only
def test_a_process_of_a_container_is_never_named(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its number may be that of another process on the daemon's host."""
    _fake_systemd_run(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    monkeypatch.setattr(hostos, "has_host_pids", lambda: False)
    _reserve_routes(stub)
    result = CliRunner().invoke(main, ["reserve", "1GiB", "--url", stub.url, "--", "true"])
    assert result.exit_code == 0, result.output
    assert "process IDs in this container" in result.stderr
    assert not [p for _, p in stub.calls() if p.endswith("/attribution")]


@pytest.mark.parametrize(
    ("link", "host"), [("pid:[4026531836]", True), ("pid:[4026532201]", False), (None, False)]
)
def test_the_process_ids_of_a_container_are_not_those_of_the_host(
    monkeypatch: pytest.MonkeyPatch, link: str | None, host: bool
) -> None:
    def readlink(_path: str) -> str:
        if link is None:
            raise FileNotFoundError
        return link

    monkeypatch.setattr(hostos, "is_linux", lambda: True)
    monkeypatch.setattr("os.readlink", readlink)
    assert hostos.has_host_pids() is host


@posix_only
def test_a_process_the_daemon_cannot_measure_is_held_in_full(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_systemd_run(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    monkeypatch.setattr(hostos, "has_host_pids", lambda: True)
    error = {"code": "invalid_reservation", "message": "cannot measure", "details": None}
    _reserve_routes(stub, (422, {"error": error}))
    result = CliRunner().invoke(main, ["reserve", "1GiB", "--url", stub.url, "--", "sleep", "0.5"])
    assert result.exit_code == 0, result.output
    assert "rsv-1 is unattributed" in result.stderr


@linux_only
def test_reserve_goes_on_when_the_daemon_refuses_the_scope(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_systemd_run(tmp_path, monkeypatch, EXEC)
    monkeypatch.setattr(cli_module, "wait_for_scope", lambda *_: JOB)
    error = {"code": "invalid_reservation", "message": "cannot measure", "details": None}
    _reserve_routes(stub, (422, {"error": error}))
    result = CliRunner().invoke(main, ["reserve", "1GiB", "--url", stub.url, "--", "sleep", "0.5"])
    assert result.exit_code == 0, result.output
    assert "rsv-1 is unattributed" in result.stderr


@linux_only
def test_scope_is_probed_before_anything_is_reserved(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe may take seconds, long enough to lose a reservation made before it."""
    _fake_systemd_run(tmp_path, monkeypatch, EXEC)
    monkeypatch.setattr(cli_module, "wait_for_scope", lambda *_: JOB)
    _reserve_routes(stub)
    probe, seen = transientscope.scope_prefix, []

    def watched(unit: str) -> tuple[str, ...] | None:
        seen.append(list(stub.calls()))
        return probe(unit)

    monkeypatch.setattr(cli_module, "scope_prefix", watched)
    result = CliRunner().invoke(main, ["reserve", "1GiB", "--url", stub.url, "--", "true"])
    assert result.exit_code == 0, result.output
    assert seen == [[]]
    assert stub.calls()[0] == ("POST", "/reservations")


@linux_only
def test_signal_while_probing_reserves_nothing(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_systemd_run(tmp_path, monkeypatch, EXEC)

    def interrupted(_unit: str) -> None:
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(cli_module, "scope_prefix", interrupted)
    out = tmp_path / "ran"
    result = CliRunner().invoke(
        main, ["reserve", "1GiB", "--url", stub.url, "--", "touch", str(out)]
    )
    assert result.exit_code == 128 + signal.SIGTERM
    assert stub.calls() == []
    assert not out.exists()


def test_command_never_starts_after_the_reservation_is_lost(
    stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    _reserve_routes(stub)
    error = {"code": "reservation_expired", "message": "gone", "details": None}
    stub.routes[("POST", "/reservations/rsv-1/renew")] = (410, {"error": error})
    environment = cli_module._ReservationSession._env

    def slow(session: Any) -> dict[str, str]:  # the last step before the command starts
        assert session.stop_holding.wait(20)
        return environment(session)

    monkeypatch.setattr(cli_module._ReservationSession, "_env", slow)
    started: list[object] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **_: started.append(a))
    result = CliRunner().invoke(
        main, ["reserve", "1GiB", "--url", stub.url, "--renew-every", "0.05", "--", "true"]
    )
    assert started == []  # not even for a moment
    assert result.exit_code == cli_module.EXIT_LEASE_LOST, result.output


def test_reserve_names_an_explicit_target(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    _reserve_routes(stub)
    for flag, value, sent in (("--cgroup", JOB, JOB), ("--pid", "77", 77)):
        stub.seen.clear()
        result = CliRunner().invoke(
            main,
            ["reserve", "1GiB", "--url", stub.url, flag, value, "--", sys.executable, "-c", ""],
        )
        assert result.exit_code == 0, result.output
        body = stub.decisions()[0][3]
        assert (body[flag[2:]], body["boot_id"]) == (sent, BOOT)
        assert "unattributed" not in result.stderr
    both = CliRunner().invoke(
        main, ["reserve", "1GiB", "--url", stub.url, "--cgroup", JOB, "--pid", "7"]
    )
    assert both.exit_code == 2


class TestTransientScope:
    @pytest.fixture(autouse=True)
    def _on_linux(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hostos, "is_linux", lambda: True)

    @staticmethod
    def runner(accepts: Callable[[list[str]], bool], calls: list[list[str]]) -> Any:
        class Result:
            def __init__(self, code: int) -> None:
                self.returncode = code

        def run(argv: list[str], **_: object) -> Result:
            calls.append(argv)
            return Result(0 if accepts(argv) else 1)

        return run

    def test_probes_before_use(self) -> None:
        calls: list[list[str]] = []
        prefix = transientscope.scope_prefix("u", runner=self.runner(lambda _: True, calls))
        assert prefix is not None
        assert prefix[-2:] == ("--unit=u", "--")
        assert "--expand-environment=no" in prefix
        assert len(calls) == 1
        assert "--unit=u" not in calls[0]  # the check has a unit of its own

    def test_older_systemd(self) -> None:
        def old(argv: list[str]) -> bool:
            return "--expand-environment=no" not in argv

        prefix = transientscope.scope_prefix("u", runner=self.runner(old, []))
        assert prefix is not None
        assert "--expand-environment=no" not in prefix

    def test_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert transientscope.scope_prefix("u", runner=self.runner(lambda _: False, [])) is None

        def missing(*_: object, **__: object) -> Any:
            raise FileNotFoundError("systemd-run")

        assert transientscope.scope_prefix("u", runner=missing) is None
        monkeypatch.setattr(hostos, "is_linux", lambda: False)
        calls: list[list[str]] = []
        assert transientscope.scope_prefix("u", runner=self.runner(lambda _: True, calls)) is None
        assert calls == []

    def test_wait_for_scope(self, tmp_path: Path) -> None:
        cgroup = tmp_path / "7" / "cgroup"
        cgroup.parent.mkdir()
        cgroup.write_text("0::/user.slice/login.scope\n")

        def wait(running: Callable[[], bool], timeout_s: float = 0.05) -> str | None:
            return transientscope.wait_for_scope(
                7, "u", running, timeout_s=timeout_s, proc_root=tmp_path
            )

        assert wait(lambda: True) is None  # never got there
        assert wait(lambda: False) is None  # already over

        def enters() -> bool:
            cgroup.write_text("0::/user.slice/app.slice/u.scope\n")
            return True

        assert wait(enters, 5) == "/user.slice/app.slice/u.scope"
        cgroup.unlink()
        assert wait(lambda: True, 5) is None


def test_status_json_is_passed_through(xdg: Path, stub: Stub) -> None:
    data = {**STATUS, "last_sweep_error": "x"}
    stub.routes[("GET", "/status")] = (200, data)
    stub.routes[("GET", "/ready")] = (200, {"ready": True, "checks": {}})
    result = CliRunner().invoke(main, ["status", "--url", stub.url, "--json"])
    assert json.loads(result.output)["last_sweep_error"] == "x"


@linux_only
@pytest.mark.parametrize("matching", [True, False])
def test_docker_reservation_checks_local_container_scope(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matching: bool
) -> None:
    cid = "a" * 64
    group = f"/system.slice/docker-{cid}.scope"
    tool = tmp_path / "docker"
    tool.write_text(f"""#!/bin/sh
if [ ! -f "{tmp_path}/seen" ]; then
    : > "{tmp_path}/seen"
    echo 'No such container' >&2
    exit 1
fi
echo '{{"id":"{cid}","pid":321,"name":"/bench"}}'
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    monkeypatch.setattr(
        CgroupV2Probe,
        "process_group_path",
        lambda _, pid: group if matching and pid == 321 else JOB,
    )
    _reserve_routes(stub)
    result = CliRunner().invoke(
        main,
        [
            "reserve",
            "12GiB",
            "--url",
            stub.url,
            "--owner",
            "me",
            "--docker-container",
            "bench",
            "--",
            sys.executable,
            "-c",
            "import time; time.sleep(0.4)",
        ],
    )
    assert result.exit_code == 0, result.output
    sent = [b for _, p, _, b in stub.seen if p.endswith("/attribution")]
    assert sent == ([{"owner": "me", "cgroup": group, "boot_id": BOOT}] if matching else [])
    assert ("unattributed" in result.stderr) != matching


@linux_only
def test_existing_container_refused_before_reserving(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "docker"
    tool.write_text("#!/bin/sh\necho '{}'\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    result = CliRunner().invoke(
        main,
        ["reserve", "12GiB", "--url", stub.url, "--docker-container", "bench", "--", "unused"],
    )
    assert result.exit_code == 2
    assert "unused Docker container name" in result.output
    assert not stub.decisions()


@linux_only
@pytest.mark.parametrize(("nested", "slow"), [(True, False), (False, False), (False, True)])
def test_reserve_discovers_docker_id_from_its_own_launch(
    stub: Stub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool, slow: bool
) -> None:
    if slow:
        monkeypatch.setattr(cli_module, "CONTAINER_WAIT_S", 0.0)
    _fake_systemd_run(tmp_path, monkeypatch, EXEC)
    monkeypatch.setattr(cli_module, "wait_for_scope", lambda *_: JOB)
    monkeypatch.setattr(cli_module, "_local_boot_id", lambda: BOOT)
    cid = "b" * 64
    group = f"/docker/{cid}"
    monkeypatch.setattr(CgroupV2Probe, "process_group_path", lambda _, pid: group)
    tool = tmp_path / "bin" / "docker"
    tool.write_text(f"""#!/bin/sh
case "$1" in
run)
    if [ "$2" = --cidfile ]; then
        sleep {0.4 if slow else 0}
        echo {cid} > "$3"
        shift 2
    fi
    test "$2" = 'image' && test "$3" = 'a b' || exit 23
    sleep 0.4 ;;
inspect)
    test "$5" = "{cid}" || exit 24
    echo '{{"id":"{cid}","pid":321,"name":"/random"}}' ;;
esac
""")
    tool.chmod(0o755)
    _reserve_routes(stub)
    command = ["docker", "run", "image", "a b"]
    if nested:
        command = ["sh", "-c", 'docker ps; "$@"', "script", *command]
    result = CliRunner().invoke(main, ["reserve", "12GiB", "--url", stub.url, "--", *command])
    assert result.exit_code == 0, result.output
    (sent,) = [b for _, p, _, b in stub.seen if p.endswith("/attribution")]
    assert ("still looking" in result.stderr) or not slow
    assert sent["cgroup"] == group
    assert sent["boot_id"] == BOOT
