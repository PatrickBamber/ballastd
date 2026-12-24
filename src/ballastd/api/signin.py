"""Sign a browser in from the tray, without a token in an address, a log or the clipboard.

1. The tray, which has a token, asks for a sign-in and opens the page with its ID.
2. The page claims the ID and shows a number. Only the first to claim it can.
3. The tray shows the number that the daemon names. The user compares both and agrees.
4. The page redeems its claim for a session: a random token of its own, with no more rights
   than the tray has, kept in memory only until it expires or the daemon restarts.

The ID proves nothing. Whoever reads it on the way and claims it first gets another number,
and nothing at all unless the user agrees to that one.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, TypeVar

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ballastd.api.auth import AuthConfig, Scope, bearer_token
from ballastd.errors import BallastError

__all__ = ["OPEN_SIGN_IN_PATHS", "SignInRefused", "SignIns", "register_sign_in"]

OPEN_SIGN_IN_PATHS = frozenset({"/sign-in/claim", "/sign-in/redeem"})
WAIT_S = 120.0
SESSION_S = 12 * 3600.0
_MOST_WAITING = 16
_MOST_SESSIONS = 64
"""Of clients with the same scopes: a read token never ends the session of a control token."""
_MOST_BYTES = 1024
_NO_STORE = {"Cache-Control": "no-store"}


class SignInRefused(BallastError):
    code = "sign_in_refused"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_Secret = Annotated[str, Field(min_length=16, max_length=64)]


class _Claim(_Strict):
    id: _Secret


class _Redeem(_Claim):
    secret: _Secret


class _Approve(_Strict):
    number: Annotated[str, Field(pattern="^[0-9]{6}$")]


_B = TypeVar("_B", bound=BaseModel)


@dataclass(slots=True)
class _Waiting:
    scopes: frozenset[Scope]
    expires: float
    number: str | None = None
    claim: bytes = b""
    approved: bool = False


def _digest(secret: str) -> bytes:
    return sha256(secret.encode()).digest()


class SignIns:
    """Sign-ins under way and the sessions that came of them. Holds no secret in clear."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._waiting: dict[str, _Waiting] = {}
        self._sessions: dict[bytes, tuple[frozenset[Scope], float]] = {}

    def scopes_for(self, token: str) -> frozenset[Scope] | None:
        """By hash, so how long it takes tells nothing about a token."""
        found = self._sessions.get(_digest(token))
        return found[0] if found is not None and self._clock() < found[1] else None

    def end(self, token: str) -> None:
        self._sessions.pop(_digest(token), None)

    def _tidy(self) -> None:
        now = self._clock()
        self._waiting = {k: v for k, v in self._waiting.items() if now < v.expires}
        self._sessions = {k: v for k, v in self._sessions.items() if now < v[1]}

    def _find(self, key: str) -> _Waiting:
        self._tidy()
        found = self._waiting.get(key)
        if found is None:
            raise SignInRefused("this sign-in has expired: open the dashboard from the tray again")
        return found

    def begin(self, scopes: frozenset[Scope]) -> str:
        self._tidy()
        if sum(found.scopes == scopes for found in self._waiting.values()) >= _MOST_WAITING:
            raise SignInRefused("too many sign-ins are under way: try again in two minutes")
        key = secrets.token_urlsafe(18)
        self._waiting[key] = _Waiting(scopes, self._clock() + WAIT_S)
        return key

    def claim(self, key: str) -> tuple[str, str]:
        found = self._find(key)
        if found.number is not None:
            raise SignInRefused(
                "another page has used this sign-in already. If that was not you, choose Cancel in "
                "the tray and open the dashboard from there again"
            )
        secret = secrets.token_urlsafe(32)
        found.number = f"{secrets.randbelow(1_000_000):06d}"
        found.claim = _digest(secret)
        return found.number, secret

    def _own(self, key: str, scopes: frozenset[Scope]) -> _Waiting:
        """A caller with fewer rights than the sign-in has no say in it."""
        found = self._find(key)
        if not found.scopes <= scopes:
            raise SignInRefused("this is not the sign-in that was shown")
        return found

    def number(self, key: str, scopes: frozenset[Scope]) -> str | None:
        return self._own(key, scopes).number

    def approve(self, key: str, number: str, scopes: frozenset[Scope]) -> None:
        found = self._own(key, scopes)
        if found.number != number:
            raise SignInRefused("this is not the sign-in that was shown")
        found.approved = True

    def refuse(self, key: str, scopes: frozenset[Scope]) -> None:
        if key in self._waiting:
            self._own(key, scopes)
            del self._waiting[key]

    def redeem(self, key: str, secret: str) -> tuple[str, frozenset[Scope]] | None:
        """The session, once; ``None`` as long as the user has not answered."""
        found = self._find(key)
        if not secrets.compare_digest(found.claim, _digest(secret)):
            raise SignInRefused("this page did not begin the sign-in")
        if not found.approved:
            return None
        del self._waiting[key]
        alike = [key for key, (scopes, _) in self._sessions.items() if scopes == found.scopes]
        if len(alike) >= _MOST_SESSIONS:
            del self._sessions[alike[0]]
        token = secrets.token_urlsafe(32)
        self._sessions[_digest(token)] = (found.scopes, self._clock() + SESSION_S)
        return token, found.scopes


async def _parse(request: Request, model: type[_B]) -> _B:
    """The body, read only as far as an honest one goes: anybody may send one here."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MOST_BYTES:
            raise SignInRefused("the request is too large")
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise SignInRefused("the request is not valid") from None


def register_sign_in(app: FastAPI, auth: AuthConfig, signins: SignIns) -> None:

    def caller(request: Request) -> frozenset[Scope]:
        """Only a configured token counts: a session may not extend itself."""
        token = bearer_token(request.headers.get("authorization"))
        scopes = None if "link_scopes" in request.scope else auth.configured_scopes(token)
        if scopes is None:
            raise SignInRefused("only a client with a token of this daemon can sign a browser in")
        return scopes

    @app.post("/sign-in")
    async def begin(request: Request) -> JSONResponse:
        return JSONResponse({"id": signins.begin(caller(request)), "expires_in_s": WAIT_S}, 201)

    @app.post("/sign-in/claim")
    async def claim(request: Request) -> JSONResponse:
        number, secret = signins.claim((await _parse(request, _Claim)).id)
        return JSONResponse({"number": number, "secret": secret}, headers=_NO_STORE)

    @app.post("/sign-in/redeem")
    async def redeem(request: Request) -> JSONResponse:
        body = await _parse(request, _Redeem)
        found = signins.redeem(body.id, body.secret)
        if found is None:
            return JSONResponse({"state": "waiting"}, 202, headers=_NO_STORE)
        return JSONResponse({"state": "approved", "token": found[0]}, headers=_NO_STORE)

    @app.post("/sign-in/end")
    async def end(request: Request) -> JSONResponse:
        if token := bearer_token(request.headers.get("authorization")):
            signins.end(token)
        return JSONResponse({"state": "ended"})

    @app.get("/sign-in/{key}")
    async def look(key: str, request: Request) -> JSONResponse:
        number = signins.number(key, caller(request))
        return JSONResponse({"number": number}, headers=_NO_STORE)

    @app.post("/sign-in/{key}/approve")
    async def approve(key: str, request: Request) -> JSONResponse:
        scopes = caller(request)
        signins.approve(key, (await _parse(request, _Approve)).number, scopes)
        return JSONResponse({"state": "approved"})

    @app.delete("/sign-in/{key}")
    async def refuse(key: str, request: Request) -> JSONResponse:
        signins.refuse(key, caller(request))
        return JSONResponse({"state": "refused"})
