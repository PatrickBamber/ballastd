"""MCP transports: newline-delimited ``stdio`` and standalone ``streamable-http``."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import IO

from fastapi import FastAPI, Request
from fastapi.responses import Response

from ballastd.api.auth import AuthConfig
from ballastd.api.server import ApiError, error_body, mcp_endpoint
from ballastd.mcp.server import McpServer, parse_error_response

__all__ = ["create_mcp_app", "run_stdio"]


async def run_stdio(
    server: McpServer, stdin: IO[str] | None = None, stdout: IO[str] | None = None
) -> None:
    """Serve MCP over stdio: one JSON-RPC message per line; logs go to stderr only."""
    reader = stdin or sys.stdin
    writer = stdout or sys.stdout
    while True:
        line = await asyncio.to_thread(reader.readline)
        if not line:
            return
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError as exc:
            reply: object = parse_error_response(str(exc))
        else:
            reply = await server.handle(message)
        if reply is not None:
            writer.write(json.dumps(reply, separators=(",", ":")) + "\n")
            writer.flush()


def create_mcp_app(server: McpServer, auth: AuthConfig) -> FastAPI:
    """A standalone app exposing only ``/mcp`` (tools proxy to the daemon)."""
    app = FastAPI(title="ballastd-mcp", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> Response:
        from fastapi.responses import JSONResponse  # noqa: PLC0415

        return JSONResponse(
            error_body(exc.code, exc.message), status_code=exc.status, headers=exc.headers
        )

    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def mcp_route(request: Request) -> Response:
        return await mcp_endpoint(request, server, auth)

    return app
