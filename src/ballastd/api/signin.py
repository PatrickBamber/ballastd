"""Sign a browser in from the tray, without a token in an address, a log or the clipboard.

1. The tray, which has a token, asks for a sign-in and opens the page with its ID.
2. The page claims the ID and shows a number. Only the first to claim it can.
3. The tray shows the number that the daemon names. The user compares both and agrees.
4. The page redeems its claim for a session: a random token of its own, with no more rights
   than the tray has, kept in memory only until it expires or the daemon restarts.

The ID proves nothing. Whoever reads it on the way and claims it first gets another number,
and nothing at all unless the user agrees to that one.

A phone is signed in the same way, but :mod:`ballastd.api.phone` begins it for a page that is
signed in already, so the tray has to ask which phones wait for an answer.
"""

from __future__ import annotations

import ipaddress
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, TypeVar

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ballastd.api.auth import AuthConfig, Scope, bearer_token
from ballastd.errors import BallastError

__all__ = [
    "NO_STORE",
    "OPEN_SIGN_IN_PATHS",
    "WAIT_S",
    "PhoneState",
    "SignInForbidden",
    "SignInRefused",
    "SignIns",
    "Strict",
    "TooManyAttempts",
    "WaitingPhone",
    "configured_caller",
    "parse_body",
    "register_sign_in",
]

PhoneState = Literal["waiting", "claimed", "approved", "paired"]

OPEN_SIGN_IN_PATHS = frozenset({"/sign-in/claim", "/sign-in/redeem"})
WAIT_S = 120.0
SESSION_S = 12 * 3600.0
_MOST_WAITING = 16
_MOST_SESSIONS = 64
"""Of clients with the same scopes: a read token never ends the session of a control token."""
_MOST_PHONES = 8
"""Of clients with the same scopes, apart from the sign-ins of the tray."""
_MOST_BYTES = 1024
_WINDOW_S = 60.0
_MOST_BEGUN = 20
"""Codes for phones that one client may make within the window."""
_MOST_FAILED = 30
"""Claims and redemptions that may fail within the window, for each address."""
_MOST_CALLERS = 1024
NO_STORE = {"Cache-Control": "no-store"}


class SignInRefused(BallastError):
    code = "sign_in_refused"


class SignInForbidden(BallastError):
    code = "forbidden"


class TooManyAttempts(BallastError):
    code = "too_many_attempts"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_Secret = Annotated[str, Field(min_length=16, max_length=64)]


class _Claim(Strict):
    id: _Secret


class _Redeem(_Claim):
    secret: _Secret


class _Approve(Strict):
    number: Annotated[str, Field(pattern="^[0-9]{6}$")]


_B = TypeVar("_B", bound=BaseModel)


@dataclass(slots=True)
class _Waiting:
    key: str
    scopes: frozenset[Scope]
    expires: float
    minter: bytes | None = None
    """Who made the code for a phone, as a hash; ``None`` for a sign-in of the tray."""
    number: str | None = None
    claim: bytes = b""
    approved: bool = False
    redeemed: bool = False


@dataclass(frozen=True, slots=True)
class WaitingPhone:
    key: str
    number: str
    scopes: frozenset[Scope]


def _digest(secret: str) -> bytes:
    return sha256(secret.encode()).digest()


class _Limit:
    """At most ``most`` within the window for each caller, in bounded memory."""

    def __init__(self, most: int, clock: Callable[[], float]) -> None:
        self._most = most
        self._clock = clock
        self._seen: dict[bytes | str, tuple[int, float]] = {}

    def check(self, caller: bytes | str) -> None:
        count, until = self._seen.get(caller, (0, 0.0))
        if count >= self._most and self._clock() < until:
            raise TooManyAttempts("too many attempts: wait a minute and try again")

    def count(self, caller: bytes | str) -> None:
        now = self._clock()
        count, until = self._seen.pop(caller, (0, 0.0))
        if now >= until:
            count, until = 0, now + _WINDOW_S
        if len(self._seen) >= _MOST_CALLERS:
            del self._seen[next(iter(self._seen))]
        self._seen[caller] = (count + 1, until)


class SignIns:
    """Sign-ins under way and the sessions that came of them. Holds no secret in clear."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._waiting: dict[bytes, _Waiting] = {}
        self._sessions: dict[bytes, tuple[frozenset[Scope], float]] = {}
        self._begun = _Limit(_MOST_BEGUN, clock)
        self._failed = _Limit(_MOST_FAILED, clock)

    def scopes_for(self, token: str) -> frozenset[Scope] | None:
        """By hash, so how long it takes tells nothing about a token."""
        found = self._sessions.get(_digest(token))
        return found[0] if found is not None and self._clock() < found[1] else None

    def end(self, token: str) -> None:
        """Also what this session has begun for a phone and nobody has finished."""
        session = _digest(token)
        if self._sessions.pop(session, None) is not None:
            self._drop_phone(session)

    def _drop_phone(self, minter: bytes) -> None:
        self._waiting = {k: v for k, v in self._waiting.items() if v.minter != minter}

    def _tidy(self) -> None:
        now = self._clock()
        self._waiting = {k: v for k, v in self._waiting.items() if now < v.expires}
        self._sessions = {k: v for k, v in self._sessions.items() if now < v[1]}

    def _find(self, key: str) -> _Waiting:
        self._tidy()
        found = self._waiting.get(_digest(key))
        if found is None or found.redeemed:
            raise SignInRefused(
                "this sign-in has expired or was used already: start again on the computer that "
                "runs this ballastd"
            )
        return found

    def _begin(self, scopes: frozenset[Scope], minter: bytes | None, most: int) -> str:
        alike = [
            found
            for found in self._waiting.values()
            if found.scopes == scopes and (found.minter is None) == (minter is None)
        ]
        if len(alike) >= most:
            raise SignInRefused("too many sign-ins are under way: try again in two minutes")
        key = secrets.token_urlsafe(18)
        self._waiting[_digest(key)] = _Waiting(key, scopes, self._clock() + WAIT_S, minter)
        return key

    def begin(self, scopes: frozenset[Scope]) -> str:
        self._tidy()
        return self._begin(scopes, None, _MOST_WAITING)

    def begin_phone(self, scopes: frozenset[Scope], token: str) -> str:
        """For whoever has ``token``. A new code takes the place of the one before."""
        minter = _digest(token)
        self._begun.check(minter)
        self._begun.count(minter)
        self._tidy()
        self._drop_phone(minter)
        return self._begin(scopes, minter, _MOST_PHONES)

    def _phone(self, key: str, token: str) -> _Waiting:
        self._tidy()
        found = self._waiting.get(_digest(key))
        if (
            found is None
            or found.minter is None
            or not secrets.compare_digest(found.minter, _digest(token))
        ):
            raise SignInRefused("this code has expired or was refused: make a new one")
        return found

    def phone_state(self, key: str, token: str) -> tuple[PhoneState, float]:
        """How far it is and how long it lasts. Never the number, which the tray compares."""
        found = self._phone(key, token)
        state: PhoneState = "waiting"
        if found.redeemed:
            state = "paired"
        elif found.approved:
            state = "approved"
        elif found.number is not None:
            state = "claimed"
        return state, found.expires - self._clock()

    def cancel_phone(self, key: str, token: str) -> None:
        self._phone(key, token)
        del self._waiting[_digest(key)]

    def phones(self, scopes: frozenset[Scope]) -> tuple[list[WaitingPhone], bool]:
        """Phones whose number a caller with ``scopes`` may confirm, and whether more may come."""
        self._tidy()
        mine = [
            found
            for found in self._waiting.values()
            if found.minter is not None
            and not found.approved
            and not found.redeemed
            and found.scopes <= scopes
        ]
        asking = [WaitingPhone(f.key, f.number, f.scopes) for f in mine if f.number is not None]
        return asking, bool(mine)

    def claim(self, key: str) -> tuple[str, str]:
        found = self._find(key)
        if found.number is not None:
            again = "open the dashboard from there" if found.minter is None else "make a new code"
            raise SignInRefused(
                "another page has used this sign-in already. If that was not you, choose Cancel in "
                f"the tray and {again}"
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
        if found.number is None or not secrets.compare_digest(found.number, number):
            raise SignInRefused("this is not the sign-in that was shown")
        found.approved = True

    def refuse(self, key: str, scopes: frozenset[Scope]) -> None:
        if _digest(key) in self._waiting:
            self._own(key, scopes)
            del self._waiting[_digest(key)]

    def redeem(self, key: str, secret: str) -> tuple[str, frozenset[Scope]] | None:
        """The session, once; ``None`` as long as the user has not answered."""
        found = self._find(key)
        if not secrets.compare_digest(found.claim, _digest(secret)):
            raise SignInRefused("this page did not begin the sign-in")
        if not found.approved:
            return None
        if found.minter is None:
            del self._waiting[_digest(key)]
        else:
            found.redeemed = True
        alike = [key for key, (scopes, _) in self._sessions.items() if scopes == found.scopes]
        if len(alike) >= _MOST_SESSIONS:
            del self._sessions[alike[0]]
        token = secrets.token_urlsafe(32)
        self._sessions[_digest(token)] = (found.scopes, self._clock() + SESSION_S)
        return token, found.scopes

    @contextmanager
    def attempt(self, address: str) -> Iterator[None]:
        """One request that anybody may send. After too many failures an address has to wait."""
        self._failed.check(address)
        try:
            yield
        except SignInRefused:
            self._failed.count(address)
            raise


def _address(request: Request) -> str:
    """Of the peer, never a header. One network of IPv6 counts as one address."""
    host = "" if request.client is None else request.client.host
    try:
        ip = ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((int(ip) >> 64 << 64, 64)))
    return str(ip)


async def parse_body(request: Request, model: type[_B]) -> _B:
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


def configured_caller(request: Request, auth: AuthConfig) -> frozenset[Scope]:
    """Only a configured token counts: a session may not extend itself."""
    token = bearer_token(request.headers.get("authorization"))
    scopes = None if "link_scopes" in request.scope else auth.configured_scopes(token)
    if scopes is None:
        raise SignInRefused("only a client with a token of this daemon can sign a browser in")
    return scopes


def register_sign_in(app: FastAPI, auth: AuthConfig, signins: SignIns) -> None:

    def caller(request: Request) -> frozenset[Scope]:
        return configured_caller(request, auth)

    @app.post("/sign-in")
    async def begin(request: Request) -> JSONResponse:
        return JSONResponse({"id": signins.begin(caller(request)), "expires_in_s": WAIT_S}, 201)

    @app.post("/sign-in/claim")
    async def claim(request: Request) -> JSONResponse:
        with signins.attempt(_address(request)):
            number, secret = signins.claim((await parse_body(request, _Claim)).id)
        return JSONResponse({"number": number, "secret": secret}, headers=NO_STORE)

    @app.post("/sign-in/redeem")
    async def redeem(request: Request) -> JSONResponse:
        with signins.attempt(_address(request)):
            body = await parse_body(request, _Redeem)
            found = signins.redeem(body.id, body.secret)
        if found is None:
            return JSONResponse({"state": "waiting"}, 202, headers=NO_STORE)
        return JSONResponse({"state": "approved", "token": found[0]}, headers=NO_STORE)

    @app.post("/sign-in/end")
    async def end(request: Request) -> JSONResponse:
        if token := bearer_token(request.headers.get("authorization")):
            signins.end(token)
        return JSONResponse({"state": "ended"})

    @app.get("/sign-in/{key}")
    async def look(key: str, request: Request) -> JSONResponse:
        number = signins.number(key, caller(request))
        return JSONResponse({"number": number}, headers=NO_STORE)

    @app.post("/sign-in/{key}/approve")
    async def approve(key: str, request: Request) -> JSONResponse:
        scopes = caller(request)
        signins.approve(key, (await parse_body(request, _Approve)).number, scopes)
        return JSONResponse({"state": "approved"})

    @app.delete("/sign-in/{key}")
    async def refuse(key: str, request: Request) -> JSONResponse:
        signins.refuse(key, caller(request))
        return JSONResponse({"state": "refused"})
