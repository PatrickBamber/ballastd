"""``/links``: linked machines, managed from the dashboard of either end.

Every route needs the control scope and is about this machine alone. None is in
:mod:`ballastd.link_scope`, so no linked machine can reach them: a dashboard is let in only
by somebody who may control the machine that it is to see.
"""

from __future__ import annotations

import importlib.util
import socket
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from ipaddress import IPv4Address
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, Field, StringConstraints

from ballastd.link_store import Access, Address, LinkError, Strict, owner_of
from ballastd.links import Invitation, LinkDown, Links, why_not_connected

__all__ = ["DEFAULT_LINK_PORT", "own_addresses", "register_machines"]

DEFAULT_LINK_PORT = 7435
_NO_STORE = {"Cache-Control": "no-store"}
_ELSEWHERE = ("192.0.2.1", str(IPv4Address(0x64646464)))
"""Some address of the internet, and the one of Tailscale's own name server."""


def _printable(name: str) -> str:
    if not name.isprintable():
        raise ValueError("expected a printable name")
    return name


_Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80),
    AfterValidator(_printable),
]
_FingerprintPath = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class _Connect(Strict):
    invitation: str = Field(min_length=1, max_length=2048)
    name: _Name
    replace: bool = False


class _Approve(Strict):
    access: Access


def own_addresses() -> list[str]:
    """Addresses at which another machine may reach this one, the likeliest first.

    Connecting a UDP socket sends nothing: the system only says which address it would use,
    towards the internet and towards a Tailscale network.
    """
    found: list[str] = []
    for there in _ELSEWHERE:
        with suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((there, 9))
            found.append(probe.getsockname()[0])
    with suppress(OSError):
        named = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        found += [str(info[4][0]) for info in named]
    return [a for a in dict.fromkeys(found) if not a.startswith("127.")]


def _error(status: int, code: str, message: str) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": []}}
    return JSONResponse(body, status_code=status)


class _Machines:
    def __init__(self, links: Links, *, guarded: bool) -> None:
        self.links = links
        self.guarded = guarded

    def require_guarded(self) -> None:
        """Without tokens any program on this computer has this API. It may not open the
        computer to others, or decide who gets in."""
        if not self.guarded:
            raise LinkError(
                "set a token first: without one, any program on this computer could let others "
                "in. Run `ballast service install --create-tokens`"
            )

    def view(self) -> dict[str, Any]:
        links, now = self.links, time.time()
        state = links.store.read()
        listener = state.listener
        return {
            "enabled": True,
            "name": links.name,
            "may_share": self.guarded,
            "listener": listener
            and {
                "host": listener.host,
                "port": listener.port,
                "fingerprint": listener.identity,
                "open": links.server is not None,
            },
            "inviting_s": max(0.0, state.expires - now) if state.inviting() else None,
            "dashboards": [
                {
                    "fingerprint": key,
                    "name": owner_of(grant.certificate),
                    "access": grant.access,
                    "expires_in_s": None if grant.access else grant.expires - now,
                    "seen_s": now - links.heard[key] if key in links.heard else None,
                }
                for key, grant in state.grants.items()
                if grant.access or now < grant.expires
            ],
            "targets": [
                {
                    "fingerprint": key,
                    "name": peer.name,
                    "access": peer.access,
                    "address": f"{peer.host}:{peer.port}",
                    "dashboard_fingerprint": peer.identity,
                    "known": key in links.trouble,
                    "trouble": links.trouble.get(key),
                }
                for key, peer in state.peers.items()
            ],
        }

    async def invite(self, address: Address) -> dict[str, Any]:
        """Listen first if nothing does yet. One that listens already stays where it is: what
        others reach may be a proxy in front of it."""
        self.require_guarded()
        links = self.links
        before = links.store.read().listener
        if links.server is None and not (before and await links.reopen()):
            await run_in_threadpool(links.listen, address)
        if links.server is None and not await links.reopen():
            with links.store.edit() as state:
                made = state.listener
                state.listener = before
            if before is None and made is not None:
                links.store.forget_key(made.identity)
            raise LinkError(
                f"cannot listen on {address.host} port {address.port}: is that an address of this "
                "machine, and is the port free?"
            )
        invitation = await run_in_threadpool(links.invite, address)
        return {
            "invitation": invitation.text(),
            "fingerprint": invitation.fingerprint,
            "expires_in_s": 300,
        }

    async def connect(self, body: _Connect) -> dict[str, Any]:
        found = Invitation.parse(body.invitation)
        try:
            identity = await self.links.connect(
                found, found.fingerprint, body.name, found.code, replace=body.replace
            )
        except (LinkDown, TimeoutError, EOFError) as exc:
            raise LinkError(why_not_connected(exc, found)) from None
        return {
            "fingerprint": found.fingerprint,
            "dashboard_fingerprint": identity,
            "expires_in_s": 300,
        }


def register_machines(
    app: FastAPI,
    links: Links | None,
    control: Callable[[Request], Awaitable[None]],
    *,
    linking: bool,
    guarded: bool,
) -> None:
    router = APIRouter(prefix="/links", dependencies=[Depends(control)])
    if links is None:
        reason = "off" if not linking else "unavailable"

        @router.get("")
        async def off() -> dict[str, Any]:
            return {"enabled": False, "reason": reason}

        app.include_router(router)
        return
    machines = _Machines(links, guarded=guarded)

    @app.exception_handler(LinkError)
    async def refused(_: Request, exc: LinkError) -> JSONResponse:
        return _error(409, "link_refused", str(exc))

    @router.get("")
    async def view() -> JSONResponse:
        if importlib.util.find_spec("cryptography") is None:
            return JSONResponse({"enabled": False, "reason": "missing_extra"})
        addresses = await run_in_threadpool(own_addresses)
        found = {**machines.view(), "addresses": addresses, "port": DEFAULT_LINK_PORT}
        return JSONResponse(found, headers=_NO_STORE)

    @router.post("/invitation")
    async def invite(body: Address) -> JSONResponse:
        return JSONResponse(await machines.invite(body), 201, headers=_NO_STORE)

    @router.delete("/invitation")
    async def withdraw() -> dict[str, str]:
        with links.store.edit() as state:
            state.invite_hash, state.expires = "", 0
        return {"state": "withdrawn"}

    @router.post("/targets")
    async def connect(body: _Connect) -> JSONResponse:
        return JSONResponse(await machines.connect(body), 201)

    @router.delete("/targets/{fingerprint}")
    async def disconnect(fingerprint: _FingerprintPath) -> dict[str, str]:
        links.disconnect(fingerprint)
        return {"state": "disconnected"}

    @router.post("/dashboards/{fingerprint}/approve")
    async def approve(fingerprint: _FingerprintPath, body: _Approve) -> dict[str, str]:
        machines.require_guarded()
        links.approve(fingerprint, body.access)
        return {"state": body.access}

    @router.post("/dashboards/{fingerprint}/refuse")
    async def refuse(fingerprint: _FingerprintPath) -> dict[str, str]:
        links.refuse(fingerprint)
        return {"state": "refused"}

    @router.delete("/dashboards/{fingerprint}")
    async def revoke(fingerprint: _FingerprintPath) -> dict[str, str]:
        links.revoke(fingerprint)
        return {"state": "revoked"}

    app.include_router(router)
