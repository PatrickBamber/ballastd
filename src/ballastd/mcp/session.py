"""A stdio proxy owns one open daemon response, including during admission.

The daemon releases the reservations of the session when that connection closes, which the
operating system does however the proxy ends (:class:`ballastd.api.server._StdioSession`).
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

from ballastd.client import ApiError, BallastClient, DaemonUnreachable

__all__ = ["EOF_GRACE_S", "Session", "stdio_session"]

EOF_GRACE_S = 10.0
"""How long calls under way may go on once stdin has ended."""


class Session:
    def __init__(self, client: BallastClient) -> None:
        self.client = client
        self.resources = ExitStack()
        self.closed = False
        self.lock = asyncio.Lock()
        self.key: str | None = None
        self.last: threading.Timer | None = None
        self.warned = False

    def close(self) -> None:
        self.closed = True
        self.resources.close()

    def end(self) -> None:
        """Stdin has ended: close now, and end the process soon even if a call never returns.

        A worker thread blocked in a call would otherwise hold the interpreter."""
        self.close()
        self.last = threading.Timer(EOF_GRACE_S, os._exit, (0,))
        self.last.daemon = True
        self.last.start()

    async def start(self, stale: str | None = None) -> str | None:
        """The key of the open session. ``stale`` is one that the daemon no longer knows.

        ``None`` if the daemon keeps none for this proxy: it is on another computer or older."""
        async with self.lock:
            if self.closed:
                raise DaemonUnreachable("stdio session closed")
            if self.key is not None and self.key == stale:
                self.key = None
                self.resources.close()
            if self.key is None:
                if not self.client.is_local:
                    self._warn_once()
                    return None
                with ExitStack() as opening:
                    try:
                        key = await asyncio.to_thread(self.client.open_stdio, opening)
                    except ApiError as exc:
                        if exc.status in (404, 405) or exc.code == "loopback_only":
                            self._warn_once()
                            return None
                        raise
                    if self.closed:
                        raise DaemonUnreachable("stdio session closed")
                    self.resources = opening.pop_all()
                    self.key = key
            return self.key

    def _warn_once(self) -> None:
        if not self.warned:
            self.warned = True
            print(
                "ballast mcp: this daemon is on another computer or older, so it does not notice "
                "when this server ends: a reservation then stays until it is released or its TTL "
                "has passed",
                file=sys.stderr,
            )


@contextmanager
def stdio_session(client: BallastClient) -> Iterator[Session]:
    """Interrupts close the socket even while a worker is blocked reading stdin."""
    session = Session(client)
    previous = signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        yield session
    finally:
        signal.signal(signal.SIGINT, previous)
        session.close()
        if session.last is not None:
            session.last.cancel()
