"""``/links``: linked machines, managed from the dashboard of either end.

Every route needs the control scope and is about this machine alone. None is in
:mod:`ballastd.link_scope`, so no linked machine can reach them: a dashboard is let in only
by somebody who may control the machine that it is to see. What another machine may say over
a link (an offer, an introduction, the end of the link) is handled in :mod:`ballastd.links`.
"""

from __future__ import annotations

import importlib.util
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, Field, StringConstraints

from ballastd.link_store import (
    Access,
    Address,
    LinkError,
    Preference,
    Proposal,
    State,
    Strict,
    owner_of,
)
from ballastd.links import (
    DEFAULT_LINK_PORT,
    Invitation,
    LinkDown,
    Links,
    own_addresses,
    why_not_connected,
)

__all__ = ["DEFAULT_LINK_PORT", "own_addresses", "register_machines"]

_NO_STORE = {"Cache-Control": "no-store"}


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
_ProposalPath = Annotated[str, Field(pattern="^p-[a-f0-9]{16}$")]
_Machine = Annotated[str, Field(pattern="^([a-f0-9]{64}|local)$")]


class _Connect(Strict):
    invitation: str = Field(min_length=1, max_length=2048)
    name: _Name
    replace: bool = False
    share_back: Access | None = None
    address: Address | None = None
    """Where the target reaches this machine, if nothing listens here yet."""


class _Approve(Strict):
    access: Access


class _ShareBack(Strict):
    access: Access
    address: Address | None = None


class _Preference(Strict):
    machine: _Machine
    preference: Preference


class _Introduce(Strict):
    a: _FingerprintPath
    b: _FingerprintPath


class _Decision(Strict):
    access: Access | None = None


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
        listener, listening = state.listener, links.listening
        matching = {g.machine: key for key, g in state.grants.items() if g.access and g.machine}
        introducible = [
            {"a": a, "b": b, "a_name": state.peers[a].name, "b_name": state.peers[b].name}
            for a, b in links.introducible(state)
        ]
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
                "state": listening.state,
                "reason": listening.reason,
                "errno": listening.errno,
                "errno_name": listening.errno_name,
                "tries": listening.tries,
            },
            "inviting_s": max(0.0, state.expires - now) if state.inviting() else None,
            "dashboards": [
                {
                    "fingerprint": key,
                    "name": owner_of(grant.certificate),
                    "access": grant.access,
                    "expires_in_s": None if grant.access else grant.expires - now,
                    "seen_s": now - links.heard[key] if key in links.heard else None,
                    "machine": grant.machine,
                    "introduced_by": grant.introduced_by or None,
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
                    "two_way": state.two_way(key),
                    "offer": _offer(state, key),
                    "routes": links.routes(key, peer),
                    "dashboard": matching.get(key),
                }
                for key, peer in state.peers.items()
            ],
            "proposals": [
                _proposal(key, found, now)
                for key, found in state.current().items()
                if found.state != "refused"
            ],
            "introducible": introducible,
        }

    async def invite(self, address: Address) -> dict[str, Any]:
        """Listen first if nothing does yet. One that listens already stays where it is: what
        others reach may be a proxy in front of it."""
        self.require_guarded()
        links = self.links
        await links.ensure_listener(address)
        invitation = await run_in_threadpool(links.invite, address)
        return {
            "invitation": invitation.text(),
            "fingerprint": invitation.fingerprint,
            "expires_in_s": 300,
        }

    async def connect(self, body: _Connect) -> dict[str, Any]:
        found = Invitation.parse(body.invitation)
        if body.share_back is not None:
            self.require_guarded()
            await self.links.ensure_listener(body.address)
        try:
            identity = await self.links.connect(
                found,
                found.fingerprint,
                body.name,
                found.code,
                replace=body.replace,
                share_back=body.share_back,
            )
        except (LinkDown, TimeoutError, EOFError) as exc:
            raise LinkError(why_not_connected(exc, found)) from None
        return {
            "fingerprint": found.fingerprint,
            "dashboard_fingerprint": identity,
            "expires_in_s": 300,
        }


def _offer(state: State, machine: str) -> str:
    """How far the way back is."""
    if state.two_way(machine):
        return "done"
    found = state.peers[machine].offer
    return "none" if found == "done" else found


def _proposal(key: str, found: Proposal, now: float) -> dict[str, Any]:
    return {
        "id": key,
        "kind": found.kind,
        "from_name": found.from_name,
        "name": found.name,
        "fingerprint": found.machine,
        "access": found.access,
        "expires_in_s": found.expires - now,
        "state": found.state,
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

    @router.post("/targets/{fingerprint}/share-back")
    async def share_back(fingerprint: _FingerprintPath, body: _ShareBack) -> dict[str, str]:
        machines.require_guarded()
        return {"state": await links.share_back(fingerprint, body.access, body.address)}

    @router.delete("/machines/{fingerprint}")
    async def unlink(fingerprint: _FingerprintPath) -> dict[str, Any]:
        told = await links.unlink(fingerprint)
        return {"state": "unlinked", "told": told, "untied": 0 if told else links.untied()}

    @router.post("/preferences")
    async def prefer(body: _Preference) -> dict[str, str]:
        links.set_preference(body.machine, body.preference)
        return {"state": body.preference}

    @router.post("/introductions")
    async def introduce(body: _Introduce) -> dict[str, Any]:
        machines.require_guarded()
        sent, failed = await links.introduce(body.a, body.b)
        return {"sent": sent, "failed": failed}

    @router.post("/proposals/{proposal}/approve")
    async def approve_proposal(proposal: _ProposalPath, body: _Decision) -> dict[str, str]:
        machines.require_guarded()
        links.approve_proposal(proposal, body.access)
        return {"state": "approved"}

    @router.post("/proposals/{proposal}/refuse")
    async def refuse_proposal(proposal: _ProposalPath) -> dict[str, str]:
        links.refuse_proposal(proposal)
        return {"state": "refused"}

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
