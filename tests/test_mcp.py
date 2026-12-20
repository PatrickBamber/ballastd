"""MCP JSON-RPC dispatcher and stdio transport (stub backend)."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any

import pytest

from ballastd.api.auth import Scope
from ballastd.api.schemas import AcquireRequest, ReleaseRequest
from ballastd.mcp import SUPPORTED_PROTOCOL_VERSIONS, McpServer, ToolFailure
from ballastd.mcp.server import FORBIDDEN, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND
from ballastd.mcp.transports import run_stdio
from ballastd.orchestrator import UnknownSpec


class StubBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def get_status(self) -> dict[str, Any]:
        self.calls.append(("status", None))
        return {"pools": []}

    async def plan_workload(self, workload: str) -> dict[str, Any]:
        if workload == "missing":
            raise UnknownSpec("no workload spec named 'missing'")
        self.calls.append(("plan", workload))
        return {"workload": workload, "feasible": True}

    async def acquire_lease(self, request: AcquireRequest) -> dict[str, Any]:
        self.calls.append(("acquire", request))
        return {"lease": {"lease_id": "lease-1"}}

    async def release_lease(self, request: ReleaseRequest) -> dict[str, Any]:
        raise ToolFailure("lease_owner_mismatch", "not yours")

    async def doctor(self) -> dict[str, Any]:
        return {"ok": True}


def handle(message: object, scopes: frozenset[Scope] | None = None) -> Any:
    backend = StubBackend()
    return asyncio.run(McpServer(backend).handle(message, scopes=scopes))


def call(name: str, arguments: object = None, **kw: Any) -> Any:
    params: dict[str, Any] = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}, **kw)


class TestProtocol:
    @pytest.mark.parametrize("requested", [*SUPPORTED_PROTOCOL_VERSIONS, "1999-01-01", None])
    def test_initialize_negotiates_version(self, requested: str | None) -> None:
        params = {} if requested is None else {"protocolVersion": requested}
        reply = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
        result = reply["result"]
        expected = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        assert result["protocolVersion"] == expected
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert result["serverInfo"]["name"] == "ballastd"

    def test_ping_and_ids(self) -> None:
        assert handle({"jsonrpc": "2.0", "id": "a", "method": "ping"}) == {
            "jsonrpc": "2.0",
            "id": "a",
            "result": {},
        }

    @pytest.mark.parametrize(
        "message",
        [
            [],
            "text",
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1},
            {"jsonrpc": "2.0", "id": True, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
            {"jsonrpc": "2.0", "id": None, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]},
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "extra": 1},
        ],
    )
    def test_invalid_requests(self, message: object) -> None:
        reply = handle(message)
        assert reply["error"]["code"] == INVALID_REQUEST

    def test_notifications_and_client_responses_get_no_reply(self) -> None:
        assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
        assert handle({"jsonrpc": "2.0", "method": "unknown/notification"}) is None
        assert handle({"jsonrpc": "2.0", "id": 3, "result": {}}) is None

    def test_unknown_method(self) -> None:
        reply = handle({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
        assert reply["error"]["code"] == METHOD_NOT_FOUND

    def test_batch(self) -> None:
        reply = handle(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "nope"},
            ]
        )
        assert [r["id"] for r in reply] == [1, 2]
        assert handle([{"jsonrpc": "2.0", "method": "notifications/initialized"}]) is None


class TestTools:
    def test_schemas_are_strict(self) -> None:
        tools = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        assert set(by_name) == {
            "get_status",
            "plan_workload",
            "acquire_lease",
            "release_lease",
            "doctor",
        }
        for tool in tools:
            schema = tool["inputSchema"]
            assert schema["type"] == "object"
            assert schema["additionalProperties"] is False
        acquire = by_name["acquire_lease"]["inputSchema"]
        assert set(acquire["required"]) == {"workload", "owner"}
        assert by_name["acquire_lease"]["annotations"]["readOnlyHint"] is False
        assert by_name["get_status"]["annotations"]["readOnlyHint"] is True

    def test_call_ok(self) -> None:
        result = call("plan_workload", {"workload": "w"})["result"]
        assert result["isError"] is False
        assert result["structuredContent"] == {"workload": "w", "feasible": True}
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("get_status", {"verbose": True}),
            ("plan_workload", {}),
            ("plan_workload", {"workload": "w", "dryRun": True}),
            ("plan_workload", {"workload": 3}),
            ("acquire_lease", {"workload": "w", "owner": "o", "ttl_s": -1}),
            ("release_lease", {"lease_id": "l"}),
        ],
    )
    def test_invalid_arguments_are_tool_errors(self, name: str, arguments: object) -> None:
        result = call(name, arguments)["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["error"]["code"] == "validation_error"

    def test_domain_errors_are_tool_errors(self) -> None:
        result = call("plan_workload", {"workload": "missing"})["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["error"]["code"] == "unknown_spec"
        result = call("release_lease", {"lease_id": "l", "owner": "o"})["result"]
        assert result["structuredContent"]["error"]["code"] == "lease_owner_mismatch"

    @pytest.mark.parametrize(
        "params",
        [
            {"name": "nope"},
            {"name": 3},
            {"name": "doctor", "arguments": []},
            {"name": "doctor", "x": 1},
        ],
    )
    def test_bad_call_params(self, params: dict[str, Any]) -> None:
        reply = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        assert reply["error"]["code"] == INVALID_PARAMS

    def test_scopes(self) -> None:
        read_only = frozenset({Scope.READ})
        args = {"workload": "w", "owner": "o"}
        assert call("acquire_lease", args, scopes=read_only)["error"]["code"] == FORBIDDEN
        assert call("get_status", scopes=read_only)["result"]["isError"] is False
        both = frozenset({Scope.READ, Scope.MUTATE})
        assert call("acquire_lease", args, scopes=both)["result"]["isError"] is False


def test_stdio_transport() -> None:
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        "",
        "{not json",
        json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "doctor"}}
        ),
    ]
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    asyncio.run(run_stdio(McpServer(StubBackend()), stdin, stdout))
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, None, 2]
    assert replies[1]["error"]["code"] == -32700
    assert replies[2]["result"]["structuredContent"] == {"ok": True}
