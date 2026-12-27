"""MCP JSON-RPC dispatcher and stdio transport (stub backend)."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any, ClassVar

import pytest

from ballastd.advancedsettings import AdvancedSettingsChange
from ballastd.api.auth import Scope
from ballastd.api.schemas import (
    AcquireRequest,
    DrainRequest,
    HeadroomRequest,
    NoArguments,
    ReleaseRequest,
    ReservationReleaseArgs,
    ReservationRenewArgs,
    ReserveRequest,
    TuneApplyRequest,
    TunePlanRequest,
)
from ballastd.autosettings import AutoSettingsChange
from ballastd.mcp import SUPPORTED_PROTOCOL_VERSIONS, McpServer, ToolFailure
from ballastd.mcp.server import (
    FORBIDDEN,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    TOOLS,
    Backend,
    Tool,
)
from ballastd.mcp.transports import run_stdio
from ballastd.orchestrator import UnknownSpec
from ballastd.ownership import OwnershipChange
from ballastd.strict import StrictModel


class StubBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def get_status(self) -> dict[str, Any]:
        self.calls.append(("status", None))
        return {"pools": []}

    async def headroom(self, request: HeadroomRequest) -> dict[str, Any]:
        self.calls.append(("headroom", request))
        return {"recommended_additional_workers": 0}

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

    async def list_reservations(self) -> dict[str, Any]:
        return {"reservations": []}

    async def reserve_memory(self, request: ReserveRequest) -> dict[str, Any]:
        self.calls.append(("reserve", request))
        return {"reservation": {"reservation_id": "rsv-1", "bytes": request.byte_count}}

    async def renew_reservation(self, request: ReservationRenewArgs) -> dict[str, Any]:
        self.calls.append(("renew_reservation", request))
        return {"reservation_id": request.reservation_id}

    async def release_reservation(self, request: ReservationReleaseArgs) -> dict[str, Any]:
        raise ToolFailure("reservation_owner_mismatch", "not yours")

    async def advanced_settings(self) -> dict[str, Any]:
        return {}

    async def change_advanced_settings(self, change: AdvancedSettingsChange) -> dict[str, Any]:
        return {}

    async def bench(self) -> dict[str, Any]:
        return {}

    async def tune_plan(self, request: TunePlanRequest) -> dict[str, Any]:
        return {}

    async def tune_apply(self, request: TuneApplyRequest) -> dict[str, Any]:
        return {}

    async def auto_settings(self) -> dict[str, Any]:
        self.calls.append(("auto_settings", None))
        return {"settings": []}

    async def change_auto_settings(self, change: AutoSettingsChange) -> dict[str, Any]:
        self.calls.append(("change_auto_settings", change))
        return {"settings": []}

    async def ownership(self) -> dict[str, Any]:
        self.calls.append(("ownership", None))
        return {"settings": {}}

    async def change_ownership(self, change: OwnershipChange) -> dict[str, Any]:
        self.calls.append(("change_ownership", change))
        return {"settings": {}}

    async def drain(self, request: DrainRequest) -> dict[str, Any]:
        self.calls.append(("drain", request))
        return {"ok": True, "errors": []}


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


LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


class CountedArguments(StrictModel):
    """Counts how often its schema is generated."""

    generated: ClassVar[int] = 0
    size: int = 1

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        cls.generated += 1
        return super().model_json_schema(*args, **kwargs)


async def _no_result(_backend: Backend, _arguments: Any) -> dict[str, Any]:
    return {}


def custom_tool(name: str, arguments: type[StrictModel] = NoArguments) -> Tool:
    return Tool(name, name.title(), f"About {name}.", arguments, Scope.READ, _no_result)


def listed(server: McpServer) -> Any:
    return asyncio.run(server.handle(LIST_TOOLS))


class TestToolList:
    def test_every_listing_is_byte_for_byte_what_the_tools_describe(self) -> None:
        server = McpServer(StubBackend())
        expected = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"tools": [t.describe() for t in TOOLS]}}
        )
        assert [json.dumps(listed(server)) for _ in range(3)] == [expected] * 3

    def test_schemas_are_generated_once_per_server(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(CountedArguments, "generated", 0)
        server = McpServer(StubBackend(), tools=(custom_tool("counted", CountedArguments),))
        for _ in range(3):
            listed(server)
        assert CountedArguments.generated == 1

    def test_a_changed_reply_does_not_reach_later_ones(self) -> None:
        server = McpServer(StubBackend())
        before = json.dumps(listed(server))
        for _ in range(2):
            tools = listed(server)["result"]["tools"]
            for tool in tools:
                tool["name"] = "changed"
                tool["annotations"].clear()
                tool["inputSchema"]["properties"]["injected"] = {"type": "string"}
            tools[2]["inputSchema"]["properties"]["workload"].clear()
            tools.pop()
        assert json.dumps(listed(server)) == before

    def test_each_server_lists_its_own_tools(self) -> None:
        one, two, none = (
            McpServer(StubBackend(), tools=tools)
            for tools in (
                (custom_tool("alpha"), custom_tool("beta", CountedArguments)),
                (custom_tool("alpha", CountedArguments),),
                (),
            )
        )
        default = McpServer(StubBackend())
        for _ in range(2):
            assert [t["name"] for t in listed(one)["result"]["tools"]] == ["alpha", "beta"]
            (alpha,) = listed(two)["result"]["tools"]
            assert set(alpha["inputSchema"]["properties"]) == {"size"}
            assert listed(none)["result"] == {"tools": []}
            assert len(listed(default)["result"]["tools"]) == len(TOOLS)


class TestTools:
    def test_schemas_are_strict(self) -> None:
        tools = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        assert set(by_name) == {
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
            "get_ownership_settings",
            "set_ownership_settings",
            "get_auto_optimise_settings",
            "set_auto_optimise_settings",
            "get_advanced_settings",
            "set_advanced_settings",
            "run_benchmark",
            "plan_tuning",
            "apply_tuning",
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


def test_rpc_responses_nulls_and_internal_errors() -> None:
    base = {"jsonrpc": "2.0", "id": 9}
    assert handle({**base, "id": None, "error": {"code": -32700, "message": "bad"}}) is None
    extra: dict[str, Any]
    for extra in ({"method": "ping", "result": {}}, {"result": {}, "error": {}}):
        assert handle({**base, **extra})["error"]["code"] == INVALID_REQUEST
    assert "result" in handle({**base, "method": "tools/list", "params": None})
    msg = {**base, "method": "tools/call", "params": {"name": "get_status", "arguments": None}}
    assert handle(msg)["result"]["isError"] is False

    class Broken(StubBackend):
        async def get_status(self) -> dict[str, Any]:
            raise RuntimeError("private detail")

    output = io.StringIO()
    lines = [msg, {**base, "id": 10, "method": "ping"}]
    asyncio.run(
        run_stdio(McpServer(Broken()), io.StringIO("\n".join(map(json.dumps, lines))), output)
    )
    replies = {r["id"]: r for r in map(json.loads, output.getvalue().splitlines())}
    assert replies[9]["error"] == {"code": -32603, "message": "Internal error"}
    assert replies[10]["result"] == {}


def test_stdio_ping_during_acquisition() -> None:
    ping = asyncio.Event()

    class Slow(StubBackend):
        async def acquire_lease(self, request: AcquireRequest) -> dict[str, Any]:
            await asyncio.wait_for(ping.wait(), 2)
            return await super().acquire_lease(request)

    class Output(io.StringIO):
        def write(self, text: str) -> int:
            if json.loads(text)["id"] == 2:
                ping.set()
            return super().write(text)

    output = Output()
    params = {"name": "acquire_lease", "arguments": {"workload": "w", "owner": "a"}}
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    asyncio.run(
        run_stdio(McpServer(Slow()), io.StringIO("\n".join(map(json.dumps, messages))), output)
    )
    replies = list(map(json.loads, output.getvalue().splitlines()))
    assert [r["id"] for r in replies] == [2, 1]
    assert replies[1]["result"]["isError"] is False
