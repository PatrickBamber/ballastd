"""Tiny in-process ASGI client (no httpx dependency) for API tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI


@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def data(self) -> Any:
        return json.loads(self.body) if self.body else None


class AsgiClient:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.server: tuple[str, int | None] = ("127.0.0.1", 80)
        """What uvicorn reports; ``(path, None)`` for a Unix socket."""
        self.peer: tuple[str, int] | None = ("127.0.0.1", 50000)
        self.gone = asyncio.Event()
        """Set it to hang up while a request is being answered."""

    async def request(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        token: str | None = None,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> Resp:
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        payload = raw if raw is not None else b""
        if body is not None:
            payload = json.dumps(body).encode()
            hdrs.setdefault("content-type", "application/json")
        if token is not None:
            hdrs["authorization"] = f"Bearer {token}"
        path_only, _, query = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path_only,
            "raw_path": path_only.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
            "server": self.server,
            "client": self.peer,
        }
        sent = False

        async def receive() -> dict[str, Any]:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await self.gone.wait()
            return {"type": "http.disconnect"}

        status = 0
        out_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def send(message: MutableMapping[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                for k, v in message.get("headers", []):
                    out_headers[k.decode().lower()] = v.decode()
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await self.app(scope, receive, send)
        return Resp(status, out_headers, b"".join(chunks))


@asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[AsgiClient]:
    """Run the app's lifespan (recovery, loops) around the client."""
    async with app.router.lifespan_context(app):
        yield AsgiClient(app)
