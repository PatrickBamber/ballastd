"""A lease that names no end gets one, unless somebody asks for a standing lease."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd.api.runtime import DaemonRuntime, ServerSettings
from ballastd.api.server import create_app
from ballastd.cli import main
from ballastd.client import BallastClient, DaemonUnreachable
from tests.asgi import AsgiClient, running
from tests.test_api import make_config

Timers = dict[str, Any]


def settings(tmp_path: Path, idle_s: float = 900.0, **profile: Any) -> ServerSettings:
    config = make_config(tmp_path)
    changed = tuple(each.model_copy(update=profile) for each in config.workloads)
    advanced = config.advanced.model_copy(update={"lease_idle_ttl_s": idle_s})
    config = config.model_copy(update={"workloads": changed, "advanced": advanced})
    return ServerSettings(config=config, driver="fake")


async def lease_of(client: AsgiClient, path: str = "/leases", **body: Any) -> Timers:
    if path == "/leases":
        body["workload"] = "small"
    answer = await client.request("POST", path, {"owner": "me", **body})
    assert answer.status == 201, answer.data
    lease: Timers = answer.data["lease"]
    return {name: lease[name] for name in ("ttl_s", "idle_ttl_s")}


@pytest.mark.parametrize("path", ["/leases", "/profiles/small/activate"])
def test_a_lease_that_names_no_timer_ends_some_time_after_its_last_renewal(
    tmp_path: Path, path: str
) -> None:
    async def scenario() -> None:
        app = create_app(settings(tmp_path))
        async with running(app) as client:
            runtime: DaemonRuntime = app.state.runtime
            longest = runtime.orchestrator.acquire_budget_s("small")
            assert await lease_of(client, path) == {"ttl_s": None, "idle_ttl_s": 900.0 + longest}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("asked", "profile", "idle_s", "expected"),
    [
        ({"ttl_s": "never"}, {}, 900.0, (None, None)),
        ({"idle_ttl_s": "never"}, {}, 900.0, (None, None)),
        ({"ttl_s": 60.0}, {}, 900.0, (60.0, None)),
        ({}, {"ttl_s": 50.0}, 900.0, (50.0, None)),
        ({}, {"idle_ttl_s": 40.0}, 900.0, (None, 40.0)),
        ({}, {}, 0.0, (None, None)),
    ],
)
def test_a_timer_that_is_named_counts_alone(
    tmp_path: Path, asked: Timers, profile: Timers, idle_s: float, expected: tuple[Any, Any]
) -> None:
    async def scenario() -> None:
        async with running(create_app(settings(tmp_path, idle_s, **profile))) as client:
            got = await lease_of(client, **asked)
            assert (got["ttl_s"], got["idle_ttl_s"]) == expected

    asyncio.run(scenario())


def test_the_workload_of_a_client_that_is_gone_stops_and_a_renewed_one_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        app = create_app(settings(tmp_path, 0.6))
        async with running(app) as client:
            runtime: DaemonRuntime = app.state.runtime
            monkeypatch.setattr(runtime.orchestrator, "acquire_budget_s", lambda _: 0.4)
            gone = await client.request("POST", "/leases", {"workload": "small", "owner": "gone"})
            kept = await client.request("POST", "/leases", {"workload": "pinned", "owner": "kept"})
            path = f"/leases/{kept.data['lease']['lease_id']}/renew"
            async with asyncio.timeout(20):
                while True:
                    renewed = await client.request("POST", path, {"owner": "kept"})
                    assert renewed.status == 200
                    held = (await client.request("GET", "/leases")).data
                    if [each["owner"] for each in held] == ["kept"]:
                        break
                    await asyncio.sleep(0.05)
            shown = await client.request("GET", "/workloads?include_finished=true")
            states = {each["workload_id"]: each["state"] for each in shown.data}
            assert states[gone.data["workload_id"]] == "stopped"

    asyncio.run(scenario())


def test_a_start_that_takes_longer_than_the_setting_is_not_cut_short(tmp_path: Path) -> None:
    async def scenario() -> None:
        app = create_app(settings(tmp_path, 0.05))
        async with running(app) as client:
            runtime: DaemonRuntime = app.state.runtime
            orch = runtime.orchestrator
            began = time.monotonic()
            orch._readiness = lambda *_: time.monotonic() - began > 0.5
            assert (await lease_of(client))["ttl_s"] is None
            assert time.monotonic() - began > 0.5

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("profile", "options", "sent"),
    [
        ({"ttl_s": None, "idle_ttl_s": None}, [], {"idle_ttl_s": "never"}),
        ({"ttl_s": 60.0, "idle_ttl_s": None}, [], {}),
        ({"ttl_s": None, "idle_ttl_s": 60.0}, [], {}),
        ({"ttl_s": None, "idle_ttl_s": None}, ["--ttl", "9"], {"ttl_s": 9.0}),
        (None, [], {}),
    ],
)
def test_lease_acquire_asks_for_a_standing_lease_unless_a_timer_is_named(
    monkeypatch: pytest.MonkeyPatch, profile: Timers | None, options: list[str], sent: Timers
) -> None:
    bodies: list[Any] = []

    def call(_: BallastClient, method: str, path: str, body: Any = None) -> Any:
        if path == "/profiles":
            return [] if profile is None else [{"name": "w", **profile}]
        if path == "/leases":
            bodies.append(body)
        lease = {"lease_id": "l", "workload_id": "w-1", "state": "running", "owner": "me"}
        return {"workload_id": "w-1", "lease": {**lease, "expires_in_s": None}, "evicted": []}

    monkeypatch.setattr(BallastClient, "call", call)
    argv = ["lease", "acquire", "w", "--owner", "me", "--json", "--url", "http://127.0.0.1:1"]
    done = CliRunner().invoke(main, [*argv, *options])
    assert done.exit_code == 0, done.output
    assert json.loads(done.output)["workload_id"] == "w-1"
    assert bodies == [{"workload": "w", "owner": "me", **sent}]


def test_lease_acquire_does_not_guess_if_the_profile_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    def call(self: BallastClient, method: str, path: str, *_: Any, **__: Any) -> Any:
        if method != "GET":
            sent.append(path)
        raise DaemonUnreachable("no answer in time")

    monkeypatch.setattr(BallastClient, "call", call)
    done = CliRunner().invoke(main, ["lease", "acquire", "w", "--owner", "me"])
    assert done.exit_code == 3
    assert not sent
