"""The event loop of a server on Windows (:mod:`ballastd.winloop`), on the real system."""

from __future__ import annotations

import asyncio
import importlib
import socket
import struct
import sys
import time
from contextlib import suppress
from typing import Any

import pytest

from ballastd import winloop

windows = pytest.mark.skipif(sys.platform != "win32", reason="the proactor loop of Windows")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has a loop of its own")
def test_elsewhere_asyncio_chooses_the_loop() -> None:
    assert winloop.loop_factory() is None


class Echo:
    """A server on a free port, and what the loop reported while it ran."""

    def __init__(self) -> None:
        self.reported: list[dict[str, Any]] = []

    async def __aenter__(self) -> Echo:
        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with suppress(ConnectionError):
                writer.write(await reader.readline())
                await writer.drain()
            writer.close()

        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: self.reported.append(context)
        )
        self.server = await asyncio.start_server(answer, "127.0.0.1", 0)
        self.address = self.server.sockets[0].getsockname()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.server.close()
        await self.server.wait_closed()
        await asyncio.sleep(0.05)

    async def answers(self) -> bool:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(*self.address), 10)
        writer.write(b"hello\n")
        line = await asyncio.wait_for(reader.readline(), 10)
        writer.close()
        await writer.wait_closed()
        return line == b"hello\n"

    def reset(self) -> None:
        sock = socket.create_connection(self.address, 5)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
        sock.close()


def run(main: Any) -> None:
    with asyncio.Runner(loop_factory=winloop.loop_factory()) as runner:
        runner.run(main())


@windows
def test_clients_that_reset_before_the_accept_are_skipped_without_a_report() -> None:
    async def main() -> None:
        async with Echo() as echo:
            await asyncio.sleep(0.05)
            for _ in range(20):
                echo.reset()
            time.sleep(0.1)
            assert await echo.answers()
        assert echo.reported == []

    run(main)


@windows
def test_an_accept_that_fails_at_once_is_repeated_only_if_the_client_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proactor: Any = importlib.import_module("ballastd.winproactor").ServerProactor
    real = proactor._accept_one
    failures = [10054, 10054, 64]

    def failing(self: Any, listener: socket.socket) -> Any:
        if failures:
            raise OSError(None, "made up", None, failures.pop())
        return real(self, listener)

    monkeypatch.setattr(proactor, "_accept_one", failing)

    async def main() -> None:
        async with Echo() as echo:
            assert await echo.answers()
            assert failures == []
        assert echo.reported == []
        async with Echo() as echo:
            await asyncio.sleep(0.05)
            failures.append(10055)
            await echo.answers()
            await asyncio.sleep(0.05)
        assert [str(found["message"]) for found in echo.reported] == ["Accept failed on a socket"]

    run(main)


@windows
def test_a_connection_that_is_gone_can_still_be_shut_down() -> None:
    kind: Any = importlib.import_module("ballastd.winproactor").Connection
    with socket.socket() as plain, pytest.raises(OSError, match="10057"):
        plain.shutdown(socket.SHUT_RDWR)
    with kind(socket.AF_INET) as tolerant:
        tolerant.shutdown(socket.SHUT_RDWR)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.setblocking(False)
            with socket.create_connection(listener.getsockname(), 5):
                accepted, _ = await asyncio.wait_for(loop.sock_accept(listener), 10)
                with accepted:
                    assert isinstance(accepted, kind)

    run(main)


@windows
def test_a_closed_server_leaves_nothing_behind() -> None:
    async def main() -> None:
        async with Echo() as echo:
            await asyncio.sleep(0.05)
        assert echo.reported == []
        with pytest.raises(OSError, match=r"10061|1225"):
            await asyncio.wait_for(asyncio.open_connection(*echo.address), 10)

    run(main)
