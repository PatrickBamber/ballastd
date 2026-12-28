"""The guard over HTTP and MCP, and how the daemon feeds it."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig, DriverKind
from ballastd.guard.service import GuardService
from ballastd.link_scope import operation
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.probes.protocol import MemoryPressure, PressureStall, RefaultCounters
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import parse, workload
from tests.test_optimise import MUTATE, READ

GIB = 2**30
AUTH = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
WAITER = "a" * 32
TICKET = "grd-" + "0" * 16
ROUTES = (
    ("GET", "/guard"),
    ("GET", "/guard/log"),
    ("GET", "/settings/guard"),
    ("POST", "/settings/guard"),
    ("POST", "/guard/tickets"),
    ("POST", f"/guard/tickets/{TICKET}/renew"),
    ("DELETE", f"/guard/tickets/{TICKET}"),
)


def daemon(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    factory: Callable[[DaemonConfig, DriverKind], Components] = build_components,
    **sections: Any,
) -> None:
    config = parse(tmp_path, workload("one", 4), **sections)

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=AUTH)
        async with running(create_app(settings, components_factory=factory)) as client:
            await scenario(client)

    asyncio.run(run())


def ask(**more: Any) -> dict[str, Any]:
    return {"waiter": WAITER, "program": "pytest", "kind": "test_runner", "workers": 2, **more}


def by_name(reply: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {each["name"]: each for each in reply["settings"]}


def test_no_route_of_the_guard_crosses_a_link() -> None:
    for method, path in ROUTES:
        assert operation(method, path) is None


def test_a_read_token_looks_and_changes_nothing(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for path in ("/guard", "/guard/log", "/settings/guard"):
            assert (await c.request("GET", path)).status == 401
            assert (await c.request("GET", path, token=READ)).status == 200
        for method, path in ROUTES:
            if method == "GET":
                continue
            body = {"/settings/guard": {}, "/guard/tickets": ask()}.get(path, {})
            reply = await c.request(method, path, body, token=READ)
            assert reply.status == 403, path

    daemon(tmp_path, scenario)


def test_bodies_and_ids_are_checked(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for path, body in (
            ("/settings/guard", {"colour": 1}),
            ("/settings/guard", {"max_guarded": 0}),
            ("/guard/tickets", ask(argv=["x"])),
            ("/guard/tickets", ask(program="/srv/bin/pytest")),
            (f"/guard/tickets/{TICKET}/renew", {"owner": "x"}),
            ("/guard/tickets/nope/renew", {}),
        ):
            assert (await c.request("POST", path, body, token=MUTATE)).status == 422, body
        for limit in (0, 1001):
            reply = await c.request("GET", f"/guard/log?limit={limit}", token=READ)
            assert reply.status == 422
        reply = await c.request(
            "POST",
            "/settings/guard",
            {"critical_available_percent": 80},
            token=MUTATE,
        )
        assert (reply.status, reply.data["error"]["code"]) == (422, "conflicting_settings")

    daemon(tmp_path, scenario)


def test_a_ticket_from_start_to_end(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        taken = (await c.request("POST", "/guard/tickets", ask(), token=MUTATE)).data
        assert taken["admitted"] is True
        ticket = taken["ticket"]["ticket_id"]
        path = f"/guard/tickets/{ticket}"
        assert (await c.request("POST", f"{path}/renew", {}, token=MUTATE)).status == 200
        unknown = await c.request(
            "POST", f"{path}/renew", {"pid": 999_999, "pid_start": 1}, token=MUTATE
        )
        assert (unknown.status, unknown.data["error"]["code"]) == (409, "invalid_ticket_target")
        status = (await c.request("GET", "/guard", token=READ)).data
        assert [each["ticket_id"] for each in status["tickets"]] == [ticket]
        assert (await c.request("DELETE", path, token=MUTATE)).status == 204
        gone = await c.request("DELETE", path, token=MUTATE)
        assert (gone.status, gone.data["error"]["code"]) == (404, "unknown_ticket")
        entries = (await c.request("GET", "/guard/log", token=READ)).data["entries"]
        assert "ticket_granted" in {each["event"] for each in entries}

    daemon(tmp_path, scenario)


def test_what_the_ledger_owes_is_not_free_for_a_launch(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        held = await c.request(
            "POST",
            "/reservations",
            {"size": "55GiB", "owner": "render", "evict": False},
            token=MUTATE,
        )
        assert held.status == 201
        answer = (
            await c.request("POST", "/guard/tickets", ask(memory_bytes=6 * GIB), token=MUTATE)
        ).data
        assert (answer["admitted"], answer["position"]) == (False, 1)

    daemon(tmp_path, scenario)


def test_changes_stay_and_are_audited(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def change(c: AsgiClient) -> None:
        body = {"max_guarded": 3, "protected_names": ["ollama", "vllm"]}
        with caplog.at_level(logging.INFO, logger="ballastd.audit"):
            done = await c.request("POST", "/settings/guard", body, token=MUTATE)
        assert by_name(done.data)["max_guarded"]["value"] == 3
        assert "event=settings.guard" in caplog.text
        assert "protected_names=ollama,vllm" in caplog.text

    async def later(c: AsgiClient) -> None:
        found = by_name((await c.request("GET", "/settings/guard", token=READ)).data)
        assert found["max_guarded"]["source"] == "saved"
        assert found["max_guarded"]["fallback"] == 2
        assert found["max_workers"]["source"] == "config"
        reset = await c.request("POST", "/settings/guard", {"max_guarded": None}, token=MUTATE)
        assert by_name(reset.data)["max_guarded"]["source"] == "default"

    daemon(tmp_path, change, guard={"max_workers": 5})
    daemon(tmp_path, later, guard={"max_workers": 5})


def test_agents_use_the_same_guard(tmp_path: Path) -> None:
    async def call(c: AsgiClient, name: str, arguments: dict[str, Any], token: str) -> Any:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        return await c.request("POST", "/mcp", body, token=token)

    async def scenario(c: AsgiClient) -> None:
        status = await call(c, "get_guard_status", {}, READ)
        assert status.data["result"]["structuredContent"]["supported"] is True
        refused = await call(c, "set_guard_settings", {"max_guarded": 3}, READ)
        assert refused.status == 403
        done = await call(c, "set_guard_settings", {"max_guarded": 3}, MUTATE)
        found = await call(c, "get_guard_settings", {}, READ)
        for reply in (done, found):
            assert by_name(reply.data["result"]["structuredContent"])["max_guarded"]["value"] == 3
        bad = await call(c, "set_guard_settings", {"colour": 1}, MUTATE)
        assert bad.data["result"]["isError"] is True

    daemon(tmp_path, scenario)


class _Probe:
    def read_memory_pressure(self) -> MemoryPressure:
        line = PressureStall(avg10=0.0, avg60=0.0, avg300=0.0, total_us=0)
        return MemoryPressure(some=line, full=line)

    def read_refaults(self) -> RefaultCounters:
        return RefaultCounters(workingset_refault_file=0, workingset_refault_anon=0, pgmajfault=0)


def test_the_thrash_guard_takes_its_stall_limits_from_the_settings(tmp_path: Path) -> None:
    thrash = ThrashGuard(_Probe(), _Probe())

    def factory(config: DaemonConfig, driver: DriverKind) -> Components:
        return replace(build_components(config, driver), guard=thrash)

    def limits() -> tuple[float | None, ...]:
        t = thrash.thresholds
        return t.some_avg10, t.some_avg60, t.full_avg10, t.full_avg60, t.refault_file_per_s

    async def scenario(c: AsgiClient) -> None:
        assert limits() == (25.0, 15.0, 10.0, 5.0, 50_000.0)
        await c.request("POST", "/settings/guard", {"start_psi_percent": 50}, token=MUTATE)
        assert limits() == (50.0, 30.0, 20.0, 10.0, 50_000.0)

    daemon(tmp_path, scenario, factory)


@pytest.mark.parametrize(
    ("relief", "stopped_idle", "asked"),
    [("idle", False, ["idle"]), ("stop", False, ["idle", "least"]), ("stop", True, ["idle"])],
)
def test_relief_goes_to_idle_work_first(relief: str, stopped_idle: bool, asked: list[str]) -> None:
    seen: list[str] = []

    class Relieves:
        def __init__(self, name: str, done: bool) -> None:
            self.name, self.done = name, done

        async def relieve(self) -> bool:
            seen.append(self.name)
            return self.done

    asyncio.run(
        GuardService._relieve(
            object.__new__(GuardService),
            relief,  # type: ignore[arg-type]
            Relieves("idle", stopped_idle),
            Relieves("least", True),
        )
    )
    assert seen == asked


def test_nothing_of_a_command_is_answered(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        await c.request("POST", "/guard/tickets", ask(), token=MUTATE)
        for path in ("/guard", "/guard/log"):
            text = json.dumps((await c.request("GET", path, token=READ)).data)
            assert "argv" not in text

    daemon(tmp_path, scenario)
