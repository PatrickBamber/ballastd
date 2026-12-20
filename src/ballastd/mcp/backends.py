"""MCP tool backends: in-process (inside the daemon) or remote (via the HTTP API)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from ballastd.api.schemas import AcquireRequest, ReleaseRequest
from ballastd.api.service import BallastService
from ballastd.client import ApiError, BallastClient, DaemonUnreachable, quote_segment
from ballastd.doctor import run_doctor
from ballastd.mcp.server import JsonObject, ToolFailure

__all__ = ["LocalBackend", "RemoteBackend"]


def _doctor_payload() -> JsonObject:
    return run_doctor().to_json()


class LocalBackend:
    """Calls the daemon's service layer directly (``/mcp`` on the daemon)."""

    def __init__(self, service: Callable[[], BallastService]) -> None:
        self._service = service

    async def get_status(self) -> JsonObject:
        return (await self._service().status()).model_dump(mode="json")

    async def plan_workload(self, workload: str) -> JsonObject:
        return (await self._service().plan(workload)).model_dump(mode="json")

    async def acquire_lease(self, request: AcquireRequest) -> JsonObject:
        result = await self._service().acquire(
            request.workload, request.owner, ttl_s=request.ttl_s, idle_ttl_s=request.idle_ttl_s
        )
        return result.model_dump(mode="json")

    async def release_lease(self, request: ReleaseRequest) -> JsonObject:
        result = await self._service().release(request.lease_id, request.owner)
        return result.model_dump(mode="json")

    async def doctor(self) -> JsonObject:
        return await asyncio.to_thread(_doctor_payload)


class RemoteBackend:
    """Proxies tools to a running daemon over its HTTP API (stdio / standalone MCP)."""

    def __init__(self, client: BallastClient) -> None:
        self._client = client

    async def _call(self, method: str, path: str, body: object = None) -> JsonObject:
        try:
            data: Any = await asyncio.to_thread(self._client.call, method, path, body)
        except ApiError as exc:
            raise ToolFailure(exc.code, exc.message, exc.details or None) from exc
        except DaemonUnreachable as exc:
            raise ToolFailure("daemon_unreachable", str(exc)) from exc
        if not isinstance(data, dict):
            raise ToolFailure("bad_response", "daemon returned a non-object response")
        return data

    async def get_status(self) -> JsonObject:
        return await self._call("GET", "/status")

    async def plan_workload(self, workload: str) -> JsonObject:
        return await self._call("POST", "/plan", {"workload": workload})

    async def acquire_lease(self, request: AcquireRequest) -> JsonObject:
        return await self._call("POST", "/leases", request.model_dump(exclude_none=True))

    async def release_lease(self, request: ReleaseRequest) -> JsonObject:
        return await self._call(
            "DELETE", f"/leases/{quote_segment(request.lease_id)}", {"owner": request.owner}
        )

    async def doctor(self) -> JsonObject:
        return await asyncio.to_thread(_doctor_payload)
