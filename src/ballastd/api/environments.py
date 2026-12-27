"""One-hop dashboard operations over approved links, and how each linked machine is doing."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.types import Message

from ballastd.api.auth import Scope
from ballastd.link_scope import operation
from ballastd.link_store import State, owner_of
from ballastd.links import LinkBusy, LinkDown, Links, Trouble

_log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024
_RECENT_S = 300.0


_WHY: dict[Trouble, str] = {
    "not_running": "ballastd is not running on that machine",
    "unreachable": "That machine cannot be reached. It may be off or on another network, or a "
    "firewall or an access rule of the VPN blocks connections from here",
    "one_way": "That machine asked this one for something in the last minutes, but cannot be "
    "reached from here. A firewall or an "
    "access rule of the VPN may block connections from here",
    "slow": "That machine did not answer in time",
    "refused": "That machine no longer accepts this dashboard. Pair it again",
    "changed": "Another ballastd answers there than the one that was paired. Pair it again",
    "waiting": "That machine has not approved this dashboard yet",
    "failed": "The link to that machine does not work",
}


def _error(status: int, code: str, message: str, reason: str | None = None) -> tuple[int, bytes]:
    details = [] if reason is None else [{"reason": reason}]
    error = {"code": code, "message": message, "details": details}
    return status, json.dumps({"error": error}).encode()


async def _bounded(request: Request) -> bytes | None:
    """The body, read only as far as a link would carry it."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    return body


def _read_only(about: bytes) -> tuple[int, bytes]:
    try:
        return 200, json.dumps(dict(json.loads(about), access="read")).encode()
    except (ValueError, TypeError, RecursionError):
        return _error(502, "peer_failed", "The linked machine gave an answer of no use")


class Environments:
    def __init__(self, app: FastAPI, name: str, links: Links | None) -> None:
        self.app = app
        self.name = name
        self.links = links

    def members(self) -> list[dict[str, str]]:
        """This machine and the linked ones; this one alone if the links cannot be read."""
        local = {
            "id": "local",
            "name": self.name,
            "access": "control",
            "direction": "self",
            "preference": "normal",
            "offer": "none",
        }
        if self.links is None:
            return [local]
        try:
            state = self.links.store.read()
            local["fingerprint"] = self.links.fingerprint
        except (OSError, ValueError):
            _log.warning("cannot read the linked machines")
            return [local]
        local["preference"] = state.preferences.get("local", "normal")
        peers = [
            {
                "id": key,
                "name": peer.name,
                "access": peer.access,
                "fingerprint": key,
                "direction": "both" if state.two_way(key) else "out",
                "preference": state.preferences.get(key, "normal"),
                "offer": peer.offer,
            }
            for key, peer in state.peers.items()
        ]
        return [local, *peers]

    def trouble(self, machine: str) -> str | None:
        """Why the last call to a linked machine failed, if it did."""
        return None if self.links is None else self.links.trouble.get(machine)

    def _health(self, member: dict[str, str]) -> dict[str, Any]:
        if member["id"] == "local" or self.links is None:
            return {"state": "online", "reason": None, "last_ok_s": None, "routes": []}
        links, key = self.links, member["id"]
        answered = links.answered.get(key)
        ago = None if answered is None else time.monotonic() - answered
        reason = links.trouble.get(key)
        if key not in links.trouble:
            state = "unknown"
        elif reason is None:
            state = "online"
        elif reason == "waiting":
            state = "waiting"
        else:
            state = "reconnecting" if ago is not None and ago < _RECENT_S else "offline"
        peer = links.store.read().peers.get(key)
        routes = [] if peer is None else links.routes(key, peer)
        return {"state": state, "reason": reason, "last_ok_s": ago, "routes": routes}

    def _inbound(self, links: Links, state: State) -> list[dict[str, Any]]:
        """Machines that may see this one, which cannot see them."""
        now = time.time()
        return [
            {
                "fingerprint": key,
                "name": owner_of(grant.certificate),
                "access": grant.access,
                "seen_s": now - links.heard[key] if key in links.heard else None,
            }
            for key, grant in state.grants.items()
            if grant.access and grant.machine not in state.peers
        ]

    def overview(self, access: str) -> dict[str, Any]:
        """Every machine with its health. Addresses are for those who may control this one."""
        found, inbound = [], []
        for member in self.members():
            health = self._health(member)
            shown = {**member, **health}
            del shown["offer"]
            if access == "read":
                shown["access"] = "read"
                for route in health["routes"]:
                    del route["address"]
            found.append(shown)
        if self.links is not None:
            try:
                inbound = self._inbound(self.links, self.links.store.read())
                self.links.probe()
            except (OSError, ValueError):
                _log.warning("cannot read the linked machines")
        return {"environments": found, "inbound": inbound}

    async def dispatch(self, method: str, path: str, body: bytes, access: str) -> tuple[int, bytes]:
        """Re-enter the local handlers with only the authenticated link's scopes."""
        required = operation(method, path)
        if (
            required is None
            or access not in ("read", "control")
            or (required == "control" and access != "control")
        ):
            return _error(403, "forbidden", "Operation outside link grant")
        scopes = frozenset(Scope) if access == "control" else frozenset({Scope.READ})
        status = 500
        chunks: list[bytes] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await self.app(
            {
                "type": "http",
                "method": method,
                "path": path,
                "query_string": b"",
                "scheme": "https",
                "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
                "link_scopes": scopes,
            },
            receive,
            send,
        )
        return status, b"".join(chunks)

    async def request(self, peer: str, method: str, path: str, body: bytes) -> tuple[int, bytes]:
        if peer == "local":
            return await self.dispatch(method, path, body, "read")
        if self.links is None or operation(method, path) is None:
            return _error(404, "unknown_operation", "Unknown linked operation")
        try:
            status, reply = await self.links.request(peer, method, path, body)
        except LinkBusy:
            return _error(
                503, "peer_busy", "That machine is busy with other changes. Nothing was sent."
            )
        except OSError as exc:
            reason = exc.reason if isinstance(exc, LinkDown) else "failed"
            return _error(503, "peer_unavailable", _WHY[reason], reason)
        if not 200 <= status < 600 or status == 401:
            return _error(502, "peer_failed", "The linked machine gave an answer of no use")
        return status, reply

    def install(self, access_for: Callable[[Request], str]) -> None:
        @self.app.get("/environments")
        async def environments(request: Request) -> JSONResponse:
            return JSONResponse(self.overview(access_for(request)))

        @self.app.get("/environments/{peer}/{route:path}")
        @self.app.post("/environments/{peer}/{route:path}")
        @self.app.delete("/environments/{peer}/{route:path}")
        async def forward(peer: str, route: str, request: Request) -> Response:
            path = "/" + route
            required = operation(request.method, path)
            caller = access_for(request)
            if not re.fullmatch("[a-f0-9]{64}", peer) or required is None or request.url.query:
                status, payload = _error(404, "unknown_operation", "Unknown linked operation")
            elif required == "control" and caller != "control":
                status, payload = _error(403, "forbidden", "Control access required")
            else:
                body = await _bounded(request)
                if body is None:
                    status, payload = _error(413, "too_large", "The request is too large")
                else:
                    status, payload = await self.request(peer, request.method, path, body)
                if path == "/about" and status == 200 and caller == "read":
                    status, payload = _read_only(payload)
            return Response(payload, status_code=status, media_type="application/json")
