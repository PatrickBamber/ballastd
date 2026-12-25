"""An evicted workload says why its lease ended, and does not push the next one out at once."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ballastd.cli import _evicted_line
from ballastd.errors import UnknownLease
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import LeaseEvicted, Orchestrator, OrchestratorConfig, RecentlyEvicted
from ballastd.orchestrator.evictions import Evictions
from ballastd.store import StateStore
from tests.asgi import AsgiClient
from tests.test_api import run_app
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
def store(tmp_path: Path) -> StateStore:
    return make_store(tmp_path)


def two(
    store: StateStore, clock: ManualClock, *, cooldown_s: float = 60.0
) -> tuple[Orchestrator, SimHost]:
    """Two models of which only one fits."""
    host = SimHost(UMA)
    config = OrchestratorConfig(
        poll_interval_s=0.001,
        admission_timeout_s=2.0,
        kill_timeout_s=0.05,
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
        found.began(f"w{index}", "a", f"l{index}", "evicted", now)
        found.began(f"w{index}", "a", f"l{index}", "operator_stop", now + S)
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
    found.began("w", "a", "l", "evicted", now + 3600 * S)
    later = found.cooling("a", now + 3600 * S)
    assert later is not None
    assert later.cooldown_s == 60
    assert found.cooling("b", now) is None


def test_old_leases_are_forgotten() -> None:
    found = Evictions(60)
    for index in range(600):
        found.began(f"w{index}", f"s{index}", f"l{index}", "evicted", 0)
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
