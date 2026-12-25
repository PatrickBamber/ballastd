"""An evicted workload says why its lease ended, and does not push the next one out at once."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from click.testing import CliRunner

from ballastd.api.runtime import ServerSettings
from ballastd.api.schemas import ReleaseRequest
from ballastd.api.server import create_app
from ballastd.cli import _evicted_line, _LeaseSession, main
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig
from ballastd.errors import LeaseOwnerMismatch, UnknownLease
from ballastd.lifecycle import WorkloadState
from ballastd.mcp.backends import RemoteBackend
from ballastd.mcp.server import ToolFailure
from ballastd.orchestrator import (
    EvictionFailed,
    LeaseEvicted,
    Orchestrator,
    OrchestratorConfig,
    OrchestratorInconsistent,
    RecentlyEvicted,
)
from ballastd.orchestrator.evictions import Evictions
from ballastd.store import StateStore
from tests.asgi import AsgiClient, running
from tests.test_api import make_config, run_app
from tests.test_orchestrator_harness import (
    GIB,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    make_store,
    spec,
)

S = 1_000_000_000


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    with make_store(tmp_path) as opened:
        yield opened


def two(
    store: StateStore, clock: ManualClock, *, cooldown_s: float = 60.0, kill_timeout_s: float = 0.05
) -> tuple[Orchestrator, SimHost]:
    """Two models of which only one fits."""
    host = SimHost(UMA)
    config = OrchestratorConfig(
        poll_interval_s=0.001,
        admission_timeout_s=2.0,
        kill_timeout_s=kill_timeout_s,
        eviction_cooldown_s=cooldown_s,
    )
    specs = [spec(name, {"host": 40 * GIB}) for name in ("a", "b")]
    return make_orchestrator(host, store, specs, clock=clock, config=config), host


def test_an_evicted_model_waits_before_it_evicts_in_turn(store: StateStore) -> None:
    clock = ManualClock()
    orch, _ = two(store, clock)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        second = await orch.acquire("b", "y")
        assert second.evicted == (first.workload_id,)
        with pytest.raises(RecentlyEvicted, match="to free memory") as refused:
            await orch.acquire("a", "x")
        assert refused.value.retry_after_s == pytest.approx(60, abs=1)
        with pytest.raises(RecentlyEvicted):
            await orch.acquire("a", "x", approved_victims=[second.workload_id])
        assert [lease.owner for lease in store.list_leases()] == ["y"]
        clock.advance(61)
        third = await orch.acquire("a", "x")
        assert third.evicted == (second.workload_id,)

    asyncio.run(scenario())


def test_it_starts_at_once_if_it_fits_again(store: StateStore) -> None:
    orch, _ = two(store, ManualClock())

    async def scenario() -> None:
        await orch.acquire("a", "x")
        second = await orch.acquire("b", "y")
        await orch.release(second.lease.lease_id, "y")
        assert (await orch.acquire("a", "x")).evicted == ()

    asyncio.run(scenario())


def test_without_a_cooldown_it_may_evict_at_once(store: StateStore) -> None:
    orch, _ = two(store, ManualClock(), cooldown_s=0)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        await orch.acquire("b", "y")
        assert (await orch.acquire("a", "x")).evicted
        with pytest.raises(LeaseEvicted) as ended:
            orch.renew(first.lease.lease_id, "x")
        assert ended.value.retry_after_s is None

    asyncio.run(scenario())


def test_the_lease_of_an_evicted_workload_says_so(store: StateStore) -> None:
    clock = ManualClock()
    orch, _ = two(store, clock)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        await orch.acquire("b", "y")
        with pytest.raises(LeaseEvicted, match="to free memory for workload b-"):
            orch.renew(first.lease.lease_id, "x")
        with pytest.raises(LeaseEvicted, match="Do not start it again"):
            await orch.release(first.lease.lease_id, "x")
        with pytest.raises(UnknownLease):
            orch.renew("lease-missing", "x")
        clock.advance(3700)
        with pytest.raises(UnknownLease):
            orch.renew(first.lease.lease_id, "x")

    asyncio.run(scenario())


def test_a_stop_by_the_operator_says_so_and_starts_no_cooldown(store: StateStore) -> None:
    orch, _ = two(store, ManualClock())

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        task = orch.begin_reap(first.workload_id, WorkloadState.STOPPED)
        assert task is not None
        await task
        assert orch.cooling("a") is None
        with pytest.raises(LeaseEvicted, match="by the operator") as ended:
            orch.renew(first.lease.lease_id, "x")
        assert ended.value.retry_after_s is None

    asyncio.run(scenario())


def test_the_cooldown_doubles_and_counts_from_the_end_of_the_stop() -> None:
    found = Evictions(60)
    now = 0
    seen = []
    for index in range(7):
        found.began(f"w{index}", "a", f"l{index}", "evicted", now, owner="x")
        found.began(f"w{index}", "a", f"l{index}", "operator_stop", now + S, owner="x")
        now += 30 * S
        found.ended(f"w{index}", now)
        cooling = found.cooling("a", now)
        assert cooling is not None
        assert cooling.reason == "evicted"
        left = cooling.retry_after_s(now)
        assert left is not None
        seen.append(left)
        now += round(left * S)
        assert found.cooling("a", now) is None
    assert seen == [60, 120, 240, 480, 900, 900, 900]
    found.began("w", "a", "l", "evicted", now + 3600 * S, owner="x")
    later = found.cooling("a", now + 3600 * S)
    assert later is not None
    assert later.cooldown_s == 60
    assert found.cooling("b", now) is None


def test_old_leases_are_forgotten() -> None:
    found = Evictions(60)
    for index in range(600):
        found.began(f"w{index}", f"s{index}", f"l{index}", "evicted", 0, owner="x")
        found.ended(f"w{index}", 0)
    assert found.of_lease("l0", 0) is None
    assert found.of_lease("l599", 0) is not None


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
def test_a_cooldown_is_a_time(bad: float) -> None:
    with pytest.raises(ValueError, match="eviction_cooldown_s"):
        OrchestratorConfig(eviction_cooldown_s=bad)


def test_the_api_carries_reason_and_wait(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        small = (await c.request("POST", "/leases", {"workload": "small", "owner": "a"})).data
        assert "retry_after_s" not in (await c.request("POST", "/plan", {"workload": "small"})).data
        big = (await c.request("POST", "/leases", {"workload": "big", "owner": "b-secret"})).data
        cause = {"kind": "workload", "id": big["workload_id"], "spec_name": "big"}
        path = f"/leases/{small['lease']['lease_id']}"
        for method, where in (("POST", f"{path}/renew"), ("DELETE", path)):
            gone = await c.request(method, where, {"owner": "a"})
            assert gone.status == 410
            error = gone.data["error"]
            assert error["code"] == "lease_evicted"
            (facts,) = error["details"]
            assert (facts["workload"], facts["reason"]) == ("small", "evicted")
            assert facts["evicted_for"] == cause
            assert "b-secret" not in str(gone.data)
            assert big["lease"]["lease_id"] not in str(gone.data)
            assert 0 < facts["retry_after_s"] <= 60
            assert 0 < int(gone.headers["retry-after"]) <= 60
        (ending,) = (await c.request("GET", "/status")).data["endings"]
        assert ending["reason"] == "evicted"
        assert ending["evicted_for"] == cause
        assert f"for workload {big['workload_id']}, " in _evicted_line(ending)
        assert 0 < ending["retry_after_s"] <= 60
        assert "retry after" in _evicted_line(ending)

    run_app(tmp_path, scenario)


def test_the_plan_says_what_an_acquire_would(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        await c.request("POST", "/leases", {"workload": "big", "owner": "a"})
        assert (await c.request("POST", "/plan", {"workload": "big"})).data["needs_eviction"]
        again = await c.request("POST", "/leases", {"workload": "big", "owner": "b"})
        assert again.data["evicted"]
        plan = (await c.request("POST", "/plan", {"workload": "big"})).data
        assert not plan["feasible"]
        assert 0 < plan["retry_after_s"] <= 60
        assert any("cooldown" in reason for reason in plan["reasons"])
        refused = await c.request("POST", "/leases", {"workload": "big", "owner": "a"})
        assert refused.status == 409
        assert refused.data["error"]["code"] == "recently_evicted"
        assert int(refused.headers["retry-after"]) <= 60
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "acquire_lease", "arguments": {"workload": "big", "owner": "a"}},
        }
        told = (await c.request("POST", "/mcp", call)).data["result"]
        assert told["isError"]
        assert told["structuredContent"]["error"]["code"] == "recently_evicted"
        assert told["structuredContent"]["error"]["details"][0]["retry_after_s"] > 0

    run_app(tmp_path, scenario)


def test_a_reservation_and_the_operator_are_named_too(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        async def ended() -> dict[str, dict[str, object]]:
            found = (await c.request("GET", "/status")).data["endings"]
            return {e["spec_name"]: e for e in found}

        held = (await c.request("POST", "/leases", {"workload": "big", "owner": "a"})).data
        body = {"bytes": 40 * GIB, "owner": "train", "label": "private words"}
        made = (await c.request("POST", "/reservations", body)).data["reservation"]
        cause = {"kind": "reservation", "id": made["reservation_id"], "spec_name": None}
        assert (await ended())["big"]["evicted_for"] == cause
        gone = await c.request("POST", f"/leases/{held['lease']['lease_id']}/renew", {"owner": "a"})
        assert f"to free memory for reservation {made['reservation_id']}" in str(gone.data)
        assert "private words" not in str(gone.data)

        held = (await c.request("POST", "/leases", {"workload": "pinned", "owner": "a"})).data
        await c.request("POST", f"/workloads/{held['workload_id']}/stop", {})
        operator = {"kind": "operator", "id": None, "spec_name": None}
        assert (await ended())["pinned"]["evicted_for"] == operator
        gone = await c.request("POST", f"/leases/{held['lease']['lease_id']}/renew", {"owner": "a"})
        assert gone.data["error"]["details"][0]["evicted_for"] == operator

        held = (await c.request("POST", "/leases", {"workload": "pinned", "owner": "a"})).data
        await c.request("DELETE", f"/leases/{held['lease']['lease_id']}", {"owner": "a"})
        assert (await ended())["pinned"]["evicted_for"] is None

    run_app(tmp_path, scenario)


def test_the_requester_is_kept_with_the_lease_and_then_forgotten(store: StateStore) -> None:
    orch, _ = two(store, ManualClock())

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        second = await orch.acquire("b", "y")
        cause = orch.endings["a"].cause
        assert cause is not None
        assert (cause.kind, cause.id, cause.spec_name) == ("workload", second.workload_id, "b")
        with pytest.raises(LeaseEvicted) as ended:
            orch.renew(first.lease.lease_id, "x")
        assert ended.value.evicted.cause == cause
        assert orch._causes == {}

    asyncio.run(scenario())


def test_an_older_daemon_names_nobody() -> None:
    line = _evicted_line({"workload_id": "a-1", "age_s": 3.0, "reason": "evicted"})
    assert line == "evicted: a-1 was stopped to free memory for other work, 3s ago"


def test_the_cooldown_does_not_run_out_while_the_stop_lasts(store: StateStore) -> None:
    """The instance still holds its memory, so another one of its profile may not evict yet."""
    clock = ManualClock()
    host = SimHost(UMA)
    config = OrchestratorConfig(
        poll_interval_s=0.001, kill_timeout_s=0.02, admission_timeout_s=0.2, eviction_cooldown_s=60
    )
    specs = [
        spec("a", {"host": 22 * GIB}),
        spec("b", {"host": 40 * GIB}),
        spec("c", {"host": 20 * GIB}),
    ]
    orch = make_orchestrator(host, store, specs, clock=clock, config=config)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        other = await orch.acquire("c", "z")
        host.behaviour[first.workload_id] = "unkillable"
        with pytest.raises(EvictionFailed):
            await orch.acquire("b", "y", approved_victims=[first.workload_id])
        for _ in range(3):
            clock.advance(5000)
            cooling = orch.cooling("a")
            assert cooling is not None
            assert cooling.retry_after_s(clock()) == 60
            with pytest.raises(LeaseEvicted) as told:
                orch.renew(first.lease.lease_id, "x")
            assert told.value.retry_after_s == 60
            with pytest.raises(RecentlyEvicted):
                await orch.acquire("a", "x")
        assert other.workload_id in {lease.workload_id for lease in store.list_leases()}
        host.release_children(host.process_of(first.workload_id))
        released = await orch.release(first.lease.lease_id, "x")
        assert released.state is WorkloadState.STOPPED
        clock.advance(59)
        assert orch.cooling("a") is not None
        clock.advance(2)
        assert orch.cooling("a") is None

    asyncio.run(scenario())


def test_instances_that_stop_together_are_one_eviction() -> None:
    found = Evictions(60)
    found.began("w1", "a", "l1", "evicted", 0, owner="x")
    found.began("w2", "a", "l2", "evicted", 0, owner="x")
    found.ended("w2", 5 * S)
    cooling = found.cooling("a", 500 * S)
    assert cooling is not None
    assert (cooling.workload_id, cooling.cooldown_s) == ("w1", 60)
    found.ended("w1", 500 * S)
    cooling = found.cooling("a", 500 * S)
    assert cooling is not None
    assert cooling.retry_after_s(500 * S) == 60
    assert found.cooling("a", 560 * S) is None
    found.began("w3", "a", "l3", "evicted", 600 * S, owner="x")
    again = found.cooling("a", 600 * S)
    assert again is not None
    assert again.cooldown_s == 120


def test_the_wait_told_to_an_owner_is_that_of_the_whole_profile(store: StateStore) -> None:
    clock = ManualClock()
    host = SimHost(UMA)
    config = OrchestratorConfig(
        poll_interval_s=0.001, kill_timeout_s=0.02, admission_timeout_s=0.2, eviction_cooldown_s=60
    )
    specs = [spec("a", {"host": 20 * GIB}), spec("b", {"host": 50 * GIB})]
    orch = make_orchestrator(host, store, specs, clock=clock, config=config)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        second = await orch.acquire("a", "x")
        host.behaviour[second.workload_id] = "unkillable"
        with pytest.raises(EvictionFailed):
            await orch.acquire("b", "y")
        clock.advance(61)
        with pytest.raises(LeaseEvicted, match=first.workload_id) as told:
            orch.renew(first.lease.lease_id, "x")
        assert told.value.retry_after_s == 60

    asyncio.run(scenario())


def test_a_stop_that_lasts_is_not_forgotten_among_many() -> None:
    found = Evictions(60)
    found.began("slow", "a", "slow", "evicted", 0, owner="x")
    for index in range(600):
        found.began(f"w{index}", f"s{index}", f"l{index}", "evicted", 0, owner="x")
        found.ended(f"w{index}", 0)
    assert found.of_lease("slow", 0) is not None
    found.ended("slow", 0)
    assert found.cooling("a", 61 * S) is None


def test_only_the_owner_learns_what_became_of_a_lease(store: StateStore) -> None:
    orch, _ = two(store, ManualClock())

    async def scenario() -> None:
        first = await orch.acquire("a", "alice")
        lease_id = first.lease.lease_id
        with pytest.raises(LeaseOwnerMismatch) as before:
            orch.renew(lease_id, "bob")
        await orch.acquire("b", "carol")
        with pytest.raises(LeaseOwnerMismatch) as after:
            orch.renew(lease_id, "bob")
        with pytest.raises(LeaseOwnerMismatch) as released:
            await orch.release(lease_id, "bob")
        assert str(before.value) == str(after.value) == str(released.value)
        with pytest.raises(LeaseEvicted) as told:
            orch.renew(lease_id, "alice")
        assert "alice" not in repr(told.value.evicted) + str(told.value.details())
        orch._inconsistent = "the store failed"
        with pytest.raises(OrchestratorInconsistent):
            orch.renew(lease_id, "alice")
        with pytest.raises(OrchestratorInconsistent):
            await orch.release(lease_id, "alice")

    asyncio.run(scenario())


def test_while_it_stops_a_renewal_is_refused_and_a_release_waits(store: StateStore) -> None:
    orch, host = two(store, ManualClock(), kill_timeout_s=0.5)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        host.behaviour[first.workload_id] = "unkillable"
        with pytest.raises(EvictionFailed):
            await orch.acquire("b", "y")
        with pytest.raises(LeaseEvicted):
            orch.renew(first.lease.lease_id, "x")
        with pytest.raises(LeaseOwnerMismatch):
            orch.renew(first.lease.lease_id, "y")
        release = asyncio.create_task(orch.release(first.lease.lease_id, "x"))
        await asyncio.sleep(0.01)
        assert not release.done()
        host.release_children(host.process_of(first.workload_id))
        assert (await release).state is WorkloadState.STOPPED

    asyncio.run(scenario())


def test_a_restart_forgets_evictions(store: StateStore) -> None:
    clock = ManualClock()
    orch, host = two(store, clock)

    async def scenario() -> None:
        first = await orch.acquire("a", "x")
        second = await orch.acquire("b", "y")
        assert orch.cooling("a") is not None
        await orch.release(second.lease.lease_id, "y")
        specs = [spec(name, {"host": 40 * GIB}) for name in ("a", "b")]
        later = make_orchestrator(host, store, specs, clock=clock)
        assert later.cooling("a") is None
        with pytest.raises(UnknownLease):
            later.renew(first.lease.lease_id, "x")

    asyncio.run(scenario())


def test_a_running_instance_can_be_reused_during_the_cooldown(tmp_path: Path) -> None:
    """Joining it stops nobody. Only a further one would."""
    raw = make_config(tmp_path).model_dump(mode="json")
    for workload in raw["workloads"]:
        if workload["name"] == "big":
            workload["placement_group"] = "chat"
    app = create_app(ServerSettings(config=DaemonConfig.model_validate(raw), driver="fake"))

    async def scenario() -> None:
        async with running(app) as c:
            await c.request("POST", "/leases", {"workload": "big", "owner": "a"})
            body = {"workload": "big", "owner": "b"}
            second = (await c.request("POST", "/leases", body)).data
            assert second["evicted"]
            plan = (await c.request("POST", "/plan", {"workload": "big"})).data
            assert not plan["feasible"]
            assert "retry_after_s" not in plan, "a dashboard of 0.6.0 would refuse it"
            assert any("Retry after" in reason for reason in plan["reasons"])
            assert plan["reusable"]["workload_id"] == second["workload_id"]
            choice = {"environment": "local", "workload": "big"}
            (only,) = (await c.request("POST", "/placement", choice)).data["candidates"]
            assert only["reuse"]
            assert only["reuse_id"] == second["workload_id"]
            assert only["victims"] == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("idle_ttl_s", "every"), [(None, 10.0), (300.0, 10.0), (30.0, 10.0), (6.0, 2.0)]
)
def test_run_notices_an_eviction_within_ten_seconds(idle_ttl_s: float | None, every: float) -> None:
    class Client:
        def call(self, method: str, path: str, body: object = None) -> dict[str, Any]:
            lease = {"lease_id": "l", "idle_ttl_s": idle_ttl_s}
            return {} if path == "/plan" else {"workload_id": "w", "lease": lease}

    session = _LeaseSession(Client(), "me", {"workload": "a"})  # type: ignore[arg-type]
    assert session._acquire(as_json=False) == every


@pytest.fixture
def daemon_url(tmp_path: Path) -> Iterator[str]:
    config = make_config(tmp_path)
    policies = {name: rule for name, rule in config.policies.items() if name != "small"}
    config = config.model_copy(update={"policies": policies})
    app = create_app(ServerSettings(config=config, driver="fake"))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


def test_every_client_gets_the_facts_of_an_eviction(daemon_url: str) -> None:
    """The CLI with ``--json``, MCP inside the daemon, and MCP in a process of its own."""
    client = BallastClient(daemon_url)
    held = client.call("POST", "/leases", {"workload": "small", "owner": "a"})
    big = client.call("POST", "/leases", {"workload": "big", "owner": "b"})
    lease_id = held["lease"]["lease_id"]

    def check(error: dict[str, Any], code: str = "lease_evicted") -> None:
        assert error["code"] == code
        (facts,) = error["details"]
        assert (facts["workload"], facts["reason"]) == ("small", "evicted")
        assert facts["evicted_for"]["id"] == big["workload_id"]
        assert 0 < facts["retry_after_s"] <= 60

    where = ["--owner", "a", "--url", daemon_url, "--json"]
    for action in ("renew", "release"):
        done = CliRunner().invoke(main, ["lease", action, lease_id, *where])
        assert done.exit_code == 4
        check(json.loads(done.stdout)["error"])
    refused = CliRunner().invoke(main, ["lease", "acquire", "small", *where])
    check(json.loads(refused.stdout)["error"], "recently_evicted")

    arguments = {"lease_id": lease_id, "owner": "a"}
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "release_lease", "arguments": arguments},
    }
    told = client.call("POST", "/mcp", call)["result"]
    assert told["isError"]
    check(told["structuredContent"]["error"])
    with pytest.raises(ToolFailure) as failed:
        asyncio.run(RemoteBackend(client).release_lease(ReleaseRequest(**arguments)))
    check(failed.value.payload()["error"])
