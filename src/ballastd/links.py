"""One length-delimited message per TLS connection. Only enrollment accepts no client cert.

A connection carries one HTTP operation of the other daemon (:func:`ballastd.link_scope.operation`)
or one message of the link itself (:func:`ballastd.link_scope.message`): an offer of the way back,
an introduction, or the notice that a link ended. Messages never reach the HTTP API.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hmac
import ipaddress
import logging
import math
import os
import platform
import re
import secrets
import socket
import ssl
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import Annotated, Any, Concatenate, Literal, ParamSpec

import click
from pydantic import AfterValidator, Field

from ballastd import hostos
from ballastd.audit import AUDIT_LOGGER, audit
from ballastd.clientconf import CONFIG_FILENAME, user_config_dir
from ballastd.config import links_directory, load_config
from ballastd.errors import BallastError
from ballastd.interfaces import own_addresses
from ballastd.link_scope import message, operation
from ballastd.link_store import (
    MAX_PER_INTRODUCER,
    MAX_PROPOSALS,
    MAX_ROUTES,
    Access,
    Address,
    Fingerprint,
    Grant,
    LinkError,
    Listener,
    Offer,
    Peer,
    Preference,
    Proposal,
    State,
    Store,
    Strict,
    certificate_identity,
    classify,
    digest,
    owner_of,
    proven,
    usable,
    wildcard,
)

__all__ = [
    "CONTROL_TIMEOUT_S",
    "DEFAULT_LINK_PORT",
    "READ_TIMEOUT_S",
    "Invitation",
    "LinkBusy",
    "LinkDown",
    "LinkError",
    "Links",
    "ListenerState",
    "Trouble",
    "Unbound",
    "link",
    "own_addresses",
]

_log = logging.getLogger(__name__)

P = ParamSpec("P")
Handler = Callable[[str, str, bytes, str], Awaitable[tuple[int, bytes]]]
READ_TIMEOUT_S = 8.0
CONTROL_TIMEOUT_S = 1800.0
"""A start ends only when the model is ready, which its own daemon bounds."""
_CONNECT_S = 5.0
_REJECTED = "invitation rejected: used or expired, so issue a new one"
_INVITATION = "ballast-link-"
_PENDING_S = 300.0
_RETRY_S = 15.0
_PER_PEER = 8
_ARRIVING = 64
_ARRIVING_PER_HOST = 16
_PER_DASHBOARD = 24
_MAX_ENROLL = 8 * 1024
_MAX_REQUEST = 256 * 1024
_MAX_REPLY = 8 * 1024 * 1024
_MESSAGE_S = 10.0
_NOTICE_S = 5.0
_ROUTE_S = 3.0
"""How long one of several routes may take to connect before the next one is tried."""
_PROBE_S = 60.0
_HEARD_LATELY_S = 300.0
"""A machine that cannot be reached, but asked for something this recently, is on."""
_PROPOSAL_S = 24 * 3600.0
_OFFER_AGAIN_S: dict[Offer, float] = {"pending": 60.0, "needs_update": 3600.0}
"""After a successful call, at most this often."""
_TICK_S = 5.0
_WAITING_S = 10.0
"""How often a new pairing is asked whether it is approved, to offer the way back."""
_BACKOFF_S = 2.0
_LONGEST_BACKOFF_S = 60.0
DEFAULT_LINK_PORT = 7435


def _host(address: str) -> str:
    """Whom a connection counts for: an IPv6 host has a whole /64 to choose from."""
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return address
    if ip.version == 4:
        return address
    return str(ip.ipv4_mapped or ipaddress.ip_network((ip, 64), strict=False))


class LinkBusy(LinkError):
    """Nothing was sent, as too many changes on that machine are still under way."""


Trouble = Literal[
    "not_running", "unreachable", "one_way", "slow", "refused", "changed", "waiting", "failed"
]


class LinkDown(LinkError):
    """The other machine could not be asked. ``reason`` says why, as far as that shows here."""

    def __init__(self, reason: Trouble, message: str = "linked environment unavailable") -> None:
        super().__init__(message)
        self.reason: Trouble = reason


Unbound = Literal["address_unavailable", "port_in_use", "not_permitted", "failed"]
_BIND_ERRORS: tuple[tuple[Unbound, str, tuple[int, ...]], ...] = (
    ("address_unavailable", "EADDRNOTAVAIL", (errno.EADDRNOTAVAIL, 10049)),
    ("port_in_use", "EADDRINUSE", (errno.EADDRINUSE, 10048)),
    ("not_permitted", "EACCES", (errno.EACCES, 10013)),
    ("not_permitted", "EPERM", (errno.EPERM,)),
)
"""With the numbers that Windows Sockets uses for the same."""
_PLAIN: dict[Unbound, str] = {
    "address_unavailable": "this machine does not have the address now "
    "(for example a VPN that is not up yet)",
    "port_in_use": "another program holds the port",
    "not_permitted": "this machine may not use the port, or the system has reserved it",
    "failed": "the listener could not start",
}


@dataclass(frozen=True)
class ListenerState:
    """Whether other machines can connect here. No address is in it."""

    state: Literal["off", "open", "retrying", "closed"]
    reason: Unbound | None = None
    errno: int | None = None
    errno_name: str | None = None
    tries: int = 0
    """Attempts that failed since it last listened."""
    since: float = 0.0
    """How many seconds ago this state began."""


class _NotBound(Exception):
    """The system did not let the listener bind or listen."""

    def __init__(self, cause: OSError, where: str) -> None:
        super().__init__(where)
        self.cause = cause
        self.where = where


def _explain(exc: Exception) -> tuple[Unbound, int | None, str | None, str]:
    """Why the listener did not start: reason, error number, its name, and a text for the log."""
    if not isinstance(exc, _NotBound):
        said = str(exc) if isinstance(exc, OSError) else type(exc).__name__
        return "failed", None, None, said
    cause, number = exc.cause, exc.cause.errno
    reason: Unbound = "failed"
    name = None if number is None else errno.errorcode.get(number)
    for code in (getattr(cause, "winerror", None), cause.errno):
        found = next((row for row in _BIND_ERRORS if code in row[2]), None)
        if found:
            reason, name, number = found[0], found[1], code
            break
    detail = f"{name or 'no name'}, errno {number}: {cause.strerror or cause}"
    return reason, number, name, f"{_PLAIN[reason]}, at {exc.where} ({detail})"


def _try_bind(found: list[tuple[Any, ...]]) -> OSError | None:
    """Bind as asyncio does, never listen, and close at once."""
    for family, kind, protocol, _, where in found:
        try:
            with socket.socket(family, kind, protocol) as sock:
                if os.name == "posix" and sys.platform != "cygwin":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6 and hasattr(socket, "IPPROTO_IPV6"):
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(where)
        except OSError as exc:
            return exc
    return None


async def _lost_error(host: str, port: int) -> OSError | None:
    """asyncio drops the error number if every address is not available: bind once more to
    learn it. If that works now, the address has only just appeared."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(
            host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
    except (OSError, UnicodeError):
        return None
    return await asyncio.to_thread(_try_bind, found) or OSError(
        errno.EADDRNOTAVAIL, os.strerror(errno.EADDRNOTAVAIL)
    )


class Invitation(Address):
    """All that a dashboard needs to ask for a link, as one text to copy. Private: it holds
    the code. The fingerprint in it is what the target is checked against."""

    fingerprint: Fingerprint
    code: str = Field(min_length=1, max_length=128)
    name: str = Field(default="", max_length=80)

    def text(self) -> str:
        data = self.model_dump_json().encode()
        return f"{_INVITATION}{base64.urlsafe_b64encode(data).decode().rstrip('=')}"

    @classmethod
    def parse(cls, text: str) -> Invitation:
        found = re.fullmatch(rf"{_INVITATION}([A-Za-z0-9_-]{{1,1400}})", "".join(text.split()))
        try:
            if found is None:
                raise ValueError
            return cls.model_validate_json(base64.urlsafe_b64decode(found[1] + "==="))
        except ValueError:
            raise LinkError("this is not an invitation, or a part of it is missing") from None


class _Enroll(Strict):
    invite: str = Field(min_length=1, max_length=128)
    certificate: str = Field(max_length=4096)
    proof: str = Field(default="", max_length=256)
    """Of an introduction: that the listener which was introduced holds the new key."""


class _Request(Strict):
    method: Literal["GET", "POST", "DELETE"]
    path: str = Field(max_length=2048)
    body: str


class _Reply(Strict):
    status: int = Field(ge=100, le=599)
    body: str = ""
    access: Access = "read"


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("expected printable text")
    return value


def _reachable(address: Address) -> Address:
    if not usable(address):
        raise ValueError("expected an address that another machine can be reached at")
    return address


_Name = Annotated[str, Field(max_length=80), AfterValidator(_printable)]
_Addresses = Annotated[
    list[Annotated[Address, AfterValidator(_reachable)]],
    Field(min_length=1, max_length=MAX_ROUTES),
]
_Certificate = Annotated[str, Field(max_length=4096)]


class _Offer(Strict):
    """The way back: see me too. ``proof`` ties the listener to the key that says so."""

    certificate: _Certificate
    addresses: _Addresses
    access: Access
    name: _Name
    proof: str = Field(max_length=256)
    renew: bool = False
    asked: bool = False


class _Offered(Strict):
    state: Literal["accepted", "proposed", "refused", "conflict"]
    certificate: _Certificate = ""
    addresses: list[Annotated[Address, AfterValidator(_reachable)]] = Field(
        default_factory=list, max_length=MAX_ROUTES
    )


class _Introduce(Strict):
    """Another machine to link with, and the code that one of the two redeems at the other."""

    certificate: _Certificate
    addresses: _Addresses
    name: _Name
    code: str = Field(min_length=32, max_length=128)


class _Result(Strict):
    state: Literal["proposed", "linked", "conflict", "full", "not_two_way", "unlinked"]
    key: Fingerprint | None = None
    """After an unlink: the key that this machine used for the one that asked."""
    proof: str = Field(default="", max_length=256)
    """By that key."""


class _Unlink(Strict):
    """``proof`` ties the listener to the key that says so, for links that were made by hand in
    both directions: nothing else tells that the two belong together."""

    certificate: _Certificate = ""
    proof: str = Field(default="", max_length=256)


async def _read(reader: asyncio.StreamReader, limit: int) -> bytes:
    size = int.from_bytes(await reader.readexactly(4), "big")
    if not 0 < size <= limit:
        raise LinkError("invalid frame size")
    return await reader.readexactly(size)


async def _write(writer: asyncio.StreamWriter, content: Strict, limit: int) -> None:
    data = content.model_dump_json(exclude_defaults=True).encode()
    if len(data) > limit:
        raise LinkError("oversized frame")
    writer.write(len(data).to_bytes(4, "big") + data)
    await writer.drain()


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with suppress(OSError, TimeoutError):
        async with asyncio.timeout(1):
            await writer.wait_closed()


async def _open(
    address: Address, context: ssl.SSLContext
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """One that takes the connection and drops it before TLS, as a proxy does whose service is
    down, counts as not running."""
    try:
        return await asyncio.open_connection(
            address.host, address.port, ssl=context, ssl_handshake_timeout=_CONNECT_S
        )
    except ssl.SSLCertVerificationError as exc:
        raise LinkDown("changed", "target fingerprint does not match") from exc
    except (EOFError, ConnectionError, ssl.SSLError) as exc:
        raise LinkDown("not_running") from exc
    except (OSError, UnicodeError) as exc:
        raise LinkDown("unreachable") from exc


async def _answer(reader: asyncio.StreamReader) -> _Reply:
    """A target ends the connection without a word if it does not know the certificate."""
    try:
        return _Reply.model_validate_json(await _read(reader, _MAX_REPLY))
    except (EOFError, ConnectionError, ssl.SSLError) as exc:
        raise LinkDown("refused") from exc


async def _reach(
    address: Address, fingerprint: str, context: ssl.SSLContext, seconds: float
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to the machine with this fingerprint. Nothing has been sent over it."""
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    try:
        async with asyncio.timeout(seconds):
            reader, writer = await _open(address, context)
    except TimeoutError as exc:
        raise LinkDown("unreachable") from exc
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    if not der or not hmac.compare_digest(digest(der), fingerprint):
        await _close(writer)
        raise LinkDown("changed", "target fingerprint does not match")
    return reader, writer


async def _talk(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, content: Strict
) -> tuple[_Reply, str]:
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        await _write(writer, content, _MAX_REQUEST)
        return await _answer(reader), ssl.DER_cert_to_PEM_cert(der)
    finally:
        await _close(writer)


def _anonymous() -> ssl.SSLContext:
    """For who has no approved key yet: the fingerprint is checked, nothing is shown."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _at(address: Address) -> str:
    host = address.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{address.port}"


def _no_way(reasons: list[Trouble]) -> LinkDown:
    """Another machine at one address says nothing about the one that is looked for."""
    return LinkDown(next((found for found in reasons if found != "changed"), "changed"))


def _routes(peer: Peer, addresses: list[Address]) -> list[Address]:
    """The further routes of a peer that now names ``addresses``. The one that was paired
    with stays first."""
    primary = Address(host=peer.host, port=peer.port)
    others = [found for n, found in enumerate(addresses) if found not in addresses[:n]]
    return [found for found in others if found != primary][: MAX_ROUTES - 1] or peer.routes


def _room(state: State) -> bool:
    """Make room for one more suggestion, at the cost of those that were turned down."""
    if len(state.proposals) >= MAX_PROPOSALS:
        state.proposals = {k: p for k, p in state.proposals.items() if p.state != "refused"}
    return len(state.proposals) < MAX_PROPOSALS


def _remove(state: State, machine: str) -> None:
    """Forget a machine: what this one may see of it, what it may see here, and the rest."""
    gone = {key for key, grant in state.grants.items() if grant.machine == machine}
    state.peers.pop(machine, None)
    state.grants = {key: g for key, g in state.grants.items() if key not in gone}
    state.proposals = {
        key: p for key, p in state.proposals.items() if p.machine != machine and p.grant not in gone
    }
    state.preferences.pop(machine, None)


async def _stop_accepting(server: asyncio.Server) -> None:
    """Stop reading the listening sockets and let what was accepted get its transport.

    asyncio cannot make the transport of an accepted connection once the server is closed
    (``Server._attach`` asserts): it drops the socket without closing it, and its client
    waits until the garbage collector finds it. The proactor loop of Windows has no readers
    to remove; nothing changes there.
    """
    loop = asyncio.get_running_loop()
    with suppress(NotImplementedError):
        for sock in server.sockets:
            loop.remove_reader(sock.fileno())
        await asyncio.sleep(0)


class Links:
    def __init__(self, directory: Path, name: str = "") -> None:
        self.store = Store(directory)
        self.name = name
        """What this machine calls itself to others."""
        self.handler: Handler | None = None
        self.trouble: dict[str, Trouble | None] = {}
        """How the last call to each machine ended; nothing before the first."""
        self.waiting: dict[str, float] = {}
        """Machines that have to approve this one, and until when they can."""
        self.heard: dict[str, float] = {}
        """When each dashboard last asked for something."""
        self.server: asyncio.Server | None = None
        self.retry: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        """Held by whoever opens or closes the listener, or owns its retry."""
        self._closed = False
        self._state = ListenerState("off")
        self._since = time.monotonic()
        self._tries = 0
        self._said: str | None = None
        self.arriving: dict[asyncio.Task[None], str] = {}
        """Connections that have not proven who they are, by host."""
        self.known: dict[asyncio.Task[None], str] = {}
        """Connections of approved dashboards, by fingerprint."""
        self.calls: set[asyncio.Task[_Reply]] = set()
        self.stopping = False
        self.slots: defaultdict[tuple[str, str], asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(_PER_PEER)
        )
        """Per machine, and changes apart from figures: one that hangs holds up nothing else."""
        self.answered: dict[str, float] = {}
        """When each machine last answered."""
        self.silent: dict[str, float] = {}
        """Since when each machine cannot be reached."""
        self.good: dict[str, str] = {}
        """The route of each machine that answered last."""
        self.seen: dict[tuple[str, str], tuple[Trouble | None, float | None]] = {}
        """How each route did when it was last tried, and how long it took to connect."""
        self.probed: dict[tuple[str, str], float] = {}
        self.probing = asyncio.Semaphore(6)
        self.offered: dict[str, float] = {}
        """When the way back was last offered to each machine."""
        self.offering: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.backoff: dict[str, tuple[float, float]] = {}
        """When an introduction is redeemed next, and the pause before that."""
        self.background: set[asyncio.Task[Any]] = set()
        self.chores: asyncio.Task[None] | None = None
        self.wake: asyncio.Event | None = None
        self.trusted: set[str] = set()
        """Grants whose certificates the listener has loaded."""

    @property
    def fingerprint(self) -> str:
        listener = self.store.read().listener
        return listener.identity if listener else "local"

    @property
    def listening(self) -> ListenerState:
        return replace(self._state, since=time.monotonic() - self._since)

    def _publish(self, state: ListenerState) -> None:
        if state.state != self._state.state:
            self._since = time.monotonic()
        self._state = state

    def peers(self) -> list[dict[str, str]]:
        return [
            {"id": key, "name": peer.name, "access": peer.access}
            for key, peer in self.store.read().peers.items()
        ]

    async def connect(
        self,
        address: Address,
        fingerprint: str,
        name: str,
        code: str,
        *,
        replace: bool = False,
        share_back: Access | None = None,
    ) -> str:
        """Ask the target for a link. ``replace``: give up the present one once it is there.
        ``share_back``: once approved, offer the target to see this machine too."""
        if not replace and fingerprint in self.store.read().peers:
            raise LinkError("disconnect the existing target first")
        identity, pem = self.store.generate(self.name)
        old: Peer | None = None
        try:
            async with asyncio.timeout(_MESSAGE_S):
                streams = await _reach(address, fingerprint, _anonymous(), _CONNECT_S)
                reply, certificate = await _talk(*streams, _Enroll(invite=code, certificate=pem))
            if reply.status != 202:
                raise LinkError(_REJECTED)
            with self.store.edit() as state:
                old = state.peers.get(fingerprint)
                if old is not None and not replace:
                    raise LinkError("target already linked")
                peer = Peer(
                    host=address.host,
                    port=address.port,
                    identity=identity,
                    name=name,
                    certificate=certificate,
                    offer="pending" if share_back else "none",
                    offer_access=share_back,
                    asked=share_back is not None,
                    named_here=True,
                )
                if old is not None:
                    peer.routes = _routes(peer, old.routes)
                state.peers[fingerprint] = peer
        except BaseException:
            self.store.forget_key(identity)
            raise
        if old is not None:
            self.store.forget_key(old.identity)
        self._forget(fingerprint)
        self.waiting[fingerprint] = time.time() + _PENDING_S
        self.trouble[fingerprint] = "waiting"
        audit("link.pair", peer=fingerprint, result="requested")
        return identity

    def listen(self, address: Address) -> str:
        """Set where dashboards connect. :meth:`reopen` or a restart applies it."""
        with self.store.edit() as state:
            identity = (
                state.listener.identity if state.listener else self.store.generate(self.name)[0]
            )
            state.listener = Listener(host=address.host, port=address.port, identity=identity)
        return identity

    async def ensure_listener(self, address: Address | None) -> None:
        """Listen, so that another machine can come to this one. A listener that listens
        already stays where it is: what others reach may be a proxy in front of it. One that
        cannot be used leaves everything as it was."""
        missing = (
            "this machine does not listen yet: name the address that the other one reaches it at"
        )
        if self.handler is None:
            if self.store.read().listener:
                return
            if address is None:
                raise LinkError(missing)
            await asyncio.to_thread(self.listen, address)
            with self.store.edit() as state:
                state.advertise(address)
            return
        async with self._lock:
            if self._ending():
                raise LinkError("shutting down")
            before = self.store.read().listener
            if self.server is None and before:
                await self._reopen(self.handler)
            if self.server is not None:
                return
            if address is None:
                raise LinkError(missing)
            await self._try_address(self.handler, address, before)
        with self.store.edit() as state:
            state.advertise(address)

    async def _try_address(
        self, handler: Handler, address: Address, before: Listener | None
    ) -> None:
        """Listen at a new address, or put everything back. The lock is held."""
        try:
            await self._unlisten()
            saving = asyncio.create_task(asyncio.to_thread(self.listen, address))
            try:
                await asyncio.shield(saving)
            except asyncio.CancelledError:
                await asyncio.wait({saving})
                raise
            try:
                await self._bind(handler)
            except (OSError, ValueError, _NotBound):
                raise LinkError(
                    f"cannot listen on {address.host} port {address.port}: is that an address "
                    "of this machine, and is the port free?"
                ) from None
            self._opened()
        finally:
            if self.server is None:
                try:
                    with self.store.edit() as state:
                        made = state.listener
                        state.listener = before
                    if before is None:
                        if made is not None:
                            self.store.forget_key(made.identity)
                        self._tries, self._said = 0, None
                        self._publish(ListenerState("off"))
                finally:
                    if before is not None and not self._ending():
                        self._retry_later(handler)

    def addresses(self) -> list[Address]:
        """Where another machine may find this one: what the user named, then the listener."""
        state = self.store.read()
        listener, found = state.listener, list(state.advertised)
        if listener and wildcard(listener.host):
            found += [Address(host=host, port=listener.port) for host in own_addresses()]
        elif listener and (classify(listener.host) != "loopback" or not found):
            found.append(Address(host=listener.host, port=listener.port))
        found = [a for n, a in enumerate(found) if usable(a) and a not in found[:n]]
        return found[:MAX_ROUTES]

    def invite(self, address: Address) -> Invitation:
        """``address`` is where the other machine reaches this one."""
        fingerprint, code = self.store.invite()
        with self.store.edit() as state:
            state.advertise(address)
        return Invitation(
            host=address.host,
            port=address.port,
            fingerprint=fingerprint,
            code=code,
            name=self.name,
        )

    def approve(self, fingerprint: str, access: Access) -> None:
        with self.store.edit() as state:
            grant = state.grants.get(fingerprint)
            if not grant or (not grant.access and time.time() >= grant.expires):
                raise LinkError("no matching dashboard or approval window expired")
            grant.access = access
        audit("link.pair", peer=fingerprint, result=access)

    def refuse(self, fingerprint: str) -> None:
        """Turn a request down. One that was approved in the meantime stays approved."""
        with self.store.edit() as state:
            grant = state.grants.get(fingerprint)
            if grant is None or grant.access:
                raise LinkError("this dashboard is not waiting for an answer any more")
            del state.grants[fingerprint]
        audit("link.pair", peer=fingerprint, result="refused")

    def revoke(self, fingerprint: str) -> None:
        with self.store.edit() as state:
            grant = state.grants.pop(fingerprint, None)
            if not grant:
                raise LinkError("unknown dashboard")
            state.proposals = {k: p for k, p in state.proposals.items() if p.grant != fingerprint}
            peer = state.peers.get(grant.machine or "")
            if peer and not state.two_way(grant.machine or ""):
                peer.offer, peer.offer_access, peer.renew = "none", None, True
            if grant.machine is None:
                for other in state.peers.values():
                    if other.offer in ("pending", "needs_update"):
                        other.offer, other.offer_access = "none", None
        self.heard.pop(fingerprint, None)
        audit("link.pair", peer=fingerprint, result="revoked")

    def disconnect(self, fingerprint: str) -> None:
        with self.store.edit() as state:
            peer = state.peers.pop(fingerprint, None)
            if not peer:
                raise LinkError("unknown target")
            state.preferences.pop(fingerprint, None)
        self.store.forget_key(peer.identity)
        self._forget(fingerprint)
        audit("link.pair", peer=fingerprint, result="disconnected")

    def set_preference(self, machine: str, preference: Preference) -> None:
        """What this dashboard prefers. It stays on this machine."""
        with self.store.edit() as state:
            if machine != "local" and machine not in state.peers:
                raise LinkError("unknown machine")
            if preference == "normal":
                state.preferences.pop(machine, None)
            else:
                state.preferences[machine] = preference

    def _forget(self, machine: str) -> None:
        """What was learned about the way to a machine."""
        for found in (
            self.trouble,
            self.waiting,
            self.answered,
            self.silent,
            self.good,
            self.offered,
        ):
            found.pop(machine, None)
        for route in [route for route in (*self.seen, *self.probed) if route[0] == machine]:
            self.seen.pop(route, None)
            self.probed.pop(route, None)

    async def request(self, peer_id: str, method: str, path: str, body: bytes) -> tuple[int, bytes]:
        scope = operation(method, path)
        if scope is None or self.stopping:
            raise LinkError("unknown operation" if scope is None else "shutting down")
        try:
            peer = self.store.read().peers.get(peer_id)
            if not peer:
                raise LinkError("unknown peer")
            request = _Request.model_validate(
                {"method": method, "path": path, "body": body.decode()}
            )
            slot = self.slots[peer_id, scope]
            if scope == "control":
                if slot.locked():
                    raise LinkBusy("too many changes under way")
                await slot.acquire()
            call = asyncio.create_task(self._send(peer_id, peer, scope, request))
            if scope == "control":
                call.add_done_callback(lambda _: slot.release())
            self.calls.add(call)
            call.add_done_callback(self.calls.discard)
            try:
                await asyncio.wait({call})
            finally:
                call.cancel()
            if call.cancelled():
                raise LinkError("shutting down")
            reply = call.result()
            self._answered(peer_id, peer, reply)
            self._offer_again(peer_id, peer)
            return reply.status, reply.body.encode()
        except LinkBusy:
            raise
        except (OSError, ValueError, EOFError, OverflowError) as exc:
            raise self._down(peer_id, exc) from exc

    def _answered(self, peer_id: str, peer: Peer, reply: _Reply) -> None:
        self.trouble[peer_id] = None
        self.silent.pop(peer_id, None)
        self.waiting.pop(peer_id, None)
        self.answered[peer_id] = time.monotonic()
        if reply.access != peer.access:
            with suppress(OSError, ValueError), self.store.edit() as state:
                if state.peers.get(peer_id) == peer:
                    state.peers[peer_id].access = reply.access

    def _down(self, peer_id: str, exc: Exception) -> LinkDown:
        reason: Trouble = "slow" if isinstance(exc, TimeoutError) else "failed"
        if isinstance(exc, LinkDown):
            reason = exc.reason
        if reason == "refused" and time.time() < self.waiting.get(peer_id, 0):
            reason = "waiting"
        state = self.store.read()
        if peer_id not in state.peers:
            return LinkDown(reason)
        if reason != "unreachable":
            self.silent.pop(peer_id, None)
        elif self._heard_since(state, peer_id, self.silent.setdefault(peer_id, time.time())):
            reason = "one_way"
        self.trouble[peer_id] = reason
        return LinkDown(reason)

    def _heard_since(self, state: State, machine: str, silent: float) -> bool:
        """Did it ask for something lately, and after it could not be reached any more? Before
        that proves nothing: it may have been switched off since."""
        since = max(silent, time.time() - _HEARD_LATELY_S)
        return any(
            grant.machine == machine and self.heard.get(key, 0) > since
            for key, grant in state.grants.items()
        )

    async def _send(
        self, peer_id: str, peer: Peer, scope: str, request: _Request, limit: float | None = None
    ) -> _Reply:
        """The time may be up before the last of several silent routes was tried. The routes
        that failed by then say what is wrong, and not that the machine is slow."""
        limit = limit or (READ_TIMEOUT_S if scope == "read" else CONTROL_TIMEOUT_S)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(cadata=peer.certificate)
        context.load_cert_chain(self.store.key(peer.identity))
        waiting = self.slots[peer_id, scope] if scope == "read" else nullcontext()
        failed: list[Trouble] = []
        try:
            async with asyncio.timeout(limit), waiting:
                streams = await self._connect(peer_id, peer.ways(), context, failed)
                failed.clear()
                reply, _ = await _talk(*streams, request)
        except TimeoutError as exc:
            if failed:
                raise _no_way(failed) from exc
            raise
        return reply

    def _order(self, peer_id: str, address: Address) -> int:
        """The route that answered last, then the untried, the silent and the changed ones."""
        key = _at(address)
        trouble, _ = self.seen.get((peer_id, key), (None, None))
        if trouble is None:
            return 0 if self.good.get(peer_id) == key else 1
        return 3 if trouble == "changed" else 2

    async def _connect(
        self,
        peer_id: str,
        addresses: list[Address],
        context: ssl.SSLContext,
        failed: list[Trouble],
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """The first route that answers; ``failed`` gets the reasons of those before it. Another
        one is tried only while nothing has been sent, so that nothing is ever delivered twice."""
        ordered = sorted(addresses, key=lambda address: self._order(peer_id, address))
        for address in ordered:
            key, began = _at(address), time.perf_counter()
            seconds = _CONNECT_S if len(ordered) == 1 else _ROUTE_S
            try:
                streams = await _reach(address, peer_id, context, seconds)
            except LinkDown as exc:
                _log.debug("a route failed: %s", exc.reason)
                self.seen[peer_id, key] = (exc.reason, None)
                failed.append(exc.reason)
                continue
            self.seen[peer_id, key] = (None, (time.perf_counter() - began) * 1000)
            self.good[peer_id] = key
            return streams
        raise _no_way(failed)

    def routes(self, machine: str, peer: Peer) -> list[dict[str, Any]]:
        found = []
        for address in peer.ways():
            key = _at(address)
            seen = self.seen.get((machine, key))
            if seen is None:
                state = "unknown"
            elif seen[0] is not None:
                state = "offline"
            else:
                state = "in_use" if self.good.get(machine) == key else "standby"
            latency = None if seen is None or seen[1] is None else round(seen[1], 1)
            kind = classify(address.host)
            found.append({"kind": kind, "state": state, "latency_ms": latency, "address": key})
        return found

    def probe(self) -> None:
        """Look in the background whether the routes that are not in use would work."""
        if self.stopping:
            return
        now = time.monotonic()
        for machine, peer in self.store.read().peers.items():
            addresses = peer.ways()
            for address in addresses if len(addresses) > 1 else []:
                route = machine, _at(address)
                due = now - self.probed.get(route, -_PROBE_S) >= _PROBE_S
                if due and self.good.get(machine) != route[1]:
                    self.probed[route] = now
                    self._spawn(self._probe(machine, peer, address))

    async def _probe(self, machine: str, peer: Peer, address: Address) -> None:
        context = _anonymous()
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=peer.certificate)
        async with self.probing:
            began = time.perf_counter()
            try:
                _, writer = await _reach(address, machine, context, _CONNECT_S)
            except LinkDown as exc:
                _log.debug("a route failed: %s", exc.reason)
                self.seen[machine, _at(address)] = (exc.reason, None)
                return
            self.seen[machine, _at(address)] = (None, (time.perf_counter() - began) * 1000)
            await _close(writer)

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        if self.stopping:
            work.close()
            return
        task = asyncio.create_task(work)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def _message(
        self, peer_id: str, peer: Peer, path: str, content: Strict, limit: float = _MESSAGE_S
    ) -> _Reply:
        """Send a message of the link itself."""
        body = content.model_dump_json(exclude_defaults=True)
        try:
            request = _Request(method="POST", path=path, body=body)
            reply = await self._send(peer_id, peer, "read", request, limit)
        except (OSError, ValueError, EOFError, OverflowError) as exc:
            raise self._down(peer_id, exc) from exc
        self._answered(peer_id, peer, reply)
        return reply

    async def share_back(
        self, machine: str, access: Access, address: Address | None = None
    ) -> Offer:
        """Offer a machine that this one sees to see this one too. ``address``: where it
        reaches this one, if nothing listens here yet."""
        if machine not in self.store.read().peers:
            raise LinkError("unknown target")
        await self.ensure_listener(address)
        with self.store.edit() as state:
            peer = state.peers.get(machine)
            if peer is None:
                raise LinkError("unknown target")
            peer.offer, peer.offer_access, peer.asked = "pending", access, True
        result = await self.offer(machine)
        if result == "none":
            raise LinkError("the other machine did not accept it")
        return result

    def _offer_again(self, machine: str, peer: Peer) -> None:
        pause = _OFFER_AGAIN_S.get(peer.offer)
        if pause is not None and time.monotonic() - self.offered.get(machine, -pause) >= pause:
            self.offered[machine] = time.monotonic()
            self._spawn(self._offer_quietly(machine))

    async def _offer_quietly(self, machine: str) -> None:
        try:
            await self.offer(machine)
        except (OSError, ValueError, EOFError, OverflowError) as exc:
            _log.debug("the way back was not offered: %s", type(exc).__name__)

    async def offer(self, machine: str) -> Offer:
        """Send the offer of the way back that is pending, and take the answer."""
        async with self.offering[machine]:
            state = self.store.read()
            peer, listener = state.peers.get(machine), state.listener
            if peer is None:
                return "none"
            if listener is None or peer.offer_access is None:
                return peer.offer
            if state.two_way(machine) and peer.offer == "done" and not peer.asked:
                return "done"
            self.offered[machine] = time.monotonic()
            addresses = await asyncio.to_thread(self.addresses)
            if not addresses:
                raise LinkError("no address is known at which another machine reaches this one")
            content = _Offer(
                certificate=self.store.certificate(listener.identity),
                addresses=addresses,
                access=peer.offer_access,
                name=self.name[:80] if self.name.isprintable() else "",
                proof=self.store.prove(listener.identity, "offer", peer.identity, machine),
                renew=peer.renew,
                asked=peer.asked,
            )
            try:
                reply = await self._message(machine, peer, "/link/offer", content)
            except LinkDown:
                return "pending"
            try:
                result = self._answer_to_offer(machine, peer, reply)
            except ValueError:
                raise LinkError("the other machine gave an answer of no use") from None
            audit("link.offer", peer=machine, result=result)
            return result

    def _answer_to_offer(self, machine: str, sent: Peer, reply: _Reply) -> Offer:
        found = _Offered.model_validate_json(reply.body) if reply.status == 200 else None
        with self.store.edit() as state:
            peer = state.peers.get(machine)
            if peer is None:
                return "none"
            if (peer.identity, peer.offer_access) != (sent.identity, sent.offer_access):
                return peer.offer
            peer.asked = False
            if found is None:
                peer.offer = "pending" if reply.status == 503 else "needs_update"
            elif found.state == "refused":
                peer.offer, peer.offer_access = "none", None
            elif found.state == "accepted":
                identity = certificate_identity(found.certificate)
                known = state.grants.get(identity)
                if known and known.machine not in (None, machine):
                    raise LinkError("that key belongs to another machine")
                state.grants = {
                    key: grant for key, grant in state.grants.items() if grant.machine != machine
                }
                state.grants[identity] = Grant(
                    certificate=found.certificate,
                    access=peer.offer_access,
                    expires=0,
                    machine=machine,
                    introduced_by=peer.introduced_by,
                )
                peer.routes = _routes(peer, found.addresses)
                peer.offer, peer.renew = "done", False
            else:
                peer.offer = "pending"
            return peer.offer

    async def unlink(self, machine: str) -> bool:
        """End a link in both directions, here at once, then tell the other machine.
        ``False``: it could not be told. Its access is gone all the same."""
        content = _Unlink()
        with self.store.edit() as state:
            peer, here = state.peers.get(machine), state.listener
            if peer and here:
                content = _Unlink(
                    certificate=self.store.certificate(here.identity),
                    proof=self.store.prove(here.identity, "unlink", peer.identity, machine),
                )
            tied = [key for key, grant in state.grants.items() if grant.machine == machine]
            if peer is None and not tied:
                raise LinkError("unknown machine")
            _remove(state, machine)
        for key in tied:
            self.heard.pop(key, None)
        audit("link.unlink", peer=machine, result="removed")
        if peer is None:
            return False
        try:
            reply = await self._message(machine, peer, "/link/unlink", content, _NOTICE_S)
            if reply.status != 200:
                return False
            self._drop_key_of(machine, _Result.model_validate_json(reply.body))
            return True
        except (LinkDown, ValueError):
            return False
        finally:
            self.store.forget_key(peer.identity)
            self._forget(machine)

    def _drop_key_of(self, machine: str, told: _Result) -> None:
        """Take back what an unlinked machine may do here through a key that nothing tied to
        it. The key itself has to say so: no machine can name the one of another."""
        with self.store.edit() as state:
            here, grant = state.listener, state.grants.get(told.key or "")
            if (
                here is None
                or told.key is None
                or grant is None
                or grant.machine not in (None, machine)
                or not proven(grant.certificate, told.proof, "unlinked", told.key, here.identity)
            ):
                return
            del state.grants[told.key]
            state.proposals = {k: p for k, p in state.proposals.items() if p.grant != told.key}
        self.heard.pop(told.key, None)
        audit("link.unlink", peer=told.key, result="removed")

    def untied(self) -> int:
        """How many keys have access here without it being known whose they are."""
        grants = self.store.read().grants.values()
        return sum(bool(grant.access) and grant.machine is None for grant in grants)

    def introducible(self, state: State) -> list[tuple[str, str]]:
        """Pairs of machines that are linked both ways with this one, and let it change them."""
        found = sorted(
            key
            for key, peer in state.peers.items()
            if peer.access == "control" and state.two_way(key)
        )
        return [(a, b) for n, a in enumerate(found) for b in found[n + 1 :]]

    async def introduce(self, a: str, b: str) -> tuple[list[str], list[dict[str, str]]]:
        """Suggest to two machines that they link with each other. Each decides for itself."""
        state = self.store.read()
        if tuple(sorted((a, b))) not in self.introducible(state):
            raise LinkError(
                "two different machines, each linked both ways with full control, are needed"
            )
        code = secrets.token_urlsafe(32)
        sent: list[str] = []
        failed: list[dict[str, str]] = []
        for target, other in ((a, b), (b, a)):
            about = state.peers[other]
            try:
                content = _Introduce(
                    certificate=about.certificate,
                    addresses=about.ways(),
                    name=about.name if about.name.isprintable() else "",
                    code=code,
                )
                reply = await self._message(target, state.peers[target], "/link/introduce", content)
                if reply.status == 200:
                    result: str = _Result.model_validate_json(reply.body).state
                else:
                    result = "needs_update" if reply.status == 403 else "failed"
            except LinkDown as exc:
                result = exc.reason
            except ValueError:
                result = "failed"
            audit("link.introduce", peer=target, about=other, result=result)
            if result == "proposed":
                sent.append(target)
            else:
                failed.append({"fingerprint": target, "reason": result})
        return sent, failed

    def approve_proposal(self, proposal: str, access: Access | None) -> None:
        """``access`` is what an introduced machine gets here; an offer gives nobody any."""
        with self.store.edit() as state:
            state.proposals = state.current()
            found = state.proposals.get(proposal)
            if found is None or found.state != "waiting":
                raise LinkError("this suggestion is not waiting for an answer any more")
            if found.kind == "introduction":
                if access is None:
                    raise LinkError("choose what the introduced machine may do here")
                found.access = access
            found.state = "approved"
        self._record(found, "approved")
        if self.wake:
            self.wake.set()

    def refuse_proposal(self, proposal: str) -> None:
        with self.store.edit() as state:
            state.proposals = state.current()
            found = state.proposals.get(proposal)
            if found is None or found.state == "refused":
                raise LinkError("this suggestion is not waiting for an answer any more")
            if found.kind == "offer":
                found.state = "refused"
            else:
                del state.proposals[proposal]
        self._record(found, "refused")

    def _record(self, found: Proposal, result: str) -> None:
        event: Literal["link.offer", "link.introduce"] = (
            "link.offer" if found.kind == "offer" else "link.introduce"
        )
        audit(event, peer=found.machine, result=result)

    async def _link_message(self, kind: str, identity: str, body: str) -> Strict:
        """A message of an approved dashboard. It changes only what belongs to that key."""
        if kind == "offer":
            content = _Offer.model_validate_json(body)
            addresses = await asyncio.to_thread(self.addresses)
            return self._offered(identity, content, addresses)
        if kind == "introduce":
            about = _Introduce.model_validate_json(body)
            result = self._introduced(identity, about)
            machine = certificate_identity(about.certificate)
            audit("link.introduce", peer=machine, through=identity, result=result.state)
            return result
        return self._unlinked(identity, _Unlink.model_validate_json(body))

    def _offered(self, identity: str, offer: _Offer, addresses: list[Address]) -> _Offered:
        machine = certificate_identity(offer.certificate)
        state = self.store.read()
        grant, here = state.grants[identity], state.listener
        if (
            here is None
            or machine == here.identity
            or not proven(offer.certificate, offer.proof, "offer", identity, here.identity)
            or grant.machine not in (None, machine)
        ):
            audit("link.offer", peer=identity, result="conflict")
            return _Offered(state="conflict")
        earlier = next(
            (
                (key, found)
                for key, found in state.current().items()
                if found.kind == "offer" and found.grant == identity and found.machine == machine
            ),
            None,
        )
        wanted = earlier is not None and earlier[1].state == "approved"
        settled = self._settled(state, machine, grant, offer)
        if not (grant.access == "control" or grant.expects_offer or wanted or settled):
            return self._propose(identity, machine, offer)
        made = old = None
        try:
            with self.store.edit() as state:
                grant = state.grants[identity]
                peer = state.peers.get(machine)
                if peer is None or offer.renew or not self._usable_key(peer.identity):
                    made, _ = self.store.generate(self.name)
                if peer is None:
                    first = next(
                        (a for a in offer.addresses if classify(a.host) != "loopback"),
                        offer.addresses[0],
                    )
                    peer = state.peers[machine] = Peer(
                        host=first.host,
                        port=first.port,
                        identity=made or "",
                        name=(earlier[1] if earlier else offer).name.strip() or "Linked machine",
                        certificate=offer.certificate,
                        introduced_by=grant.introduced_by,
                    )
                else:
                    if made:
                        old, peer.identity = peer.identity, made
                    if not peer.named_here:
                        peer.name = offer.name.strip() or peer.name
                peer.access = offer.access
                peer.routes = _routes(peer, offer.addresses)
                peer.offer, peer.offer_access, peer.renew = "done", None, False
                grant.machine, grant.expects_offer = machine, False
                replaced = {
                    key
                    for key, other in state.grants.items()
                    if key != identity and other.machine == machine
                }
                state.grants = {k: g for k, g in state.grants.items() if k not in replaced}
                state.proposals = {
                    key: found
                    for key, found in state.proposals.items()
                    if not (found.kind == "offer" and found.grant == identity)
                }
        except BaseException:
            if made:
                self.store.forget_key(made)
            raise
        if old:
            self.store.forget_key(old)
        if made:
            self._forget(machine)
        for key in replaced:
            self.heard.pop(key, None)
            audit("link.pair", peer=key, result="replaced")
        audit("link.offer", peer=machine, result="accepted")
        return _Offered(
            state="accepted",
            certificate=self.store.certificate(peer.identity),
            addresses=addresses,
        )

    def _settled(self, state: State, machine: str, grant: Grant, offer: _Offer) -> bool:
        """Was exactly this approved before? Then asking again needs no second approval."""
        peer = state.peers.get(machine)
        return (
            peer is not None
            and grant.machine == machine
            and peer.access == offer.access
            and not offer.renew
            and self._usable_key(peer.identity)
            and all(address in peer.addresses() for address in offer.addresses)
        )

    def _usable_key(self, identity: str) -> bool:
        try:
            self.store.key(identity)
        except OSError:
            return False
        return True

    def _propose(self, identity: str, machine: str, offer: _Offer) -> _Offered:
        """Keep the suggestion for the user. An approval given since the caller looked stays:
        the next offer takes it."""
        with self.store.edit() as state:
            state.proposals = state.current()
            key, found = next(
                (
                    (key, found)
                    for key, found in state.proposals.items()
                    if found.kind == "offer" and found.grant == identity
                ),
                (None, None),
            )
            same = found is not None and found.machine == machine
            shown = found is not None and (
                (found.machine, found.access, found.addresses)
                == (machine, offer.access, offer.addresses)
            )
            if found is not None and same and found.state == "refused" and not offer.asked:
                return _Offered(state="refused")
            if found is not None and shown and found.state == "approved":
                return _Offered(state="proposed")
            if key is None and not _room(state):
                return _Offered(state="conflict")
            if key is not None and not shown:
                del state.proposals[key]
                key = None
            state.proposals[key or f"p-{secrets.token_hex(8)}"] = Proposal(
                kind="offer",
                grant=identity,
                machine=machine,
                certificate=offer.certificate,
                addresses=offer.addresses,
                name=found.name if found and shown else offer.name,
                from_name=owner_of(state.grants[identity].certificate),
                access=offer.access,
                expires=found.expires if found and same else time.time() + _PROPOSAL_S,
            )
        if not same:
            audit("link.offer", peer=machine, result="proposed")
        return _Offered(state="proposed")

    def _introduced(self, identity: str, content: _Introduce) -> _Result:
        machine = certificate_identity(content.certificate)
        with self.store.edit() as state:
            grant, here = state.grants[identity], state.listener
            introducer = grant.machine
            if (
                grant.access != "control"
                or introducer is None
                or here is None
                or not state.two_way(introducer)
            ):
                return _Result(state="not_two_way")
            if machine in (here.identity, introducer):
                return _Result(state="conflict")
            if state.two_way(machine):
                return _Result(state="linked")
            state.proposals = state.current()
            earlier = {
                key: found
                for key, found in state.proposals.items()
                if found.kind == "introduction" and found.machine == machine
            }
            if any(f.grant != identity and f.state == "approved" for f in earlier.values()):
                return _Result(state="conflict")
            for key in earlier:
                del state.proposals[key]
            mine = sum(
                f.kind == "introduction" and f.grant == identity for f in state.proposals.values()
            )
            if mine >= MAX_PER_INTRODUCER or not _room(state):
                return _Result(state="full")
            redeems = here.identity < machine
            state.proposals[f"p-{secrets.token_hex(8)}"] = Proposal(
                kind="introduction",
                grant=identity,
                machine=machine,
                certificate=content.certificate,
                addresses=content.addresses,
                name=content.name,
                from_name=state.peers[introducer].name,
                expires=time.time() + _PROPOSAL_S,
                code=content.code if redeems else "",
                code_hash="" if redeems else digest(content.code.encode()),
            )
        return _Result(state="proposed")

    def _unlinked(self, identity: str, content: _Unlink) -> _Result:
        result = _Result(state="unlinked")
        with self.store.edit() as state:
            grant, here = state.grants.pop(identity), state.listener
            if grant.machine is None and here and content.certificate:
                machine = certificate_identity(content.certificate)
                if proven(content.certificate, content.proof, "unlink", identity, here.identity):
                    grant.machine = machine
            state.proposals = {k: p for k, p in state.proposals.items() if p.grant != identity}
            peer = state.peers.get(grant.machine or "")
            if peer and grant.machine and self._usable_key(peer.identity):
                result.key = peer.identity
                result.proof = self.store.prove(
                    peer.identity, "unlinked", peer.identity, grant.machine
                )
            if grant.machine:
                _remove(state, grant.machine)
        self.heard.pop(identity, None)
        if peer:
            self.store.forget_key(peer.identity)
        if grant.machine:
            self._forget(grant.machine)
        audit("link.unlink", peer=grant.machine or identity, result="received")
        return result

    async def _chores(self, wake: asyncio.Event) -> None:
        """What waits for somebody else: an approved introduction, and a way back that was not
        accepted yet, also while no dashboard is open. Also picks up what ``ballast link``
        approved."""
        while not self.stopping:
            with suppress(TimeoutError):
                async with asyncio.timeout(_TICK_S):
                    await wake.wait()
            wake.clear()
            try:
                await self._tend()
            except (OSError, ValueError, EOFError, OverflowError) as exc:
                _log.debug("a link chore failed: %s", type(exc).__name__)

    async def _tend(self) -> None:
        state = self.store.read()
        for key, found in state.current().items():
            now = time.monotonic()
            due, pause = self.backoff.get(key, (0.0, _BACKOFF_S / 2))
            if found.state == "approved" and found.code and now >= due:
                pause = min(_LONGEST_BACKOFF_S, pause * 2)
                self.backoff[key] = now + pause, pause
                await self._redeem(key, found)
        for machine, peer in state.peers.items():
            asked = time.monotonic() - self.offered.get(machine, -_WAITING_S)
            fresh = time.time() < self.waiting.get(machine, 0)
            if peer.offer == "pending" and fresh and asked >= _WAITING_S:
                await self._offer_quietly(machine)
            elif peer.offer == "pending" and not fresh:
                self._offer_again(machine, peer)

    async def _redeem(self, proposal: str, found: Proposal) -> None:
        """Use an approved introduction: get a key in at the other machine, then offer it the
        way back. It refuses until somebody has approved there too."""
        here = self.store.read().listener
        if here is None:
            return
        identity, pem = self.store.generate(self.name)
        old: Peer | None = None
        try:
            proof = self.store.prove(here.identity, "enroll", identity, found.machine)
            content = _Enroll(invite=found.code, certificate=pem, proof=proof)
            address, reply, certificate = await self._enroll_at(found, content)
            if reply.status != 202:
                raise LinkError(_REJECTED)
            with self.store.edit() as state:
                current = state.current().get(proposal)
                if current is None or current.state != "approved" or current.code != found.code:
                    raise LinkError("withdrawn")
                old = state.peers.get(found.machine)
                peer = Peer(
                    host=address.host,
                    port=address.port,
                    identity=identity,
                    name=found.name.strip() or "Linked machine",
                    certificate=certificate,
                    offer="pending",
                    offer_access=current.access,
                    asked=True,
                    introduced_by=found.from_name,
                )
                peer.routes = _routes(peer, found.addresses)
                state.peers[found.machine] = peer
                del state.proposals[proposal]
        except (OSError, ValueError, EOFError, OverflowError) as exc:
            self.store.forget_key(identity)
            _log.debug("an introduction waits: %s", type(exc).__name__)
            return
        except BaseException:
            self.store.forget_key(identity)
            raise
        if old:
            self.store.forget_key(old.identity)
        self._forget(found.machine)
        self.backoff.pop(proposal, None)
        self.waiting[found.machine] = time.time() + _PENDING_S
        audit("link.introduce", peer=found.machine, result="linked")
        await self._offer_quietly(found.machine)

    async def _enroll_at(self, found: Proposal, content: _Enroll) -> tuple[Address, _Reply, str]:
        for address in found.addresses:
            async with asyncio.timeout(_MESSAGE_S):
                try:
                    streams = await _reach(address, found.machine, _anonymous(), _ROUTE_S)
                except LinkDown:
                    continue
                return (address, *await _talk(*streams, content))
        raise LinkDown("unreachable")

    def begin_shutdown(self) -> None:
        """End the calls to other machines, whose outcome is then unknown (never waits)."""
        self.stopping = True
        for call in (*self.calls, *self.background):
            call.cancel()
        if self.retry:
            self.retry.cancel()
        if self._state.state == "retrying":
            self._publish(ListenerState("closed"))

    async def start(self, handler: Handler) -> None:
        """Listen for dashboards. A listener that cannot start is tried again, and stops nothing."""
        self.handler = handler
        self._closed = False
        if self.chores is None:
            self.wake = asyncio.Event()
            self.chores = asyncio.create_task(self._chores(self.wake))
        async with self._lock:
            if self.server is None and not self._ending():
                await self._reopen(handler)

    async def reopen(self) -> bool:
        """Listen where the state says now. ``False`` if that failed; it is tried again."""
        if self.handler is None or self._ending():
            return False
        async with self._lock:
            if self._ending():
                return False
            await self._reopen(self.handler)
            return self.server is not None

    async def _reopen(self, handler: Handler) -> None:
        """The lock is held. Also if the caller is cancelled, somebody goes on trying."""
        settled = False
        try:
            await self._unlisten()
            settled = await self._listen(handler)
        finally:
            if not settled and not self._ending():
                self._retry_later(handler)

    def _ending(self) -> bool:
        """Closed or shutting down. Asked again after every wait."""
        return self._closed or self.stopping

    def _retry_later(self, handler: Handler) -> None:
        """The lock is held. There is never more than one retry."""
        if self.retry is None or self.retry.done():
            if self._state.state != "retrying":
                self._publish(ListenerState("retrying", "failed", tries=self._tries))
            self.retry = asyncio.create_task(self._keep_trying(handler))

    async def _keep_trying(self, handler: Handler) -> None:
        while True:
            await asyncio.sleep(_RETRY_S)
            async with self._lock:
                if self._ending() or self.server is not None:
                    return
                if await self._listen(handler):
                    return

    async def _listen(self, handler: Handler) -> bool:
        """``False`` if it is worth another try."""
        try:
            await self._bind(handler)
        except (OSError, ValueError, _NotBound) as exc:
            reason, number, name, said = _explain(exc)
            self._tries += 1
            if said != self._said:
                _log.warning("no other machine can connect here, trying again: %s", said)
                self._said = said
            self._publish(ListenerState("retrying", reason, number, name, self._tries))
            return False
        if self.server is None:
            self._tries, self._said = 0, None
            self._publish(ListenerState("off"))
        else:
            self._opened()
        return True

    def _opened(self) -> None:
        if self._tries:
            _log.info("listening for other machines again, after %d failed tries", self._tries)
        self._tries, self._said = 0, None
        self._publish(ListenerState("open"))

    async def _bind(self, handler: Handler) -> None:
        state = self.store.read()
        if not state.listener:
            return
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.store.key(state.listener.identity))
        context.verify_mode = ssl.CERT_OPTIONAL
        self.trusted = set()
        self._trust(context)

        def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            host = _host(str((writer.get_extra_info("peername") or ("",))[0]))
            if self.server is None or not self._make_room(host):
                writer.transport.abort()
                return
            task = asyncio.create_task(self._serve(reader, writer, context, handler))
            self.arriving[task] = host
            task.add_done_callback(lambda _: writer.transport.abort())
            task.add_done_callback(self._done)

        await self._serve_on(accept, state.listener.host, state.listener.port)

    async def _serve_on(
        self,
        accept: Callable[[asyncio.StreamReader, asyncio.StreamWriter], None],
        host: str,
        port: int,
    ) -> None:
        """Bind, then serve. The server is ``self.server`` before anything is awaited that a
        cancellation could end, so no listening socket is ever without an owner."""
        server: asyncio.Server | None = None
        try:
            server = await asyncio.start_server(accept, host, port, start_serving=False)
            self.server = server
            await server.start_serving()
        except BaseException as exc:
            self.server = None
            if server is not None:
                server.close()
            if not isinstance(exc, OSError) or isinstance(exc, socket.gaierror):
                raise
            cause = exc if exc.errno is not None else await _lost_error(host, port) or exc
            raise _NotBound(cause, _at(Address(host=host, port=port))) from exc

    def _make_room(self, host: str) -> bool:
        """Let a host in; if all is full, at the cost of the one with the most connections."""
        hosts = Counter(self.arriving.values())
        if hosts[host] >= _ARRIVING_PER_HOST:
            return False
        if hosts.total() < _ARRIVING:
            return True
        busiest, count = hosts.most_common(1)[0]
        if count <= hosts[host] + 1:
            return False
        oldest = next(task for task, found in self.arriving.items() if found == busiest)
        del self.arriving[oldest]
        oldest.cancel()
        return True

    def _done(self, task: asyncio.Task[None]) -> None:
        self.arriving.pop(task, None)
        self.known.pop(task, None)
        if not task.cancelled() and task.exception() is not None:
            audit("link.request", result="failed")

    def _trust(self, context: ssl.SSLContext) -> None:
        """Load the keys of grants that are new, such as one that an offer just made. A revoked
        one stays loaded and is refused by the check of the grant on every request."""
        for identity, grant in self.store.read().grants.items():
            if identity not in self.trusted:
                context.load_verify_locations(cadata=grant.certificate)
                self.trusted.add(identity)

    async def close(self, within_s: float = math.inf) -> None:
        """Requests of other machines that still run after ``within_s`` are cancelled."""
        until = asyncio.get_running_loop().time() + within_s
        self._closed = True
        if self.retry:
            self.retry.cancel()
        work = [*self.background]
        if self.chores:
            work.append(self.chores)
            self.chores = None
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        async with self._lock:
            await self._unlisten(until)
            self._tries, self._said = 0, None
            self._publish(ListenerState("closed"))

    async def _unlisten(self, until: float = math.inf) -> None:
        """Nobody can join ``known`` once those that arrive have ended, so ``until`` counts from
        there for all of them."""
        retry, self.retry = self.retry, None
        if retry and retry is not asyncio.current_task():
            retry.cancel()
            await asyncio.wait({retry})
        if self.server:
            server, self.server = self.server, None
            try:
                await _stop_accepting(server)
            finally:
                server.close()
            for task in self.arriving:
                task.cancel()
            await asyncio.gather(*self.arriving, return_exceptions=True)
            known = [*self.known]
            if known and until < math.inf:
                left = max(0.0, until - asyncio.get_running_loop().time())
                for task in (await asyncio.wait(known, timeout=left))[1]:
                    task.cancel()
            await asyncio.gather(*known, return_exceptions=True)
            await server.wait_closed()

    def _admit(self, identity: str, task: asyncio.Task[None] | None) -> bool:
        """Count a connection for its dashboard, no longer for its host."""
        grant = self.store.read().grants.get(identity)
        if not grant or not grant.access:
            audit("link.request", peer=identity, result="unapproved")
            return False
        if task is None or list(self.known.values()).count(identity) >= _PER_DASHBOARD:
            return False
        self.arriving.pop(task, None)
        self.known[task] = identity
        return True

    async def _serve(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        context: ssl.SSLContext,
        handler: Handler,
    ) -> None:
        heard = False
        try:
            if getattr(reader, "_buffer", b""):
                raise LinkError("sent in clear before TLS, so it must not pass for more")
            self._trust(context)
            await writer.start_tls(context, ssl_handshake_timeout=5)
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if der:
                heard = self._admit(digest(der), asyncio.current_task())
            else:
                state = self.store.read()
                heard = state.inviting() or state.introduced()
            if not heard:
                return
            async with asyncio.timeout(5):
                data = await _read(reader, _MAX_REQUEST if der else _MAX_ENROLL)
            if der:
                reply = await self._dispatch(
                    digest(der), _Request.model_validate_json(data), handler
                )
            else:
                invite = _Enroll.model_validate_json(data)
                identity = self.store.enroll(invite.invite, invite.certificate, invite.proof)
                grant = self.store.read().grants[identity]
                if grant.expects_offer:
                    audit("link.introduce", peer=grant.machine, result="accepted")
                else:
                    audit("link.pair", peer=identity, result="pending")
                reply = _Reply(status=202)
            async with asyncio.timeout(5):
                await _write(writer, reply, _MAX_REPLY)
        except (OSError, ValueError, EOFError, OverflowError):
            heard = False
        finally:
            if heard:
                await _close(writer)
            writer.transport.abort()

    async def _dispatch(self, identity: str, request: _Request, handler: Handler) -> _Reply:
        grant = self.store.read().grants.get(identity)
        if not grant or not grant.access:
            audit("link.request", peer=identity, result="unapproved")
            raise LinkError("grant unavailable")
        kind = message(request.method, request.path)
        if kind:
            self.heard[identity] = time.time()
            try:
                content = await self._link_message(kind, identity, request.body)
            except (OSError, ValueError, LookupError) as exc:
                audit("link.request", peer=identity, result="failed")
                refusal = 503 if isinstance(exc, OSError) else 400
                return _Reply(status=refusal, access=grant.access)
            answer = content.model_dump_json(exclude_defaults=True)
            return _Reply(status=200, body=answer, access=grant.access)
        scope = operation(request.method, request.path)
        if not scope or (scope == "control" and grant.access != "control"):
            audit("link.request", peer=identity, result="forbidden")
            return _Reply(status=403, body='{"error":{"code":"forbidden"}}', access=grant.access)
        self.heard[identity] = time.time()
        origin = {"peer": identity, "method": request.method, "path": request.path}
        if scope == "control":
            audit("link.request", **origin, result="begun")
        status, body = await handler(
            request.method, request.path, request.body.encode(), grant.access
        )
        if scope == "control" or status >= 400:
            audit("link.request", **origin, result=status)
        return _Reply(status=status, body=body.decode(), access=grant.access)


class _LinkGroup(click.Group):
    def invoke(self, ctx: click.Context) -> object:
        try:
            return super().invoke(ctx)
        except LinkError as exc:
            raise click.ClickException(str(exc)) from None
        except (ValueError, OSError, EOFError, OverflowError):
            raise click.ClickException(
                "Cannot open private links state or reach the pinned target."
            ) from None


@click.group(cls=_LinkGroup)
@click.option(
    "--directory",
    type=click.Path(path_type=Path, file_okay=False),
    help="Default: links_dir in [api] of the default configuration.",
)
@click.pass_context
def link(ctx: click.Context, directory: Path | None) -> None:
    """Link machines, so that one dashboard shows them all.

    A link has one direction: `invite` and `approve` run on the machine to be shown,
    `connect` on the one with the dashboard. `share-back` then adds the way back, and
    `introduce` suggests to two linked machines that they link with each other.
    """
    logger = logging.getLogger(AUDIT_LOGGER)
    logger.setLevel(logging.INFO)
    if not logging.getLogger().handlers:
        logging.basicConfig(stream=sys.stderr, format="%(name)s %(message)s")
    ctx.obj = directory


def _configured() -> Path:
    path = user_config_dir() / CONFIG_FILENAME
    try:
        found = links_directory(load_config(path), path)
    except (BallastError, ValueError):
        raise click.UsageError(f"cannot read {path}: use --directory") from None
    if found is None:
        raise click.UsageError(f"{path} says links = false in [api]: use --directory")
    return found


def _own_name(directory: Path | None) -> str:
    """What the daemon of these links calls itself: ``display_name``, else the host name."""
    path = (directory.parent if directory else user_config_dir()) / CONFIG_FILENAME
    with suppress(BallastError, ValueError):
        return load_config(path).daemon.display_name or platform.node()
    return platform.node()


def _with_links(command: Callable[Concatenate[Links, P], None]) -> Callable[P, None]:
    """Open the directory only when the command runs, so that `--help` needs none."""

    @wraps(command)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        directory = click.get_current_context().obj
        command(Links(directory or _configured()), *args, **kwargs)

    return run


@link.command()
@click.argument("host")
@click.argument("port", type=click.IntRange(1, 65535))
@_with_links
def listen(links: Links, host: str, port: int) -> None:
    """Configure the target's dedicated TLS listener. Restart serve to apply."""
    click.echo(f"Target fingerprint: {links.listen(Address(host=host, port=port))}")


@link.command()
@click.option("--address", help="Where the other machine reaches this one, if not as set here.")
@_with_links
def invite(links: Links, address: str | None) -> None:
    """Issue a single-use invitation, replacing any unused one."""
    listener = links.store.read().listener
    if listener is None:
        raise LinkError("configure a link listener first")
    invitation = links.invite(Address(host=address or listener.host, port=listener.port))
    click.echo(f"Target fingerprint: {invitation.fingerprint}")
    click.echo(f"To paste under Machines in a dashboard (private): {invitation.text()}")
    click.echo(f"Invitation (private, expires in 5 minutes): {invitation.code}")


def _invitation() -> str:
    """Typed unseen, or piped in: a hidden prompt on Windows waits for the keyboard all the same."""
    if hostos.at_keyboard():
        return str(click.prompt("Invitation", hide_input=True))
    code = sys.stdin.readline().strip()
    if not code:
        raise click.UsageError("no invitation: type it when asked, or pipe it in")
    return code


def why_not_connected(exc: Exception, address: Address) -> str:
    reason = exc.reason if isinstance(exc, LinkDown) else "refused"
    if reason in ("not_running", "unreachable"):
        return (
            f"Nothing answered at {address.host} port {address.port}. Check that ballastd is "
            "running there and that both computers are on the same network or VPN."
        )
    return str(exc) if reason == "changed" else _REJECTED


def _fingerprint(value: str) -> str:
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value.lower()):
        raise click.BadParameter("expected the full SHA-256 fingerprint")
    return value.lower()


@link.command()
@click.argument("host")
@click.argument("port", type=click.IntRange(1, 65535))
@click.option("--name", required=True)
@click.option("--fingerprint", required=True, type=_fingerprint)
@_with_links
def connect(links: Links, host: str, port: int, name: str, fingerprint: str) -> None:
    """Verify the target, then request approval of a new dashboard key."""
    if not name.strip() or not name.isprintable() or len(name) > 80:
        raise click.BadParameter("expected a printable name of 1 to 80 characters")
    code = _invitation()
    address = Address(host=host, port=port)
    links.store.read()
    try:
        identity = asyncio.run(links.connect(address, fingerprint, name, code))
    except (LinkDown, TimeoutError, EOFError) as exc:
        raise LinkError(why_not_connected(exc, address)) from None
    click.echo(f"Dashboard fingerprint: {identity}")
    click.echo("Compare this fingerprint on the target before approving within 5 minutes.")


@link.command()
@_with_links
def pending(links: Links) -> None:
    """Show unapproved dashboard fingerprints on the target."""
    for key, grant in links.store.read().grants.items():
        if not grant.access and time.time() < grant.expires:
            click.echo(key)


@link.command()
@click.argument("fingerprint", type=_fingerprint)
@click.option("--control", is_flag=True, help="Allow changes on this target, including drain.")
@_with_links
def approve(links: Links, fingerprint: str, control: bool) -> None:
    """Grant access after comparing the full dashboard fingerprint out of band."""
    access: Access = "control" if control else "read"
    links.approve(fingerprint, access)
    click.echo(f"Granted {access} access to {fingerprint}")


@link.command("list")
@_with_links
def list_links(links: Links) -> None:
    """Show target grants and dashboards' last known access."""
    state = links.store.read()
    for key, grant in state.grants.items():
        if grant.access:
            click.echo(f"Dashboard {key} {grant.access}")
    for key, peer in state.peers.items():
        click.echo(f"Target {key} {peer.access} {peer.name} (dashboard key {peer.identity})")


@link.command()
@click.argument("fingerprint", type=_fingerprint)
@_with_links
def revoke(links: Links, fingerprint: str) -> None:
    """Revoke a dashboard fingerprint on the target, including pending requests."""
    links.revoke(fingerprint)
    click.echo(f"Revoked {fingerprint}")


@link.command()
@click.argument("fingerprint", type=_fingerprint)
@_with_links
def disconnect(links: Links, fingerprint: str) -> None:
    """Forget a target and delete this dashboard's private key for it."""
    links.disconnect(fingerprint)
    click.echo(f"Disconnected {fingerprint}")


@link.command("share-back")
@click.argument("fingerprint", type=_fingerprint)
@click.option("--control", is_flag=True, help="Let that machine change this one, including drain.")
@click.option("--address", help="Where it reaches this machine, if nothing listens here yet.")
@_with_links
def share_back(links: Links, fingerprint: str, control: bool, address: str | None) -> None:
    """Let a machine that this one sees see this one too."""
    listening = links.store.read().listener is not None
    links.name = links.name or _own_name(click.get_current_context().obj)
    where = Address(host=address, port=DEFAULT_LINK_PORT) if address else None
    access: Access = "control" if control else "read"
    result = asyncio.run(links.share_back(fingerprint, access, where))
    if not listening:
        click.echo("Restart ballastd so that this machine listens.")
    said = {
        "done": f"That machine now sees this one, with {access} access.",
        "needs_update": "That machine needs ballastd 0.5.3 or later.",
    }
    click.echo(said.get(result, "Pending: approve it there, then run this again."))


@link.command()
@click.argument("fingerprint", type=_fingerprint)
@_with_links
def unlink(links: Links, fingerprint: str) -> None:
    """End a link with a machine in both directions, and tell it."""
    told = asyncio.run(links.unlink(fingerprint))
    after = "was told" if told else "could not be told: it still lists this one until it asks again"
    click.echo(f"Unlinked. The other machine {after}.")
    if not told and links.untied():
        click.echo(
            "If it was also paired by hand the other way round, it may still have access: "
            "see `ballast link list`, and revoke its key."
        )


@link.command()
@_with_links
def proposals(links: Links) -> None:
    """Show what other machines suggest and nobody has decided yet."""
    for key, found in links.store.read().current().items():
        if found.state != "refused":
            asks = f" asks {found.access}" if found.kind == "offer" else ""
            click.echo(f"{key} {found.kind} {found.machine} {found.state} {found.name}{asks}")


@link.command()
@click.argument("proposal")
@click.option("--control", is_flag=True, help="Let an introduced machine change this one.")
@_with_links
def accept(links: Links, proposal: str, control: bool) -> None:
    """Approve a suggestion, after comparing its fingerprint."""
    links.approve_proposal(proposal, "control" if control else "read")
    click.echo("Approved. ballastd completes it once the other machine is ready too.")


@link.command()
@click.argument("first", type=_fingerprint)
@click.argument("second", type=_fingerprint)
@_with_links
def introduce(links: Links, first: str, second: str) -> None:
    """Suggest to two machines that they link. Each approves for itself."""
    names = {key: peer.name for key, peer in links.store.read().peers.items()}
    sent, failed = asyncio.run(links.introduce(first, second))
    for found in sent:
        click.echo(f"Suggested to {names.get(found, 'a machine')} ({found}): approve it there.")
    for miss in failed:
        key = miss["fingerprint"]
        click.echo(f"Not suggested to {names.get(key, 'a machine')} ({key}): {miss['reason']}")
