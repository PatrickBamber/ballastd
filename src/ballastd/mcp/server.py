"""Transport-independent MCP (JSON-RPC 2.0) server for ballastd.

Supports ``initialize``, ``ping``, ``tools/list`` and ``tools/call`` plus
client notifications. Tool arguments are validated against strict Pydantic
models (unknown fields rejected); the advertised ``inputSchema`` is generated
from the same models, so schema and validation cannot drift apart.

Invalid tool arguments and domain failures are reported as tool execution
errors (``isError: true`` with a structured ``error``), so an agent can read
and correct them. Protocol violations (bad JSON-RPC, unknown method or tool)
are JSON-RPC errors. A tool whose scope the caller lacks yields the JSON-RPC
error :data:`FORBIDDEN`. An unexpected failure yields :data:`INTERNAL_ERROR`
for that request (the server keeps serving). ``params``/``arguments`` sent as
``null`` mean "absent".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from ballastd import __version__
from ballastd.advancedsettings import AdvancedSettingsChange
from ballastd.api.auth import Scope
from ballastd.api.schemas import (
    AcquireRequest,
    DrainRequest,
    HeadroomRequest,
    NoArguments,
    PlanRequest,
    ReleaseRequest,
    ReservationReleaseArgs,
    ReservationRenewArgs,
    ReserveRequest,
    TuneApplyRequest,
    TunePlanRequest,
)
from ballastd.autosettings import AutoSettingsChange
from ballastd.errors import BallastError
from ballastd.ownership import OwnershipChange
from ballastd.strict import StrictModel

__all__ = [
    "FORBIDDEN",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOLS",
    "Backend",
    "McpServer",
    "Tool",
    "ToolFailure",
    "parse_error_response",
]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
FORBIDDEN = -32001

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

JsonObject = dict[str, Any]

log = logging.getLogger("ballastd.mcp")


class ToolFailure(Exception):
    """A tool ran but failed; reported to the agent as ``isError: true``."""

    def __init__(self, code: str, message: str, details: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def payload(self) -> JsonObject:
        err: JsonObject = {"code": self.code, "message": self.message}
        if self.details is not None:
            err["details"] = self.details
        return {"error": err}


class Backend(Protocol):
    async def get_status(self) -> JsonObject: ...
    async def headroom(self, request: HeadroomRequest) -> JsonObject: ...
    async def plan_workload(self, workload: str) -> JsonObject: ...
    async def acquire_lease(self, request: AcquireRequest) -> JsonObject: ...
    async def release_lease(self, request: ReleaseRequest) -> JsonObject: ...
    async def doctor(self) -> JsonObject: ...
    async def list_reservations(self) -> JsonObject: ...
    async def reserve_memory(self, request: ReserveRequest) -> JsonObject: ...
    async def renew_reservation(self, request: ReservationRenewArgs) -> JsonObject: ...
    async def release_reservation(self, request: ReservationReleaseArgs) -> JsonObject: ...
    async def drain(self, request: DrainRequest) -> JsonObject: ...
    async def auto_settings(self) -> JsonObject: ...
    async def change_auto_settings(self, change: AutoSettingsChange) -> JsonObject: ...
    async def ownership(self) -> JsonObject: ...
    async def change_ownership(self, change: OwnershipChange) -> JsonObject: ...
    async def advanced_settings(self) -> JsonObject: ...
    async def change_advanced_settings(self, change: AdvancedSettingsChange) -> JsonObject: ...
    async def bench(self) -> JsonObject: ...
    async def tune_plan(self, request: TunePlanRequest) -> JsonObject: ...
    async def tune_apply(self, request: TuneApplyRequest) -> JsonObject: ...


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    title: str
    description: str
    arguments: type[StrictModel]
    scope: Scope
    run: Callable[[Backend, Any], Awaitable[JsonObject]]
    read_only: bool = True
    destructive: bool = False

    def describe(self) -> JsonObject:
        schema = self.arguments.model_json_schema()
        schema.pop("title", None)
        schema.setdefault("properties", {})
        schema["additionalProperties"] = False
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.read_only,
                "openWorldHint": False,
            },
        }


async def _status(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.get_status()


async def _headroom(backend: Backend, args: HeadroomRequest) -> JsonObject:
    return await backend.headroom(args)


async def _plan(backend: Backend, args: PlanRequest) -> JsonObject:
    return await backend.plan_workload(args.workload)


async def _acquire(backend: Backend, args: AcquireRequest) -> JsonObject:
    return await backend.acquire_lease(args)


async def _release(backend: Backend, args: ReleaseRequest) -> JsonObject:
    return await backend.release_lease(args)


async def _doctor(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.doctor()


async def _list_reservations(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.list_reservations()


async def _reserve(backend: Backend, args: ReserveRequest) -> JsonObject:
    return await backend.reserve_memory(args)


async def _renew_reservation(backend: Backend, args: ReservationRenewArgs) -> JsonObject:
    return await backend.renew_reservation(args)


async def _release_reservation(backend: Backend, args: ReservationReleaseArgs) -> JsonObject:
    await backend.release_reservation(args)
    return {"reservation_id": args.reservation_id, "released": True, "status": "released"}


async def _drain(backend: Backend, args: DrainRequest) -> JsonObject:
    return await backend.drain(args)


async def _auto_settings(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.auto_settings()


async def _ownership(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.ownership()


async def _change_ownership(backend: Backend, args: OwnershipChange) -> JsonObject:
    return await backend.change_ownership(args)


async def _change_auto_settings(backend: Backend, args: AutoSettingsChange) -> JsonObject:
    return await backend.change_auto_settings(args)


async def _advanced_settings(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.advanced_settings()


async def _change_advanced_settings(backend: Backend, args: AdvancedSettingsChange) -> JsonObject:
    return await backend.change_advanced_settings(args)


async def _bench(backend: Backend, _: NoArguments) -> JsonObject:
    return await backend.bench()


async def _tune_plan(backend: Backend, args: TunePlanRequest) -> JsonObject:
    return await backend.tune_plan(args)


async def _tune_apply(backend: Backend, args: TuneApplyRequest) -> JsonObject:
    return await backend.tune_apply(args)


TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_status",
        "Memory status",
        "Memory pools (headroom, safety floor, charges), active workloads, leases and "
        "memory pressure and swap of this host. `admissible_bytes` may be gone a moment later: do "
        "not poll it to time a reservation, use `wait_s` of reserve_memory. Read-only.",
        NoArguments,
        Scope.READ,
        _status,
    ),
    Tool(
        "get_headroom_recommendation",
        "Room for more workers",
        "How many more parallel workers (subagents, test runs, builds) are safe to start on this "
        "host now, and what limits that. Call it before you start workers in parallel. Obey "
        "`scale_action`: `scale_up` allows up to `recommended_additional_workers` more, `hold` "
        "none, and after `scale_down` run no more than `safe_total_concurrency`. The answer "
        "reserves nothing: hold memory for each worker with reserve_memory, then ask again. Only "
        "workers with a reservation are in `active_workers`. Give `per_worker_mib` if you know "
        "what one worker needs. Read-only.",
        HeadroomRequest,
        Scope.READ,
        _headroom,
    ),
    Tool(
        "plan_workload",
        "Plan workload admission",
        "Dry run: would starting the configured workload profile fit, and which running "
        "workloads would be evicted? Changes nothing. Call before acquire_lease.",
        PlanRequest,
        Scope.READ,
        _plan,
    ),
    Tool(
        "acquire_lease",
        "Acquire workload lease",
        "Start (evicting evictable workloads of the same or a lower priority if needed) a "
        "configured workload profile and lease it to `owner`. Blocks until the workload is "
        "ready (its readiness probe passed) or refused. `ttl_s`/`idle_ttl_s`: seconds, or "
        '"never" for no timer; '
        "omit for the profile default. If the profile has none either, the lease ends some time "
        "after its last renewal (`lease_idle_ttl_s` of the advanced settings; the answer shows "
        "`idle_ttl_s`), so name a `ttl_s` that covers the work. "
        "With `wait_s` (up to 60) it waits in the queue for room, and for memory pressure on the "
        "host to pass, instead of failing at once. "
        "Release it with release_lease when done.",
        AcquireRequest,
        Scope.MUTATE,
        _acquire,
        read_only=False,
    ),
    Tool(
        "release_lease",
        "Release workload lease",
        "Release a lease you own: the workload is stopped and its memory is credited back "
        "once release is verified.",
        ReleaseRequest,
        Scope.MUTATE,
        _release,
        read_only=False,
        destructive=True,
    ),
    Tool(
        "doctor",
        "Host health check",
        "Read-only host checks: unified memory / GPUs, PSI, cgroup v2, dmem and permissions.",
        NoArguments,
        Scope.READ,
        _doctor,
    ),
    Tool(
        "list_reservations",
        "List memory reservations",
        "Active memory reservations: pool, bytes, owner, who each is for (identity), expiry, "
        "whether its memory is measured (attribution), and if not, why. Read-only.",
        NoArguments,
        Scope.READ,
        _list_reservations,
    ),
    Tool(
        "reserve_memory",
        "Reserve memory",
        'Hold `bytes` (or `size`, e.g. "12GiB") of a memory pool for work ballastd does not '
        "launch (a one-shot render or benchmark), evicting evictable workloads of priority 0 "
        "or lower if needed (`evict`, default true). Expires after `ttl_s` unless renewed with "
        "renew_reservation. Name the job's `cgroup` or `pid` if you know it: its use is then "
        "measured and only the rest stays held; otherwise the reservation is unattributed and "
        "held in full. If others hold the memory now, it fails with `insufficient_memory`, "
        "`admissible_bytes` and `retry_after_s`; with `wait_s` (up to 60) it first waits that "
        "long for room and for memory pressure on the host to pass (else `memory_thrashing`). "
        "Others may be ahead in the queue (`queue_ahead`, see `queue` of "
        "get_status). Say who it is for in `identity`: your `thread_id` (the value of "
        "BALLAST_OWNER_THREAD in your shell, or of the variable your app sets, such as "
        "T3CODE_THREAD_ID in T3 Code), and `run_id` or `job_id` if there is one. "
        "Always release_reservation when done. Over stdio it also ends when this server ends, "
        "whatever its TTL: use `ballast reserve SIZE -- CMD` for a job that outlives your session.",
        ReserveRequest,
        Scope.MUTATE,
        _reserve,
        read_only=False,
    ),
    Tool(
        "renew_reservation",
        "Renew memory reservation",
        "Extend a reservation you own: it then expires `ttl_s` (default: its TTL) from now.",
        ReservationRenewArgs,
        Scope.MUTATE,
        _renew_reservation,
        read_only=False,
    ),
    Tool(
        "release_reservation",
        "Release memory reservation",
        "Release a reservation you own; its bytes count as headroom again immediately.",
        ReservationReleaseArgs,
        Scope.MUTATE,
        _release_reservation,
        read_only=False,
        destructive=True,
    ),
    Tool(
        "drain",
        "Drain the daemon",
        "Operator teardown: release EVERY reservation and stop EVERY leased workload (any "
        "owner), verifying each release. Reports what could not be released. `close` keeps "
        "refusing new work until the daemon restarts.",
        DrainRequest,
        Scope.MUTATE,
        _drain,
        read_only=False,
        destructive=True,
    ),
    Tool(
        "get_auto_optimise_settings",
        "Auto Optimise settings",
        "The settings of Auto Optimise (automatic stops of idle workloads when memory is low): "
        "value, allowed range, default, and where each value comes from. Read-only.",
        NoArguments,
        Scope.READ,
        _auto_settings,
    ),
    Tool(
        "set_auto_optimise_settings",
        "Change Auto Optimise settings",
        "Change settings of Auto Optimise for everybody on this host; they stay after a restart. "
        "Only when the user asked for it. Omit what should stay as it is; null returns a setting "
        "to the configuration file or default. It does not turn Auto Optimise on or off.",
        AutoSettingsChange,
        Scope.MUTATE,
        _change_auto_settings,
        read_only=False,
    ),
    Tool(
        "get_ownership_settings",
        "Ownership settings",
        "How clients find out who a reservation is for (thread, run, job), which variables they "
        "read for that, and whether a reservation has to say it. Read-only.",
        NoArguments,
        Scope.READ,
        _ownership,
    ),
    Tool(
        "set_ownership_settings",
        "Change ownership settings",
        "Change them for everybody on this host; they stay after a restart. Only when the user "
        "asked for it. Omit what should stay as it is; null returns a setting to the "
        "configuration file or default.",
        OwnershipChange,
        Scope.MUTATE,
        _change_ownership,
        read_only=False,
    ),
    Tool(
        "get_advanced_settings",
        "Advanced settings",
        "In which order waiting work gets its turn (`queue_policy`, `queue_ageing_s`, "
        "`queue_backfill`), how often the daemon looks at the memory, whether admissions respect "
        "the commit limit (RAM plus page files, Windows), and how benchmarks (bench_*) and tuning "
        "(tune_*) work: value, allowed range, default, and where each value comes from. Read-only.",
        NoArguments,
        Scope.READ,
        _advanced_settings,
    ),
    Tool(
        "set_advanced_settings",
        "Change advanced settings",
        "Change the advanced settings for everybody on this host; they stay after a restart. "
        "Only when the user asked for it. Omit what should stay as it is; null returns a setting "
        "to the configuration file or default.",
        AdvancedSettingsChange,
        Scope.MUTATE,
        _change_advanced_settings,
        read_only=False,
    ),
    Tool(
        "run_benchmark",
        "Benchmark this machine",
        "Measure how fast ballastd is on its host: reading the memory, and starting, asking and "
        "admitting in a private daemon that launches nothing. Takes up to `bench_time_limit_s` "
        "(default 120 s), touches no workload, and keeps the result on the host. Only when the "
        "user asked for it. Next: plan_tuning.",
        NoArguments,
        Scope.MUTATE,
        _bench,
        read_only=False,
    ),
    Tool(
        "plan_tuning",
        "Propose settings",
        "Dry run: which settings a benchmark suggests for this host, and why. Changes nothing. "
        "Show it to the user before apply_tuning. `advice` can only be done by a person, in "
        "ballastd.toml.",
        TunePlanRequest,
        Scope.READ,
        _tune_plan,
    ),
    Tool(
        "apply_tuning",
        "Apply proposed settings",
        "Apply the `changes` of the plan with this `plan_id`, for everybody on this host; they "
        "stay after a restart. Only when the user saw that plan and agreed. Undo with "
        "set_advanced_settings and null.",
        TuneApplyRequest,
        Scope.MUTATE,
        _tune_apply,
        read_only=False,
    ),
)


def _error(id_: object, code: int, message: str, data: object = None) -> JsonObject:
    err: JsonObject = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": err}


def parse_error_response(detail: str) -> JsonObject:
    return _error(None, PARSE_ERROR, "Parse error", {"detail": detail})


def _valid_id(value: object) -> bool:
    return isinstance(value, str | int) and not isinstance(value, bool)


def _is_client_response(message: Mapping[str, object]) -> bool:
    """A well-formed JSON-RPC response (to a request this server never sends)."""
    return (
        message.get("jsonrpc") == "2.0"
        and "method" not in message
        and "id" in message
        and set(message) <= {"jsonrpc", "id", "result", "error"}
        and (("result" in message) != ("error" in message))
        and (_valid_id(message["id"]) or (message["id"] is None and "error" in message))
    )


def _tool_result(data: JsonObject, *, is_error: bool) -> JsonObject:
    return {
        "content": [{"type": "text", "text": json.dumps(data, sort_keys=True)}],
        "structuredContent": data,
        "isError": is_error,
    }


def _validation_details(exc: ValidationError) -> list[JsonObject]:
    return [
        {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
        for e in exc.errors(include_url=False, include_input=False)
    ]


class McpServer:
    def __init__(self, backend: Backend, *, tools: tuple[Tool, ...] = TOOLS) -> None:
        self.on_eof: Callable[[], None] | None = None
        self._backend = backend
        self._tools: Mapping[str, Tool] = {t.name: t for t in tools}
        self._descriptions: list[JsonObject] | None = None

    def _describe_tools(self) -> list[JsonObject]:
        """What ``tools/list`` shows: generated once, copied so that no caller can change it."""
        if self._descriptions is None:
            self._descriptions = [t.describe() for t in self._tools.values()]
        return deepcopy(self._descriptions)

    async def handle(
        self, message: object, *, scopes: frozenset[Scope] | None = None
    ) -> JsonObject | list[JsonObject] | None:
        """Handle one JSON-RPC message or batch; ``None`` means "no response".

        ``scopes=None`` means the transport is not authenticated (all tools allowed).
        """
        if isinstance(message, list):
            if not message:
                return _error(None, INVALID_REQUEST, "Invalid Request", {"detail": "empty batch"})
            out: list[JsonObject] = []
            for item in message:
                reply = await self._handle_one(item, scopes)
                if reply is not None:
                    out.append(reply)
            return out or None
        return await self._handle_one(message, scopes)

    async def _handle_one(  # noqa: PLR0911 - one return per JSON-RPC rule
        self, message: object, scopes: frozenset[Scope] | None
    ) -> JsonObject | None:
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request")
        if _is_client_response(message):
            return None  # a response from the client; this server sends no requests
        is_request = "id" in message
        id_ = message.get("id")
        if is_request and not _valid_id(id_):
            return _error(None, INVALID_REQUEST, "Invalid Request", {"detail": "invalid id"})
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(id_ if is_request else None, INVALID_REQUEST, "Invalid Request")
        extra = set(message) - {"jsonrpc", "id", "method", "params"}
        params = message.get("params")
        if params is None:
            params = {}
        if extra or not isinstance(params, dict):
            return _error(id_, INVALID_REQUEST, "Invalid Request") if is_request else None
        if not is_request:
            return None  # notifications (initialized, cancelled, ...) need no reply
        try:
            result = await self._dispatch(method, params, scopes)
        except _RpcError as exc:
            return _error(id_, exc.code, exc.message, exc.data)
        except Exception:
            log.exception("MCP %s failed", method)
            return _error(id_, INTERNAL_ERROR, "Internal error")
        return {"jsonrpc": "2.0", "id": id_, "result": result}

    async def _dispatch(
        self, method: str, params: JsonObject, scopes: frozenset[Scope] | None
    ) -> JsonObject:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ballastd", "title": "ballastd", "version": __version__},
                "instructions": (
                    "ballastd coordinates memory-heavy local AI workloads. Call plan_workload "
                    "before acquire_lease, and always release_lease when finished. For work "
                    "ballastd does not launch, reserve_memory and always release_reservation."
                ),
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._describe_tools()}
        if method == "tools/call":
            return await self._call(params, scopes)
        raise _RpcError(METHOD_NOT_FOUND, "Method not found", {"method": method})

    async def _call(self, params: JsonObject, scopes: frozenset[Scope] | None) -> JsonObject:
        extra = set(params) - {"name", "arguments", "_meta"}
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if extra or not isinstance(name, str) or not isinstance(arguments, dict):
            raise _RpcError(
                INVALID_PARAMS,
                "Invalid params",
                {"detail": "expected {name: string, arguments?: object}"},
            )
        tool = self._tools.get(name)
        if tool is None:
            raise _RpcError(INVALID_PARAMS, f"Unknown tool: {name}", {"tool": name})
        if scopes is not None and tool.scope not in scopes:
            raise _RpcError(
                FORBIDDEN,
                f"Forbidden: tool {name!r} requires the {tool.scope.value!r} scope",
                {"required_scope": tool.scope.value},
            )
        try:
            args = tool.arguments.model_validate(arguments)
        except ValidationError as exc:
            failure = ToolFailure(
                "validation_error",
                f"invalid arguments for {name}",
                _validation_details(exc),
            )
            return _tool_result(failure.payload(), is_error=True)
        try:
            data = await tool.run(self._backend, args)
        except ToolFailure as exc:
            return _tool_result(exc.payload(), is_error=True)
        except BallastError as exc:
            return _tool_result(
                ToolFailure(exc.code, str(exc), exc.details() or None).payload(), is_error=True
            )
        return _tool_result(data, is_error=False)


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
