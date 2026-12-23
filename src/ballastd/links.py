"""One length-delimited message per TLS connection. Only enrollment accepts no client cert."""

from __future__ import annotations

import asyncio
import hmac
import ssl
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Literal

import click
from pydantic import Field

from ballastd.api.environments import operation
from ballastd.audit import audit
from ballastd.link_store import Access, Address, LinkError, Listener, Peer, Store, Strict, digest

Handler = Callable[[str, str, bytes, str], Awaitable[tuple[int, bytes]]]
_MAX_REQUEST = 256 * 1024
_MAX_REPLY = 8 * 1024 * 1024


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


async def _exchange(
    address: Address, fingerprint: str, context: ssl.SSLContext, message: Strict, timeout: float
) -> tuple[_Reply, str]:
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_connection(
            address.host, address.port, ssl=context, ssl_handshake_timeout=5
        )
        try:
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if not der or not hmac.compare_digest(digest(der), fingerprint):
                raise LinkError("target fingerprint does not match")
            await _write(writer, message, _MAX_REQUEST)
            reply = _Reply.model_validate_json(await _read(reader, _MAX_REPLY))
            return reply, ssl.DER_cert_to_PEM_cert(der)
        finally:
            await _close(writer)


class Links:
    def __init__(self, directory: Path) -> None:
        self.store = Store(directory)
        self.server: asyncio.Server | None = None
        self.tasks: set[asyncio.Task[None]] = set()
        self.outbound = asyncio.Semaphore(8)

    @property
    def fingerprint(self) -> str:
        listener = self.store.read().listener
        return listener.identity if listener else "local"

    def peers(self) -> list[dict[str, str]]:
        return [
            {"id": key, "name": peer.name, "access": peer.access}
            for key, peer in self.store.read().peers.items()
        ]

    async def connect(self, address: Address, fingerprint: str, name: str, code: str) -> str:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        if fingerprint in self.store.read().peers:
            raise LinkError("disconnect the existing target first")
        identity, pem = self.store.generate()
        try:
            reply, certificate = await _exchange(
                address, fingerprint, context, _Enroll(invite=code, certificate=pem), 10
            )
            if reply.status != 202:
                raise LinkError("invitation rejected")
            with self.store.edit() as state:
                if fingerprint in state.peers:
                    raise LinkError("target already linked")
                state.peers[fingerprint] = Peer(
                    host=address.host,
                    port=address.port,
                    identity=identity,
                    name=name,
                    certificate=certificate,
                )
        except BaseException:
            self.store.key(identity).unlink()
            raise
        return identity

    async def request(self, peer_id: str, method: str, path: str, body: bytes) -> tuple[int, bytes]:
        try:
            async with self.outbound:
                peer = self.store.read().peers.get(peer_id)
                if not peer:
                    raise LinkError("unknown peer")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.check_hostname = False
                context.load_verify_locations(cadata=peer.certificate)
                context.load_cert_chain(self.store.key(peer.identity))
                request = _Request.model_validate(
                    {"method": method, "path": path, "body": body.decode()}
                )
                reply, _ = await _exchange(
                    peer, peer_id, context, request, 8 if method == "GET" else 120
                )
                if reply.access != peer.access:
                    with self.store.edit() as state:
                        if state.peers.get(peer_id) == peer:
                            state.peers[peer_id].access = reply.access
                return reply.status, reply.body.encode()
        except (OSError, ValueError, EOFError, OverflowError) as exc:
            raise LinkError("linked environment unavailable") from exc

    async def start(self, handler: Handler) -> None:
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
            if len(self.tasks) >= 32 or self.server is None:
                writer.close()
                return
            task = asyncio.create_task(self._serve(reader, writer, context, handler))
            self.tasks.add(task)
            task.add_done_callback(self._done)

        self.server = await asyncio.start_server(
            accept, state.listener.host, state.listener.port, ssl=context, ssl_handshake_timeout=5
        )

    def _done(self, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            audit("link.request", result="failed")

    async def close(self) -> None:
        if self.server:
            server, self.server = self.server, None
            server.close()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            await server.wait_closed()

    async def _serve(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        context: ssl.SSLContext,
        handler: Handler,
    ) -> None:
        try:
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            async with asyncio.timeout(5):
                data = await _read(reader, _MAX_REQUEST)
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
            return
        finally:
            await _close(writer)

    async def _dispatch(self, identity: str, request: _Request, handler: Handler) -> _Reply:
        grant = self.store.read().grants.get(identity)
        if not grant or not grant.access:
            audit("link.request", peer=identity, result="unapproved")
            raise LinkError("grant unavailable")
        scope = operation(request.method, request.path)
        if not scope or (scope == "control" and grant.access != "control"):
            audit("link.request", peer=identity, result="forbidden")
            return _Reply(status=403, body='{"error":{"code":"forbidden"}}', access=grant.access)
        status, body = await handler(
            request.method, request.path, request.body.encode(), grant.access
        )
        audit(
            "link.request", peer=identity, method=request.method, path=request.path, result=status
        )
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
@click.option("--directory", required=True, type=click.Path(path_type=Path, file_okay=False))
@click.pass_context
def link(ctx: click.Context, directory: Path) -> None:
    """Manage one-way dashboard links locally. Use the same directory as serve --links."""
    ctx.obj = Links(directory)


@link.command()
@click.argument("host")
@click.argument("port", type=click.IntRange(1, 65535))
@click.pass_obj
def listen(links: Links, host: str, port: int) -> None:
    """Configure the target's dedicated TLS listener. Restart serve to apply."""
    with links.store.edit() as state:
        identity = state.listener.identity if state.listener else links.store.generate()[0]
        state.listener = Listener(host=host, port=port, identity=identity)
    click.echo(f"Target fingerprint: {identity}")


@link.command()
@click.pass_obj
def invite(links: Links) -> None:
    """Issue a single-use invitation, replacing any unused one."""
    identity, code = links.store.invite()
    click.echo(f"Target fingerprint: {identity}")
    click.echo(f"Invitation (private, expires in 5 minutes): {code}")


def _fingerprint(value: str) -> str:
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value.lower()):
        raise click.BadParameter("expected the full SHA-256 fingerprint")
    return value.lower()


@link.command()
@click.argument("host")
@click.argument("port", type=click.IntRange(1, 65535))
@click.option("--name", required=True)
@click.option("--fingerprint", required=True, type=_fingerprint)
@click.pass_obj
def connect(links: Links, host: str, port: int, name: str, fingerprint: str) -> None:
    """Verify the target, then request approval of a new dashboard key."""
    if not name.strip() or not name.isprintable() or len(name) > 80:
        raise click.BadParameter("expected a printable name of 1 to 80 characters")
    code = click.prompt("Invitation", hide_input=True)
    identity = asyncio.run(links.connect(Address(host=host, port=port), fingerprint, name, code))
    click.echo(f"Dashboard fingerprint: {identity}")
    click.echo("Compare this fingerprint on the target before approving within 5 minutes.")


@link.command()
@click.pass_obj
def pending(links: Links) -> None:
    """Show unapproved dashboard fingerprints on the target."""
    for key, grant in links.store.read().grants.items():
        if not grant.access and time.time() < grant.expires:
            click.echo(key)


@link.command()
@click.argument("fingerprint", type=_fingerprint)
@click.option("--control", is_flag=True, help="Allow changes on this target, including drain.")
@click.pass_obj
def approve(links: Links, fingerprint: str, control: bool) -> None:
    """Grant access after comparing the full dashboard fingerprint out of band."""
    with links.store.edit() as state:
        grant = state.grants.get(fingerprint)
        if not grant or (not grant.access and time.time() >= grant.expires):
            raise LinkError("no matching dashboard or approval window expired")
        grant.access = "control" if control else "read"
    audit("link.pair", peer=fingerprint, result=grant.access)
    click.echo(f"Granted {grant.access} access to {fingerprint}")


@link.command("list")
@click.pass_obj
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
@click.pass_obj
def revoke(links: Links, fingerprint: str) -> None:
    """Revoke a dashboard fingerprint on the target, including pending requests."""
    with links.store.edit() as state:
        if not state.grants.pop(fingerprint, None):
            raise LinkError("unknown dashboard")
    audit("link.pair", peer=fingerprint, result="revoked")
    click.echo(f"Revoked {fingerprint}")


@link.command()
@click.argument("fingerprint", type=_fingerprint)
@click.pass_obj
def disconnect(links: Links, fingerprint: str) -> None:
    """Forget a target and delete this dashboard's private key for it."""
    with links.store.edit() as state:
        peer = state.peers.pop(fingerprint, None)
        if not peer:
            raise LinkError("unknown target")
    links.store.key(peer.identity).unlink(missing_ok=True)
    audit("link.pair", peer=fingerprint, result="disconnected")
    click.echo(f"Disconnected {fingerprint}")
