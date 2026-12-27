"""MCP transports: newline-delimited ``stdio`` and standalone ``streamable-http``."""

from __future__ import annotations

import asyncio
import io
import json
import sys
from contextlib import suppress
from typing import IO

from fastapi import FastAPI, Request
from fastapi.responses import Response

from ballastd.api.auth import AuthConfig
from ballastd.api.server import install_error_handlers, install_gates, mcp_endpoint
from ballastd.mcp.server import McpServer, parse_error_response

__all__ = ["create_mcp_app", "run_stdio"]


async def run_stdio(
    server: McpServer, stdin: IO[str] | None = None, stdout: IO[str] | None = None
) -> None:
    """Serve MCP over stdio: one JSON-RPC message per line; logs go to stderr only.

    Each message is handled in its own task, so a long ``acquire_lease`` never
    blocks ``ping`` or ``get_status``; replies are written whole, one per line,
    under a lock. On EOF ``server.on_eof`` is called, then every in-flight request
    finishes before returning; ``ballast mcp`` limits that time (``Session.end``).
    """
    reader = stdin or sys.stdin
    writer = stdout or sys.stdout
    write_lock = asyncio.Lock()
    pending: set[asyncio.Task[None]] = set()

    async def answer(line: str) -> None:
        try:
            line.encode("utf-8")
            message = json.loads(line)
        except (ValueError, RecursionError) as exc:
            reply: object = parse_error_response(str(exc))
        else:
            reply = await server.handle(message)
        if reply is not None:
            text = json.dumps(reply, separators=(",", ":")) + "\n"
            async with write_lock:
                writer.write(text)
                writer.flush()

    if isinstance(reader, io.TextIOWrapper):
        with suppress(io.UnsupportedOperation, ValueError):
            reader.reconfigure(errors="surrogateescape")

    while True:
        line = await asyncio.to_thread(reader.readline)
        if not line:
            break
        if not line.strip():
            continue
        task = asyncio.create_task(answer(line))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if server.on_eof is not None:
        server.on_eof()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def create_mcp_app(server: McpServer, auth: AuthConfig) -> FastAPI:
    """A standalone app exposing only ``/mcp`` (tools proxy to the daemon)."""
    app = FastAPI(
        title="ballastd-mcp",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        telemetry={"auto_configure": False, "tracing": False, "metrics": False, "logs": False},
    )
    install_gates(app, auth)
    install_error_handlers(app)

    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
    async def mcp_route(request: Request) -> Response:
        return await mcp_endpoint(request, server, auth)

    return app
