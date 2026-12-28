"""Sign a phone in with a QR code that a signed-in dashboard shows.

1. The dashboard asks for a code. It may give the phone what it may do itself, never more.
2. The code holds an address of this daemon and a one-time ID, which proves nothing.
3. The phone opens the page there, claims the ID and shows a number (:mod:`ballastd.api.signin`).
4. The tray finds the waiting phone here and asks the user to compare. Only a client with a
   configured token can agree: neither the dashboard nor the phone has a say in that.

The address comes from how the daemon listens and the network interfaces of this computer, never
from a header of the request. If it listens on loopback only, there is no code at all.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Sequence
from typing import Literal, NamedTuple

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from ballastd.api.auth import AuthConfig, Scope, bearer_token
from ballastd.api.signin import (
    NO_STORE,
    WAIT_S,
    SignInForbidden,
    SignInRefused,
    SignIns,
    Strict,
    configured_caller,
    parse_body,
)
from ballastd.errors import BallastError
from ballastd.interfaces import is_tailscale, own_addresses

__all__ = ["PhoneAddress", "PhoneUnreachable", "phone_addresses", "register_phone_pairing"]

_ACCESS = {
    "read": frozenset({Scope.READ}),
    "control": frozenset({Scope.READ, Scope.MUTATE}),
}


class PhoneUnreachable(BallastError):
    code = "phone_unreachable"


class _Ask(Strict):
    access: Literal["read", "control"]


class PhoneAddress(NamedTuple):
    host: str
    network: Literal["tailscale", "local"]

    def url(self, port: int, key: str) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{port}/ui#pair={key}"


def _dual_stack() -> bool:
    """Whether a socket for ``::`` also takes IPv4 here, as the daemon does not set that."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            return probe.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
    except OSError:
        return False


def phone_addresses(
    bound: str,
    own: Callable[[], Sequence[str]] = own_addresses,
    dual_stack: Callable[[], bool] = _dual_stack,
) -> list[PhoneAddress]:
    """Where a phone may reach a socket bound to ``bound``, Tailscale first. Often nowhere.

    With a wildcard, addresses of the internet are left out: the page has no encryption.
    """
    try:
        ip = ipaddress.ip_address(bound.strip("[]"))
    except ValueError:
        return []
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    if not ip.is_unspecified:
        usable = not (ip.is_loopback or ip.is_link_local or ip.is_multicast)
        found = [str(ip)] if usable else []
    elif ip.version == 4 or dual_stack():
        found = [
            address
            for address in own()
            if is_tailscale(address) or ipaddress.ip_address(address).is_private
        ]
    else:
        found = []
    places = [
        PhoneAddress(address, "tailscale" if is_tailscale(address) else "local")
        for address in found
        if not ipaddress.ip_address(address).is_loopback
    ]
    return sorted(places, key=lambda place: place.network != "tailscale")


def _bound(request: Request, host: str, port: int) -> tuple[str, int]:
    """A name and port 0 are settled only by the socket, which the server reports."""
    server = request.scope.get("server")
    at, on = server if server is not None and server[1] is not None else (host, port)
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        host = at
    return host, port or on


def register_phone_pairing(
    app: FastAPI, auth: AuthConfig, signins: SignIns, *, host: str | None, port: int
) -> None:
    """``host``: what the daemon listens on, ``None`` if that is a Unix socket only."""

    def minter(request: Request) -> tuple[str, frozenset[Scope]]:
        """A session may ask too: it is the tray that agrees, and only to these scopes."""
        token = bearer_token(request.headers.get("authorization"))
        scopes = None if "link_scopes" in request.scope else auth.scopes_for(token)
        if token is None or scopes is None:
            raise SignInRefused("only a signed-in dashboard of this daemon can pair a phone")
        return token, scopes

    @app.post("/phone-pairing")
    async def begin(request: Request) -> JSONResponse:
        access = (await parse_body(request, _Ask)).access
        bound, on = ("", 0) if host is None else _bound(request, host, port)
        places = await run_in_threadpool(phone_addresses, bound) if on else []
        if not places:
            raise PhoneUnreachable(
                "a phone cannot reach this ballastd: it listens on this computer only"
            )
        token, scopes = minter(request)
        if not _ACCESS[access] <= scopes:
            raise SignInForbidden("a read-only dashboard cannot give a phone full control")
        key = signins.begin_phone(_ACCESS[access], token)
        found = {
            "id": key,
            "access": access,
            "expires_in_s": WAIT_S,
            "addresses": [{"url": p.url(on, key), "network": p.network} for p in places],
        }
        return JSONResponse(found, 201, headers=NO_STORE)

    @app.get("/phone-pairing")
    async def asking(request: Request) -> JSONResponse:
        phones, pending = signins.phones(configured_caller(request, auth))
        waiting = [
            {
                "id": phone.key,
                "number": phone.number,
                "access": "control" if Scope.MUTATE in phone.scopes else "read",
            }
            for phone in phones
        ]
        return JSONResponse({"waiting": waiting, "pending": pending}, headers=NO_STORE)

    @app.get("/phone-pairing/{key}")
    async def look(key: str, request: Request) -> JSONResponse:
        state, left = signins.phone_state(key, minter(request)[0])
        return JSONResponse({"state": state, "expires_in_s": left}, headers=NO_STORE)

    @app.delete("/phone-pairing/{key}")
    async def cancel(key: str, request: Request) -> JSONResponse:
        signins.cancel_phone(key, minter(request)[0])
        return JSONResponse({"state": "cancelled"}, headers=NO_STORE)
