"""Release stdio reservations even when the proxy is forcibly terminated."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from ballastd.client import ApiError, BallastClient, DaemonUnreachable, quote_segment


def _watch() -> None:
    """Only the proxy holds the write end. Its death closes the pipe on Windows too."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    client = BallastClient(**json.loads(sys.stdin.readline()))
    held: dict[str, str] = {}
    with suppress(ValueError, OSError):
        for line in sys.stdin:
            rid, owner = json.loads(line)
            if owner is None:
                held.pop(rid, None)
            else:
                held[rid] = owner

    def release() -> None:
        for rid, owner in held.items():
            with suppress(ApiError, DaemonUnreachable):
                client.call(
                    "DELETE", f"/reservations/{quote_segment(rid)}", {"owner": owner}, timeout=0.5
                )

    if held:
        worker = threading.Thread(target=release, daemon=True)
        worker.start()
        worker.join(2)


class Session:
    """Start a single cleanup process lazily, before requesting any memory."""

    def __init__(self, client: BallastClient) -> None:
        self.client = client
        self.process: subprocess.Popen[str] | None = None

    def start(self) -> None:
        if self.process is None:
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-m", "ballastd.mcp.session"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
            if self.process.stdin is not None:
                self.client.write_connection(self.process.stdin)

    def record(self, rid: str, owner: str | None) -> None:
        if self.process is not None and self.process.stdin is not None:
            with suppress(OSError):
                self.process.stdin.write(json.dumps((rid, owner)) + "\n")
                self.process.stdin.flush()

    def close(self) -> None:
        if self.process is not None:
            if self.process.stdin is not None:
                with suppress(OSError):
                    self.process.stdin.close()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


@contextmanager
def stdio_session(client: BallastClient) -> Iterator[Session]:
    """Let interrupts close the pipe even while stdin is blocked in a worker."""
    session = Session(client)
    previous = signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        yield session
    finally:
        signal.signal(signal.SIGINT, previous)
        session.close()


if __name__ == "__main__":
    _watch()
