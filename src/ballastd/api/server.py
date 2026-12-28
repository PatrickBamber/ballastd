"""ballastd HTTP API (FastAPI) and its MCP ``streamable-http`` endpoint.

* Binds ``127.0.0.1`` by default; an optional Unix domain socket (mode 0600)
  is served alongside. Binding any non-loopback address without bearer-token
  auth is refused when the settings are built (fail closed).
* Optional scoped bearer auth: ``read`` for observation, ``mutate`` for
  lease/workload mutations. ``GET /health`` is always open (liveness only), and
  so are the static files of the web GUI (:mod:`ballastd.api.webui`).
  Authentication runs before any body is read, so an unauthenticated request
  is always 401, never 422.
* State-changing requests a foreign web page could cause are refused with 403,
  with or without tokens (:func:`~ballastd.api.auth.browser_refusal`).
* Every request body is a strict model: unknown fields (e.g. ``dryRun``) are
  rejected with HTTP 422. Every error, including unknown routes (404), wrong
  methods (405) and unexpected failures (500), uses the ``{"error": {...}}``
  envelope.
* A Unix socket is owned through a lock file next to it, which also says which
  socket that is. Only that one is ever removed: by the server that bound it, or by
  the next one if that server crashed.
* Lifespan runs WAL crash recovery before serving, then the background probe
  sweep and idle/orphan reaper (see :mod:`ballastd.api.runtime`).
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import math
import os
import platform
import re
import secrets
import signal
import socket
import stat
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any, Final, TypeVar

import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ValidationError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Send
from starlette.types import Scope as AsgiScope

from ballastd import __version__, hostos
from ballastd.advancedsettings import AdvancedSettingsChange
from ballastd.api.auth import (
    AuthConfig,
    Origin,
    Scope,
    bearer_token,
    browser_refusal,
    ensure_bind_allowed,
    is_loopback_host,
)
from ballastd.api.environments import Environments
from ballastd.api.fleet import register_fleet
from ballastd.api.guardviews import register_guard_views
from ballastd.api.machines import register_machines
from ballastd.api.phone import PhoneUnreachable, register_phone_pairing
from ballastd.api.placement import register_placement
from ballastd.api.queueview import register_fleet_queue
from ballastd.api.runtime import Components, DaemonRuntime, ServerSettings, build_components
from ballastd.api.schemas import (
    AcquireRequest,
    ActivateRequest,
    AutoOptimiseRequest,
    DrainBody,
    HeadroomRequest,
    NoArguments,
    OptimiseApplyRequest,
    OwnerRequest,
    PlanRequest,
    ReleaseBody,
    ReservationAttributeBody,
    ReservationOwnerBody,
    ReservationRenewBody,
    ReserveRequest,
    ReserveResponse,
    StdioReserveRequest,
    StdioSessionRequest,
    StopRequest,
    TuneApplyRequest,
    TunePlanRequest,
)
from ballastd.api.service import BallastService
from ballastd.api.signin import (
    OPEN_SIGN_IN_PATHS,
    SignInForbidden,
    SignInRefused,
    SignIns,
    TooManyAttempts,
    register_sign_in,
)
from ballastd.api.webui import UI_PATHS, install_ui
from ballastd.autosettings import AutoSettingsChange
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import (
    BallastError,
    BenchFailed,
    BenchOutputRefused,
    BenchResultMissing,
    BenchResultUnusable,
    BenchRunning,
    ConfigError,
    DriverError,
    GateClosed,
    LeaseError,
    LeaseExpired,
    LeaseOwnerMismatch,
    LedgerError,
    OwnerIdentityRequired,
    ProbeError,
    ReservationConflict,
    ReservationError,
    ReservationExpired,
    ReservationInvalid,
    ReservationOwnerMismatch,
    SettingsNotSaved,
    StateStoreError,
    TopologyError,
    TuningChanged,
    UnknownLease,
    UnknownPlan,
    UnknownPool,
    UnknownReservation,
    UnknownWorkload,
)
from ballastd.guard import platforms
from ballastd.guard.engine import InvalidTicketTarget, UnknownTicket
from ballastd.guard.model import GuardHost
from ballastd.guard.routes import GuardUnavailable, register_guard
from ballastd.guard.service import GuardService
from ballastd.guard.settings import ConflictingSettings
from ballastd.guard.synthetic import SyntheticGuardHost
from ballastd.hostos import local_boot_id
from ballastd.links import Links
from ballastd.mcp.server import (
    FORBIDDEN,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpServer,
    parse_error_response,
)
from ballastd.orchestrator import (
    AdmissionTimeout,
    Draining,
    DrainNotApproved,
    EvictionFailed,
    EvictionNotApproved,
    InsufficientMemory,
    LeaseEvicted,
    OrchestratorInconsistent,
    QueuedBehind,
    RecentlyEvicted,
    RecoveryBlocked,
    ShuttingDown,
    StartFailed,
    ThrashDetected,
    UnknownSpec,
    WorkloadBusy,
)
from ballastd.ownership import OwnershipChange
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.winloop import loop_factory

__all__ = [
    "ApiError",
    "BoundSockets",
    "bind_sockets",
    "create_app",
    "error_body",
    "install_error_handlers",
    "mcp_endpoint",
    "serve",
    "status_for",
]

log = logging.getLogger("ballastd")

_T = TypeVar("_T")
_CONNECTED_S = 0.5
"""How often to look whether the caller of a waiting request is still there."""

_DRAIN_ALL = DrainBody()
_NO_ARGUMENTS = NoArguments()
_RELEASE_AGAIN_S = (0.5, 1.0, 2.0, 4.0, 0.0)
_NEWEST_RUN = TunePlanRequest()

_STATUS: tuple[tuple[type[BallastError], int], ...] = (
    (UnknownSpec, 404),
    (UnknownLease, 404),
    (UnknownWorkload, 404),
    (UnknownReservation, 404),
    (UnknownPlan, 404),
    (UnknownPool, 404),
    (UnknownTicket, 404),
    (InvalidTicketTarget, 409),
    (ConflictingSettings, 422),
    (GuardUnavailable, 503),
    (LeaseOwnerMismatch, 409),
    (ReservationOwnerMismatch, 409),
    (LeaseExpired, 410),
    (LeaseEvicted, 410),
    (ReservationExpired, 410),
    (ReservationInvalid, 422),
    (OwnerIdentityRequired, 422),
    (ReservationConflict, 409),
    (InsufficientMemory, 409),
    (QueuedBehind, 409),
    (EvictionFailed, 409),
    (DrainNotApproved, 409),
    (EvictionNotApproved, 409),
    (RecentlyEvicted, 409),
    (WorkloadBusy, 409),
    (GateClosed, 409),
    (ThrashDetected, 503),
    (AdmissionTimeout, 503),
    (OrchestratorInconsistent, 503),
    (RecoveryBlocked, 503),
    (ShuttingDown, 503),
    (Draining, 503),
    (StateStoreError, 503),
    (SettingsNotSaved, 503),
    (BenchResultMissing, 404),
    (BenchRunning, 409),
    (BenchFailed, 503),
    (BenchOutputRefused, 409),
    (BenchResultUnusable, 409),
    (TuningChanged, 409),
    (ProbeError, 503),
    (StartFailed, 502),
    (DriverError, 502),
    (ConfigError, 400),
    (SignInRefused, 409),
    (SignInForbidden, 403),
    (TooManyAttempts, 429),
    (PhoneUnreachable, 409),
    (LeaseError, 409),
    (ReservationError, 409),
    (LedgerError, 409),
    (TopologyError, 400),
)


def status_for(exc: BallastError) -> int:
    for cls, code in _STATUS:
        if isinstance(exc, cls):
            return code
    return 500


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


def error_body(
    code: str, message: str, details: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or []}}


async def _while_connected(
    request: Request, work: Coroutine[Any, Any, _T], *, active: Callable[[], bool] | None = None
) -> _T:
    """The result of ``work``, which is cancelled once nobody is there to receive it."""
    task = asyncio.ensure_future(work)
    try:
        while not (await asyncio.wait({task}, timeout=_CONNECTED_S))[0]:
            if (active is not None and not active()) or await request.is_disconnected():
                task.cancel()
                await asyncio.wait({task})
                if task.cancelled():
                    raise AdmissionTimeout("the caller went away while it waited")
        return await task
    finally:
        task.cancel()


def _require_running(request: Request) -> None:
    """Said before a session is looked up, as a closing daemon has none."""
    if _service(request).runtime.orchestrator.closing:
        raise ShuttingDown("the daemon is shutting down; no new reservations are admitted")


class _StdioSession(Response):
    """An open response that stands for one ``ballast mcp`` stdio proxy.

    The operating system closes its connection however the proxy ends, and then the
    reservations admitted through this session are released, no others. While the daemon
    itself shuts down nothing is released: the job behind the proxy still runs, and a
    reservation outlives a restart of the daemon.
    """

    def __init__(self, service: BallastService, sessions: dict[str, _StdioSession]) -> None:
        self.key = secrets.token_hex(16)
        super().__init__(headers={"Ballast-Session": self.key, "Cache-Control": "no-store"})
        del self.headers["content-length"]
        self.service = service
        self.sessions = sessions
        self.held: dict[str, tuple[str, int]] = {}

    @property
    def closing(self) -> bool:
        return self.service.runtime.orchestrator.closing

    def _release(self, rid: str, owner: str, created: int) -> bool:
        """Whether nothing is left to do for ``rid``."""
        orch = self.service.runtime.orchestrator
        try:
            current = orch.store.get_reservation(rid)
            if current is not None and current.created_at_ns == created:
                orch.release_reservation(rid, owner)
        except BallastError as exc:
            log.warning("cannot release %s of an ended stdio session: %s", rid, exc.code)
            return False
        return True

    async def _release_all(self) -> None:
        """A store that fails for a moment gets a few more attempts; then the TTL applies."""
        for wait_s in _RELEASE_AGAIN_S:
            self.held = {rid: of for rid, of in self.held.items() if not self._release(rid, *of)}
            if not self.held:
                return
            await asyncio.sleep(wait_s)
            if self.closing:
                return

    async def reserve(self, body: ReserveRequest) -> ReserveResponse:
        """Admission and its record are one synchronous step, so none falls in between."""
        made = await self.service.reserve(body)
        view = made.reservation
        if self.key not in self.sessions:
            self._release(view.reservation_id, view.owner, view.created_at_ns)
            raise AdmissionTimeout("stdio session ended during admission")
        if len(self.held) >= 128:
            live = self.service.runtime.orchestrator.ledger.reservations()
            self.held = {
                r.reservation_id: self.held[r.reservation_id]
                for r in live
                if r.reservation_id in self.held
            }
        self.held[view.reservation_id] = (view.owner, view.created_at_ns)
        return made

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        self.sessions[self.key] = self
        try:
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            await send({"type": "http.response.body", "body": b" ", "more_body": True})
            while not self.closing:
                try:
                    message = await asyncio.wait_for(receive(), 1)
                except TimeoutError:
                    continue
                if message["type"] == "http.disconnect":
                    return
            await send({"type": "http.response.body", "body": b""})
        finally:
            self.sessions.pop(self.key, None)
            if not self.closing:
                await self._release_all()


def _json(model: BaseModel | tuple[BaseModel, ...], status: int = 200) -> JSONResponse:
    if isinstance(model, tuple):
        return JSONResponse([m.model_dump(mode="json") for m in model], status_code=status)
    return JSONResponse(model.model_dump(mode="json"), status_code=status)


# -- auth ------------------------------------------------------------------------------


def _auth(request: Request) -> AuthConfig:
    auth: AuthConfig = request.app.state.auth
    return auth


def resolve_scopes(auth: AuthConfig, authorization: str | None) -> frozenset[Scope] | None:
    """Scopes of the caller, ``None`` if auth is disabled; raise 401 on a bad token."""
    if not auth.enabled:
        return None
    token = bearer_token(authorization)
    scopes = auth.scopes_for(token)
    if scopes is None:
        raise ApiError(
            401,
            "unauthorized",
            "missing bearer token" if token is None else "invalid bearer token",
            {"WWW-Authenticate": 'Bearer realm="ballastd"'},
        )
    return scopes


def _scopes(request: Request) -> frozenset[Scope] | None:
    linked: frozenset[Scope] | None = request.scope.get("link_scopes")
    if linked is not None:
        return linked
    return resolve_scopes(_auth(request), request.headers.get("authorization"))


def _access(request: Request) -> str:
    scopes = _scopes(request)
    return "control" if scopes is None or Scope.MUTATE in scopes else "read"


def _require(scope: Scope) -> Callable[[Request], Awaitable[None]]:
    async def dependency(request: Request) -> None:
        scopes = _scopes(request)
        if scopes is not None and scope not in scopes:
            hint = (
                ": this token is read-only. Use a control token (mutate scope) instead"
                if scope is Scope.MUTATE
                else ""
            )
            raise ApiError(
                403, "forbidden", f"this endpoint requires the {scope.value!r} scope{hint}"
            )

    return dependency


Read = Annotated[None, Depends(_require(Scope.READ))]
Mutate = Annotated[None, Depends(_require(Scope.MUTATE))]


async def _require_local(request: Request) -> None:
    """Only a peer on this computer: over a network a lost connection proves no exit."""
    server = request.scope.get("server")
    if server is not None and server[1] is None:
        return
    host = "" if request.client is None else request.client.host
    if not is_loopback_host(host.removeprefix("::ffff:")):
        raise ApiError(
            403, "loopback_only", "stdio sessions are only for programs on this computer"
        )


Local = Annotated[None, Depends(_require_local)]

#: Paths reachable without a bearer token.
OPEN_PATHS = frozenset({"/health"})


class AuthGate:
    """ASGI middleware: authenticate every request before its body is parsed.

    Only *authentication* happens here (any valid token, else 401); per-route
    scope checks (403) stay with the route dependencies.
    """

    def __init__(
        self, app: ASGIApp, auth: AuthConfig, open_paths: frozenset[str] = OPEN_PATHS
    ) -> None:
        self.app = app
        self.auth = auth
        self.open_paths = open_paths

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and "link_scopes" not in scope
            and self.auth.enabled
            and scope["path"] not in self.open_paths
        ):
            try:
                resolve_scopes(self.auth, Headers(scope=scope).get("authorization"))
            except ApiError as exc:
                response = JSONResponse(
                    error_body(exc.code, exc.message), status_code=exc.status, headers=exc.headers
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


#: Methods that never change state; every other one passes :class:`BrowserGate`.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class BrowserGate:
    """ASGI middleware: refuse state-changing requests caused by a foreign web page.

    It guards by method, not by route, so a new mutating route cannot forget it.
    """

    def __init__(
        self, app: ASGIApp, auth: AuthConfig, allowed_origins: frozenset[Origin] = frozenset()
    ) -> None:
        self.app = app
        self.auth = auth
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in _SAFE_METHODS:
            headers = Headers(scope=scope)
            server = scope.get("server")
            why = browser_refusal(
                headers.get("origin"),
                headers.get("host"),
                auth_enabled=self.auth.enabled,
                over_tcp=server is None or server[1] is not None,  # (path, None): Unix socket
                allowed_origins=self.allowed_origins,
            )
            if why is not None:
                await JSONResponse(error_body("forbidden", why), status_code=403)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


def install_gates(
    app: FastAPI,
    auth: AuthConfig,
    *,
    open_paths: frozenset[str] = OPEN_PATHS,
    allowed_origins: frozenset[Origin] = frozenset(),
) -> None:
    """Authentication first (401), then the browser check (403), then the routes.

    Starlette runs the middleware added last first.
    """
    app.add_middleware(BrowserGate, auth=auth, allowed_origins=allowed_origins)
    app.add_middleware(AuthGate, auth=auth, open_paths=open_paths)


_HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}


def install_error_handlers(app: FastAPI) -> None:
    """Every error leaves in the ``{"error": {"code", "message", "details"}}`` envelope."""

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            error_body(exc.code, exc.message), status_code=exc.status, headers=exc.headers
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, f"http_{exc.status_code}")
        return JSONResponse(
            error_body(code, str(exc.detail)),
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _internal(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error: %s", exc, exc_info=exc)
        return JSONResponse(error_body("internal_error", "internal server error"), status_code=500)


def _service(request: Request) -> BallastService:
    service: BallastService = request.app.state.service
    return service


# -- MCP over streamable HTTP ----------------------------------------------------------


async def mcp_endpoint(request: Request, server: McpServer, auth: AuthConfig) -> Response:
    """POST-only streamable-HTTP transport answering with ``application/json``."""
    if request.method != "POST":
        return JSONResponse(
            error_body("method_not_allowed", "use POST for MCP messages; no SSE stream"),
            status_code=405,
            headers={"Allow": "POST"},
        )
    scopes = resolve_scopes(auth, request.headers.get("authorization"))
    version = request.headers.get("mcp-protocol-version")
    if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
        return JSONResponse(
            error_body("unsupported_protocol_version", f"unsupported MCP version {version!r}"),
            status_code=400,
        )
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return JSONResponse(
            error_body("unsupported_media_type", "Content-Type must be application/json"),
            status_code=415,
        )
    try:
        message = json.loads(await request.body())
    except (ValueError, RecursionError) as exc:
        return JSONResponse(parse_error_response(str(exc)), status_code=400)
    reply = await server.handle(message, scopes=scopes)
    if reply is None:
        return Response(status_code=202)
    replies = reply if isinstance(reply, list) else [reply]
    forbidden = any(r.get("error", {}).get("code") == FORBIDDEN for r in replies)
    return Response(
        content=json.dumps(reply, ensure_ascii=True, separators=(",", ":")),
        status_code=403 if forbidden else 200,
        media_type="application/json",
    )


# -- application -----------------------------------------------------------------------


def _ownership_routes(app: FastAPI) -> None:
    @app.get("/ownership")
    async def ownership(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).ownership())

    @app.post("/ownership")
    async def change_ownership(body: OwnershipChange, _: Mutate, request: Request) -> JSONResponse:
        return _json(_service(request).change_ownership(body))


def _optimise_routes(app: FastAPI) -> None:
    @app.post("/optimise/auto")
    async def auto_optimise(body: AutoOptimiseRequest, _: Mutate, request: Request) -> JSONResponse:
        runtime = _service(request).runtime
        if body.mode != "off" and runtime.config.daemon.optimise_policy == "off":
            raise ApiError(409, "optimise_disabled", "Optimise is disabled by daemon policy.")
        runtime.optimiser.set_auto(body.mode)
        return _json(body)

    @app.get("/optimise/settings")
    async def auto_settings(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).auto_settings())

    @app.post("/optimise/settings")
    async def change_auto_settings(
        body: AutoSettingsChange, _: Mutate, request: Request
    ) -> JSONResponse:
        return _json(_service(request).change_auto_settings(body))

    @app.post("/optimise/plan")
    async def optimise_plan(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).optimise_plan())

    @app.post("/optimise/apply")
    async def optimise_apply(
        body: OptimiseApplyRequest, _: Mutate, request: Request
    ) -> JSONResponse:
        return _json(await _service(request).optimise_apply(body.plan_id))


def _advanced_routes(app: FastAPI) -> None:
    @app.get("/settings/advanced")
    async def advanced_settings(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).advanced_settings())

    @app.post("/settings/advanced")
    async def change_advanced_settings(
        body: AdvancedSettingsChange, _: Mutate, request: Request
    ) -> JSONResponse:
        return _json(_service(request).change_advanced_settings(body))


_DIGITS = re.compile(r"[0-9]{1,10}")


def _headroom_query(request: Request) -> HeadroomRequest:
    """The query, each name once and each value a plain whole number, or a 422."""
    given: dict[str, object] = {}
    for name, text in request.query_params.multi_items():
        if name in given:
            problem = {"loc": ("query", name), "msg": "give it once", "type": "repeated"}
            raise RequestValidationError([problem])
        given[name] = int(text) if _DIGITS.fullmatch(text) else text
    try:
        return HeadroomRequest.model_validate(given)
    except ValidationError as exc:
        found = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError(
            [{**each, "loc": ("query", *each["loc"])} for each in found]
        ) from None


def _headroom_routes(app: FastAPI) -> None:
    @app.get("/headroom")
    async def headroom(_: Read, request: Request) -> JSONResponse:
        return _json(await _service(request).headroom(_headroom_query(request)))


def _bench_routes(app: FastAPI) -> None:
    @app.post("/bench")
    async def bench(_: Mutate, request: Request, body: NoArguments = _NO_ARGUMENTS) -> JSONResponse:
        return _json(await _service(request).bench())

    @app.post("/tune/plan")
    async def tune_plan(
        _: Read, request: Request, body: TunePlanRequest = _NEWEST_RUN
    ) -> JSONResponse:
        return _json(await _service(request).tune_plan(body))

    @app.post("/tune/apply")
    async def tune_apply(body: TuneApplyRequest, _: Mutate, request: Request) -> JSONResponse:
        return _json(await _service(request).tune_apply(body))


def _open_links(directory: Path, name: str) -> Links | None:
    """Linked machines are an extra: without them, this one is managed all the same."""
    try:
        return Links(directory, name)
    except OSError as exc:
        logging.getLogger(__name__).warning("linked machines are off: %s", exc)
        return None


def _guard_host_of(driver: DriverKind, real: bool) -> Callable[[], GuardHost | None]:
    """``fake`` and ``demo`` see a made-up host. The real one is for the ``process`` driver
    with its own components only, so that injected ones never reach real processes."""
    if driver != "process":
        return lambda: SyntheticGuardHost().host
    return platforms.host_for_this_system if real else lambda: None


async def _start_guard(
    runtime: DaemonRuntime, guard_host: Callable[[], GuardHost | None]
) -> GuardService | None:
    """A guard that cannot start never keeps the daemon from serving."""

    async def build(host: GuardHost | None) -> GuardService:
        probe = runtime.components.cgroups if runtime.components else None
        guard = GuardService(
            runtime.config.guard,
            Path(runtime.config.state_dir),
            host,
            runtime.orchestrator,
            runtime.store,
            scopes=probe.scope_pids if isinstance(probe, CgroupV2Probe) else None,
            recover=runtime.settings.driver == "process",
        )
        guard.start(runtime.optimiser)
        return guard

    (host,) = await asyncio.gather(asyncio.to_thread(guard_host), return_exceptions=True)
    if isinstance(host, BaseException):
        _guard_failed("cannot watch processes here", host)
        host = None
    (guard,) = await asyncio.gather(build(host), return_exceptions=True)
    if isinstance(guard, BaseException):
        _guard_failed("cannot start", guard)
        return None
    return guard


def _guard_failed(what: str, exc: BaseException) -> None:
    logging.getLogger("ballastd").warning("guard: %s (%s)", what, type(exc).__name__)


async def _stop_guard(app: FastAPI, runtime: DaemonRuntime) -> None:
    guard: GuardService | None = app.state.guard
    app.state.guard = None
    if guard is None:
        return
    closing = guard.close(max(1.0, runtime.time_to_end() / 4))
    (failed,) = await asyncio.gather(closing, return_exceptions=True)
    if failed is not None:
        _guard_failed("closing failed", failed)


def _install_guard(app: FastAPI) -> None:
    app.state.guard = None
    register_guard(app, _require(Scope.READ), _require(Scope.MUTATE))


def create_app(
    settings: ServerSettings,
    *,
    components_factory: Callable[[DaemonConfig, DriverKind], Components] = build_components,
    guard_host: Callable[[], GuardHost | None] | None = None,
) -> FastAPI:
    """Build the app. Bind safety is enforced by :class:`ServerSettings` itself."""
    ensure_bind_allowed(settings.host if settings.tcp else "127.0.0.1", settings.auth)
    guard_host = guard_host or _guard_host_of(
        settings.driver, components_factory is build_components
    )
    runtime = DaemonRuntime(settings, components_factory)
    service = BallastService(runtime)
    name = settings.config.daemon.display_name or platform.node() or "Local"
    api = settings.config.api
    directory = settings.links_dir or (Path(api.links_dir) if api.links_dir and api.links else None)
    links = _open_links(directory, name) if directory is not None else None
    signins = SignIns()
    auth = replace(settings.auth, sessions=signins)
    if links:
        runtime.on_shutdown.append(links.begin_shutdown)
        runtime.listener = lambda: links.listening

    @asynccontextmanager
    async def lifespan(running: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        try:
            running.state.guard = await _start_guard(runtime, guard_host)
            if links:
                await links.start(environments.dispatch)
            try:
                yield
            finally:
                await _stop_guard(running, runtime)
                if links:
                    await links.close(runtime.time_to_end() / 2)
        finally:
            await _stop_guard(running, runtime)
            await runtime.stop()

    app = FastAPI(
        title="ballastd",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        telemetry={"auto_configure": False, "tracing": False, "metrics": False, "logs": False},
    )
    environments = Environments(app, name, links)
    environments.install(_access)
    register_placement(app, environments.members, environments.request)
    register_fleet(
        app,
        environments.members,
        environments.request,
        _require(Scope.READ),
        environments.trouble,
    )
    register_fleet_queue(app, environments.members, environments.request, _require(Scope.READ))
    register_machines(
        app,
        links,
        _require(Scope.MUTATE),
        linking=settings.config.api.links,
        guarded=auth.enabled,
    )
    register_sign_in(app, auth, signins)
    register_phone_pairing(
        app, auth, signins, host=settings.host if settings.tcp else None, port=settings.port
    )
    register_guard_views(
        app,
        driver=settings.driver,
        state_dir=Path(settings.config.state_dir),
        boot=lambda: engine.boot_id if (engine := runtime.orchestrator_or_none) else None,
        reader=_require(Scope.READ),
    )
    _install_guard(app)
    app.state.auth = auth
    app.state.links = links
    app.state.runtime = runtime
    app.state.service = service
    install_gates(
        app,
        auth,
        open_paths=OPEN_PATHS | UI_PATHS | OPEN_SIGN_IN_PATHS,
        allowed_origins=settings.config.api.origins,
    )
    install_error_handlers(app)
    _install_extras(app)
    _install_routes(app, service, auth)
    return app


def _install_routes(app: FastAPI, service: BallastService, auth: AuthConfig) -> None:
    mcp = McpServer(_local_backend(service))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {
                "loc": list(e.get("loc", ())),
                "msg": str(e.get("msg", "")),
                "type": str(e.get("type", "")),
            }
            for e in exc.errors()
        ]
        return JSONResponse(
            error_body("validation_error", "request validation failed", details), status_code=422
        )

    @app.exception_handler(BallastError)
    async def _domain_error(_: Request, exc: BallastError) -> JSONResponse:
        after = exc.retry_after_s
        return JSONResponse(
            error_body(exc.code, str(exc), exc.details()),
            status_code=status_for(exc),
            headers=None if after is None else {"Retry-After": str(math.ceil(after))},
        )

    @app.get("/health")
    async def health(pid: int | None = None) -> JSONResponse:
        asked = {} if pid is None else {"pid_matches": pid == os.getpid()}
        return JSONResponse({"status": "ok", "version": __version__, **asked})

    @app.get("/ready")
    async def ready(_: Read, request: Request) -> JSONResponse:
        view = _service(request).ready()
        return _json(view, 200 if view.ready else 503)

    @app.get("/status")
    async def status(_: Read, request: Request) -> JSONResponse:
        return _json(await _service(request).status())

    @app.get("/doctor")
    async def doctor(_: Read, request: Request) -> JSONResponse:
        return JSONResponse(await _service(request).doctor())

    @app.post("/plan")
    async def plan(body: PlanRequest, _: Read, request: Request) -> JSONResponse:
        return _json(await _service(request).plan(body.workload))

    @app.get("/leases")
    async def leases(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).leases())

    @app.post("/leases")
    async def acquire(body: AcquireRequest, _: Mutate, request: Request) -> JSONResponse:
        if body.placement_group is not None:
            spec = _service(request).runtime.orchestrator.spec(body.workload)
            if spec.placement_group != body.placement_group:
                raise ApiError(409, "placement_changed", "Profile changed. Request a new plan.")
        acquiring = _service(request).acquire(
            body.workload,
            body.owner,
            ttl_s=body.ttl_s,
            idle_ttl_s=body.idle_ttl_s,
            approved_victims=body.approved_victims,
            wait_s=body.wait_s,
            estimate_s=body.estimate_s,
        )
        if body.wait_s:
            return _json(await _while_connected(request, acquiring), 201)
        return _json(await acquiring, 201)

    @app.post("/leases/{lease_id}/renew")
    async def renew(lease_id: str, body: OwnerRequest, _: Mutate, request: Request) -> JSONResponse:
        return _json(_service(request).renew(lease_id, body.owner))

    @app.delete("/leases/{lease_id}")
    async def release(
        lease_id: str, body: ReleaseBody, _: Mutate, request: Request
    ) -> JSONResponse:
        return _json(await _service(request).release(lease_id, body.owner, wait=body.wait))

    @app.get("/reservations")
    async def reservations(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).reservations())

    sessions: dict[str, _StdioSession] = {}

    @app.post("/mcp/session")
    async def stdio_session(
        body: StdioSessionRequest, _: Mutate, __: Local, request: Request
    ) -> Response:
        _require_running(request)
        if body.boot_id != await asyncio.to_thread(local_boot_id):
            raise ApiError(403, "loopback_only", "this stdio proxy runs on another computer")
        return _StdioSession(_service(request), sessions)

    @app.post("/mcp/reservations")
    async def stdio_reserve(
        body: StdioReserveRequest, _: Mutate, __: Local, request: Request
    ) -> JSONResponse:
        _require_running(request)
        session = sessions.get(body.session)
        if session is None:
            raise ApiError(409, "session_closed", "stdio reservation session is closed")
        return _json(
            await _while_connected(
                request, session.reserve(body.request), active=lambda: body.session in sessions
            ),
            201,
        )

    @app.post("/reservations")
    async def reserve(body: ReserveRequest, _: Mutate, request: Request) -> JSONResponse:
        reserving = _service(request).reserve(body)
        if body.wait_s:
            return _json(await _while_connected(request, reserving), 201)
        return _json(await reserving, 201)

    @app.post("/reservations/{reservation_id}/attribution")
    async def attribute_reservation(
        reservation_id: str, body: ReservationAttributeBody, _: Mutate, request: Request
    ) -> JSONResponse:
        return _json(await _service(request).attribute_reservation(reservation_id, body))

    @app.post("/reservations/{reservation_id}/renew")
    async def renew_reservation(
        reservation_id: str, body: ReservationRenewBody, _: Mutate, request: Request
    ) -> JSONResponse:
        view = _service(request).renew_reservation(reservation_id, body.owner, ttl_s=body.ttl_s)
        return _json(view)

    @app.delete("/reservations/{reservation_id}")
    async def release_reservation(
        reservation_id: str, body: ReservationOwnerBody, _: Mutate, request: Request
    ) -> JSONResponse:
        return _json(_service(request).release_reservation(reservation_id, body.owner))

    @app.post("/drain")
    async def drain(_: Mutate, request: Request, body: DrainBody = _DRAIN_ALL) -> JSONResponse:
        if body.expected_pid not in (None, os.getpid()):
            raise ApiError(409, "another_daemon", "this daemon has another process ID")
        return _json(await _service(request).drain(close=body.close, approved=body.approved))

    @app.get("/workloads")
    async def workloads(_: Read, request: Request, include_finished: bool = False) -> JSONResponse:
        return _json(_service(request).workloads(include_finished=include_finished))

    @app.post("/workloads/{workload_id}/stop")
    async def stop(
        workload_id: str, _: Mutate, request: Request, body: StopRequest | None = None
    ) -> JSONResponse:
        wait = True if body is None else body.wait
        return _json(await _service(request).stop_workload(workload_id, wait=wait))

    @app.get("/profiles")
    async def profiles(_: Read, request: Request) -> JSONResponse:
        return _json(_service(request).profiles())

    @app.post("/profiles/{profile_name}/activate")
    async def activate(
        profile_name: str, body: ActivateRequest, _: Mutate, request: Request
    ) -> JSONResponse:
        result = await _service(request).acquire(
            profile_name, body.owner, ttl_s=body.ttl_s, idle_ttl_s=body.idle_ttl_s
        )
        return _json(result, 201)

    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def mcp_route(request: Request) -> Response:
        return await mcp_endpoint(request, mcp, auth)


def _install_extras(app: FastAPI) -> None:
    """The web GUI, the reads that only it needs, and ``ballast optimise``."""
    install_ui(app)
    _optimise_routes(app)
    _ownership_routes(app)
    _advanced_routes(app)
    _headroom_routes(app)
    _bench_routes(app)

    @app.get("/about")
    async def about(_: Read, request: Request) -> JSONResponse:
        scopes = _scopes(request)
        return _json(_service(request).about(scopes))

    @app.get("/workloads/{workload_id}")
    async def workload(workload_id: str, _: Read, request: Request) -> JSONResponse:
        return _json(_service(request).workload(workload_id))

    @app.get("/activity")
    async def activity(_: Read, request: Request) -> JSONResponse:
        return _json(await _service(request).activity())


def _local_backend(service: BallastService) -> Any:
    from ballastd.mcp.backends import LocalBackend  # noqa: PLC0415 - avoid import cycle

    return LocalBackend(lambda: service)


# -- serving ---------------------------------------------------------------------------


@dataclass
class _UnixSocket:
    path: Path
    identity: tuple[int, int]
    lock_fd: int


def _lock_socket_path(path: Path) -> int:
    """Hold ``<path>.lock`` for the server's lifetime: whoever holds it owns ``path``."""
    lock = Path(f"{path}.lock")
    hostos.require_posix("serving on a Unix socket")
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise ConfigError(f"cannot open socket lock {lock}: {exc}") from exc
    try:
        hostos.flock_exclusive(fd, "serving on a Unix socket")
    except BlockingIOError:
        os.close(fd)
        raise ConfigError(f"{path} is in use by a running server") from None
    except OSError as exc:
        os.close(fd)
        raise ConfigError(f"cannot lock {lock}: {exc}") from exc
    try:
        ours = _is_ours(fd)
    except OSError as exc:
        os.close(fd)
        raise ConfigError(f"cannot read {lock}: {exc}") from exc
    if not ours:
        os.close(fd)
        raise ConfigError(f"{lock} exists and is not a lock file of ballastd")
    return fd


_RECORD_RE = re.compile(rb"([0-9]{1,20} [0-9]{1,20}\n)?")


def _read_record(lock_fd: int) -> bytes:
    """The record, or more than any record can have if the file is something else."""
    return os.pread(lock_fd, 64, 0)


def _write_record(lock_fd: int, record: bytes) -> None:
    """Replace the record, or leave none: half of one would not be taken for ours."""
    os.ftruncate(lock_fd, 0)
    try:
        if os.pwrite(lock_fd, record, 0) != len(record):
            raise OSError(errno.ENOSPC, "the record of the socket was cut short")
    except BaseException:
        os.ftruncate(lock_fd, 0)
        raise


def _is_ours(lock_fd: int) -> bool:
    """Is this a file that may be written to: one of its own, with a record or nothing in it?"""
    found = os.fstat(lock_fd)
    plain = stat.S_ISREG(found.st_mode) and found.st_nlink == 1
    return plain and _RECORD_RE.fullmatch(_read_record(lock_fd)) is not None


def _identity(found: os.stat_result) -> bytes:
    """What tells one socket file from any other, also after a restart of the machine."""
    return b"%d %d\n" % (found.st_ino, found.st_mtime_ns)


def _answers(path: Path) -> bool:
    """Does somebody listen? One that has no room for another client at the moment does."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.setblocking(False)
        try:
            probe.connect(str(path))
        except BlockingIOError:
            return True
        except OSError:
            return False
    return True


def _remove_stale_socket(path: Path, lock_fd: int) -> None:
    """Make room for a new socket, but only by removing one that ballastd left behind.

    No list of the system tells for sure that nobody uses a socket: it may be bound under
    another name, from another directory or in another network namespace. So the lock file
    names the socket that was made for ``path``. Its maker held the lock that we hold now,
    so it has ended. Anything else stays, and the user decides.

    A file is removed by its name, so what it is, is looked at directly before that.
    """
    try:
        found = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(found.st_mode):
        raise ConfigError(f"{path} exists and is not a socket")
    if _answers(path):
        raise ConfigError(f"{path} is in use by a running server")
    record = _read_record(lock_fd)
    try:
        found = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(found.st_mode):
        raise ConfigError(f"{path} exists and is not a socket")
    if record != _identity(found):
        raise ConfigError(
            f"{path} is a socket that ballastd has no record of (0.2.0 left one at every stop); "
            "remove it if no program uses it"
        )
    path.unlink(missing_ok=True)


def _bind_uds(path: Path) -> tuple[socket.socket, _UnixSocket]:
    lock_fd = _lock_socket_path(path)
    try:
        _remove_stale_socket(path, lock_fd)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            made = _make_socket(sock, path, lock_fd)
        except BaseException:
            sock.close()
            raise
    except BaseException:
        os.close(lock_fd)
        raise
    return sock, _UnixSocket(path, (made.st_dev, made.st_ino), lock_fd)


def _make_socket(sock: socket.socket, path: Path, lock_fd: int) -> os.stat_result:
    """Bind the socket and record it, or leave no file behind."""
    old = os.umask(0o177)
    try:
        sock.bind(str(path))
    finally:
        os.umask(old)
    made = path.lstat()
    try:
        _write_record(lock_fd, _identity(made))
    except BaseException:
        _remove_socket(path, (made.st_dev, made.st_ino))
        raise
    return made


def _remove_socket(path: Path, identity: tuple[int, int]) -> None:
    """Remove a socket that we made, unless something else has its place by now."""
    with suppress(OSError):
        st = path.lstat()
        if stat.S_ISSOCK(st.st_mode) and (st.st_dev, st.st_ino) == identity:
            path.unlink()


def _bind_option() -> int:
    """Rebind a port in ``TIME_WAIT``, but never one that is in use.

    ``SO_REUSEADDR`` means just that on POSIX hosts. On Windows it would let a second
    process share the port of a running daemon; the exclusive option does not.
    """
    if hostos.is_windows():
        return int(getattr(socket, "SO_EXCLUSIVEADDRUSE", ~socket.SO_REUSEADDR))
    return socket.SO_REUSEADDR


def _bind_tcp(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host.strip("[]") else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, _bind_option(), 1)
    try:
        sock.bind((host.strip("[]"), port))
    except OSError:
        sock.close()
        raise
    return sock


@dataclass
class BoundSockets:
    sockets: list[socket.socket] = field(default_factory=list)
    unix: _UnixSocket | None = None

    def close(self) -> None:
        """Close the sockets; remove the Unix socket only if it is still the one we bound."""
        for s in self.sockets:
            s.close()
        if self.unix is not None:
            unix, self.unix = self.unix, None
            _remove_socket(unix.path, unix.identity)
            os.close(unix.lock_fd)


def bind_sockets(settings: ServerSettings) -> BoundSockets:
    bound = BoundSockets()
    try:
        if settings.tcp:
            bound.sockets.append(_bind_tcp(settings.host, settings.port))
        if settings.uds is not None:
            sock, bound.unix = _bind_uds(settings.uds)
            bound.sockets.append(sock)
    except BaseException:
        bound.close()
        raise
    return bound


_MARGIN_S: Final = 10.0
"""How much longer than ``shutdown_timeout_s`` an orderly end may take before :func:`_end_now`."""


def _end_now() -> None:
    """End the process although a thread of it hangs.

    Python waits for the threads of ``asyncio.to_thread`` at its end, and one that is inside a
    driver call which never returns cannot be interrupted. The store survives this like a crash."""
    log.error("shutdown: a call never returned, so the process ends without waiting for it")
    logging.shutdown()
    os._exit(1)


class _Server(uvicorn.Server):
    """uvicorn server that tells the runtime about SIGINT/SIGTERM at once and closes its sockets.

    uvicorn waits for in-flight requests before the lifespan shutdown runs,
    and a ``POST /leases`` can be waiting on a readiness probe for up to
    ``startup_timeout_s``. Refusing admissions as soon as the signal arrives
    ends that probing (the workload stays STARTING for the next start to
    resume), the request answers 503 and shutdown proceeds promptly.

    Once it has shut down uvicorn raises the signal again, and SIGTERM then ends the
    process: what has to be tidied up belongs in :meth:`shutdown`, not after ``serve``.
    The SIGBREAK of Windows does not (:func:`_stopping_on_ctrl_break`).
    """

    def __init__(
        self, config: uvicorn.Config, runtime: DaemonRuntime | None, bound: BoundSockets
    ) -> None:
        super().__init__(config)
        self.runtime = runtime
        self.bound = bound
        self.loop: asyncio.AbstractEventLoop | None = None
        self.last: threading.Timer | None = None

    def handle_exit(self, sig: int, frame: Any) -> None:
        super().handle_exit(sig, frame)
        if self.runtime is not None and self.loop is not None:
            # Signal handlers may interrupt the loop mid-step: schedule, never call.
            self.loop.call_soon_threadsafe(self.runtime.begin_shutdown)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Requests get half of the time that is left; then they are cancelled, and the runtime
        has the rest to settle launches and stops."""
        if self.runtime is not None:
            left = self.runtime.time_to_end()
            self.config.timeout_graceful_shutdown = left / 2  # type: ignore[assignment]
            self.last = threading.Timer(left + _MARGIN_S, _end_now)
            self.last.daemon = True
            self.last.start()
        try:
            await super().shutdown(sockets)
        finally:
            self.bound.close()


@contextmanager
def _stopping_on_ctrl_break(server: uvicorn.Server) -> Iterator[None]:
    """Make the SIGBREAK that uvicorn raises again after a shutdown harmless.

    uvicorn restores the handler it found and raises the signal once more. The default
    action of SIGBREAK ends the process with code 3, so the handler it finds is one that
    only asks ``server`` to stop. An ignored SIGBREAK stays ignored, and SIGINT and SIGTERM
    are left alone. Does nothing outside Windows or the main thread.
    """
    sigbreak: int | None = getattr(signal, "SIGBREAK", None)
    if sigbreak is None or threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(sigbreak)
    if previous == signal.SIG_IGN:
        yield
        return

    def stop(_sig: int, _frame: object) -> None:
        server.should_exit = True

    signal.signal(sigbreak, stop)
    try:
        yield
    finally:
        signal.signal(sigbreak, signal.SIG_DFL if previous is None else previous)


def serve(
    app: Any,
    settings: ServerSettings,
    *,
    log_level: str = "warning",
    on_started: Callable[[list[socket.socket]], None] | None = None,
) -> bool:
    """Serve ``app`` on the configured sockets until SIGINT/SIGTERM (Windows: or Ctrl+Break).

    Returns ``False`` if startup failed (e.g. recovery was blocked).
    """
    bound = bind_sockets(settings)
    sockets = bound.sockets
    config = uvicorn.Config(
        app, log_level=log_level, access_log=False, lifespan="on", server_header=False
    )
    runtime = getattr(getattr(app, "state", None), "runtime", None)
    server = _Server(config, runtime if isinstance(runtime, DaemonRuntime) else None, bound)

    async def main() -> None:
        server.loop = asyncio.get_running_loop()
        task = asyncio.create_task(server.serve(sockets=sockets))
        while not server.started and not task.done():
            await asyncio.sleep(0.02)
        if server.started and on_started is not None:
            on_started(sockets)
        await task

    try:
        with _stopping_on_ctrl_break(server), asyncio.Runner(loop_factory=loop_factory()) as runner:
            runner.run(main())
    finally:
        if server.last is not None:
            server.last.cancel()
        bound.close()
    return bool(server.started)
