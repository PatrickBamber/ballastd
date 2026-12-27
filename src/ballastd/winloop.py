"""The event loop of a server on Windows: a client that hangs up cannot stop it.

asyncio's proactor loop closes the listening socket after any failed ``AcceptEx``. A client that
resets its connection before it was accepted makes one fail (error 64), so one client ended the
service for all of them (CPython before the fix in later 3.14 releases).
:class:`ballastd.winproactor.ServerProactor` drops such a connection and accepts the next one,
whatever the Python version. The selector loop is no way out: ``select`` takes 512 sockets on
Windows, and one more ends the whole process.

Any other failure, such as a listener that was closed or a lack of sockets, stays what it was.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import uvicorn

from ballastd import hostos

__all__ = ["loop_factory", "run_app"]


def loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    """For ``asyncio.Runner``: on Windows a loop whose listeners outlive any client, elsewhere
    ``None``, so asyncio makes its own choice. What only Windows has is loaded here, on use."""
    if not hostos.is_windows():
        return None
    factory: Callable[[], asyncio.AbstractEventLoop] = importlib.import_module(
        "ballastd.winproactor"
    ).server_loop
    return factory


def run_app(app: Any, **options: Any) -> None:
    """``uvicorn.run`` on the loop of :func:`loop_factory`, which not every version accepts."""
    server = uvicorn.Server(uvicorn.Config(app, **options))
    with suppress(KeyboardInterrupt), asyncio.Runner(loop_factory=loop_factory()) as runner:
        runner.run(server.serve())
    if not server.started:
        sys.exit(3)
