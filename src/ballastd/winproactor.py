"""The proactor of :mod:`ballastd.winloop`. Only Windows can import it."""

from __future__ import annotations

import asyncio
import importlib
import socket
import struct
import sys
from collections.abc import Callable
from typing import Any, Final

assert sys.platform == "win32"

__all__ = ["CLIENT_GONE", "Connection", "ServerProactor", "server_loop"]

CLIENT_GONE: Final = frozenset({64, 121, 1236, 10053, 10054, 10057})
"""Windows errors about the one connection that is being accepted: ``ERROR_NETNAME_DELETED``,
``ERROR_SEM_TIMEOUT``, ``ERROR_CONNECTION_ABORTED``, ``WSAECONNABORTED``, ``WSAECONNRESET`` and
``WSAENOTCONN``. ``ERROR_OPERATION_ABORTED`` (995) is about the listener and is not one of them."""

_overlapped: Any = importlib.import_module("_overlapped")

Accepted = tuple[socket.socket, Any]


class Connection(socket.socket):
    """A connection whose ``shutdown`` does not mind that the client reset it.

    asyncio shuts a socket down before it closes it and tells the server that it is gone. An
    error there skips both, and stopping the server then waits for that client for ever.
    """

    __slots__ = ()

    def shutdown(self, how: int) -> None:
        try:
            super().shutdown(how)
        except OSError as exc:
            if exc.winerror not in CLIENT_GONE:
                raise


class _Accepting(asyncio.Future[Accepted]):
    """The next connection. Cancelling it also cancels the call that waits for it, at once:
    the caller closes the listener right after."""

    pending: asyncio.Future[Accepted | None] | None = None

    def cancel(self, msg: Any | None = None) -> bool:
        if self.pending is not None:
            self.pending.cancel(msg)
        return super().cancel(msg)


class ServerProactor(asyncio.IocpProactor):
    """An ``IocpProactor`` whose :meth:`accept` skips clients that are gone already."""

    _register: Callable[..., asyncio.Future[Any]]
    _register_with_iocp: Callable[[socket.socket], None]

    def accept(self, listener: socket.socket) -> asyncio.Future[Any]:
        loop = asyncio.get_running_loop()
        accepting = _Accepting(loop=loop)

        def attempt() -> None:
            if accepting.done():
                return
            try:
                accepting.pending = self._accept_one(listener)
            except OSError as exc:
                if exc.winerror in CLIENT_GONE:
                    loop.call_soon(attempt)
                else:
                    accepting.set_exception(exc)
                return
            accepting.pending.add_done_callback(finished)

        def finished(pending: asyncio.Future[Accepted | None]) -> None:
            if pending.cancelled():
                accepting.cancel()
                return
            failure = pending.exception()
            accepted = None if failure is not None else pending.result()
            if accepting.done():
                if accepted is not None:
                    accepted[0].close()
            elif failure is not None:
                accepting.set_exception(failure)
            elif accepted is None:
                attempt()
            else:
                accepting.set_result(accepted)

        attempt()
        return accepting

    def _accept_one(self, listener: socket.socket) -> asyncio.Future[Accepted | None]:
        """One ``AcceptEx``. Its result is ``None`` if the client was gone by then."""
        self._register_with_iocp(listener)
        connection = Connection(listener.family)
        connection.settimeout(0)
        overlapped = _overlapped.Overlapped(0)
        try:
            overlapped.AcceptEx(listener.fileno(), connection.fileno())
        except OSError:
            connection.close()
            raise

        def finish(_sent: object, _key: object, done: Any) -> Accepted | None:
            try:
                done.getresult()
                connection.setsockopt(
                    socket.SOL_SOCKET,
                    _overlapped.SO_UPDATE_ACCEPT_CONTEXT,
                    struct.pack("@P", listener.fileno()),
                )
                connection.settimeout(listener.gettimeout())
                return connection, connection.getpeername()
            except OSError as exc:
                connection.close()
                if exc.winerror in CLIENT_GONE:
                    return None
                raise

        def let_go(future: asyncio.Future[Any]) -> None:
            if future.cancelled():
                connection.close()

        pending = self._register(overlapped, listener, finish)
        pending.add_done_callback(let_go)
        return pending


def server_loop() -> asyncio.AbstractEventLoop:
    return asyncio.ProactorEventLoop(ServerProactor())
