"""The listener of ``ballast link``: why it cannot bind, and that only one of it ever exists."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from ballastd.link_store import Address, Store
from ballastd.links import LinkError, Links, ListenerState
from tests.test_webui import NODE
from tests.test_webui_machines import HERE, links, settings, words

_UNAVAILABLE = (errno.EADDRNOTAVAIL, 10049)
_IN_USE = (errno.EADDRINUSE, 10048)


@pytest.fixture(autouse=True)
def _quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ballastd.links._RETRY_S", 0.02)


async def _handler(method: str, path: str, body: bytes, access: str) -> tuple[int, bytes]:
    return 200, b"{}"


def _socket(port: int = 0) -> socket.socket:
    sock = socket.socket()
    if os.name == "posix" and sys.platform != "cygwin":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    return sock


def _taken(port: int = 0) -> socket.socket:
    sock = _socket(port)
    sock.listen()
    return sock


def _configured(directory: Path) -> tuple[Links, int]:
    with _socket() as sock:
        port = int(sock.getsockname()[1])
    links = Links(directory)
    links.listen(Address(host="127.0.0.1", port=port))
    return links, port


def _retries() -> list[asyncio.Task[Any]]:
    found = []
    for task in asyncio.all_tasks():
        name = getattr(task.get_coro(), "__qualname__", "")
        if name == "Links._keep_trying" and not task.done():
            found.append(task)
    return found


def test_overlapping_reopens_leave_one_retry_and_none_after_close(tmp_path: Path) -> None:
    async def scenario() -> None:
        links, port = _configured(tmp_path)
        with _taken(port):
            await links.start(_handler)
            await asyncio.gather(links.reopen(), links.reopen(), links.reopen())
            await asyncio.sleep(0.05)
            assert len(_retries()) == 1
            await links.close()
        await asyncio.sleep(0.05)
        assert not _retries()

    asyncio.run(scenario())


def test_a_close_during_a_reopen_leaves_no_listening_socket(tmp_path: Path) -> None:
    async def scenario() -> None:
        links, port = _configured(tmp_path)
        await links.start(_handler)
        await asyncio.gather(links.reopen(), links.close())
        await asyncio.sleep(0.05)
        assert links.server is None
        _taken(port).close()

    asyncio.run(scenario())


def test_a_reopen_cancelled_as_it_begins_to_serve_leaks_no_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve = asyncio.Server._start_serving  # type: ignore[attr-defined]
    cancel: list[asyncio.Task[Any]] = []

    def serving(server: asyncio.Server) -> None:
        serve(server)
        while cancel:
            cancel.pop().cancel()

    monkeypatch.setattr(asyncio.Server, "_start_serving", serving)

    async def scenario() -> None:
        links, port = _configured(tmp_path)
        await links.start(_handler)
        task = asyncio.create_task(links.reopen())
        cancel.append(task)
        with pytest.raises(asyncio.CancelledError):
            await task
        await links.close()
        await asyncio.sleep(0.05)
        _taken(port).close()

    asyncio.run(scenario())


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "ballastd.links"]


async def _until(links: Links, state: str, tries: int = 0) -> ListenerState:
    async with asyncio.timeout(5):
        while links.listening.state != state or links.listening.tries < tries:
            await asyncio.sleep(0.01)
    return links.listening


def _elsewhere(directory: Path, host: str = "192.0.2.1") -> Links:
    links = Links(directory)
    links.listen(Address(host=host, port=7434))
    return links


def test_a_held_port_is_told_once_and_listening_again_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="ballastd.links")

    async def scenario() -> None:
        links, port = _configured(tmp_path)
        assert links.listening.state == "off"
        with _taken(port):
            await links.start(_handler)
            found = await _until(links, "retrying", tries=4)
            assert (found.reason, found.errno_name) == ("port_in_use", "EADDRINUSE")
            assert found.errno in _IN_USE
            assert found.since > 0
            assert not await links.reopen()
            (said,) = _warnings(caplog)
            assert "another program holds the port" in said
            assert f"127.0.0.1:{port}" in said
            assert f"errno {found.errno}" in said
        found = await _until(links, "open")
        assert (found.reason, found.errno, found.tries) == (None, None, 0)
        await asyncio.sleep(0.05)
        _, again = _warnings(caplog)
        assert again.startswith("listening for other machines again, after ")
        assert links.retry is None or links.retry.done()
        assert not _retries()
        await links.close()
        closed: str = links.listening.state
        assert closed == "closed"
        _taken(port).close()

    asyncio.run(scenario())


def test_an_address_that_is_not_here_keeps_its_error_number(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        links = _elsewhere(tmp_path)
        await links.start(_handler)
        found = await _until(links, "retrying", tries=3)
        assert (found.reason, found.errno_name) == ("address_unavailable", "EADDRNOTAVAIL")
        assert found.errno in _UNAVAILABLE
        (said,) = _warnings(caplog)
        assert "does not have the address now" in said
        assert "VPN" in said
        assert "192.0.2.1" not in repr(found)
        await links.close()

    asyncio.run(scenario())


def test_a_number_that_asyncio_dropped_is_found_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def swallowed(*_: object, **__: object) -> None:
        raise OSError("could not bind on any address out of [('192.0.2.1', 7434)]")

    monkeypatch.setattr(asyncio, "start_server", swallowed)

    async def scenario() -> None:
        links = _elsewhere(tmp_path)
        await links.start(_handler)
        found = links.listening
        assert (found.reason, found.errno_name) == ("address_unavailable", "EADDRNOTAVAIL")
        assert found.errno in _UNAVAILABLE
        assert f"errno {found.errno}" in _warnings(caplog)[0]
        await links.close()

    asyncio.run(scenario())


def test_a_new_reason_is_logged_again(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        links, port = _configured(tmp_path)
        with _taken(port):
            await links.start(_handler)
            links.listen(Address(host="192.0.2.1", port=port))
            async with asyncio.timeout(5):
                while links.listening.reason != "address_unavailable":
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
        first, second = _warnings(caplog)
        assert "holds the port" in first
        assert "does not have the address" in second
        await links.close()

    asyncio.run(scenario())


def test_a_damaged_state_file_has_no_error_number(tmp_path: Path) -> None:
    async def scenario() -> None:
        links, _ = _configured(tmp_path)
        links.store.path.write_text("{")
        await links.start(_handler)
        found = links.listening
        assert (found.state, found.reason, found.errno, found.errno_name) == (
            "retrying",
            "failed",
            None,
            None,
        )
        await links.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("working", [True, False])
def test_an_address_that_is_refused_leaves_the_state_as_it_was(
    tmp_path: Path, working: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        links, port = _configured(tmp_path)
        with _taken(port):
            if not working:
                links = Links(tmp_path / "new")
            await links.start(_handler)
            before = links.store.read().listener
            said = len(_warnings(caplog))
            with pytest.raises(LinkError, match="port free"):
                await links.ensure_listener(Address(host="127.0.0.1", port=port))
            assert links.store.read().listener == before
            assert links.listening.state == ("retrying" if working else "off")
            assert len(_warnings(caplog)) == said
            await asyncio.sleep(0.05)
            assert len(_retries()) == int(working)
        await links.close()

    asyncio.run(scenario())


def test_shutdown_ends_the_retry(tmp_path: Path) -> None:
    async def scenario() -> None:
        links, port = _configured(tmp_path)
        with _taken(port):
            await links.start(_handler)
            links.begin_shutdown()
        await asyncio.sleep(0.1)
        assert not _retries()
        assert links.server is None
        assert links.listening.state == "closed"
        assert not await links.reopen()
        await links.close()
        _taken(port).close()

    asyncio.run(scenario())


def test_it_listens_again_after_a_close_and_a_start(tmp_path: Path) -> None:
    async def scenario() -> None:
        links, _ = _configured(tmp_path)
        await links.start(_handler)
        await links.close()
        assert not await links.reopen()
        await links.start(_handler)
        assert links.listening.state == "open"
        await links.close()

    asyncio.run(scenario())


def test_a_rollback_that_cannot_be_written_still_leaves_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        links, port = _configured(tmp_path)
        with _taken(port):
            await links.start(_handler)
            edit, edits = Store.edit, 0

            def failing(store: Store) -> Any:
                nonlocal edits
                edits += 1
                if edits == 2:
                    raise PermissionError(errno.EACCES, "in use")
                return edit(store)

            monkeypatch.setattr(Store, "edit", failing)
            with pytest.raises(PermissionError):
                await links.ensure_listener(Address(host="127.0.0.1", port=port))
            await asyncio.sleep(0.05)
            assert len(_retries()) == 1
            await links.close()

    asyncio.run(scenario())


def _shown(tmp_path: Path, **listening: Any) -> str:
    listener = {"host": "198.51.100.7", "port": 9000, "fingerprint": HERE, "open": False}
    page = settings(tmp_path, links=links(listener={**listener, **listening}))["seen"][-1]
    return words(page, "machines")


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
@pytest.mark.parametrize(
    ("reason", "name", "says"),
    [
        ("address_unavailable", "EADDRNOTAVAIL", "does not have the address 198.51.100.7 now"),
        ("port_in_use", "EADDRINUSE", "Another program holds port 9000"),
        ("not_permitted", "EACCES", "may not use port 9000"),
        ("failed", None, "The log of ballastd on this machine says why"),
    ],
)
def test_the_dashboard_says_why_nobody_can_connect(
    tmp_path: Path, reason: str, name: str | None, says: str
) -> None:
    shown = _shown(tmp_path, state="retrying", reason=reason, errno_name=name)
    assert "No other machine can connect here" in shown
    assert says in shown
    assert name is None or name in shown


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
@pytest.mark.parametrize("listening", [{"state": "open", "open": True}, {}])
def test_the_dashboard_says_nothing_of_a_listener_without_trouble(
    tmp_path: Path, listening: dict[str, Any]
) -> None:
    assert "can connect here" not in _shown(tmp_path, **listening)
