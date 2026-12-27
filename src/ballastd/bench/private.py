"""The daemon that a benchmark measures: ``python -m ballastd.bench.private``.

It is the real daemon with the ``fake`` driver, so it starts no program, holds no memory and does
not know the daemon in use. Its configuration and its token come on the first line of standard
input. It listens on a free loopback port, prints it, and ends when standard input closes: also
if whoever started it was killed.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex
from typing import Any

from ballastd import hostos
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.config import DaemonConfig
from ballastd.errors import BenchFailed

__all__ = [
    "WORKLOAD",
    "clean_environ",
    "end_with_parent",
    "module_command",
    "private_config",
    "private_daemon",
]

WORKLOAD = "bench"
CHARGE_BYTES = 2**20
_HOST = "127.0.0.1"
_POLL_S = 0.005
_CREATE_NO_WINDOW = 0x08000000


def clean_environ() -> dict[str, str]:
    """Without anything that names another daemon or holds a token for one."""
    return {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("BALLAST_", "BALLASTD_"))
    }


def module_command(module: str) -> tuple[str, ...]:
    """A module of this installation, with the interpreter that can have a console."""
    python = Path(sys.executable)
    if hostos.is_windows():
        python = python.with_name("python.exe")
    return (str(python), "-P", "-m", module)


def no_window() -> int:
    return _CREATE_NO_WINDOW if hostos.is_windows() else 0


def private_config(config: DaemonConfig, state_dir: Path) -> dict[str, Any]:
    """The pools of ``config`` and one made-up workload. Nothing else of it is used."""
    topology = config.topology.model_dump(mode="json")
    return {
        "state_dir": str(state_dir),
        "daemon": {"driver": "fake"},
        "topology": topology,
        "workloads": [
            {
                "name": WORKLOAD,
                "charges": {config.topology.domains[0].id: CHARGE_BYTES},
                "launch": {"argv": ["ballastd-bench"]},
            }
        ],
    }


def _wait_until_ready(client: BallastClient, until: float) -> None:
    while time.perf_counter() < until:
        try:
            if client.request("GET", "/ready").status == 200:
                return
        except DaemonUnreachable:
            pass
        time.sleep(_POLL_S)
    raise BenchFailed("the private daemon was not ready in time")


@contextmanager
def private_daemon(
    config: DaemonConfig, log: Path, *, timeout_s: float
) -> Iterator[tuple[BallastClient, float]]:
    """A running private daemon, and how many seconds it took until it was ready."""
    token = token_hex(24)
    until = time.perf_counter() + timeout_s
    with (
        tempfile.TemporaryDirectory(prefix="ballast-bench-", ignore_cleanup_errors=True) as home,
        log.open("ab") as errors,
    ):
        job = {"config": private_config(config, Path(home) / "state"), "token": token}
        begun = time.perf_counter()
        child = subprocess.Popen(  # noqa: S603
            module_command("ballastd.bench.private"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            env=clean_environ(),
            cwd=home,
            creationflags=no_window(),
        )
        assert child.stdin is not None  # noqa: S101
        assert child.stdout is not None  # noqa: S101
        late = threading.Timer(max(0.0, until - time.perf_counter()), child.kill)
        late.daemon = True
        late.start()
        try:
            try:
                child.stdin.write(json.dumps(job).encode() + b"\n")
                child.stdin.flush()
                port = int(child.stdout.readline())
            except (OSError, ValueError) as exc:
                raise BenchFailed("the private daemon did not start; see daemon.log") from exc
            client = BallastClient(f"http://{_HOST}:{port}", token=token, timeout=timeout_s)
            _wait_until_ready(client, until)
            late.cancel()
            yield client, time.perf_counter() - begun
        finally:
            late.cancel()
            _end(child)


def _end(child: subprocess.Popen[bytes]) -> None:
    for pipe in (child.stdin, child.stdout):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                child.kill()
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def end_with_parent() -> None:
    """End this process as soon as whoever started it closes standard input, or is gone."""
    threading.Thread(target=_leave_with_parent, args=(_lifeline(),), daemon=True).start()


def _lifeline() -> int:
    """The pipe of standard input, taken away from everything else in this process.

    On Windows a read that waits on a pipe blocks every other use of the same handle, also a
    subprocess that only inherits it. So standard input becomes the null device.
    """
    pipe = os.dup(0)
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    return pipe


def _leave_with_parent(pipe: int) -> None:
    while os.read(pipe, 4096):
        pass
    os._exit(0)


def main() -> None:
    from ballastd.api.auth import AuthConfig  # noqa: PLC0415
    from ballastd.api.runtime import ServerSettings  # noqa: PLC0415
    from ballastd.api.server import create_app, serve  # noqa: PLC0415

    job = json.loads(sys.stdin.buffer.readline())
    end_with_parent()
    settings = ServerSettings(
        config=DaemonConfig.model_validate(job["config"]),
        driver="fake",
        auth=AuthConfig(mutate_tokens=(job["token"].encode(),)),
        host=_HOST,
        port=0,
    )

    def started(sockets: list[socket.socket]) -> None:
        print(sockets[0].getsockname()[1], flush=True)

    if not serve(create_app(settings), settings, on_started=started):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
