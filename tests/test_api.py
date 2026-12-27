"""In-process HTTP API tests (fake driver, real SQLite WAL store, real lifespan)."""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import sys
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from ballastd.api import server
from ballastd.api.auth import (
    AuthConfig,
    Scope,
    bearer_token,
    ensure_bind_allowed,
    is_loopback_host,
)
from ballastd.api.runtime import ServerSettings, build_components
from ballastd.api.server import BoundSockets, bind_sockets, create_app, status_for
from ballastd.config import DaemonConfig
from ballastd.errors import BallastError, ConfigError, UnknownLease
from ballastd.orchestrator import InsufficientMemory
from tests.asgi import AsgiClient, running

GIB = 2**30
READ = "r" * 24
MUTATE = "m" * 24


def make_config(tmp_path: Path, **daemon: Any) -> DaemonConfig:
    def workload(name: str, gib: int) -> dict[str, Any]:
        return {
            "name": name,
            "charges": {"host": f"{gib}GiB"},
            "launch": {"argv": ["/bin/true"]},
            "stop_grace_s": 0.5,
            "startup_timeout_s": 2.0,
        }

    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {
                "driver": "fake",
                "sweep_interval_s": 0.05,
                "reap_interval_s": 0.05,
                "admission_timeout_s": 2.0,
                **daemon,
            },
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": "64GiB",
                        "floor_bytes": "4GiB",
                    }
                ],
                "domains": [{"id": "host", "kind": "host", "pool": "unified"}],
            },
            "workloads": [
                workload("small", 20),
                workload("big", 45),
                workload("pinned", 10),
                workload("huge", 55),
            ],
            "policies": {"pinned": {"evictable": False}, "small": {"priority": -1}},
        }
    )


def run_app(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    *,
    auth: AuthConfig | None = None,
) -> None:
    settings = ServerSettings(
        config=make_config(tmp_path), driver="fake", auth=auth or AuthConfig()
    )

    async def main() -> None:
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(main())


# -- bind safety and auth primitives ---------------------------------------------------


class TestBindSafety:
    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.10", "203.0.113.7", "example.test"])
    def test_non_loopback_refused_without_auth(self, tmp_path: Path, host: str) -> None:
        with pytest.raises(ConfigError, match="refusing to bind"):
            ServerSettings(config=make_config(tmp_path), driver="fake", host=host)

    @pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.1", "::1", "[::1]", "localhost"])
    def test_loopback_allowed(self, host: str) -> None:
        assert is_loopback_host(host)
        ensure_bind_allowed(host, AuthConfig())

    def test_non_loopback_allowed_with_auth(self, tmp_path: Path) -> None:
        auth = AuthConfig.from_tokens(mutate=[MUTATE])
        settings = ServerSettings(
            config=make_config(tmp_path), driver="fake", host="0.0.0.0", auth=auth
        )
        assert settings.auth.enabled

    def test_uds_only_needs_no_auth(self, tmp_path: Path) -> None:
        ServerSettings(
            config=make_config(tmp_path),
            driver="fake",
            host="0.0.0.0",
            tcp=False,
            uds=tmp_path / "s",
        )


class TestAuthConfig:
    @pytest.mark.parametrize("token", ["short", " " + "x" * 20, "x" * 20 + "\n"])
    def test_weak_tokens_rejected(self, token: str) -> None:
        with pytest.raises(ConfigError):
            AuthConfig.from_tokens(read=[token])

    def test_scopes(self) -> None:
        auth = AuthConfig.from_env(
            {"R": f"{READ},{'q' * 20}", "M": MUTATE}, read_var="R", mutate_var="M"
        )
        assert auth.scopes_for(READ) == frozenset({Scope.READ})
        assert auth.scopes_for("q" * 20) == frozenset({Scope.READ})
        assert auth.scopes_for(MUTATE) == frozenset({Scope.READ, Scope.MUTATE})
        assert auth.scopes_for("nope" * 5) is None
        assert auth.scopes_for(None) is None
        assert not AuthConfig.from_env({}, read_var="R", mutate_var="M").enabled

    @pytest.mark.parametrize(
        ("header", "token"),
        [
            ("Bearer abc", "abc"),
            ("bearer  abc ", "abc"),
            ("Basic abc", None),
            ("Bearer ", None),
            (None, None),
            ("", None),
        ],
    )
    def test_bearer_parsing(self, header: str | None, token: str | None) -> None:
        assert bearer_token(header) == token

    def test_error_status_mapping(self) -> None:
        assert status_for(UnknownLease("x")) == 404
        assert status_for(BallastError("x")) == 500


# -- endpoints -------------------------------------------------------------------------


def test_health_ready_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.node", lambda: "test-machine")

    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("GET", "/health")).data["status"] == "ok"
        ready = await c.request("GET", "/ready")
        assert ready.status == 200, ready.data
        assert set(ready.data["checks"]) == {
            "recovery",
            "store",
            "orchestrator",
            "admission",
            "probe_sweep",
            "background",
            "reaper",
        }
        status = (await c.request("GET", "/status")).data
        (pool,) = status["pools"]
        assert pool["floor_bytes"] == 4 * GIB
        assert pool["capacity_bytes"] == 64 * GIB
        assert pool["headroom_bytes"] == 64 * GIB
        assert pool["observed_headroom_bytes"] == 64 * GIB  # nothing reserved: the same
        assert pool["admissible_bytes"] == 60 * GIB
        assert status["driver"] == "fake"
        assert status["display_name"] == "test-machine"
        assert status["psi"] == {
            "enabled": False,
            "thrashing": None,
            "reason": None,
            "some_avg10": None,
            "full_avg10": None,
            "some_limit": None,
            "full_limit": None,
            "level": None,
            "available_percent": None,
            "errors": [],
        }

    run_app(tmp_path, scenario)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/plan", {"workload": "small", "dryRun": True}),
        ("POST", "/leases", {"workload": "small", "owner": "a", "estimated_gb": 3}),
        ("POST", "/leases/lease-x/renew", {"owner": "a", "extra": 1}),
        ("DELETE", "/leases/lease-x", {"owner": "a", "force": True}),
        ("POST", "/profiles/small/activate", {"owner": "a", "dryRun": True}),
        ("POST", "/workloads/w/stop", {"wait": True, "dryRun": True}),
        ("POST", "/leases", {"workload": "small", "owner": "UPPER CASE"}),
        ("POST", "/leases", {"workload": "small", "owner": "a", "ttl_s": "10"}),
        ("POST", "/plan", {}),
    ],
)
def test_unknown_or_invalid_fields_are_422(
    tmp_path: Path, method: str, path: str, body: dict[str, Any]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        resp = await c.request(method, path, body)
        assert resp.status == 422, resp.data
        error = resp.data["error"]
        assert error["code"] == "validation_error"
        assert error["details"]
        assert all({"loc", "msg", "type"} <= set(d) for d in error["details"])
        assert (await c.request("GET", "/leases")).data == []  # nothing was mutated

    run_app(tmp_path, scenario)


def test_malformed_json_is_422(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        resp = await c.request(
            "POST", "/plan", raw=b"{nope", headers={"content-type": "application/json"}
        )
        assert resp.status == 422

    run_app(tmp_path, scenario)


def test_lease_lifecycle(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        plan = await c.request("POST", "/plan", {"workload": "small"})
        assert plan.status == 200
        assert plan.data["feasible"]
        assert not plan.data["needs_eviction"]
        assert (await c.request("GET", "/leases")).data == []  # plan mutated nothing

        acq = await c.request("POST", "/leases", {"workload": "small", "owner": "agent-1"})
        assert acq.status == 201, acq.data
        lease = acq.data["lease"]
        assert lease["state"] == "running"
        lid = lease["lease_id"]

        status = (await c.request("GET", "/status")).data
        assert status["pools"][0]["debt_bytes"] == 20 * GIB
        assert [w["workload_id"] for w in status["workloads"]] == [acq.data["workload_id"]]

        renew = await c.request("POST", f"/leases/{lid}/renew", {"owner": "agent-1"})
        assert renew.status == 200
        wrong = await c.request("POST", f"/leases/{lid}/renew", {"owner": "agent-2"})
        assert wrong.status == 409
        assert wrong.data["error"]["code"] == "lease_owner_mismatch"

        rel = await c.request("DELETE", f"/leases/{lid}", {"owner": "agent-1"})
        assert rel.status == 200, rel.data
        assert rel.data["state"] == "stopped"
        assert (await c.request("GET", "/leases")).data == []
        status = (await c.request("GET", "/status")).data
        assert status["pools"][0]["debt_bytes"] == 0
        assert status["pools"][0]["headroom_bytes"] == 64 * GIB

        again = await c.request("DELETE", f"/leases/{lid}", {"owner": "agent-1"})
        assert again.status == 404
        assert again.data["error"]["code"] == "unknown_lease"
        finished = await c.request("GET", "/workloads?include_finished=true")
        assert [w["state"] for w in finished.data] == ["stopped"]
        assert (await c.request("GET", "/workloads")).data == []

    run_app(tmp_path, scenario)


def test_eviction_and_insufficient_memory(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        small = (await c.request("POST", "/leases", {"workload": "small", "owner": "a"})).data
        plan = (await c.request("POST", "/plan", {"workload": "big"})).data
        assert plan["feasible"]
        assert plan["victims"] == [small["workload_id"]]

        big = await c.request("POST", "/leases", {"workload": "big", "owner": "b"})
        assert big.status == 201, big.data
        assert big.data["evicted"] == [small["workload_id"]]
        leases = (await c.request("GET", "/leases")).data
        assert [x["owner"] for x in leases] == ["b"]

        # Pinned workloads are never evicted: "huge" cannot fit while "pinned" runs.
        await c.request("DELETE", f"/leases/{big.data['lease']['lease_id']}", {"owner": "b"})
        await c.request("POST", "/leases", {"workload": "pinned", "owner": "p"})
        plan = (await c.request("POST", "/plan", {"workload": "huge"})).data
        assert not plan["feasible"]
        refused = await c.request("POST", "/leases", {"workload": "huge", "owner": "h"})
        assert refused.status == 409
        assert refused.data["error"]["code"] == InsufficientMemory.code
        unknown = await c.request("POST", "/plan", {"workload": "nope"})
        assert unknown.status == 404
        assert unknown.data["error"]["code"] == "unknown_spec"

    run_app(tmp_path, scenario)


def test_plan_and_lease_say_that_a_higher_priority_stands_in_the_way(tmp_path: Path) -> None:
    config = make_config(tmp_path, admission_timeout_s=60.0)
    important = config.policies["small"].model_copy(update={"priority": 10})
    config = config.model_copy(update={"policies": {"small": important}})
    settings = ServerSettings(config=config, driver="fake", auth=AuthConfig())

    async def scenario(c: AsgiClient) -> None:
        small = (await c.request("POST", "/leases", {"workload": "small", "owner": "a"})).data
        plan = (await c.request("POST", "/plan", {"workload": "big"})).data
        assert not plan["feasible"]
        assert plan["victims"] == []
        assert "higher priority" in plan["summary"]
        assert small["workload_id"] in plan["summary"]
        (reason,) = plan["reasons"]
        assert "higher priority than 0" in reason
        assert small["workload_id"] in reason
        refused = await asyncio.wait_for(
            c.request("POST", "/leases", {"workload": "big", "owner": "b"}), 5.0
        )
        assert refused.status == 409
        assert refused.data["error"]["code"] == InsufficientMemory.code
        assert "higher priority" in refused.data["error"]["message"]
        assert small["workload_id"] in refused.data["error"]["message"]
        assert [x["owner"] for x in (await c.request("GET", "/leases")).data] == ["a"]
        (kept,) = (await c.request("GET", "/workloads")).data
        assert (kept["workload_id"], kept["state"]) == (small["workload_id"], "running")

    async def main() -> None:
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(main())


def test_profiles_and_workload_stop(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        profiles = (await c.request("GET", "/profiles")).data
        assert [p["name"] for p in profiles] == ["small", "big", "pinned", "huge"]
        assert profiles[2]["evictable"] is False
        assert profiles[0]["priority"] == -1

        act = await c.request("POST", "/profiles/small/activate", {"owner": "ops"})
        assert act.status == 201, act.data
        wid = act.data["workload_id"]
        profiles = (await c.request("GET", "/profiles")).data
        assert profiles[0]["active"] == [wid]

        stop = await c.request("POST", f"/workloads/{wid}/stop")
        assert stop.status == 200, stop.data
        assert stop.data["state"] == "stopped"
        assert (await c.request("GET", "/leases")).data == []
        again = await c.request("POST", f"/workloads/{wid}/stop", {"wait": False})
        assert again.data["state"] == "stopped"
        missing = await c.request("POST", "/workloads/nope/stop")
        assert missing.status == 404

    run_app(tmp_path, scenario)


def test_bearer_scopes(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("GET", "/health")).status == 200  # liveness stays open
        missing = await c.request("GET", "/status")
        assert missing.status == 401
        assert missing.headers["www-authenticate"].startswith("Bearer")
        assert (await c.request("GET", "/status", token="x" * 30)).status == 401
        assert (await c.request("GET", "/status", token=READ)).status == 200
        body = {"workload": "small", "owner": "a"}
        forbidden = await c.request("POST", "/leases", body, token=READ)
        assert forbidden.status == 403
        assert forbidden.data["error"]["code"] == "forbidden"
        assert (await c.request("GET", "/leases", token=MUTATE)).data == []
        ok = await c.request("POST", "/leases", body, token=MUTATE)
        assert ok.status == 201

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


# -- MCP over streamable HTTP (mounted on the daemon) ----------------------------------


def _rpc(method: str, params: dict[str, Any] | None = None, id_: int = 1) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def test_mcp_http(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        init = await c.request(
            "POST", "/mcp", _rpc("initialize", {"protocolVersion": "2025-06-18"}), token=READ
        )
        assert init.status == 200
        assert init.data["result"]["protocolVersion"] == "2025-06-18"
        note = await c.request(
            "POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, token=READ
        )
        assert note.status == 202
        assert note.body == b""
        tools = (await c.request("POST", "/mcp", _rpc("tools/list"), token=READ)).data
        names = [t["name"] for t in tools["result"]["tools"]]
        assert names == [
            "get_status",
            "get_headroom_recommendation",
            "plan_workload",
            "acquire_lease",
            "release_lease",
            "doctor",
            "list_reservations",
            "reserve_memory",
            "renew_reservation",
            "release_reservation",
            "drain",
            "get_auto_optimise_settings",
            "set_auto_optimise_settings",
            "get_ownership_settings",
            "set_ownership_settings",
            "get_advanced_settings",
            "set_advanced_settings",
            "run_benchmark",
            "plan_tuning",
            "apply_tuning",
        ]

        status = await c.request(
            "POST", "/mcp", _rpc("tools/call", {"name": "get_status"}), token=READ
        )
        result = status.data["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["pools"][0]["pool"] == "unified"

        args = {"workload": "small", "owner": "agent"}
        denied = await c.request(
            "POST",
            "/mcp",
            _rpc("tools/call", {"name": "acquire_lease", "arguments": args}),
            token=READ,
        )
        assert denied.status == 403
        assert denied.data["error"]["code"] == -32001

        bad = await c.request(
            "POST",
            "/mcp",
            _rpc("tools/call", {"name": "acquire_lease", "arguments": {**args, "dryRun": True}}),
            token=MUTATE,
        )
        assert bad.data["result"]["isError"] is True
        assert bad.data["result"]["structuredContent"]["error"]["code"] == "validation_error"

        acq = await c.request(
            "POST",
            "/mcp",
            _rpc("tools/call", {"name": "acquire_lease", "arguments": args}),
            token=MUTATE,
        )
        lease = acq.data["result"]["structuredContent"]["lease"]
        rel = await c.request(
            "POST",
            "/mcp",
            _rpc(
                "tools/call",
                {
                    "name": "release_lease",
                    "arguments": {"lease_id": lease["lease_id"], "owner": "agent"},
                },
            ),
            token=MUTATE,
        )
        assert rel.data["result"]["structuredContent"]["state"] == "stopped"

        assert (await c.request("POST", "/mcp", _rpc("ping"))).status == 401
        assert (await c.request("GET", "/mcp", token=READ)).status == 405
        evil = await c.request(
            "POST", "/mcp", _rpc("ping"), token=READ, headers={"origin": "http://evil.example"}
        )
        assert evil.status == 403
        local = await c.request(
            "POST", "/mcp", _rpc("ping"), token=READ, headers={"origin": "http://localhost:3000"}
        )
        assert local.status == 200
        parse = await c.request(
            "POST", "/mcp", raw=b"{", token=READ, headers={"content-type": "application/json"}
        )
        assert parse.status == 400
        assert parse.data["error"]["code"] == -32700
        wrong_type = await c.request(
            "POST", "/mcp", raw=b"{}", token=READ, headers={"content-type": "text/plain"}
        )
        assert wrong_type.status == 415
        version = await c.request(
            "POST",
            "/mcp",
            _rpc("ping"),
            token=READ,
            headers={"mcp-protocol-version": "1999-01-01"},
        )
        assert version.status == 400

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]))


@pytest.mark.linux
def test_openapi_and_production_wiring(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    spec = create_app(ServerSettings(config=cfg, driver="fake")).openapi()
    assert "/mcp" not in spec["paths"]
    expected = {"/status", "/plan", "/leases", "/profiles/{profile_name}/activate"}
    assert expected <= set(spec["paths"])
    # Building production components is side-effect free (no cgroup is created here).
    components = build_components(cfg, "process")
    # Always the dispatcher in process mode; native workloads never invoke docker.
    assert type(components.driver).__name__ == "DispatchDriver"
    assert components.guard is not None
    assert not (tmp_path / "state").exists()


def test_auth_before_body_and_http_envelopes(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        AuthConfig.from_env({"R": ",,"}, read_var="R", mutate_var="M")

    async def scenario(c: AsgiClient) -> None:
        headers = {"content-type": "application/json"}
        assert (await c.request("POST", "/plan", raw=b"{", headers=headers)).status == 401
        assert (await c.request("GET", "/doctor")).status == 401
        for method, path, status in (("GET", "/missing", 404), ("POST", "/status", 405)):
            reply = await c.request(method, path, token=READ)
            assert reply.status == status
            assert set(reply.data["error"]) == {"code", "details", "message"}
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "acquire_lease"},
        }
        assert (await c.request("POST", "/mcp", [call], token=READ)).status == 403

    run_app(tmp_path, scenario, auth=AuthConfig.from_tokens(read=[READ]))


def test_exclusive_runtime_and_background_health(tmp_path: Path) -> None:
    from ballastd.api.runtime import DaemonRuntime  # noqa: PLC0415
    from ballastd.api.service import BallastService  # noqa: PLC0415
    from ballastd.errors import StateStoreLocked  # noqa: PLC0415

    async def scenario() -> None:
        settings = ServerSettings(config=make_config(tmp_path), driver="fake")
        first, second = DaemonRuntime(settings), DaemonRuntime(settings)
        await first.start()
        try:
            with pytest.raises(StateStoreLocked):
                await second.start()
            service = BallastService(first)
            first.last_reap_error = "failed"
            assert not service.ready().ready
            first.last_reap_error = None
            task = first.background_tasks[0]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not service.ready().checks["background"].ok
        finally:
            await first.stop()
        await second.start()
        await second.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_socket_replacement_survives_cleanup(tmp_path: Path, short_path: Path) -> None:
    path = short_path / "service.sock"
    settings = ServerSettings(config=make_config(tmp_path), driver="fake", uds=path, tcp=False)
    bound = bind_sockets(settings)
    with socket.socket(socket.AF_UNIX) as replacement:
        path.unlink()
        replacement.bind(str(path))
        bound.close()
        assert path.is_socket()
        with pytest.raises(ConfigError):
            bind_sockets(settings)
        assert path.is_socket()


@pytest.fixture
def uds_settings(tmp_path: Path, short_path: Path) -> ServerSettings:
    path = short_path / "s.sock"
    return ServerSettings(config=make_config(tmp_path), driver="fake", uds=path, tcp=False)


def crash(bound: BoundSockets) -> None:
    """End a server as SIGKILL does: the kernel closes everything, nobody tidies up."""
    assert bound.unix is not None
    for sock in bound.sockets:
        sock.close()
    os.close(bound.unix.lock_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_a_server_replaces_the_socket_that_a_crashed_one_left(uds_settings: ServerSettings) -> None:
    path = uds_settings.uds
    assert path is not None
    for _ in range(2):
        crash(bind_sockets(uds_settings))
        assert path.is_socket()
    bind_sockets(uds_settings).close()
    assert not path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
@pytest.mark.parametrize("after_a_crash", [False, True])
@pytest.mark.parametrize("bound_as", ["s.sock", "link/s.sock", "@s.sock", "a\u2028b", "relative"])
def test_a_socket_that_another_program_bound_is_never_replaced(
    uds_settings: ServerSettings,
    monkeypatch: pytest.MonkeyPatch,
    bound_as: str,
    after_a_crash: bool,
) -> None:
    """Whatever name it was bound under, and also if ballastd had a socket there before."""
    path = uds_settings.uds
    assert path is not None
    if after_a_crash:
        crash(bind_sockets(uds_settings))
        path.unlink()
    (path.parent / "link").symlink_to(path.parent)
    monkeypatch.chdir(path.parent)
    name = Path(bound_as if bound_as.startswith(("@", "rel")) else path.parent / bound_as)
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(name))
        if not path.exists():
            path.hardlink_to(name)
        with pytest.raises(ConfigError, match="no record of"):
            bind_sockets(uds_settings)
        other.listen()
        with pytest.raises(ConfigError, match="in use"):
            bind_sockets(uds_settings)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
    with pytest.raises(ConfigError, match="no record of"):
        bind_sockets(uds_settings)
    path.unlink()
    bind_sockets(uds_settings).close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
@pytest.mark.parametrize(
    "content", ["notes\n", "1 2\n3 4\n", "1 2", "7" * 300, f"1 {'2' * 253}\ndata"]
)
def test_a_file_that_is_no_lock_file_keeps_its_content(
    uds_settings: ServerSettings, content: str
) -> None:
    lock = Path(f"{uds_settings.uds}.lock")
    lock.write_text(content)
    for _ in range(2):
        with pytest.raises(ConfigError, match="not a lock file"):
            bind_sockets(uds_settings)
    assert lock.read_text() == content
    lock.unlink()
    other = lock.with_name("other")
    other.touch()
    lock.hardlink_to(other)
    with pytest.raises(ConfigError, match="not a lock file"):
        bind_sockets(uds_settings)
    assert other.read_text() == ""
    other.unlink()
    bind_sockets(uds_settings).close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_a_server_too_busy_to_answer_does_not_hold_up_the_start(
    uds_settings: ServerSettings,
) -> None:
    path = uds_settings.uds
    assert path is not None
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(path))
        other.listen(1)
        with ExitStack() as clients:
            for _ in range(4):
                client = clients.enter_context(socket.socket(socket.AF_UNIX))
                client.setblocking(False)
                client.connect_ex(str(path))
            with pytest.raises(ConfigError, match=r"in use|no record of"):
                bind_sockets(uds_settings)
        assert path.is_socket()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
@pytest.mark.parametrize("call", ["_answers", "_read_record"])
def test_a_file_put_in_the_place_of_a_stale_socket_stays(
    uds_settings: ServerSettings, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    path = uds_settings.uds
    assert path is not None
    crash(bind_sockets(uds_settings))

    really = getattr(server, call)

    def replace(about: Any) -> Any:
        if path.is_socket():
            path.unlink()
            path.write_text("notes")
        return really(about)

    monkeypatch.setattr(server, call, replace)
    with pytest.raises(ConfigError):
        bind_sockets(uds_settings)
    assert path.read_text() == "notes"


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_a_file_put_in_the_place_of_a_socket_that_cannot_be_recorded_stays(
    uds_settings: ServerSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = uds_settings.uds
    assert path is not None

    def replace(*_: object) -> int:
        path.unlink()
        path.write_text("notes")
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(os, "pwrite", replace)
    with pytest.raises(OSError, match="no space"):
        bind_sockets(uds_settings)
    assert path.read_text() == "notes"


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_a_link_is_never_followed_to_a_socket(uds_settings: ServerSettings) -> None:
    path = uds_settings.uds
    assert path is not None
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(path.with_name("other")))
        other.listen()
        path.symlink_to("other")
        with pytest.raises(ConfigError, match="not a socket"):
            bind_sockets(uds_settings)
        other.setblocking(False)
        with pytest.raises(BlockingIOError):
            other.accept()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_a_lock_file_that_cannot_be_read_is_given_up(
    uds_settings: ServerSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> bytes:
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "pread", fail)
        with pytest.raises(ConfigError, match="cannot read"):
            bind_sockets(uds_settings)
    bind_sockets(uds_settings).close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_a_record_that_was_cut_short_is_not_left_behind(
    uds_settings: ServerSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = os.pwrite
    with monkeypatch.context() as patch:
        patch.setattr(os, "pwrite", lambda fd, data, at: write(fd, data[:1], at))
        with pytest.raises(OSError, match="cut short"):
            bind_sockets(uds_settings)
    assert uds_settings.uds is not None
    assert not uds_settings.uds.exists()
    crash(bind_sockets(uds_settings))
    bind_sockets(uds_settings).close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
@pytest.mark.parametrize("call", ["pwrite", "socket"])
def test_a_socket_that_could_not_be_made_or_recorded_leaves_nothing_behind(
    uds_settings: ServerSettings, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    def full(*_: object) -> int:
        raise OSError(errno.ENOSPC, "no space left on device")

    assert uds_settings.uds is not None
    with monkeypatch.context() as patch:
        patch.setattr(os if call == "pwrite" else socket, call, full)
        with pytest.raises(OSError, match="no space"):
            bind_sockets(uds_settings)
    assert not uds_settings.uds.exists()
    bind_sockets(uds_settings).close()


def test_a_drain_meant_for_another_process_does_nothing(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for pid, matches in ((os.getpid(), True), (os.getpid() + 1, False)):
            health = await c.request("GET", f"/health?pid={pid}")
            assert health.data["pid_matches"] is matches
        body = {"close": True, "expected_pid": os.getpid() + 1}
        refused = await c.request("POST", "/drain", body)
        assert refused.status == 409
        assert refused.data["error"]["code"] == "another_daemon"
        assert (await c.request("GET", "/ready")).status == 200
        drained = await c.request("POST", "/drain", {**body, "expected_pid": os.getpid()})
        assert drained.data["ok"] is True
        assert (await c.request("GET", "/ready")).status == 503

    run_app(tmp_path, scenario)


def test_failed_sweep_cannot_recommend_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ballastd.errors import ProbeError  # noqa: PLC0415

    async def scenario(c: AsgiClient) -> None:
        async def fail() -> None:
            raise ProbeError("unreadable")

        monkeypatch.setattr(c.app.state.runtime.orchestrator, "sweep", fail)
        result = await c.request("POST", "/plan", {"workload": "small"})
        assert result.data["feasible"] is False
        assert "unreadable" in result.data["summary"]

    run_app(tmp_path, scenario)
