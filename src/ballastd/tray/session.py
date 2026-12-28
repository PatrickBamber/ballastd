"""The tray's requests to the daemon, with the endpoint and tokens every client uses."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ballastd.client import ApiError, BallastClient, DaemonUnreachable, quote_segment
from ballastd.clientconf import Connection, resolve_connection
from ballastd.tray.model import Offline, Profile, Readiness, Snapshot, Status
from ballastd.tray.view import Destructive, Drain, Evict, Stop

__all__ = [
    "ActionFailed",
    "Phone",
    "Phones",
    "Session",
    "SignIn",
    "connect",
    "dashboard_url",
    "session_for",
]

READ_TIMEOUT_S = 10.0
_DENIED = frozenset({401, 403})
_GONE = 404
_NO_PHONES = frozenset({401, 403, 404, 405})
_UNCLEAR = 500
_NOT_UNDERSTOOD = 422
_TOO_OLD = "Nothing was drained: ballastd is older than this tray. Update it first"
_CHANGED = "Nothing was drained: leases or reservations have changed"
_PROFILES = TypeAdapter(list[Profile])


class _Ended(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    state: str


class _Drained(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    ok: bool
    errors: list[Any]


class _Begun(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    id: str = Field(pattern="^[A-Za-z0-9_-]{16,64}$")


class _Claimed(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    number: str | None = Field(pattern="^[0-9]{6}$")


@dataclass(frozen=True, slots=True)
class SignIn:
    """A browser page that waits to be signed in. Its ID is no secret and proves nothing."""

    client: BallastClient = field(repr=False)
    key: str

    def number(self) -> str | None:
        """What the page shows, once there is one."""
        found = self.client.call("GET", f"/sign-in/{self.key}", timeout=READ_TIMEOUT_S)
        return _Claimed.model_validate(found).number

    def approve(self, number: str) -> None:
        self.client.call("POST", f"/sign-in/{self.key}/approve", {"number": number})

    def refuse(self) -> None:
        self.client.call("DELETE", f"/sign-in/{self.key}")


class _Waiting(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    id: str = Field(pattern="^[A-Za-z0-9_-]{16,64}$")
    number: str = Field(pattern="^[0-9]{6}$")
    access: Literal["read", "control"]


class _Pairing(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    waiting: list[_Waiting]
    pending: bool


@dataclass(frozen=True, slots=True)
class Phone:
    """A phone that shows ``number`` and waits for the user to agree."""

    sign_in: SignIn
    number: str
    access: Literal["read", "control"]


@dataclass(frozen=True, slots=True)
class Phones:
    waiting: tuple[Phone, ...] = ()
    pending: bool = False
    """A code is out, so one may turn up any moment."""


class ActionFailed(Exception):
    """An action did not succeed. The text is shown to the user."""


def dashboard_url(connection: Connection) -> str | None:
    """``/ui`` of the daemon, without credentials; ``None`` for a Unix socket."""
    if connection.uds is not None:
        return None
    parts = urlsplit(connection.url)
    netloc = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, netloc, f"{parts.path.rstrip('/')}/ui", "", ""))


@dataclass(frozen=True, slots=True)
class Session:
    """One endpoint and its tokens. An action uses the session whose figures the user saw.

    Two of them are equal if they reach the same daemon with the same tokens.
    """

    connections: tuple[Connection, Connection] = field(repr=False)
    reader: BallastClient = field(compare=False)
    actor: BallastClient = field(compare=False)
    dashboard: str | None
    read_timeout: float = field(default=READ_TIMEOUT_S, compare=False)

    def snapshot(self) -> Snapshot:
        try:
            return self._snapshot()
        except DaemonUnreachable:
            return Snapshot.offline(Offline("ballastd is not reachable"))
        except ApiError as exc:
            if exc.status in _DENIED:
                if self.connections[0].token is None:
                    return Snapshot.offline(Offline("ballastd needs a token"))
                return Snapshot.offline(Offline("ballastd did not accept the token"))
            return Snapshot.offline(Offline(f"ballastd failed to answer (HTTP {exc.status})"))
        except ValidationError:
            return Snapshot.offline(Offline("The answer did not come from a known ballastd"))

    def _snapshot(self) -> Snapshot:
        self.reader.without_token().call("GET", "/health", timeout=self.read_timeout)
        status = Status.model_validate(self._read("/status"))
        ready = self.reader.request("GET", "/ready", timeout=self.read_timeout)
        if ready.status not in (200, 503):
            raise ApiError(ready)
        profiles = _PROFILES.validate_python(self._read("/profiles"))
        return Snapshot.judge(status, Readiness.model_validate(ready.data), profiles)

    def _read(self, path: str) -> Any:
        return self.reader.call("GET", path, timeout=self.read_timeout)

    def begin_sign_in(self) -> SignIn | None:
        """``None`` if there is no token to sign in with, or the daemon knows no such thing."""
        client = self.actor if self.connections[1].token is not None else self.reader
        if not any(connection.token for connection in self.connections):
            return None
        try:
            begun = _Begun.model_validate(client.call("POST", "/sign-in", {}))
        except (ApiError, DaemonUnreachable, ValidationError):
            return None
        return SignIn(client, begun.id)

    def phones(self) -> Phones:
        """Nothing without a token, or from a daemon that pairs no phones.

        :class:`~ballastd.client.DaemonUnreachable` or
        :class:`~ballastd.client.ApiError` if it could not be asked just now.
        """
        if not any(connection.token for connection in self.connections):
            return Phones()
        client = self.actor if self.connections[1].token is not None else self.reader
        try:
            reply = client.call("GET", "/phone-pairing", timeout=self.read_timeout)
            found = _Pairing.model_validate(reply)
        except ValidationError:
            return Phones()
        except ApiError as exc:
            if exc.status in _NO_PHONES:
                return Phones()
            raise
        return Phones(
            tuple(Phone(SignIn(client, w.id), w.number, w.access) for w in found.waiting),
            found.pending,
        )

    def perform(self, action: Destructive) -> str:
        """Do what the user confirmed and say how it ended, or raise :class:`ActionFailed`."""
        try:
            match action:
                case Stop():
                    path = f"/leases/{quote_segment(action.lease_id)}"
                    reply = self.actor.call("DELETE", path, {"owner": action.owner})
                    return _ended(action.workload_id, reply)
                case Evict():
                    path = f"/workloads/{quote_segment(action.workload_id)}/stop"
                    return _ended(action.workload_id, self.actor.call("POST", path, {"wait": True}))
                case Drain():
                    return self._drain(action)
        except DaemonUnreachable:
            raise ActionFailed("ballastd did not answer. Check what is still running.") from None
        except ApiError as exc:
            if exc.status in _DENIED:
                raise ActionFailed("Not allowed: this needs a token that may change") from None
            if exc.status == _GONE:
                raise ActionFailed("Nothing was changed: it is no longer there") from None
            if exc.status >= _UNCLEAR:
                text = f"It failed (HTTP {exc.status}). Check what is still running."
                raise ActionFailed(text) from None
            raise ActionFailed(f"ballastd refused (HTTP {exc.status})") from None
        except ValidationError:
            raise ActionFailed("The answer did not come from a known ballastd") from None

    def _drain(self, action: Drain) -> str:
        """The daemon ends only what was shown. One that cannot check that is not asked to drain."""
        if Status.model_validate(self._read("/status")).holders != action.holders:
            raise ActionFailed(_CHANGED)
        order = {"close": False, "approved": sorted(action.holders)}
        try:
            found = self.actor.call("POST", "/drain", order)
        except ApiError as exc:
            if exc.code == "drain_not_approved":
                raise ActionFailed(_CHANGED) from None
            if exc.status == _NOT_UNDERSTOOD:
                raise ActionFailed(_TOO_OLD) from None
            raise
        reply = _Drained.model_validate(found)
        if not reply.ok:
            raise ActionFailed(
                f"The drain did not finish: {len(reply.errors)} could not be released"
            )
        return "Drained"


def _ended(workload_id: str, reply: object) -> str:
    return f"{workload_id} is {_Ended.model_validate(reply).state}"


def connect(
    *,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    warn: Callable[[str], None],
    read_timeout: float = READ_TIMEOUT_S,
) -> Session:
    """Resolve endpoint and tokens as the CLI does; ``ValueError`` if they cannot be used."""
    read = resolve_connection("read", url=url, uds=uds, token=token, warn=warn)
    mutate = resolve_connection("mutate", url=url, uds=uds, token=token, warn=warn)
    if (read.url, read.uds) != (mutate.url, mutate.uds):
        raise ValueError("the configuration changed while it was read")
    return session_for(read, mutate, timeout=timeout, read_timeout=read_timeout)


def session_for(
    read: Connection,
    mutate: Connection,
    *,
    timeout: float,
    read_timeout: float = READ_TIMEOUT_S,
) -> Session:
    return Session(
        connections=(read, mutate),
        reader=BallastClient(read.url, uds=read.uds, token=read.token, timeout=timeout),
        actor=BallastClient(mutate.url, uds=mutate.uds, token=mutate.token, timeout=timeout),
        dashboard=dashboard_url(read),
        read_timeout=read_timeout,
    )
