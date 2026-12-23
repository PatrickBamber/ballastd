"""Real TLS between isolated loopback endpoints, with no production services."""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi import FastAPI

from ballastd import hostos
from ballastd.api.auth import AuthConfig
from ballastd.api.environments import MAX_BODY, Environments
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.link_scope import operation
from ballastd.link_store import Address
from ballastd.links import LinkError, Links, link
from tests.asgi import running
from tests.test_api import MUTATE, READ, make_config


def _cli(directory: Path, *args: str, code: str | None = None) -> str:
    result = CliRunner().invoke(link, ["--directory", str(directory), *args], input=code)
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def _listen(directory: Path) -> Address:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = Address(host="127.0.0.1", port=sock.getsockname()[1])
    _cli(directory, "listen", address.host, str(address.port))
    return address


Call = tuple[str, str, bytes, str]


class Pair:
    """A target and a dashboard, each with its own directory, and what reached the target."""

    def __init__(self, base: Path) -> None:
        self.target = Links(base / "target")
        self.dashboard = Links(base / "dashboard")
        self.directory = self.target.store.directory
        self.local = self.dashboard.store.directory
        self.address = _listen(self.directory)
        self.fingerprint = self.target.fingerprint
        self.calls: list[Call] = []
        self.answer = (200, b'{"ok":true}')

    async def dispatch(self, method: str, path: str, body: bytes, access: str) -> tuple[int, bytes]:
        self.calls.append((method, path, body, access))
        return self.answer

    async def invite(self) -> str:
        return _cli(self.directory, "invite").split()[-1]

    async def pair(self) -> str:
        """Everything but the approval; gives the fingerprint of the dashboard's key."""
        code = await self.invite()
        identity = await self.dashboard.connect(self.address, self.fingerprint, "Peer", code)
        assert _cli(self.directory, "pending").strip() == identity
        return identity

    async def request(self, path: str = "/status", method: str = "GET") -> int:
        status, _ = await self.dashboard.request(self.fingerprint, method, path, b"{}")
        return status


@asynccontextmanager
async def _pair(base: Path) -> AsyncIterator[Pair]:
    pair = Pair(base)
    await pair.target.start(pair.dispatch)
    try:
        yield pair
    finally:
        await pair.target.close()


def test_an_invitation_goes_only_to_the_pinned_target_and_works_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            code = await pair.invite()
            assert code not in pair.target.store.path.read_text()
            with pytest.raises(LinkError, match="fingerprint"):
                await pair.dashboard.connect(pair.address, "0" * 64, "Peer", code)
            assert pair.target.store.read().inviting()
            address = pair.address
            command = ("connect", address.host, str(address.port), "--name", "Peer")
            output = await asyncio.to_thread(
                _cli, pair.local, *command, "--fingerprint", pair.fingerprint, code=f"{code}\n"
            )
            assert code not in output
            assert _cli(pair.directory, "pending").strip() in output
            third = Links(tmp_path / "third")
            with pytest.raises((OSError, EOFError)):
                await third.connect(pair.address, pair.fingerprint, "Peer", code)
            assert not list(third.store.directory.glob("*.pem"))
            assert code not in caplog.text

    caplog.set_level("INFO", logger="ballastd.audit")
    asyncio.run(scenario())


def test_a_link_reads_by_default_and_changes_only_what_the_target_granted(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            identity = await pair.pair()
            with pytest.raises(LinkError):
                await pair.request()
            assert not pair.calls
            _cli(pair.directory, "approve", identity)
            assert await pair.request() == 200
            assert await pair.request("/plan", "POST") == 200
            assert await pair.request("/leases", "POST") == 403
            assert pair.calls[-1] == ("POST", "/plan", b"{}", "read")
            _cli(pair.directory, "approve", identity, "--control")
            assert await pair.request("/leases", "POST") == 200
            assert pair.calls[-1][-1] == "control"
            assert pair.dashboard.peers()[0]["access"] == "control"

    asyncio.run(scenario())


def test_a_grant_survives_a_restart_and_can_be_reduced(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            identity = await pair.pair()
            _cli(pair.directory, "approve", identity, "--control")
            await pair.target.close()
            await pair.target.start(pair.dispatch)
            assert await pair.request("/leases", "POST") == 200
            _cli(pair.directory, "approve", identity)
            assert await pair.request("/drain", "POST") == 403
            assert pair.dashboard.peers()[0]["access"] == "read"

    asyncio.run(scenario())


def test_revocation_also_ends_a_connection_that_is_already_open(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            identity = await pair.pair()
            _cli(pair.directory, "approve", identity)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            peer = pair.dashboard.store.read().peers[pair.fingerprint]
            context.load_verify_locations(cadata=peer.certificate)
            context.load_cert_chain(pair.dashboard.store.key(identity))
            reader, writer = await asyncio.open_connection(
                pair.address.host, pair.address.port, ssl=context
            )
            _cli(pair.directory, "revoke", identity)
            message = b'{"method":"GET","path":"/status","body":""}'
            writer.write(len(message).to_bytes(4, "big") + message)
            await writer.drain()
            assert not await reader.read()
            writer.close()
            await writer.wait_closed()
            with pytest.raises(LinkError):
                await pair.request()
            assert not pair.calls
            _cli(pair.local, "disconnect", pair.fingerprint)
            assert not pair.dashboard.peers()
            assert not list(pair.local.glob("*.pem"))

    asyncio.run(scenario())


def test_an_answer_counts_although_the_access_cannot_be_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            _cli(pair.directory, "approve", await pair.pair(), "--control")

            def refuse() -> None:
                raise BlockingIOError

            monkeypatch.setattr(pair.dashboard.store, "edit", refuse)
            assert await pair.request("/leases", "POST") == 200

    asyncio.run(scenario())


def test_nobody_without_a_key_is_heard_unless_there_is_an_invitation(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            reader, writer = await asyncio.open_connection(
                pair.address.host, pair.address.port, ssl=context
            )
            async with asyncio.timeout(2):
                assert not await reader.read()
            writer.close()

    asyncio.run(scenario())


def test_shutdown_waits_for_a_change_that_has_begun(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _pair(tmp_path) as pair:
            _cli(pair.directory, "approve", await pair.pair(), "--control")
            begun, go_on = asyncio.Event(), asyncio.Event()

            async def slow(method: str, path: str, body: bytes, access: str) -> tuple[int, bytes]:
                begun.set()
                await go_on.wait()
                return 200, b"{}"

            await pair.target.close()
            await pair.target.start(slow)
            change = asyncio.create_task(pair.request("/leases", "POST"))
            await begun.wait()
            closing = asyncio.create_task(pair.target.close())
            await asyncio.sleep(0.05)
            assert not closing.done()
            go_on.set()
            assert await change == 200
            await closing

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("method", "path", "scope"),
    [
        ("GET", "/status", "read"),
        ("GET", "/workloads/chat-1:a", "read"),
        ("POST", "/plan", "read"),
        ("POST", "/optimise/plan", "read"),
        ("POST", "/leases", "control"),
        ("POST", "/workloads/chat-1/stop", "control"),
        ("DELETE", "/leases/lease-1", "control"),
        ("GET", "/environments", None),
        ("GET", f"/environments/{'a' * 64}/status", None),
        ("POST", "/placement", None),
        ("POST", "/mcp", None),
        ("GET", "/doctor", None),
        ("GET", "/ui", None),
        ("GET", "/status?x=1", None),
        ("GET", "/workloads/a/b", None),
        ("GET", "/status\n", None),
        ("PUT", "/status", None),
    ],
)
def test_a_link_reaches_one_hop_and_only_listed_operations(
    method: str, path: str, scope: str | None
) -> None:
    assert operation(method, path) == scope


def test_approval_and_revocation_leave_a_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    directory = tmp_path / "target"
    identity = _pending(directory)
    for command, result in (("approve", "read"), ("revoke", "revoked")):
        _cli(directory, command, identity)
        assert f"event=link.pair peer={identity} result={result}" in caplog.text


def _pending(directory: Path) -> str:
    target = Links(directory)
    _listen(directory)
    _, certificate = Links(directory.parent / "other").store.generate()
    return target.store.enroll(target.store.invite()[1], certificate)


def test_windows_keeps_keys_inside_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hostos, "is_windows", lambda: True)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "me"))
    with pytest.raises(LinkError, match="user profile"):
        Links(tmp_path / "shared")
    assert not (tmp_path / "shared").exists()


def test_the_command_finds_the_directory_in_the_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "ballastd").mkdir()
    config = tmp_path / "ballastd" / "ballastd.toml"
    topology = files("ballastd").joinpath("demo.toml").read_text("utf-8")
    config.write_text(topology, "utf-8")
    assert CliRunner().invoke(link, ["listen", "--help"]).exit_code == 0
    refused = CliRunner().invoke(link, ["list"])
    assert refused.exit_code == 2
    assert "links_dir" in refused.output
    config.write_text(f'{topology}\n[api]\nlinks_dir = "links"\n', "utf-8")
    assert CliRunner().invoke(link, ["list"]).exit_code == 0
    assert (tmp_path / "ballastd" / "links").is_dir()


def _app(base: Path, auth: AuthConfig) -> FastAPI:
    config = make_config(base)
    api = config.api.model_copy(update={"links_dir": str(base / "links")})
    settings = ServerSettings(
        config=config.model_copy(update={"api": api}), driver="fake", auth=auth
    )
    return create_app(settings)


def test_two_daemons_show_and_change_only_what_both_sides_allow(tmp_path: Path) -> None:
    tokens = AuthConfig.from_tokens(read=[READ], mutate=[MUTATE])
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()

    async def scenario() -> None:
        target = Links(tmp_path / "two" / "links")
        dashboard = Links(tmp_path / "one" / "links")
        address = _listen(target.store.directory)
        async with (
            running(_app(tmp_path / "one", tokens)) as local,
            running(_app(tmp_path / "two", tokens)) as remote,
        ):
            code = target.store.invite()[1]
            identity = await dashboard.connect(address, target.fingerprint, "Two", code)
            _cli(target.store.directory, "approve", identity)
            base = f"/environments/{target.fingerprint}"
            reader = {"Authorization": f"Bearer {READ}"}
            holder = {"Authorization": f"Bearer {MUTATE}"}
            lease = {"workload": "small", "owner": "me"}
            assert (await local.request("GET", f"{base}/status")).status == 401
            seen = await local.request("GET", f"{base}/status", headers=reader)
            assert seen.status == 200
            for headers in (reader, holder):
                refused = await local.request("POST", f"{base}/leases", lease, headers=headers)
                assert refused.status == 403
            _cli(target.store.directory, "approve", identity, "--control")
            refused = await local.request("POST", f"{base}/leases", lease, headers=reader)
            assert refused.status == 403
            started = await local.request("POST", f"{base}/leases", lease, headers=holder)
            assert started.status == 201
            there = await remote.request("GET", "/leases", headers=reader)
            assert [found["owner"] for found in there.data] == ["me"]
            assert (await local.request("GET", "/leases", headers=reader)).data == []
            listed = await local.request("GET", "/environments", headers=reader)
            assert {found["access"] for found in listed.data["environments"]} == {"read"}
            large = dict(lease, owner="x" * MAX_BODY)
            too_large = await local.request("POST", f"{base}/leases", large, headers=holder)
            assert too_large.status == 413
            _cli(target.store.directory, "revoke", identity)
            gone = await local.request("GET", f"{base}/status", headers=reader)
            assert gone.status == 503

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [401, 100, 700])
def test_a_peer_cannot_sign_the_user_out_or_break_the_answer(tmp_path: Path, status: int) -> None:
    class Odd(Links):
        async def request(self, *_: object) -> tuple[int, bytes]:
            return status, b"{}"

    environments = Environments(FastAPI(), "One", Odd(tmp_path / "links"))
    found, _ = asyncio.run(environments.request("a" * 64, "GET", "/status", b""))
    assert found == 502


def test_expiry_and_private_key_isolation(tmp_path: Path) -> None:
    target = Links(tmp_path / "target")
    _listen(target.store.directory)
    first, first_cert = target.store.generate()
    second, _ = target.store.generate()
    assert len({first, second, target.fingerprint}) == 3
    _, code = target.store.invite()
    with target.store.edit() as state:
        state.expires = 1
    with pytest.raises(LinkError, match="expired"):
        target.store.enroll(code, first_cert)
    _, code = target.store.invite()
    target.store.enroll(code, first_cert)
    with target.store.edit() as state:
        state.grants[first].expires = 1
    assert not _cli(target.store.directory, "pending")
    result = CliRunner().invoke(
        link, ["--directory", str(target.store.directory), "approve", first]
    )
    assert result.exit_code != 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_refuses_unprotected_files(tmp_path: Path) -> None:
    directory = tmp_path / "links"
    directory.mkdir()
    directory.chmod(0o755)
    with pytest.raises(LinkError):
        Links(directory)
    directory.chmod(0o700)
    address = _listen(directory)
    assert address.host == "127.0.0.1"
    target = Links(directory)
    key = target.store.key(target.fingerprint)
    assert not key.stat().st_mode & 0o077
    key.chmod(0o644)
    with pytest.raises(LinkError):
        target.store.key(target.fingerprint)
