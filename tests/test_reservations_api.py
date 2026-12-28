"""HTTP + MCP tests for memory reservations and drain (fake driver, real lifespan)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.schemas import ReserveRequest
from ballastd.api.server import _StdioSession, create_app
from ballastd.config import DaemonConfig
from ballastd.errors import StateStoreUnavailable
from ballastd.link_scope import message, operation
from ballastd.mcp.backends import RemoteBackend
from ballastd.orchestrator import AdmissionTimeout, InsufficientMemory
from tests.asgi import AsgiClient, running
from tests.test_api import GIB, MUTATE, READ, make_config, run_app


def _rpc(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def _reserve(c: AsgiClient, **body: Any) -> Any:
    resp = await c.request("POST", "/reservations", {"owner": "bench", **body})
    assert resp.status == 201, resp.data
    return resp.data


def _pool(status: dict[str, Any]) -> dict[str, Any]:
    (pool,) = status["pools"]
    assert isinstance(pool, dict)
    return pool


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"owner": "o"}, "exactly one"),
        ({"owner": "o", "bytes": 1, "size": "1GiB"}, "exactly one"),
        ({"owner": "o", "bytes": 0}, "greater than 0"),
        ({"owner": "o", "bytes": -5}, "greater than 0"),
        ({"owner": "o", "bytes": "1024"}, "integer"),
        ({"owner": "o", "bytes": 1.5}, "integer"),
        ({"owner": "o", "size": "twelve gigs"}, ""),
        ({"owner": "o", "size": "0GiB"}, ""),
        ({"owner": "o", "bytes": 1, "ttl_s": 0}, ""),
        ({"owner": "o", "bytes": 1, "ttl_s": 10**9}, ""),
        ({"owner": "o", "bytes": 1, "label": "two\nlines"}, ""),
        ({"owner": "o", "bytes": 1, "evict": "no"}, ""),
        ({"owner": "o", "bytes": 1, "colour": "red"}, "extra"),
        ({"bytes": 1}, "owner"),
    ],
)
def test_reserve_request_validation(tmp_path: Path, body: dict[str, Any], fragment: str) -> None:
    async def scenario(c: AsgiClient) -> None:
        resp = await c.request("POST", "/reservations", body)
        assert resp.status == 422, resp.data
        assert resp.data["error"]["code"] == "validation_error"
        assert fragment.lower() in str(resp.data).lower()
        assert (await c.request("GET", "/reservations")).data == []

    run_app(tmp_path, scenario)


def test_closed_stdio_session_cannot_leave_a_late_admission(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        other = (await _reserve(c, size="1GiB"))["reservation"]
        sessions: dict[str, _StdioSession] = {}
        session = _StdioSession(c.app.state.service, sessions)
        body = ReserveRequest(owner="bench", bytes=1)
        with pytest.raises(AdmissionTimeout):
            await session.reserve(body)
        response = await c.request(
            "POST",
            "/mcp/reservations",
            {"session": session.key, "request": body.model_dump(exclude_none=True)},
        )
        assert response.status == 409
        assert response.data["error"]["code"] == "session_closed"
        listed = (await c.request("GET", "/reservations")).data
        assert [row["reservation_id"] for row in listed] == [other["reservation_id"]]

    run_app(tmp_path, scenario)


async def _open_sessions(
    c: AsgiClient, count: int, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, AsgiClient, asyncio.Task[Any]]]:
    """Each has a connection of its own; ``gone`` of its client ends it.

    The next one is opened only once the one before has its key, so that the order is sure."""
    keys = [f"{n:032x}" for n in range(1, count + 1)]
    taken: list[str] = []

    def take(_length: int) -> str:
        taken.append(keys[len(taken)])
        return taken[-1]

    monkeypatch.setattr("ballastd.api.server.local_boot_id", lambda: "here")
    monkeypatch.setattr("ballastd.api.server.secrets.token_hex", take)
    opened = []
    for key in keys:
        proxy = AsgiClient(c.app)
        opened.append(
            (
                key,
                proxy,
                asyncio.create_task(proxy.request("POST", "/mcp/session", {"boot_id": "here"})),
            )
        )
        async with asyncio.timeout(10):
            while key not in taken:
                await asyncio.sleep(0.001)
    return opened


async def _reserve_in(c: AsgiClient, key: str, **body: Any) -> Any:
    request = {"owner": "bench", "bytes": GIB, **body}
    return await c.request("POST", "/mcp/reservations", {"session": key, "request": request})


async def _ids(c: AsgiClient) -> set[str]:
    return {row["reservation_id"] for row in (await c.request("GET", "/reservations")).data}


def test_stdio_session_releases_only_what_it_reserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        plain = (await _reserve(c, size="1GiB"))["reservation"]["reservation_id"]
        first, second = await _open_sessions(c, 2, monkeypatch)
        await asyncio.sleep(0.05)
        mine = (await _reserve_in(c, first[0])).data["reservation"]["reservation_id"]
        theirs = (await _reserve_in(c, second[0])).data["reservation"]["reservation_id"]
        assert await _ids(c) == {plain, mine, theirs}
        first[1].gone.set()
        assert (await first[2]).status == 200
        assert await _ids(c) == {plain, theirs}
        assert (await _reserve_in(c, first[0])).data["error"]["code"] == "session_closed"
        second[1].gone.set()
        await second[2]
        assert await _ids(c) == {plain}

    run_app(tmp_path, scenario)


def test_stdio_session_ends_a_waiting_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        blocker = (await _reserve(c, bytes=50 * GIB))["reservation"]["reservation_id"]
        ((key, proxy, opened),) = await _open_sessions(c, 1, monkeypatch)
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(_reserve_in(c, key, bytes=40 * GIB, wait_s=30))
        await asyncio.sleep(0.2)
        assert not waiting.done()
        proxy.gone.set()
        await opened
        refused = await asyncio.wait_for(waiting, 5)
        assert refused.status == 503
        assert await _ids(c) == {blocker}

    run_app(tmp_path, scenario)


def test_stdio_reservations_outlive_a_shutdown_of_the_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        ((key, _, opened),) = await _open_sessions(c, 1, monkeypatch)
        await asyncio.sleep(0.05)
        made = (await _reserve_in(c, key)).data["reservation"]["reservation_id"]
        runtime = c.app.state.runtime
        runtime.begin_shutdown()
        await asyncio.wait_for(opened, 5)
        for path, body in (
            ("/mcp/session", {"boot_id": "here"}),
            ("/mcp/reservations", {"session": key, "request": {"owner": "bench", "bytes": 1}}),
        ):
            refused = await c.request("POST", path, body)
            assert refused.data["error"]["code"] == "shutting_down"
        stored = runtime.orchestrator.store.list_reservations()
        assert [r.reservation_id for r in stored] == [made]

    run_app(tmp_path, scenario)


@pytest.mark.parametrize("peer", [("192.0.2.7", 4000), None])
def test_stdio_routes_are_only_for_this_computer(
    tmp_path: Path, peer: tuple[str, int] | None
) -> None:
    reserve = {"session": "0" * 32, "request": {"owner": "bench", "bytes": 1}}

    async def scenario(c: AsgiClient) -> None:
        c.peer = peer
        for path, body in (("/mcp/session", {"boot_id": "x"}), ("/mcp/reservations", reserve)):
            refused = await c.request("POST", path, body, token=MUTATE)
            assert refused.status == 403
            assert refused.data["error"]["code"] == "loopback_only"
            assert operation("POST", path) is None
            assert message("POST", path) is None
        for c.peer in (("127.0.0.1", 1), ("::1", 1), ("::ffff:127.0.0.1", 1)):
            gone = await c.request("POST", "/mcp/reservations", reserve, token=MUTATE)
            assert gone.data["error"]["code"] == "session_closed"
        c.peer = None
        c.server = ("/run/ballastd.sock", None)
        gone = await c.request("POST", "/mcp/reservations", reserve, token=MUTATE)
        assert gone.data["error"]["code"] == "session_closed"

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


@pytest.mark.parametrize("here", ["here", None])
def test_a_proxy_behind_a_tunnel_gets_no_session(
    tmp_path: Path, here: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.api.server.local_boot_id", lambda: here)

    async def scenario(c: AsgiClient) -> None:
        refused = await c.request("POST", "/mcp/session", {"boot_id": "elsewhere"})
        assert refused.status == 403
        assert refused.data["error"]["code"] == "loopback_only"

    run_app(tmp_path, scenario)


def test_a_failed_release_of_an_ended_session_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ballastd.api.server._RELEASE_AGAIN_S", (0.01, 0.01))

    async def scenario(c: AsgiClient) -> None:
        ((key, proxy, opened),) = await _open_sessions(c, 1, monkeypatch)
        await asyncio.sleep(0.05)
        await _reserve_in(c, key)
        orch = c.app.state.runtime.orchestrator
        release, failures = orch.release_reservation, [StateStoreUnavailable("disk")]

        def flaky(*args: Any, **kwargs: Any) -> Any:
            if failures:
                raise failures.pop()
            return release(*args, **kwargs)

        monkeypatch.setattr(orch, "release_reservation", flaky)
        proxy.gone.set()
        await opened
        assert await _ids(c) == set()

    run_app(tmp_path, scenario)


def test_a_refused_body_does_not_repeat_the_session_key(tmp_path: Path) -> None:
    key = "ABCDEF" * 6

    async def scenario(c: AsgiClient) -> None:
        refused = await _reserve_in(c, key)
        assert refused.status == 422
        assert key not in refused.body.decode()

    run_app(tmp_path, scenario)


def test_reservation_lifecycle_and_status(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        data = await _reserve(c, size="12GiB", ttl_s=120, label="4k render")
        r = data["reservation"]
        assert (r["pool"], r["bytes"], r["owner"], r["label"]) == (
            "unified",
            12 * GIB,
            "bench",
            "4k render",
        )
        assert r["ttl_s"] == 120
        assert 0 < r["expires_in_s"] <= 120
        assert data["evicted"] == []
        rid = r["reservation_id"]

        status = (await c.request("GET", "/status")).data
        pool = _pool(status)
        assert pool["reserved_bytes"] == 12 * GIB
        assert pool["debt_bytes"] == 0  # existing fields unchanged
        assert pool["headroom_bytes"] == 52 * GIB
        assert pool["observed_headroom_bytes"] == 64 * GIB
        assert pool["admissible_bytes"] == 48 * GIB
        assert [x["reservation_id"] for x in status["reservations"]] == [rid]
        listed = (await c.request("GET", "/reservations")).data
        assert [x["reservation_id"] for x in listed] == [rid]

        renew = await c.request("POST", f"/reservations/{rid}/renew", {"owner": "bench"})
        assert renew.status == 200, renew.data
        assert renew.data["ttl_s"] == 120
        assert renew.data["renewed_at_ns"] >= r["renewed_at_ns"]
        shorter = await c.request(
            "POST", f"/reservations/{rid}/renew", {"owner": "bench", "ttl_s": 30}
        )
        assert shorter.data["ttl_s"] == 30
        wrong = await c.request("POST", f"/reservations/{rid}/renew", {"owner": "thief"})
        assert wrong.status == 409
        assert wrong.data["error"]["code"] == "reservation_owner_mismatch"
        stolen = await c.request("DELETE", f"/reservations/{rid}", {"owner": "thief"})
        assert stolen.status == 409
        no_owner = await c.request("DELETE", f"/reservations/{rid}")
        assert no_owner.status == 422
        extra = await c.request(
            "POST", f"/reservations/{rid}/renew", {"owner": "bench", "idle_ttl_s": 1}
        )
        assert extra.status == 422

        rel = await c.request("DELETE", f"/reservations/{rid}", {"owner": "bench"})
        assert rel.status == 200, rel.data
        assert rel.data["reservation_id"] == rid
        status = (await c.request("GET", "/status")).data
        assert _pool(status)["reserved_bytes"] == 0
        assert _pool(status)["headroom_bytes"] == 64 * GIB
        assert _pool(status)["observed_headroom_bytes"] == 64 * GIB
        assert _pool(status)["admissible_bytes"] == 60 * GIB
        assert status["reservations"] == []

        for method, path, body in (
            ("DELETE", f"/reservations/{rid}", {"owner": "bench"}),
            ("POST", f"/reservations/{rid}/renew", {"owner": "bench"}),
        ):
            gone = await c.request(method, path, body)
            assert gone.status == 404
            assert gone.data["error"]["code"] == "unknown_reservation"

    run_app(tmp_path, scenario)


def test_reservation_blocks_plans_leases_and_other_reservations(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        await _reserve(c, bytes=40 * GIB, evict=False)  # headroom 24 GiB, floor 4
        plan = (await c.request("POST", "/plan", {"workload": "small"})).data
        assert plan["feasible"]  # 20 + 4 <= 24
        plan = (await c.request("POST", "/plan", {"workload": "big"})).data
        assert not plan["feasible"]  # 45 never fits beside a 40 GiB reservation
        big = await c.request("POST", "/leases", {"workload": "big", "owner": "a"})
        assert big.status == 409
        assert big.data["error"]["code"] == InsufficientMemory.code

        second = await c.request(
            "POST", "/reservations", {"owner": "b", "size": "21GiB", "evict": False}
        )
        assert second.status == 409
        assert second.data["error"]["code"] == InsufficientMemory.code
        fits = await c.request("POST", "/reservations", {"owner": "b", "size": "20GiB"})
        assert fits.status == 201, fits.data
        status = (await c.request("GET", "/status")).data
        assert _pool(status)["reserved_bytes"] == 60 * GIB
        assert len(status["reservations"]) == 2
        small = await c.request("POST", "/leases", {"workload": "small", "owner": "a"})
        assert small.status == 409

        too_big = await c.request("POST", "/reservations", {"owner": "b", "size": "128GiB"})
        assert too_big.status == 409
        unknown_pool = await c.request(
            "POST", "/reservations", {"owner": "b", "bytes": 1, "pool": "vram9"}
        )
        assert unknown_pool.status == 404
        assert unknown_pool.data["error"]["code"] == "unknown_pool"

    run_app(tmp_path, scenario)


def test_reservation_evicts_lower_priority_but_never_pinned(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        small = (await c.request("POST", "/leases", {"workload": "small", "owner": "a"})).data
        pinned = (await c.request("POST", "/leases", {"workload": "pinned", "owner": "p"})).data
        # headroom 64 - 30 = 34 < 40 + 4: only by evicting "small"
        refused = await c.request(
            "POST", "/reservations", {"owner": "r", "size": "40GiB", "evict": False}
        )
        assert refused.status == 409
        assert "evict=false" in refused.data["error"]["message"]
        assert sorted(x["owner"] for x in (await c.request("GET", "/leases")).data) == ["a", "p"]

        data = await _reserve(c, size="40GiB")
        assert data["evicted"] == [small["workload_id"]]
        assert data["plan"]["victims"] == [small["workload_id"]]
        assert [x["owner"] for x in (await c.request("GET", "/leases")).data] == ["p"]

        # 64 - 10 (pinned) - 40 = 14 < 20 + 4: pinned is protected, nothing else evictable
        more = await c.request("POST", "/reservations", {"owner": "r", "size": "20GiB"})
        assert more.status == 409
        assert more.data["error"]["code"] == InsufficientMemory.code
        workloads = (await c.request("GET", "/workloads")).data
        assert [w["workload_id"] for w in workloads] == [pinned["workload_id"]]

    run_app(tmp_path, scenario)


def test_reservation_ttl_expires_via_runtime_loops(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        data = await _reserve(c, size="8GiB", ttl_s=0.2)
        rid = data["reservation"]["reservation_id"]
        for _ in range(100):
            if not (await c.request("GET", "/reservations")).data:
                break
            await asyncio.sleep(0.05)
        assert (await c.request("GET", "/reservations")).data == []
        status = (await c.request("GET", "/status")).data
        assert _pool(status)["reserved_bytes"] == 0
        gone = await c.request("POST", f"/reservations/{rid}/renew", {"owner": "bench"})
        assert gone.status in (404, 410)

    run_app(tmp_path, scenario)


def test_reservation_survives_restart(tmp_path: Path) -> None:
    rid: list[str] = []

    async def first(c: AsgiClient) -> None:
        data = await _reserve(c, size="16GiB", ttl_s=600, label="kept")
        rid.append(data["reservation"]["reservation_id"])

    async def second(c: AsgiClient) -> None:
        listed = (await c.request("GET", "/reservations")).data
        assert [(x["reservation_id"], x["label"]) for x in listed] == [(rid[0], "kept")]
        assert _pool((await c.request("GET", "/status")).data)["reserved_bytes"] == 16 * GIB
        rel = await c.request("DELETE", f"/reservations/{rid[0]}", {"owner": "bench"})
        assert rel.status == 200

    run_app(tmp_path, first)
    run_app(tmp_path, second)


def test_reservations_require_pool_on_multi_pool_hosts(tmp_path: Path) -> None:
    raw = make_config(tmp_path).model_dump(mode="json")
    raw["topology"] = {
        "pools": [
            {"id": "ram", "kind": "ram", "capacity_bytes": 64 * GIB, "floor_bytes": 4 * GIB},
            {
                "id": "vram0",
                "kind": "vram",
                "capacity_bytes": 24 * GIB,
                "floor_bytes": GIB,
                "device": "nvidia:0",
            },
        ],
        "domains": [
            {"id": "host", "kind": "host", "pool": "ram"},
            {"id": "gpu0", "kind": "device", "pool": "vram0"},
        ],
    }
    config = DaemonConfig.model_validate(raw)

    async def main() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=AuthConfig())
        async with running(create_app(settings)) as c:
            missing = await c.request("POST", "/reservations", {"owner": "o", "size": "1GiB"})
            assert missing.status == 422
            assert missing.data["error"]["code"] == "invalid_reservation"
            ok = await c.request(
                "POST", "/reservations", {"owner": "o", "size": "8GiB", "pool": "vram0"}
            )
            assert ok.status == 201, ok.data
            pools = {p["pool"]: p for p in (await c.request("GET", "/status")).data["pools"]}
            assert pools["vram0"]["reserved_bytes"] == 8 * GIB
            assert pools["ram"]["reserved_bytes"] == 0

    asyncio.run(main())


def test_drain_releases_everything(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        small = (await c.request("POST", "/leases", {"workload": "small", "owner": "a"})).data
        pinned = (await c.request("POST", "/leases", {"workload": "pinned", "owner": "p"})).data
        rsv = (await _reserve(c, size="4GiB"))["reservation"]

        empty_body = await c.request("POST", "/drain", {"close": False, "force": True})
        assert empty_body.status == 422
        drained = await c.request("POST", "/drain")
        assert drained.status == 200, drained.data
        d = drained.data
        assert d["ok"] is True
        assert d["errors"] == []
        assert d["released_reservations"] == [rsv["reservation_id"]]
        assert sorted(x["lease_id"] for x in d["released_leases"]) == sorted(
            [small["lease"]["lease_id"], pinned["lease"]["lease_id"]]
        )
        assert sorted(d["stopped_workloads"]) == sorted(
            [small["workload_id"], pinned["workload_id"]]
        )
        status = (await c.request("GET", "/status")).data
        assert status["reservations"] == []
        assert _pool(status)["debt_bytes"] == 0
        assert _pool(status)["reserved_bytes"] == 0
        assert (await c.request("GET", "/leases")).data == []

        # Without close the daemon keeps serving; draining again is a no-op.
        again = (await c.request("POST", "/drain", {})).data
        assert again["ok"] is True
        assert again["released_leases"] == [] == again["released_reservations"]
        ok = await c.request("POST", "/leases", {"workload": "small", "owner": "a"})
        assert ok.status == 201

        closed = await c.request("POST", "/drain", {"close": True})
        assert closed.data["ok"] is True
        assert closed.data["stopped_workloads"] == [ok.data["workload_id"]]
        for path, body in (
            ("/leases", {"workload": "small", "owner": "a"}),
            ("/reservations", {"owner": "a", "bytes": 1}),
        ):
            refused = await c.request("POST", path, body)
            assert refused.status == 503, refused.data

    run_app(tmp_path, scenario)


def test_reservation_and_drain_scopes(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        body = {"owner": "o", "size": "1GiB"}
        assert (await c.request("GET", "/reservations")).status == 401
        assert (await c.request("GET", "/reservations", token=READ)).status == 200
        for method, path, payload in (
            ("POST", "/mcp/session", {}),
            ("POST", "/mcp/reservations", {"session": "gone", "request": body}),
            ("POST", "/reservations", body),
            ("POST", "/reservations/x/renew", {"owner": "o"}),
            ("DELETE", "/reservations/x", {"owner": "o"}),
            ("POST", "/drain", None),
        ):
            assert (await c.request(method, path, payload)).status == 401
            forbidden = await c.request(method, path, payload, token=READ)
            assert forbidden.status == 403, (path, forbidden.data)
        assert (await c.request("POST", "/reservations", body, token=MUTATE)).status == 201
        assert (await c.request("POST", "/drain", token=MUTATE)).data["ok"] is True

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


def test_mcp_reservation_tools(tmp_path: Path) -> None:
    async def call(c: AsgiClient, name: str, args: dict[str, Any], token: str) -> Any:
        resp = await c.request("POST", "/mcp", _rpc(name, args), token=token)
        assert resp.status == 200, resp.data
        return resp.data["result"]

    async def forbidden(c: AsgiClient, name: str, args: dict[str, Any]) -> None:
        resp = await c.request("POST", "/mcp", _rpc(name, args), token=READ)
        assert resp.status == 403, resp.data
        assert resp.data["error"]["data"] == {"required_scope": "mutate"}

    async def scenario(c: AsgiClient) -> None:
        await forbidden(c, "reserve_memory", {"owner": "agent", "size": "2GiB"})
        bad = await call(c, "reserve_memory", {"owner": "agent", "size": "2GiB", "x": 1}, MUTATE)
        assert bad["isError"] is True
        assert bad["structuredContent"]["error"]["code"] == "validation_error"
        both = await call(
            c, "reserve_memory", {"owner": "agent", "bytes": 1, "size": "1GiB"}, MUTATE
        )
        assert both["isError"] is True

        made = await call(c, "reserve_memory", {"owner": "agent", "size": "2GiB"}, MUTATE)
        assert made["isError"] is False
        rid = made["structuredContent"]["reservation"]["reservation_id"]
        listed = await call(c, "list_reservations", {}, READ)
        assert [x["reservation_id"] for x in listed["structuredContent"]["reservations"]] == [rid]
        status = await call(c, "get_status", {}, READ)
        assert status["structuredContent"]["pools"][0]["reserved_bytes"] == 2 * GIB

        renewed = await call(
            c, "renew_reservation", {"reservation_id": rid, "owner": "agent", "ttl_s": 60}, MUTATE
        )
        assert renewed["structuredContent"]["ttl_s"] == 60
        wrong = await call(c, "release_reservation", {"reservation_id": rid, "owner": "x"}, MUTATE)
        assert wrong["isError"] is True
        assert wrong["structuredContent"]["error"]["code"] == "reservation_owner_mismatch"
        released = await call(
            c, "release_reservation", {"reservation_id": rid, "owner": "agent"}, MUTATE
        )
        assert released["isError"] is False

        await call(c, "acquire_lease", {"workload": "small", "owner": "agent"}, MUTATE)
        await forbidden(c, "drain", {})
        drained = await call(c, "drain", {}, MUTATE)
        assert drained["isError"] is False
        assert drained["structuredContent"]["ok"] is True
        assert len(drained["structuredContent"]["stopped_workloads"]) == 1

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


def test_ready_reports_closed_admission_after_drain_close(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        ready = await c.request("GET", "/ready")
        assert ready.status == 200
        assert ready.data["checks"]["admission"] == {"ok": True, "detail": "open"}
        await _reserve(c, size="1GiB")
        drained = await c.request("POST", "/drain", {"close": True})
        assert drained.data["ok"] is True
        closed = await c.request("GET", "/ready")
        assert closed.status == 503, closed.data
        assert closed.data["ready"] is False
        assert closed.data["checks"]["admission"]["ok"] is False
        assert "closed" in closed.data["checks"]["admission"]["detail"]

    run_app(tmp_path, scenario)


def test_ready_is_false_while_draining(tmp_path: Path) -> None:
    from ballastd.api.service import BallastService  # noqa: PLC0415

    async def scenario(c: AsgiClient) -> None:
        service = c.app.state.service
        assert isinstance(service, BallastService)
        orch = service.runtime.orchestrator
        orch._draining += 1  # a drain_all in progress
        try:
            view = service.ready()
            assert view.ready is False
            assert view.checks["admission"].detail == "draining"
        finally:
            orch._draining -= 1
        assert service.ready().ready is True

    run_app(tmp_path, scenario)


def test_a_short_wait_gets_the_room_that_a_poll_would_miss(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        first = (await _reserve(c, size="40GiB"))["reservation"]["reservation_id"]
        body = {"owner": "next", "size": "30GiB"}
        refused = await c.request("POST", "/reservations", body)
        assert refused.status == 409
        (told,) = refused.data["error"]["details"]
        assert told["admissible_bytes"] == 20 * GIB
        assert told["retry_after_s"] > 0
        waiting = asyncio.ensure_future(
            c.request("POST", "/reservations", {**body, "wait_s": 20.0})
        )
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await c.request("DELETE", f"/reservations/{first}", {"owner": "bench"})
        admitted = await asyncio.wait_for(waiting, 10)
        assert admitted.status == 201
        assert admitted.data["waited"] is True
        assert admitted.data["wait_ms"] > 0
        for wrong in (-1, 61, True, "5"):
            bad = await c.request("POST", "/reservations", {**body, "wait_s": wrong})
            assert bad.status == 422

    run_app(tmp_path, scenario)


def test_nobody_gets_the_room_of_a_caller_that_hung_up(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        first = (await _reserve(c, size="40GiB"))["reservation"]["reservation_id"]
        body = {"owner": "gone", "size": "30GiB", "wait_s": 30.0}
        waiting = asyncio.ensure_future(c.request("POST", "/reservations", body))
        await asyncio.sleep(0.1)
        c.gone.set()
        await asyncio.wait({waiting}, timeout=10)
        assert waiting.done()
        c.gone.clear()
        await c.request("DELETE", f"/reservations/{first}", {"owner": "bench"})
        assert (await c.request("GET", "/reservations")).data == []

    run_app(tmp_path, scenario)


def test_the_mcp_proxy_waits_as_long_as_the_daemon_may() -> None:
    asked: list[tuple[Any, float | None]] = []

    class Client:
        timeout = 5.0

        def call(self, _m: str, _p: str, body: Any, *, timeout: float | None = None) -> Any:
            asked.append((body, timeout))
            return {}

    backend = RemoteBackend(Client())  # type: ignore[arg-type]
    for wait_s in (None, 30.0):
        request = ReserveRequest(owner="me", bytes=1, wait_s=wait_s)
        asyncio.run(backend.reserve_memory(request))
    assert [timeout for _, timeout in asked] == [None, 35.0]
    assert "wait_s" not in asked[0][0]
    assert asked[1][0]["wait_s"] == 30.0
