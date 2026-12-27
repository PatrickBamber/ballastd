"""Free ports for servers that a test starts later."""

from __future__ import annotations

import os
import socket
from itertools import count

_FIRST = 12000
_BLOCK = 1000
_BLOCKS = 20

_worker = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw")) % _BLOCKS
_turn = count(os.getpid())


def free_port() -> int:
    """A loopback port that stays free until the test binds it.

    A port that the system chose can be given to somebody else as soon as it is closed, also to a
    parallel test. These are below the range that Linux, macOS and Windows choose from, and each
    worker of pytest-xdist has a block of its own.
    """
    for _ in range(_BLOCK):
        port = _FIRST + _worker * _BLOCK + next(_turn) % _BLOCK
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise RuntimeError("no free port in the block of this worker")
