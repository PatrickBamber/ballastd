"""Real TLS between isolated loopback endpoints, with no production services."""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
from pathlib import Path

import pytest
from click.testing import CliRunner

from ballastd.link_store import Address
from ballastd.links import LinkError, Links, link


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


def test_pairing_lifecycle(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def exercise() -> None:
        target = Links(tmp_path / "target")
        dashboard = Links(tmp_path / "dashboard")
        directory = target.store.directory
        local = dashboard.store.directory
        address = _listen(directory)
        fingerprint = target.fingerprint
        calls: list[tuple[str, str, bytes, str]] = []

        async def dispatch(method: str, path: str, body: bytes, access: str) -> tuple[int, bytes]:
            calls.append((method, path, body, access))
            return 200, b'{"ok":true}'

        async def request(path: str = "/status", method: str = "GET") -> int:
            status, _ = await dashboard.request(fingerprint, method, path, b"{}")
            return status

        await target.start(dispatch)
        try:
            code = _cli(directory, "invite").split()[-1]
            assert code not in target.store.path.read_text()
            with pytest.raises(LinkError, match="fingerprint"):
                await dashboard.connect(address, "0" * 64, "Peer", code)
            output = await asyncio.to_thread(
                _cli,
                local,
                "connect",
                address.host,
                str(address.port),
                "--name",
                "Peer",
                "--fingerprint",
                fingerprint,
                code=code + "\n",
            )
            assert code not in output
            identity = _cli(directory, "pending").strip()
            assert len(identity) == 64 and identity in output
            with pytest.raises((OSError, EOFError)):
                await Links(tmp_path / "third").connect(address, fingerprint, "Peer", code)
            with pytest.raises(LinkError):
                await request()
            assert not calls
            _cli(directory, "approve", identity)
            assert await request() == 200
            assert await request("/plan", "POST") == 200
            assert await request("/leases", "POST") == 403
            assert await request("/environments") == 403
            assert calls[-1] == ("POST", "/plan", b"{}", "read")
            _cli(directory, "approve", identity, "--control")
            assert await request("/leases", "POST") == 200
            assert calls[-1][-1] == "control"
            assert dashboard.peers() == [{"id": fingerprint, "access": "control", "name": "Peer"}]
            await target.close()
            await target.start(dispatch)
            _cli(directory, "approve", identity)
            assert await request("/drain", "POST") == 403
            assert dashboard.peers()[0]["access"] == "read"
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.load_verify_locations(
                cadata=dashboard.store.read().peers[fingerprint].certificate
            )
            context.load_cert_chain(dashboard.store.key(identity))
            reader, writer = await asyncio.open_connection(address.host, address.port, ssl=context)
            _cli(directory, "revoke", identity)
            message = b'{"method":"GET","path":"/status","body":""}'
            writer.write(len(message).to_bytes(4, "big") + message)
            await writer.drain()
            assert not await reader.read()
            writer.close()
            await writer.wait_closed()
            with pytest.raises(LinkError):
                await request()
            _cli(local, "disconnect", fingerprint)
            assert not dashboard.peers()
            assert not list(local.glob("*.pem"))
            assert code not in caplog.text
        finally:
            await target.close()

    caplog.set_level("INFO", logger="ballastd.audit")
    asyncio.run(exercise())


def test_expiry_and_private_key_isolation(tmp_path: Path) -> None:
    target = Links(tmp_path / "target")
    _listen(target.store.directory)
    first, first_cert = target.store.generate()
    second, _ = target.store.generate()
    assert first != second and target.fingerprint not in (first, second)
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
