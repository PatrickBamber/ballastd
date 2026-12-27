"""The way back, introductions, several routes and unlinking, over real loopback TLS."""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

import pytest
from click.testing import CliRunner
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ballastd import link_store as storage
from ballastd import links as protocol
from ballastd.api.environments import _WHY
from ballastd.api.fleet import _REPAIR
from ballastd.link_scope import message, operation
from ballastd.link_store import (
    Access,
    Address,
    Grant,
    LinkError,
    Peer,
    Proposal,
    Store,
    classify,
    digest,
)
from ballastd.links import LinkDown, Links, Trouble, link


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_TICK_S", "_WAITING_S", "_BACKOFF_S"):
        monkeypatch.setattr(protocol, name, 0.02)
    monkeypatch.setattr(protocol, "_LONGEST_BACKOFF_S", 0.05)


CONFIG = """
state_dir = "state"
[daemon]
display_name = "Studio computer"
[topology]
pools = [{ id = "ram", kind = "ram", capacity_bytes = "8GiB", floor_bytes = "1GiB" }]
domains = [{ id = "host", kind = "host", pool = "ram" }]
"""


HELD: dict[tuple[str, int], socket.socket] = {}
USED: list[socket.socket] = []


def free_address() -> Address:
    """Bind a loopback port and keep it bound, so that nobody else can take it."""
    sock = socket.socket()
    try:
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 0))
    except OSError:
        sock.close()
        raise
    address = Address(host="127.0.0.1", port=sock.getsockname()[1])
    HELD[address.host, address.port] = sock
    return address


def dead_address() -> Address:
    """Where every connection is refused, and nobody else can listen: one end of a live connection.

    A port that is only bound will not do. macOS answers nothing there, so the caller waits."""
    listener = socket.create_server(("127.0.0.1", 0))
    USED.append(listener)
    address = free_address()
    sock = HELD.pop((address.host, address.port))
    USED.append(sock)
    sock.connect(listener.getsockname())
    return address


@pytest.fixture(autouse=True)
def held_ports(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A listener at a held address gets the bound socket itself, so the port is never free."""
    real = asyncio.start_server

    async def start_server(
        accept: Any, host: str | None = None, port: int | None = None, **more: Any
    ) -> asyncio.Server:
        sock = None if host is None or port is None else HELD.pop((host, port), None)
        if sock is None:
            return await real(accept, host, port, **more)
        try:
            return await real(accept, sock=sock, **more)
        except BaseException:
            sock.close()
            raise

    monkeypatch.setattr(asyncio, "start_server", start_server)
    try:
        yield
    finally:
        while HELD:
            HELD.popitem()[1].close()
        while USED:
            USED.pop().close()


class Node:
    """One machine: its links, its listener, and the HTTP operations that reached it."""

    def __init__(self, base: Path, name: str) -> None:
        self.name = name
        self.links = Links(base / name, name)
        self.address = free_address()
        self.fingerprint = self.links.listen(self.address)
        self.calls: list[tuple[str, str]] = []
        self.instead: protocol.Handler | None = None

    async def dispatch(self, method: str, path: str, body: bytes, access: str) -> tuple[int, bytes]:
        if self.instead:
            return await self.instead(method, path, body, access)
        self.calls.append((method, path))
        return 200, b"{}"

    def lose(self, other: Node) -> None:
        """``other`` is off for this one: all it knows is an address where nobody listens."""
        with self.links.store.edit() as state:
            peer, off = state.peers[other.fingerprint], dead_address()
            peer.host, peer.port, peer.routes = off.host, off.port, []

    async def pair(self, target: Node, access: Access) -> str:
        """This one sees ``target``; gives the key that it uses for that."""
        code = target.links.store.invite()[1]
        identity = await self.links.connect(target.address, target.fingerprint, target.name, code)
        target.links.approve(identity, access)
        assert await self.ask(target) == 200
        return identity

    async def ask(self, target: Node, method: str = "GET", path: str = "/status") -> int:
        status, _ = await self.links.request(target.fingerprint, method, path, b"")
        return status

    async def fails(self, target: Node) -> str:
        with pytest.raises(LinkDown) as found:
            await self.ask(target)
        return found.value.reason

    def state(self) -> Any:
        return self.links.store.read()

    def keys(self) -> set[str]:
        return {path.stem for path in self.links.store.directory.glob("*.pem")}

    def proposals(self) -> list[tuple[str, Proposal]]:
        return [(k, p) for k, p in self.state().current().items() if p.state != "refused"]

    def two_way(self, other: Node) -> bool:
        return bool(self.state().two_way(other.fingerprint))


@asynccontextmanager
async def nodes(base: Path, *names: str) -> AsyncIterator[list[Node]]:
    found = [Node(base, name) for name in names]
    for node in found:
        await node.links.start(node.dispatch)
    try:
        yield found
    finally:
        for node in found:
            await node.links.close()


async def until(condition: Callable[[], bool], seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


def orphans(node: Node) -> set[str]:
    """Key files that nothing in the state uses."""
    state = node.state()
    used = {peer.identity for peer in state.peers.values()}
    used.add(state.listener.identity)
    return node.keys() - used


def test_a_one_way_link_with_control_becomes_two_way_at_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            assert not a.two_way(b)
            assert await a.links.share_back(b.fingerprint, "control") == "done"
            assert a.two_way(b)
            assert b.two_way(a)
            assert await b.ask(a, "POST", "/leases") == 200
            assert a.calls == [("POST", "/leases")]
            peer = b.state().peers[a.fingerprint]
            assert (peer.name, peer.access, peer.offer) == ("a", "control", "done")
            keys = b.keys()
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            assert b.keys() == keys
            assert await b.ask(a) == 200
            assert b.state().peers[a.fingerprint].access == "read"
            assert await b.ask(a, "POST", "/leases") == 403
            assert len(a.state().grants) == 1
            assert not orphans(a)
            assert not orphans(b)

    asyncio.run(scenario())


def test_two_links_made_by_hand_are_joined_without_new_keys(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            await b.pair(a, "read")
            assert not a.two_way(b)
            assert not b.two_way(a)
            keys = (a.keys(), b.keys())
            assert await a.links.share_back(b.fingerprint, "control") == "done"
            assert a.two_way(b)
            assert b.two_way(a)
            assert (a.keys(), b.keys()) == keys
            assert len(a.state().grants) == len(b.state().grants) == 1
            assert await b.ask(a, "POST", "/leases") == 200

    asyncio.run(scenario())


def test_a_reading_dashboard_can_only_propose_the_way_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once accepted it is completed without a request, as no dashboard may be open."""

    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            assert await a.links.share_back(b.fingerprint, "control") == "pending"
            assert not b.state().peers
            assert not a.state().grants
            ((key, found),) = b.proposals()
            assert (found.kind, found.machine, found.access, found.from_name) == (
                "offer",
                a.fingerprint,
                "control",
                "a",
            )
            assert await a.links.offer(b.fingerprint) == "pending"
            assert [k for k, _ in b.proposals()] == [key]
            b.links.approve_proposal(key, None)
            assert b.proposals()[0][1].state == "approved"
            assert not b.state().peers
            monkeypatch.setitem(protocol._OFFER_AGAIN_S, "pending", 0.0)
            before = list(b.calls)
            await until(lambda: a.two_way(b) and b.two_way(a))
            assert b.calls == before
            assert not b.proposals()
            assert await b.ask(a, "POST", "/leases") == 200

    caplog.set_level(logging.INFO, logger="ballastd.audit")
    asyncio.run(scenario())
    for result in ("proposed", "approved", "accepted", "done"):
        assert f"result={result}" in caplog.text


def test_a_refused_offer_is_not_repeated_until_the_user_asks_again(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            await a.links.share_back(b.fingerprint, "read")
            ((key, _),) = b.proposals()
            b.links.refuse_proposal(key)
            with pytest.raises(LinkError, match="not waiting"):
                b.links.approve_proposal(key, None)
            assert await a.links.offer(b.fingerprint) == "none"
            assert not b.proposals()
            assert a.state().peers[b.fingerprint].offer_access is None
            assert await a.links.share_back(b.fingerprint, "read") == "pending"
            assert len(b.proposals()) == 1

    asyncio.run(scenario())


def test_an_old_machine_needs_an_update_and_the_link_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            with monkeypatch.context() as old:
                old.setattr(protocol, "message", lambda method, path: None)
                assert await a.links.share_back(b.fingerprint, "control") == "needs_update"
                assert await a.ask(b) == 200
                assert b.calls[-1] == ("GET", "/status")
                assert not b.state().peers
                assert await a.links.unlink(b.fingerprint) is False
            assert not a.state().peers
            await a.pair(b, "control")
            with monkeypatch.context() as old:
                old.setattr(protocol, "message", lambda method, path: None)
                await a.links.share_back(b.fingerprint, "control")
            a.links.offered[b.fingerprint] = time.monotonic()
            assert await a.ask(b) == 200
            assert a.state().peers[b.fingerprint].offer == "needs_update"
            a.links.offered[b.fingerprint] = time.monotonic() - 3601
            assert await a.ask(b) == 200
            await until(lambda: a.two_way(b))

    asyncio.run(scenario())


def test_a_new_pairing_offers_the_way_back_once_it_is_approved(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            code = b.links.store.invite()[1]
            identity = await a.links.connect(b.address, b.fingerprint, "b", code, share_back="read")
            await asyncio.sleep(0.1)
            assert a.state().peers[b.fingerprint].offer == "pending"
            assert not b.proposals()
            b.links.approve(identity, "control")
            await until(lambda: a.two_way(b) and b.two_way(a))

    asyncio.run(scenario())


def test_either_side_revokes_alone_and_can_be_let_in_again(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            key = await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            b.links.revoke(key)
            assert await a.fails(b) == "refused"
            assert await b.ask(a) == 200
            peer = b.state().peers[a.fingerprint]
            assert (peer.offer, peer.renew) == ("none", True)
            old = peer.identity
            a.links.revoke(next(iter(a.state().grants)))
            assert await b.fails(a) == "refused"
            code = b.links.store.invite()[1]
            identity = await a.links.connect(b.address, b.fingerprint, "b", code, replace=True)
            b.links.approve(identity, "control")
            assert await a.links.share_back(b.fingerprint, "control") == "done"
            assert b.state().peers[a.fingerprint].identity == old
            assert await b.ask(a) == 200
            assert not orphans(b)

    asyncio.run(scenario())


def test_a_new_key_is_made_only_when_it_is_asked_for(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            first = b.state().peers[a.fingerprint].identity
            a.links.revoke(first)
            assert await b.fails(a) == "refused"
            assert a.state().peers[b.fingerprint].renew
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            second = b.state().peers[a.fingerprint].identity
            assert second != first
            assert set(a.state().grants) == {second}
            assert await b.ask(a) == 200
            assert not orphans(b)
            assert not a.state().peers[b.fingerprint].renew

    asyncio.run(scenario())


@pytest.mark.parametrize("who", [0, 1])
def test_unlinking_removes_both_directions_and_tells_the_other(tmp_path: Path, who: int) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as pair:
            a, b = pair
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            a.links.set_preference(b.fingerprint, "prefer")
            here, there = pair[who], pair[1 - who]
            assert await here.links.unlink(there.fingerprint) is True
            for node in pair:
                state = node.state()
                assert (state.peers, state.grants, state.preferences) == ({}, {}, {})
                assert node.keys() == {node.fingerprint}
            with pytest.raises(LinkError, match="unknown machine"):
                await here.links.unlink(there.fingerprint)

    asyncio.run(scenario())


def test_a_machine_that_is_off_cannot_be_told_and_is_locked_out_all_the_same(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            a.lose(b)
            assert await a.links.unlink(b.fingerprint) is False
            assert not a.state().grants
            assert a.keys() == {a.fingerprint}
            assert await b.fails(a) == "refused"
            assert a.calls == []

    asyncio.run(scenario())


def test_an_unlink_removes_only_what_belongs_to_who_said_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            await c.pair(b, "read")
            assert await c.links.unlink(b.fingerprint) is True
            assert b.two_way(a)
            assert len(b.state().grants) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("who", [0, 1])
def test_unlinking_also_ends_two_links_that_were_made_by_hand(tmp_path: Path, who: int) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            await b.pair(a, "control")
            await c.pair(a, "read")
            await c.pair(b, "read")
            here, there = (a, b) if who == 0 else (b, a)
            assert await here.links.unlink(there.fingerprint) is True
            for node in (a, b):
                assert not node.state().peers
                assert len(node.state().grants) == 1
                assert node.keys() == {node.fingerprint}
                assert await c.ask(node) == 200

    asyncio.run(scenario())


def test_an_unlinked_machine_cannot_name_the_key_of_another(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            other = await c.pair(a, "control")
            own = await b.pair(a, "control")
            proof = b.links.store.prove(own, "unlinked", other, a.fingerprint)
            lie = protocol._Result(state="unlinked", key=other, proof=proof)
            a.links._drop_key_of(b.fingerprint, lie)
            assert set(a.state().grants) == {other, own}

    asyncio.run(scenario())


def test_a_key_that_nothing_ties_to_a_machine_is_reported_if_it_cannot_be_told(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            await b.pair(a, "control")
            a.lose(b)
            assert await a.links.unlink(b.fingerprint) is False
            assert a.links.untied() == 1

    asyncio.run(scenario())


def test_revoking_a_key_of_unknown_owner_takes_back_what_is_still_offered(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            key = await b.pair(a, "control")
            assert await a.links.share_back(b.fingerprint, "control") == "pending"
            a.links.revoke(key)
            ((proposal, _),) = b.proposals()
            b.links.approve_proposal(proposal, None)
            assert await a.ask(b) == 200
            assert await a.links.offer(b.fingerprint) == "none"
            assert not a.state().grants
            assert await b.fails(a) == "refused"

    asyncio.run(scenario())


def test_a_suggestion_that_changes_is_another_one(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            await a.links.share_back(b.fingerprint, "read")
            ((seen, _),) = b.proposals()
            await a.links.share_back(b.fingerprint, "read")
            assert [key for key, _ in b.proposals()] == [seen]
            await a.links.share_back(b.fingerprint, "control")
            ((now, found),) = b.proposals()
            assert (now != seen, found.access) == (True, "control")
            with pytest.raises(LinkError, match="not waiting"):
                b.links.approve_proposal(seen, None)

    asyncio.run(scenario())


def test_another_machine_at_an_old_address_does_not_hide_the_route_that_works(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            with a.links.store.edit() as state:
                peer = state.peers[b.fingerprint]
                peer.host, peer.port = c.address.host, c.address.port
                peer.routes = [b.address]
            a.links._forget(b.fingerprint)
            assert await a.ask(b) == 200

    asyncio.run(scenario())


async def introducing(a: Node, b: Node, c: Node) -> tuple[Node, Node]:
    """``a`` linked both ways with the other two, which then get its suggestion. Gives the one
    that redeems and the one where the code is redeemed."""
    for other in (b, c):
        await a.pair(other, "control")
        assert await a.links.share_back(other.fingerprint, "control") == "done"
    sent, failed = await a.links.introduce(b.fingerprint, c.fingerprint)
    assert (sorted(sent), failed) == (sorted([b.fingerprint, c.fingerprint]), [])
    low, high = sorted((b, c), key=lambda node: node.fingerprint)
    return low, high


def code_of(low: Node) -> str:
    ((_, found),) = low.proposals()
    assert found.code
    return str(found.code)


@pytest.mark.parametrize("first", [0, 1])
def test_two_machines_link_once_both_have_approved(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, first: int
) -> None:
    async def scenario() -> str:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            low, high = await introducing(a, b, c)
            code = code_of(low)
            ((_, stored),) = high.proposals()
            assert (stored.code, stored.code_hash) == ("", digest(code.encode()))
            assert code not in high.links.store.path.read_text()
            pair = (low, high)
            chosen: tuple[Access, Access] = ("control", "read")
            early, late = pair[first], pair[1 - first]
            early.links.approve_proposal(early.proposals()[0][0], chosen[first])
            await asyncio.sleep(0.2)
            assert not low.two_way(high)
            assert not high.two_way(low)
            assert high.fingerprint not in low.state().peers
            late.links.approve_proposal(late.proposals()[0][0], chosen[1 - first])
            await until(lambda: low.two_way(high) and high.two_way(low))
            assert low.state().peers[high.fingerprint].access == "read"
            assert high.state().peers[low.fingerprint].access == "control"
            assert await low.ask(high) == 200
            assert await high.ask(low, "POST", "/leases") == 200
            assert await low.ask(high, "POST", "/leases") == 403
            for node, other in ((low, high), (high, low)):
                assert not node.proposals()
                assert not orphans(node)
                grants = [g for g in node.state().grants.values() if g.machine == other.fingerprint]
                assert [g.introduced_by for g in grants] == ["a"]
            with pytest.raises(LinkError, match="invalid or expired"):
                high.links.store.enroll(code, low.links.store.certificate(low.fingerprint))
            return code

    caplog.set_level(logging.DEBUG)
    code = asyncio.run(scenario())
    assert code not in caplog.text
    assert "event=link.introduce" in caplog.text


def test_a_refused_introduction_links_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            low, high = await introducing(a, b, c)
            high.links.refuse_proposal(high.proposals()[0][0])
            low.links.approve_proposal(low.proposals()[0][0], "control")
            await asyncio.sleep(0.2)
            assert high.fingerprint not in low.state().peers
            assert low.fingerprint not in high.state().peers
            assert len(high.state().grants) == 1
            await until(lambda: not orphans(low))

    asyncio.run(scenario())


def test_an_expired_introduction_can_neither_be_approved_nor_redeemed(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            low, high = await introducing(a, b, c)
            code = code_of(low)
            ((key, _),) = high.proposals()
            high.links.approve_proposal(key, "control")
            with high.links.store.edit() as state:
                state.proposals[key].expires = 1
            assert not high.state().introduced()
            with pytest.raises(LinkError, match="invalid or expired"):
                high.links.store.enroll(code, low.links.store.certificate(low.fingerprint))
            with pytest.raises(LinkError, match="not waiting"):
                high.links.approve_proposal(key, "control")

    asyncio.run(scenario())


def test_the_introducer_cannot_get_in_with_the_code(tmp_path: Path) -> None:
    async def redeem(a: Node, high: Node, code: str, identity: str, proof: str) -> int:
        certificate = a.links.store.certificate(identity)
        content = protocol._Enroll(invite=code, certificate=certificate, proof=proof)
        reply, _ = await protocol._talk(
            *await protocol._reach(high.address, high.fingerprint, protocol._anonymous(), 2),
            content,
        )
        return reply.status

    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            low, high = await introducing(a, b, c)
            code = code_of(low)
            identity, _ = a.links.store.generate("impostor")
            proof = a.links.store.prove(a.fingerprint, "enroll", identity, high.fingerprint)
            with pytest.raises(LinkDown):
                await redeem(a, high, code, identity, proof)
            ((key, _),) = high.proposals()
            high.links.approve_proposal(key, "control")
            for forged in ("", proof):
                with pytest.raises(LinkDown):
                    await redeem(a, high, code, identity, forged)
            assert identity not in high.state().grants
            assert high.proposals()
            low.links.approve_proposal(low.proposals()[0][0], "read")
            await until(lambda: high.two_way(low))

    asyncio.run(scenario())


def test_only_a_two_way_controlling_machine_can_introduce(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c", "d") as (a, b, c, d):
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            await a.pair(c, "control")
            with pytest.raises(LinkError, match="both ways"):
                await a.links.introduce(b.fingerprint, c.fingerprint)
            with pytest.raises(LinkError, match="both ways"):
                await a.links.introduce(b.fingerprint, b.fingerprint)
            await d.pair(b, "control")
            content = protocol._Introduce(
                certificate=c.links.store.certificate(c.fingerprint),
                addresses=[c.address],
                name="c",
                code="x" * 40,
            )
            peer = d.state().peers[b.fingerprint]
            reply = await d.links._message(b.fingerprint, peer, "/link/introduce", content)
            assert json.loads(reply.body) == {"state": "not_two_way"}
            assert not b.proposals()

    asyncio.run(scenario())


def test_suggestions_are_bounded(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            maker = Store(tmp_path / "others")
            states = []
            for number in range(10):
                _, pem = maker.generate(f"m{number}")
                content = protocol._Introduce(
                    certificate=pem,
                    addresses=[Address(host="127.0.0.1", port=1 + number)],
                    name="m",
                    code="y" * 40,
                )
                peer = a.state().peers[b.fingerprint]
                reply = await a.links._message(b.fingerprint, peer, "/link/introduce", content)
                states.append(json.loads(reply.body)["state"])
            assert states == ["proposed"] * 8 + ["full"] * 2
            assert len(b.proposals()) == 8

    asyncio.run(scenario())


def authority() -> str:
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "issuer")])
    now = datetime.now(UTC)
    found = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(private, hashes.SHA256())
    )
    return found.public_bytes(serialization.Encoding.PEM).decode()


def test_hostile_offers_change_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            peer = a.state().peers[b.fingerprint]
            own = a.links.store.certificate(a.fingerprint)
            proof = a.links.store.prove(a.fingerprint, "offer", peer.identity, b.fingerprint)
            good: dict[str, Any] = {
                "certificate": own,
                "addresses": [a.address.model_dump()],
                "access": "control",
                "name": "a",
                "proof": proof,
            }
            address = a.address.model_dump()
            cases: list[dict[str, Any]] = [
                {"certificate": "x" * 5000},
                {"certificate": authority()},
                {"certificate": own + own},
                {"certificate": "nonsense"},
                {"name": "a\nb"},
                {"name": "n" * 81},
                {"addresses": [address] * 9},
                {"addresses": []},
                {"addresses": [{"host": "0.0.0.0", "port": 1}]},
                {"addresses": [{"host": "a b", "port": 1}]},
                {"addresses": [{"host": "x", "port": 70000}]},
                {"proof": "AAAA"},
                {"proof": "not base64!"},
                {"certificate": c.links.store.certificate(c.fingerprint)},
                {"access": "admin"},
                {"more": 1},
            ]
            for change in cases:
                request = protocol._Request(
                    method="POST", path="/link/offer", body=json.dumps({**good, **change})
                )
                reply = await a.links._send(b.fingerprint, peer, "read", request)
                assert reply.status != 200 or json.loads(reply.body) == {"state": "conflict"}, (
                    change
                )
                assert not b.state().peers, change
                assert not b.proposals(), change
                assert [g.machine for g in b.state().grants.values()] == [None], change
            assert b.keys() == {b.fingerprint}
            request = protocol._Request(method="POST", path="/link/offer", body=json.dumps(good))
            reply = await a.links._send(b.fingerprint, peer, "read", request)
            assert json.loads(reply.body)["state"] == "accepted"
            assert b.calls == [("GET", "/status")]

    asyncio.run(scenario())


def test_an_offer_cannot_repoint_the_link_to_another_machine(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "b", "c", "m") as (b, c, m):
            await b.pair(c, "control")
            await m.pair(b, "control")
            before = b.state().peers[c.fingerprint]
            keys = b.keys()
            peer = m.state().peers[b.fingerprint]
            content = protocol._Offer(
                certificate=c.links.store.certificate(c.fingerprint),
                addresses=[m.address],
                access="control",
                name="c",
                proof=m.links.store.prove(m.fingerprint, "offer", peer.identity, b.fingerprint),
                renew=True,
            )
            reply = await m.links._message(b.fingerprint, peer, "/link/offer", content)
            assert json.loads(reply.body) == {"state": "conflict"}
            assert b.state().peers[c.fingerprint] == before
            assert b.keys() == keys
            assert await b.ask(c) == 200

    asyncio.run(scenario())


def test_pairing_again_retires_the_older_key_of_the_same_machine(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            await a.links.share_back(b.fingerprint, "control")
            code = b.links.store.invite()[1]
            second = await a.links.connect(b.address, b.fingerprint, "b", code, replace=True)
            b.links.approve(second, "control")
            assert await a.links.share_back(b.fingerprint, "control") == "done"
            assert {k: g.machine for k, g in b.state().grants.items()} == {second: a.fingerprint}
            assert await a.ask(b) == 200
            assert await b.ask(a) == 200

    asyncio.run(scenario())


def test_the_first_route_that_answers_is_used_and_the_others_stand_by(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            dead, stranger = dead_address(), c.address
            with a.links.store.edit() as state:
                peer = state.peers[b.fingerprint]
                peer.host, peer.port = dead.host, dead.port
                peer.routes = [b.address, stranger]
            a.links._forget(b.fingerprint)
            b.calls.clear()
            assert await a.ask(b, "POST", "/leases") == 200
            assert b.calls == [("POST", "/leases")]
            peer = a.state().peers[b.fingerprint]
            found = a.links.routes(b.fingerprint, peer)
            assert [route["state"] for route in found] == ["offline", "in_use", "unknown"]
            assert [route["kind"] for route in found] == ["loopback"] * 3
            a.links.probe()
            await until(lambda: len(a.links.seen) == 3 and not a.links.background)
            found = a.links.routes(b.fingerprint, peer)
            assert [route["state"] for route in found] == ["offline", "in_use", "offline"]
            assert found[1]["latency_ms"] > 0
            probed = dict(a.links.probed)
            a.links.probe()
            assert a.links.probed == probed
            assert await a.ask(b) == 200
            a.lose(b)
            assert await a.fails(b) == "not_running"

    asyncio.run(scenario())


def test_only_a_machine_that_asks_after_it_fell_silent_is_blocked_from_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def silent(*_: object) -> None:
        raise LinkDown("unreachable")

    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            (key,) = a.state().grants
            real = protocol._reach

            async def blocked(address: Address, fingerprint: str, *more: Any) -> Any:
                if fingerprint == b.fingerprint:
                    await silent()
                return await real(address, fingerprint, *more)

            assert await b.ask(a) == 200
            assert await a.ask(b) == 200
            with monkeypatch.context() as patch:
                patch.setattr(protocol, "_reach", blocked)
                assert await a.fails(b) == "unreachable"
                assert await a.fails(b) == "unreachable"
                await asyncio.sleep(0.05)
                assert await b.ask(a) == 200
                assert await a.fails(b) == "one_way"
                assert a.links.trouble[b.fingerprint] == "one_way"
                a.links.silent[b.fingerprint] -= 2 * protocol._HEARD_LATELY_S
                a.links.heard[key] -= protocol._HEARD_LATELY_S
                assert await a.fails(b) == "unreachable"
            assert await a.ask(b) == 200
            assert not a.links.silent

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("first", "says"), [("unreachable", "unreachable"), ("not_running", "not_running")]
)
def test_when_the_time_is_up_the_routes_that_failed_say_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: Trouble, says: str
) -> None:
    reasons: list[Trouble] = []

    async def dropped(*_: object) -> None:
        await asyncio.sleep(0.4)
        raise LinkDown(reasons.pop(0) if reasons else "unreachable")

    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            with a.links.store.edit() as state:
                state.peers[b.fingerprint].routes = [
                    Address(host="127.0.0.1", port=port) for port in range(1, 8)
                ]
            reasons.append(first)
            monkeypatch.setattr(protocol, "READ_TIMEOUT_S", 1.4)
            monkeypatch.setattr(protocol, "_reach", dropped)
            assert await a.fails(b) == says

    asyncio.run(scenario())


def test_a_machine_that_connects_and_does_not_answer_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        over = asyncio.Event()

        async def hangs(*_: object) -> tuple[int, bytes]:
            await over.wait()
            return 200, b""

        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            b.instead = hangs
            monkeypatch.setattr(protocol, "READ_TIMEOUT_S", 1.0)
            assert await a.fails(b) == "slow"
            over.set()

    asyncio.run(scenario())


def test_an_offer_with_a_loopback_address_is_approved_only_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            with a.links.store.edit() as state:
                state.advertised = [Address(host="127.0.0.1", port=1), Address(host="::1", port=2)]
                state.advertised.append(Address(host="192.0.2.7", port=3))
            assert await a.links.share_back(b.fingerprint, "read") == "pending"
            ((key, _),) = b.proposals()
            b.links.approve_proposal(key, None)
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            peer = b.state().peers[a.fingerprint]
            assert (peer.host, len(peer.routes), len(peer.ways())) == ("192.0.2.7", 2, 1)
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            assert not b.proposals()

    asyncio.run(scenario())


def test_every_reason_has_its_words() -> None:
    assert set(_WHY) == set(_REPAIR) == set(get_args(Trouble))


@pytest.mark.parametrize(
    ("host", "used"),
    [("192.0.2.7", ["192.0.2.7", "198.51.100.7"]), ("127.0.0.1", None), ("localhost", None)],
)
def test_the_loopback_address_of_another_machine_is_no_way_to_it(
    host: str, used: list[str] | None
) -> None:
    further = ["127.0.0.1", "::1", "198.51.100.7"]
    peer = Peer(
        host=host,
        port=7435,
        identity="a" * 64,
        name="b",
        certificate="",
        routes=[Address(host=each, port=7435) for each in further],
    )
    assert [found.host for found in peer.ways()] == (used or [host, *further])


def test_another_machine_at_an_address_does_not_hide_the_other_routes(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            await a.pair(b, "control")
            with a.links.store.edit() as state:
                peer = state.peers[b.fingerprint]
                peer.host, peer.port = c.address.host, c.address.port
                peer.routes = [b.address]
            a.links._forget(b.fingerprint)
            assert await a.ask(b) == 200
            found = a.links.routes(b.fingerprint, a.state().peers[b.fingerprint])
            assert [route["state"] for route in found] == ["offline", "in_use"]

    asyncio.run(scenario())


@pytest.mark.parametrize("within_s", [0.0, 0.2])
def test_a_request_that_hangs_does_not_keep_the_listener(tmp_path: Path, within_s: float) -> None:
    async def scenario() -> None:
        inside = asyncio.Event()

        async def hangs(*_: object) -> tuple[int, bytes]:
            inside.set()
            await asyncio.Event().wait()
            return 200, b"{}"

        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            b.instead = hangs
            asked = asyncio.ensure_future(a.ask(b, "POST", "/leases"))
            await inside.wait()
            async with asyncio.timeout(10):
                await b.links.close(within_s)
            with pytest.raises(LinkDown):
                await asked

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["drops", "hangs"])
def test_a_change_is_never_sent_again_over_another_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            with a.links.store.edit() as state:
                state.peers[b.fingerprint].routes = [Address(host="localhost", port=b.address.port)]
            delivered: list[str] = []

            async def failing(method: str, path: str, *_: object) -> tuple[int, bytes]:
                delivered.append(path)
                if fault == "drops":
                    raise RuntimeError
                await asyncio.sleep(0.5)
                return 200, b"{}"

            b.instead = failing
            monkeypatch.setattr(protocol, "CONTROL_TIMEOUT_S", 0.2)
            with pytest.raises(LinkDown):
                await a.ask(b, "POST", "/leases")
            await asyncio.sleep(0.6)
            assert delivered == ["/leases"]

    asyncio.run(scenario())


def test_a_link_message_reaches_no_http_operation(tmp_path: Path) -> None:
    for path in ("/link/offer", "/link/introduce", "/link/unlink"):
        assert operation("POST", path) is None
        assert message("POST", path)
        assert message("GET", path) is None
    assert message("POST", "/links/invitation") is None

    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            b.calls.clear()
            with pytest.raises(LinkError, match="unknown operation"):
                await a.links.request(b.fingerprint, "POST", "/link/unlink", b"{}")
            assert not b.calls

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("host", "kind"),
    [
        ("127.0.0.1", "loopback"),
        ("::1", "loopback"),
        ("localhost", "loopback"),
        (".".join(("100", "100", "0", "1")), "tailscale"),
        ("".join(("[fd7a:", "115c:a1e0::1]")), "tailscale"),
        ("box.example.ts.net", "tailscale"),
        (".".join(("192", "168", "1", "2")), "lan"),
        ("".join(("fe80", "::1%eth0")), "lan"),
        ("studio.local", "lan"),
        ("8.8.8.8", "direct"),
        ("studio.example.org", "direct"),
    ],
)
def test_addresses_are_told_apart(host: str, kind: str) -> None:
    assert classify(host) == kind


def test_a_state_of_0_5_2_is_read_and_written_as_it_was(tmp_path: Path) -> None:
    store = Store(tmp_path / "links")
    identity, pem = store.generate("a")
    old = {
        "listener": {"host": "127.0.0.1", "port": 7435, "identity": identity},
        "invite_hash": "",
        "expires": 0,
        "grants": {identity: {"certificate": pem, "access": None, "expires": 9e9}},
        "peers": {
            identity: {
                "host": "127.0.0.1",
                "port": 7435,
                "identity": identity,
                "name": "a",
                "certificate": pem,
                "access": "read",
            }
        },
    }
    store.path.write_text(json.dumps(old))
    store.path.chmod(0o600)
    with store.edit() as state:
        state.grants[identity].access = "read"
    written = json.loads(store.path.read_text())
    assert set(written) == {"listener", "grants", "peers"}
    assert set(written["grants"][identity]) == {"certificate", "access", "expires"}
    assert set(written["peers"][identity]) == {
        "host",
        "port",
        "identity",
        "name",
        "certificate",
    }


def test_the_command_line_shares_back_introduces_and_unlinks(tmp_path: Path) -> None:
    def cli(node: Node, *args: str) -> str:
        result = CliRunner().invoke(link, ["--directory", str(node.links.store.directory), *args])
        assert result.exit_code == 0, (result.output, result.exception)
        return result.output

    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b", "c") as (a, b, c):
            run = asyncio.to_thread
            await a.pair(b, "read")
            assert "Pending" in await run(cli, a, "share-back", b.fingerprint, "--control")
            listed = await run(cli, b, "proposals")
            key = listed.split()[0]
            assert f"offer {a.fingerprint} waiting " in listed
            assert "asks control" in listed
            assert "Approved" in await run(cli, b, "accept", key)
            assert "now sees" in await run(cli, a, "share-back", b.fingerprint, "--control")
            a.links.approve(next(iter(a.state().grants)), "control")
            assert await a.ask(b) == 200
            await run(cli, b, "approve", next(iter(b.state().grants)), "--control")
            assert await a.ask(b) == 200
            await a.pair(c, "control")
            await run(cli, a, "share-back", c.fingerprint, "--control")
            assert await c.ask(a) == 200
            said = await run(cli, a, "introduce", b.fingerprint, c.fingerprint)
            assert said.count("Suggested to") == 2
            assert "was told" in await run(cli, a, "unlink", b.fingerprint)
            assert a.fingerprint not in b.state().peers

    asyncio.run(scenario())


def named(store: Store, name: str) -> None:
    with store.edit() as state:
        state.preferences[name] = "prefer"


def files(store: Store) -> set[str]:
    return {found.name for found in store.directory.iterdir()}


@pytest.fixture
def busy_file(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Lets the next replacements fail as on Windows while somebody has the file open."""

    def fail(times: int) -> None:
        left = [times]
        real = Path.replace

        def replace(self: Path, target: Path) -> Path:
            if left[0]:
                left[0] -= 1
                raise PermissionError(13, "Access is denied")
            return real(self, target)

        monkeypatch.setattr(Path, "replace", replace)

    return fail


def test_a_change_waits_until_a_reader_lets_go_of_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy_file: Callable[[int], None]
) -> None:
    store = Store(tmp_path / "links")
    named(store, "first")
    monkeypatch.setattr(storage, "_files_block", lambda: True)
    busy_file(3)
    named(store, "second")
    assert set(store.read().preferences) == {"first", "second"}
    assert files(store) == {"links.json", "lock"}


def test_a_change_that_cannot_be_saved_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy_file: Callable[[int], None]
) -> None:
    store = Store(tmp_path / "links")
    named(store, "first")
    monkeypatch.setattr(storage, "_PATIENCE_S", 0.1)
    monkeypatch.setattr(storage, "_files_block", lambda: True)
    busy_file(1000)
    with pytest.raises(LinkError, match="so nothing was changed"):
        named(store, "second")
    assert set(store.read().preferences) == {"first"}
    assert files(store) == {"links.json", "lock"}


def test_a_refusal_is_not_repeated_where_an_open_file_can_be_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy_file: Callable[[int], None]
) -> None:
    store = Store(tmp_path / "links")
    monkeypatch.setattr(storage, "_files_block", lambda: False)
    busy_file(1)
    with pytest.raises(PermissionError):
        named(store, "first")
    assert files(store) == {"lock"}


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to replace an open file")
@pytest.mark.parametrize("lets_go", [True, False])
def test_an_open_reader_on_windows(tmp_path: Path, lets_go: bool) -> None:
    store = Store(tmp_path / "links")
    named(store, "first")
    reader = store.path.open("rb")
    closing = threading.Timer(0.3, reader.close)
    try:
        if lets_go:
            closing.start()
            named(store, "second")
        else:
            with pytest.raises(LinkError, match="so nothing was changed"):
                named(store, "second")
    finally:
        reader.close()
        closing.cancel()
    assert set(store.read().preferences) == ({"first", "second"} if lets_go else {"first"})
    assert files(store) == {"links.json", "lock"}


def test_readers_and_writers_of_one_file_do_not_fail_each_other(tmp_path: Path) -> None:
    """The readers pause as every real one does. On Windows a file that is open without a break
    cannot be replaced at all, however long one waits."""
    store, other = Store(tmp_path / "links"), Store(tmp_path / "links")
    named(store, "0")
    done, problems, seen = threading.Event(), list[Exception](), [0, 0]

    def look(which: int) -> None:
        try:
            while not done.is_set():
                if not other.read().preferences:
                    raise ValueError("the file was gone for a moment")
                seen[which] += 1
                time.sleep(0.005)
        except (OSError, ValueError) as exc:
            problems.append(exc)

    readers = [threading.Thread(target=look, args=(n,)) for n in range(2)]
    for reader in readers:
        reader.start()
    try:
        for n in range(1, 150):
            named(store, str(n))
    finally:
        done.set()
        for reader in readers:
            reader.join()
    assert not problems, repr(problems[0])
    assert all(seen)
    assert len(store.read().preferences) == 150
    assert files(store) == {"links.json", "lock"}


@pytest.mark.parametrize("chosen", [False, True])
def test_the_command_line_offers_the_display_name_and_renames_unless_the_user_chose(
    tmp_path: Path, chosen: bool
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            if chosen:
                await b.pair(a, "control")
            a.links.name = "old-hostname"
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            before = "a" if chosen else "old-hostname"
            assert b.state().peers[a.fingerprint].name == before
            directory = a.links.store.directory
            (directory.parent / "ballastd.toml").write_text(CONFIG, encoding="utf-8")
            for name in ("Studio computer", platform.node()):
                result = await asyncio.to_thread(
                    CliRunner().invoke,
                    link,
                    ["--directory", str(directory), "share-back", b.fingerprint],
                )
                assert "now sees" in result.output, result.output
                assert b.state().peers[a.fingerprint].name == ("a" if chosen else name)
                (directory.parent / "ballastd.toml").unlink(missing_ok=True)

    asyncio.run(scenario())


def test_a_listener_is_needed_for_the_way_back(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "b") as (b,):
            a = Links(tmp_path / "a", "a")
            await a.start(b.dispatch)
            try:
                code = b.links.store.invite()[1]
                identity = await a.connect(b.address, b.fingerprint, "b", code)
                b.links.approve(identity, "control")
                with pytest.raises(LinkError, match="name the address"):
                    await a.share_back(b.fingerprint, "read")
                with socket.socket() as taken:
                    taken.bind(("127.0.0.1", 0))
                    taken.listen()
                    busy = Address(host="127.0.0.1", port=taken.getsockname()[1])
                    with pytest.raises(LinkError, match="port free"):
                        await a.share_back(b.fingerprint, "read", busy)
                assert a.store.read().listener is None
                assert not a.store.read().advertised
                assert await a.share_back(b.fingerprint, "read", free_address()) == "done"
                status, _ = await b.links.request(a.fingerprint, "GET", "/status", b"")
                assert status == 200
            finally:
                await a.close()

    asyncio.run(scenario())


def test_a_listener_loads_keys_that_were_added_after_it_started(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "control")
            identity, pem = b.links.store.generate("late")
            with a.links.store.edit() as state:
                state.grants[identity] = Grant(certificate=pem, access="read", expires=0)
            with b.links.store.edit() as state:
                peer = state.peers.get(a.fingerprint)
                assert peer is None
                state.peers[a.fingerprint] = Peer(
                    host=a.address.host,
                    port=a.address.port,
                    identity=identity,
                    name="a",
                    certificate=a.links.store.certificate(a.fingerprint),
                )
            assert await b.ask(a) == 200

    asyncio.run(scenario())


def test_a_suggestion_stays_the_same_when_it_is_offered_again_under_another_name(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            assert await a.links.share_back(b.fingerprint, "control") == "pending"
            ((key, shown),) = b.state().proposals.items()
            a.links.name = "another"
            assert await a.links.offer(b.fingerprint) == "pending"
            assert b.state().proposals == {key: shown}
            b.links.approve_proposal(key, None)
            assert await a.links.offer(b.fingerprint) == "done"
            assert b.state().peers[a.fingerprint].name == "a"

    asyncio.run(scenario())


def test_what_was_approved_is_not_asked_a_second_time(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            await a.links.share_back(b.fingerprint, "read")
            b.links.approve_proposal(next(iter(b.state().proposals)), None)
            assert await a.links.offer(b.fingerprint) == "done"
            assert await a.links.share_back(b.fingerprint, "read") == "done"
            assert not b.state().proposals
            assert await a.links.share_back(b.fingerprint, "control") == "pending"
            assert b.state().peers[a.fingerprint].access == "read"

    asyncio.run(scenario())


def test_an_approval_given_while_an_offer_arrives_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with nodes(tmp_path, "a", "b") as (a, b):
            await a.pair(b, "read")
            assert await a.links.share_back(b.fingerprint, "control") == "pending"
            propose = b.links._propose

            def late(*args: Any) -> Any:
                b.links.approve_proposal(next(iter(b.state().proposals)), None)
                return propose(*args)

            monkeypatch.setattr(b.links, "_propose", late)
            assert await a.links.offer(b.fingerprint) == "pending"
            assert [found.state for found in b.state().proposals.values()] == ["approved"]
            assert await a.links.offer(b.fingerprint) == "done"
            assert a.two_way(b)

    asyncio.run(scenario())
