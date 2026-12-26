"""Ctrl+Break stops ``ballast serve`` cleanly: exit code 0, not the 3 of an unhandled SIGBREAK.

uvicorn shuts down, puts the previous handler back and raises the signal once more. On
Windows the default action of SIGBREAK then ends the process with code 3. The POSIX test
stands SIGUSR1 in for SIGBREAK; its default action ends the process as well.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ballastd.client import BallastClient, DaemonUnreachable
from tests.test_e2e_daemon import free_port

_STAND_IN = """
import asyncio, contextlib, os, signal, sys
import uvicorn.server
signal.SIGBREAK = signal.SIGUSR1
uvicorn.server.HANDLED_SIGNALS += (signal.SIGUSR1,)
before = signal.getsignal(signal.SIGUSR1)
if sys.argv[1] == "ignored":
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    before = signal.SIG_IGN
from ballastd.api.server import ServerSettings, serve

async def app(scope, receive, send):
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        else:
            print("lifespan shutdown", flush=True)
            await send({"type": "lifespan.shutdown.complete"})
            return

class Settings:
    host, port, uds, tcp = "127.0.0.1", 0, None, True

started = serve(app, Settings(), on_started=lambda _: os.kill(os.getpid(), signal.SIGUSR1))
assert signal.getsignal(signal.SIGUSR1) == before
print("served", started, flush=True)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGUSR1")
@pytest.mark.parametrize("previous", ["default", "ignored"])
def test_the_raised_signal_does_not_end_the_process(previous: str) -> None:
    done = subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", _STAND_IN, previous],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["lifespan shutdown", "served True"]


_CONFIG = """
state_dir = "state"
[daemon]
driver = "fake"
[topology]
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = "64GiB"
floor_bytes = "4GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"
"""


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
def test_ctrl_break_ends_serve_with_code_0(tmp_path: Path) -> None:
    config = tmp_path / "ballastd.toml"
    config.write_text(_CONFIG)
    port = free_port()
    log = tmp_path / "daemon.log"
    argv = [sys.executable, "-m", "ballastd", "serve", "--config", str(config)]
    with log.open("wb") as out:
        daemon = subprocess.Popen(  # noqa: S603 - our own CLI
            [*argv, "--fake", "--port", str(port), "--log-level", "info"],
            stdout=out,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP"),  # noqa: B009
        )
    try:
        client = BallastClient(f"http://127.0.0.1:{port}", timeout=2)
        deadline = time.monotonic() + 30
        while True:
            assert daemon.poll() is None, log.read_text()
            assert time.monotonic() < deadline, log.read_text()
            try:
                if client.request("GET", "/health").status == 200:
                    break
            except DaemonUnreachable:
                time.sleep(0.1)
        daemon.send_signal(getattr(signal, "CTRL_BREAK_EVENT"))  # noqa: B009
        assert daemon.wait(timeout=30) == 0, log.read_text()
    finally:
        daemon.kill()
        daemon.wait()
    assert "Application shutdown complete" in log.read_text()
