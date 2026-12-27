"""MCP tool backends: in-process (inside the daemon) or remote (via the HTTP API)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from typing import Any
from urllib.parse import urlencode

from ballastd.advancedsettings import SETTINGS, AdvancedSettingsChange
from ballastd.api.schemas import (
    AcquireRequest,
    DrainRequest,
    HeadroomRequest,
    ReleaseRequest,
    ReservationReleaseArgs,
    ReservationRenewArgs,
    ReserveRequest,
    TuneApplyRequest,
    TunePlanRequest,
)
from ballastd.api.service import BallastService
from ballastd.autosettings import AutoSettingsChange
from ballastd.bench import GRACE_S as BENCH_GRACE_S
from ballastd.client import (
    ApiError,
    BallastClient,
    DaemonUnreachable,
    profile_acquire_timeout,
    quote_segment,
)
from ballastd.identify import find_identity
from ballastd.mcp.server import JsonObject, ToolFailure
from ballastd.mcp.session import Session
from ballastd.ownership import OwnershipChange

__all__ = ["LocalBackend", "RemoteBackend"]


@contextmanager
def _tool_failures() -> Iterator[None]:
    """What the client raises, as the error of a tool."""
    try:
        yield
    except ApiError as exc:
        raise ToolFailure(exc.code, exc.message, exc.details or None) from exc
    except DaemonUnreachable as exc:
        raise ToolFailure("daemon_unreachable", str(exc)) from exc


class LocalBackend:
    """Calls the daemon's service layer directly (``/mcp`` on the daemon)."""

    def __init__(self, service: Callable[[], BallastService]) -> None:
        self._service = service

    async def get_status(self) -> JsonObject:
        return (await self._service().status()).model_dump(mode="json")

    async def headroom(self, request: HeadroomRequest) -> JsonObject:
        return (await self._service().headroom(request)).model_dump(mode="json")

    async def plan_workload(self, workload: str) -> JsonObject:
        return (await self._service().plan(workload)).model_dump(mode="json")

    async def acquire_lease(self, request: AcquireRequest) -> JsonObject:
        result = await self._service().acquire(
            request.workload,
            request.owner,
            ttl_s=request.ttl_s,
            idle_ttl_s=request.idle_ttl_s,
            approved_victims=request.approved_victims,
            wait_s=request.wait_s,
            estimate_s=request.estimate_s,
        )
        return result.model_dump(mode="json")

    async def release_lease(self, request: ReleaseRequest) -> JsonObject:
        result = await self._service().release(request.lease_id, request.owner)
        return result.model_dump(mode="json")

    async def doctor(self) -> JsonObject:
        return await self._service().doctor()

    async def list_reservations(self) -> JsonObject:
        views = self._service().reservations()
        return {"reservations": [v.model_dump(mode="json") for v in views]}

    async def reserve_memory(self, request: ReserveRequest) -> JsonObject:
        return (await self._service().reserve(request)).model_dump(mode="json")

    async def renew_reservation(self, request: ReservationRenewArgs) -> JsonObject:
        view = self._service().renew_reservation(
            request.reservation_id, request.owner, ttl_s=request.ttl_s
        )
        return view.model_dump(mode="json")

    async def release_reservation(self, request: ReservationReleaseArgs) -> JsonObject:
        view = self._service().release_reservation(request.reservation_id, request.owner)
        return view.model_dump(mode="json")

    async def drain(self, request: DrainRequest) -> JsonObject:
        return (await self._service().drain(close=request.close)).model_dump(mode="json")

    async def auto_settings(self) -> JsonObject:
        return self._service().auto_settings().model_dump(mode="json")

    async def change_auto_settings(self, change: AutoSettingsChange) -> JsonObject:
        return self._service().change_auto_settings(change).model_dump(mode="json")

    async def ownership(self) -> JsonObject:
        return self._service().ownership().model_dump(mode="json")

    async def change_ownership(self, change: OwnershipChange) -> JsonObject:
        return self._service().change_ownership(change).model_dump(mode="json")

    async def advanced_settings(self) -> JsonObject:
        return self._service().advanced_settings().model_dump(mode="json")

    async def change_advanced_settings(self, change: AdvancedSettingsChange) -> JsonObject:
        return self._service().change_advanced_settings(change).model_dump(mode="json")

    async def bench(self) -> JsonObject:
        return (await self._service().bench()).model_dump(mode="json")

    async def tune_plan(self, request: TunePlanRequest) -> JsonObject:
        return (await self._service().tune_plan(request)).model_dump(mode="json")

    async def tune_apply(self, request: TuneApplyRequest) -> JsonObject:
        return (await self._service().tune_apply(request)).model_dump(mode="json")


class RemoteBackend:
    """Proxies tools to a running daemon over its HTTP API (stdio / standalone MCP)."""

    def __init__(self, client: BallastClient, environ: Mapping[str, str] | None = None) -> None:
        """``environ``: that of the one agent this proxy works for, to find out who a reservation
        is for. ``None`` if several agents share the proxy: it would be right for none."""
        self._client = client
        self._environ = environ
        self.session: Session | None = None

    async def _raw(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> Any:
        with _tool_failures():
            return await asyncio.to_thread(
                partial(self._client.call, method, path, body, timeout=timeout)
            )

    async def _call(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> JsonObject:
        data = await self._raw(method, path, body, timeout=timeout)
        if not isinstance(data, dict):
            raise ToolFailure("bad_response", "daemon returned a non-object response")
        return data

    async def get_status(self) -> JsonObject:
        return await self._call("GET", "/status")

    async def headroom(self, request: HeadroomRequest) -> JsonObject:
        query = urlencode(request.model_dump(exclude_none=True))
        return await self._call("GET", f"/headroom?{query}" if query else "/headroom")

    async def plan_workload(self, workload: str) -> JsonObject:
        return await self._call("POST", "/plan", {"workload": workload})

    async def acquire_lease(self, request: AcquireRequest) -> JsonObject:
        """``POST /leases``, waiting as long as the daemon may take for this profile.

        A slow start (readiness up to ``startup_timeout_s``) can outlast the
        proxy's ``--timeout``; this call alone gets the profile's
        ``acquire_timeout_s`` when that is longer (never shorter), so the proxy
        never reports a running acquire as ``daemon_unreachable``.
        """
        client = self._client
        budget = await asyncio.to_thread(profile_acquire_timeout, client, request.workload)
        timeout = None if budget is None else max(client.timeout, budget)
        if request.wait_s is not None:
            timeout = (timeout or client.timeout) + request.wait_s
        body = request.model_dump(exclude_none=True)
        return await self._call("POST", "/leases", body, timeout=timeout)

    async def release_lease(self, request: ReleaseRequest) -> JsonObject:
        return await self._call(
            "DELETE", f"/leases/{quote_segment(request.lease_id)}", {"owner": request.owner}
        )

    async def doctor(self) -> JsonObject:
        """The *daemon's* host, config and state (authenticated), never this proxy's."""
        return await self._call("GET", "/doctor")

    async def list_reservations(self) -> JsonObject:
        data = await self._raw("GET", "/reservations")
        if not isinstance(data, list):
            raise ToolFailure("bad_response", "daemon returned a non-list response")
        return {"reservations": data}

    async def reserve_memory(self, request: ReserveRequest) -> JsonObject:
        """``POST /reservations``, waiting for ``wait_s`` longer than for any other call."""
        timeout = None if request.wait_s is None else self._client.timeout + request.wait_s
        body = request.model_dump(mode="json", exclude_none=True)
        if self._environ is not None:
            given = body.pop("identity", None)
            with _tool_failures():
                found = await asyncio.to_thread(
                    find_identity, self._client, self._environ, given or {}
                )
            if found.identity is not None:
                body["identity"] = found.identity.model_dump(mode="json", exclude_none=True)
        if self.session is not None:
            made = await self._reserve_in(self.session, body, timeout)
            if made is not None:
                return made
        return await self._call("POST", "/reservations", body, timeout=timeout)

    async def _reserve_in(
        self, session: Session, body: JsonObject, timeout: float | None
    ) -> JsonObject | None:
        """``None`` if this daemon keeps no session for this proxy.

        ``session_closed`` is said before anything is admitted, for example by a daemon that
        was started again, so this one answer is safe to repeat with a new session."""
        stale: str | None = None
        while True:
            with _tool_failures():
                key = await session.start(stale)
            if key is None:
                return None
            try:
                return await self._call(
                    "POST",
                    "/mcp/reservations",
                    {"session": key, "request": body},
                    timeout=timeout,
                )
            except ToolFailure as exc:
                if exc.code != "session_closed" or stale is not None:
                    raise
                stale = key

    async def renew_reservation(self, request: ReservationRenewArgs) -> JsonObject:
        body = request.model_dump(exclude_none=True, exclude={"reservation_id"})
        path = f"/reservations/{quote_segment(request.reservation_id)}/renew"
        return await self._call("POST", path, body)

    async def release_reservation(self, request: ReservationReleaseArgs) -> JsonObject:
        path = f"/reservations/{quote_segment(request.reservation_id)}"
        return await self._call("DELETE", path, {"owner": request.owner})

    async def drain(self, request: DrainRequest) -> JsonObject:
        return await self._call("POST", "/drain", request.model_dump())

    async def auto_settings(self) -> JsonObject:
        return await self._call("GET", "/optimise/settings")

    async def change_auto_settings(self, change: AutoSettingsChange) -> JsonObject:
        body = change.model_dump(exclude_unset=True)
        return await self._call("POST", "/optimise/settings", body)

    async def ownership(self) -> JsonObject:
        return await self._call("GET", "/ownership")

    async def change_ownership(self, change: OwnershipChange) -> JsonObject:
        body = change.model_dump(mode="json", exclude_unset=True)
        return await self._call("POST", "/ownership", body)

    async def advanced_settings(self) -> JsonObject:
        return await self._call("GET", "/settings/advanced")

    async def change_advanced_settings(self, change: AdvancedSettingsChange) -> JsonObject:
        body = change.model_dump(exclude_unset=True)
        return await self._call("POST", "/settings/advanced", body)

    async def bench(self) -> JsonObject:
        """``POST /bench``, waiting for the longest time limit that can be set."""
        longest = float(SETTINGS["bench_time_limit_s"].high) + BENCH_GRACE_S
        timeout = max(self._client.timeout, longest)
        return await self._call("POST", "/bench", {}, timeout=timeout)

    async def tune_plan(self, request: TunePlanRequest) -> JsonObject:
        return await self._call("POST", "/tune/plan", request.model_dump(exclude_none=True))

    async def tune_apply(self, request: TuneApplyRequest) -> JsonObject:
        return await self._call("POST", "/tune/apply", request.model_dump())
