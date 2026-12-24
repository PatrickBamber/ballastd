"""One length-delimited message per TLS connection. Only enrollment accepts no client cert."""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import re
import ssl
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import nullcontext, suppress
from functools import wraps
from pathlib import Path
from typing import Concatenate, Literal, ParamSpec

import click
from pydantic import Field

from ballastd import hostos
from ballastd.audit import AUDIT_LOGGER, audit
from ballastd.clientconf import CONFIG_FILENAME, user_config_dir
from ballastd.config import links_directory, load_config
from ballastd.errors import BallastError
from ballastd.link_scope import operation
from ballastd.link_store import (
    Access,
    Address,
    Fingerprint,
    LinkError,
    Listener,
    Peer,
    Store,
    Strict,
    digest,
)

__all__ = [
    "CONTROL_TIMEOUT_S",
    "READ_TIMEOUT_S",
    "Invitation",
    "LinkBusy",
    "LinkDown",
    "LinkError",
    "Links",
    "Trouble",
    "link",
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


Trouble = Literal["not_running", "unreachable", "slow", "refused", "changed", "waiting", "failed"]


class LinkDown(LinkError):
    """The other machine could not be asked. ``reason`` says why, as far as that shows here."""

    def __init__(self, reason: Trouble, message: str = "linked environment unavailable") -> None:
        super().__init__(message)
        self.reason: Trouble = reason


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


class _Request(Strict):
    method: Literal["GET", "POST", "DELETE"]
    path: str = Field(max_length=2048)
    body: str


class _Reply(Strict):
    status: int = Field(ge=100, le=599)
    body: str = ""
    access: Access = "read"


async def _read(reader: asyncio.StreamReader, limit: int) -> bytes:
    size = int.from_bytes(await reader.readexactly(4), "big")
    if not 0 < size <= limit:
        raise LinkError("invalid frame size")
    return await reader.readexactly(size)


async def _write(writer: asyncio.StreamWriter, message: Strict, limit: int) -> None:
    data = message.model_dump_json().encode()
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
    except OSError as exc:
        raise LinkDown("unreachable") from exc


async def _answer(reader: asyncio.StreamReader) -> _Reply:
    """A target ends the connection without a word if it does not know the certificate."""
    try:
        return _Reply.model_validate_json(await _read(reader, _MAX_REPLY))
    except (EOFError, ConnectionError, ssl.SSLError) as exc:
        raise LinkDown("refused") from exc


async def _exchange(
    address: Address, fingerprint: str, context: ssl.SSLContext, message: Strict, timeout: float
) -> tuple[_Reply, str]:
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    async with asyncio.timeout(timeout):
        try:
            async with asyncio.timeout(_CONNECT_S):
                reader, writer = await _open(address, context)
        except TimeoutError as exc:
            raise LinkDown("unreachable") from exc
        try:
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if not der or not hmac.compare_digest(digest(der), fingerprint):
                raise LinkDown("changed", "target fingerprint does not match")
            await _write(writer, message, _MAX_REQUEST)
            return await _answer(reader), ssl.DER_cert_to_PEM_cert(der)
        finally:
            await _close(writer)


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

    @property
    def fingerprint(self) -> str:
        listener = self.store.read().listener
        return listener.identity if listener else "local"

    def peers(self) -> list[dict[str, str]]:
        return [
            {"id": key, "name": peer.name, "access": peer.access}
            for key, peer in self.store.read().peers.items()
        ]

    async def connect(
        self, address: Address, fingerprint: str, name: str, code: str, *, replace: bool = False
    ) -> str:
        """Ask the target for a link. ``replace``: give up the present one once it is there."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        if not replace and fingerprint in self.store.read().peers:
            raise LinkError("disconnect the existing target first")
        identity, pem = self.store.generate(self.name)
        old: Peer | None = None
        try:
            reply, certificate = await _exchange(
                address, fingerprint, context, _Enroll(invite=code, certificate=pem), 10
            )
            if reply.status != 202:
                raise LinkError(_REJECTED)
            with self.store.edit() as state:
                old = state.peers.get(fingerprint)
                if old is not None and not replace:
                    raise LinkError("target already linked")
                state.peers[fingerprint] = Peer(
                    host=address.host,
                    port=address.port,
                    identity=identity,
                    name=name,
                    certificate=certificate,
                )
        except BaseException:
            self.store.forget_key(identity)
            raise
        if old is not None:
            self.store.forget_key(old.identity)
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

    def invite(self, address: Address) -> Invitation:
        """``address`` is where the other machine reaches this one."""
        fingerprint, code = self.store.invite()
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
            if not state.grants.pop(fingerprint, None):
                raise LinkError("unknown dashboard")
        self.heard.pop(fingerprint, None)
        audit("link.pair", peer=fingerprint, result="revoked")

    def disconnect(self, fingerprint: str) -> None:
        with self.store.edit() as state:
            peer = state.peers.pop(fingerprint, None)
            if not peer:
                raise LinkError("unknown target")
        self.store.forget_key(peer.identity)
        self.trouble.pop(fingerprint, None)
        self.waiting.pop(fingerprint, None)
        audit("link.pair", peer=fingerprint, result="disconnected")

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
            self.trouble[peer_id] = None
            self.waiting.pop(peer_id, None)
            if reply.access != peer.access:
                with suppress(OSError, ValueError), self.store.edit() as state:
                    if state.peers.get(peer_id) == peer:
                        state.peers[peer_id].access = reply.access
            return reply.status, reply.body.encode()
        except LinkBusy:
            raise
        except (OSError, ValueError, EOFError, OverflowError) as exc:
            raise self._down(peer_id, exc) from exc

    def _down(self, peer_id: str, exc: Exception) -> LinkDown:
        reason: Trouble = "slow" if isinstance(exc, TimeoutError) else "failed"
        if isinstance(exc, LinkDown):
            reason = exc.reason
        if reason == "refused" and time.time() < self.waiting.get(peer_id, 0):
            reason = "waiting"
        if peer_id in self.store.read().peers:
            self.trouble[peer_id] = reason
        return LinkDown(reason)

    async def _send(self, peer_id: str, peer: Peer, scope: str, request: _Request) -> _Reply:
        limit = READ_TIMEOUT_S if scope == "read" else CONTROL_TIMEOUT_S
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(cadata=peer.certificate)
        context.load_cert_chain(self.store.key(peer.identity))
        waiting = self.slots[peer_id, scope] if scope == "read" else nullcontext()
        async with asyncio.timeout(limit), waiting:
            reply, _ = await _exchange(peer, peer_id, context, request, limit)
        return reply

    def begin_shutdown(self) -> None:
        """End the calls to other machines, whose outcome is then unknown (never waits)."""
        self.stopping = True
        for call in self.calls:
            call.cancel()

    async def start(self, handler: Handler) -> None:
        """Listen for dashboards. A listener that cannot start is tried again, and stops nothing."""
        self.handler = handler
        if not await self._listen(handler):
            self.retry = asyncio.create_task(self._keep_trying(handler))

    async def reopen(self) -> bool:
        """Listen where the state says now. ``False`` if that failed; it is tried again."""
        if self.handler is None or self.stopping:
            return False
        await self.close()
        await self.start(self.handler)
        return self.server is not None

    async def _keep_trying(self, handler: Handler) -> None:
        while True:
            await asyncio.sleep(_RETRY_S)
            if await self._listen(handler):
                return

    async def _listen(self, handler: Handler) -> bool:
        try:
            await self._bind(handler)
        except (OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, OSError) else type(exc).__name__
            _log.warning("no other machine can connect here, trying again: %s", reason)
            return False
        return True

    async def _bind(self, handler: Handler) -> None:
        state = self.store.read()
        if not state.listener:
            return
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.store.key(state.listener.identity))
        context.verify_mode = ssl.CERT_OPTIONAL
        for grant in state.grants.values():
            context.load_verify_locations(cadata=grant.certificate)

        def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            host = _host(str((writer.get_extra_info("peername") or ("",))[0]))
            if self.server is None or not self._make_room(host):
                writer.transport.abort()
                return
            task = asyncio.create_task(self._serve(reader, writer, context, handler))
            self.arriving[task] = host
            task.add_done_callback(lambda _: writer.transport.abort())
            task.add_done_callback(self._done)

        self.server = await asyncio.start_server(accept, state.listener.host, state.listener.port)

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

    async def close(self) -> None:
        if self.retry:
            self.retry.cancel()
            self.retry = None
        if self.server:
            server, self.server = self.server, None
            server.close()
            for task in self.arriving:
                task.cancel()
            await asyncio.gather(*self.arriving, *self.known, return_exceptions=True)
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
            await writer.start_tls(context, ssl_handshake_timeout=5)
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            heard = (
                self._admit(digest(der), asyncio.current_task())
                if der
                else self.store.read().inviting()
            )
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
                identity = self.store.enroll(invite.invite, invite.certificate)
                context.load_verify_locations(cadata=invite.certificate)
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
    `connect` on the one with the dashboard.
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
