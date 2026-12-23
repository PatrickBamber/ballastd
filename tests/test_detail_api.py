"""``GET /workloads/{id}``: what the detail drawer of the web GUI shows."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.masking import MASK
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import GIB, parse, start, workload
from tests.test_optimise import MUTATE, READ, Server, servers

__all__ = ["servers"]


def serve(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    *specs: dict[str, Any],
    auth: AuthConfig | None = None,
) -> None:
    config = parse(tmp_path, *specs, daemon={"idle_after_s": 1.0})

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=auth or AuthConfig())
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(run())


async def detail(c: AsgiClient, workload_id: str) -> Any:
    reply = await c.request("GET", f"/workloads/{workload_id}")
    assert reply.status == 200, reply.data
    return reply.data


def test_the_detail_tells_what_happened_from_start_to_end(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, lease = await start(c, "db")
        found = await detail(c, wid)
        assert found["workload"]["owner"] == "db-owner"
        assert found["workload"]["charges"] == {"host": 4 * GIB}
        assert found["running_for_s"] >= 0
        assert [e["event"] for e in found["events"]] == ["reserved", "starting", "ready"]
        assert found["rates"] == []
        ages = [e["age_s"] for e in found["events"]]
        assert ages == sorted(ages, reverse=True)
        gone = await c.request("DELETE", f"/leases/{lease}", {"owner": "db-owner"})
        assert gone.status == 200
        await asyncio.sleep(0.2)
        ended = await detail(c, wid)
        assert ended["workload"]["state"] == "stopped"
        assert (ended["running_for_s"], ended["memory"], ended["peak"]) == (None, [], {})
        assert ended["events"][-2]["reason"] == "lease_released"
        assert ended["events"][-1]["event"] == "stopped"

    serve(tmp_path, scenario, workload("db", 4))


def test_every_sweep_counts_for_the_peak_not_only_the_periodic_one(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "db")
        orchestrator = c.app.state.runtime.orchestrator
        read = orchestrator._sweeper.read
        amount = 9 * GIB

        def reading(*given: Any) -> Any:
            found = read(*given)
            free = {pool: size - amount for pool, size in found.available.items()}
            return replace(found, available=free, usage={wid: {"host": amount}})

        orchestrator._sweeper.read = reading
        await orchestrator.sweep()
        amount = 2 * GIB
        await orchestrator.sweep()
        found = await detail(c, wid)
        assert found["peak"] == {"host": 9 * GIB}
        assert found["memory"][-1]["usage"] == {"host": 9 * GIB}

    serve(tmp_path, scenario, workload("db", 4))


def test_token_rates_come_from_the_server_of_the_workload(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.history._SHORTEST_NS", 0)
    model = servers()

    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "model")
        plain, _ = await start(c, "speech")
        await asyncio.sleep(0.6)
        model.tokens += 1000
        await asyncio.sleep(0.6)
        assert max(r["tokens_per_s"] for r in (await detail(c, wid))["rates"]) > 100
        assert (await detail(c, plain))["rates"] == []
        activity = (await c.request("GET", "/activity")).data["workloads"]
        assert [(w["workload_id"], w["generated_tokens"]) for w in activity] == [(wid, 1010.0)]

    source = {"kind": "vllm", "url": model.url}
    serve(tmp_path, scenario, workload("model", 4, metrics=source), workload("speech", 4))


def test_a_read_token_is_enough_and_needed(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        body = {"workload": "db", "owner": "me"}
        wid = (await c.request("POST", "/leases", body, token=MUTATE)).data["workload_id"]
        path = f"/workloads/{wid}"
        assert (await c.request("GET", path, token=READ)).status == 200
        assert (await c.request("GET", path)).status == 401
        missing = await c.request("GET", "/workloads/none", token=READ)
        assert (missing.status, missing.data["error"]["code"]) == (404, "unknown_workload")

    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    serve(tmp_path, scenario, workload("db", 4), auth=auth)


def test_a_secret_in_a_command_is_not_shown(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        (found,) = (await c.request("GET", "/profiles")).data
        assert found["argv"] == ["/bin/true", "--api-key", MASK]

    launch = {"argv": ["/bin/true", "--api-key", "s3cret"]}
    serve(tmp_path, scenario, workload("db", 4, launch=launch))
