"""A real daemon process orders real requests, by a policy set over each surface.

It runs on a free loopback port with the ``fake`` driver, and its configuration, state and
environment are in a temporary directory. The order is read from the daemon's own audit log.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ballastd.client import BallastClient, DaemonUnreachable

CONFIG = """\
state_dir = "state"
[daemon]
driver = "fake"
sweep_interval_s = 0.2
[advanced]
queue_policy = "{policy}"
queue_ageing_s = 0.0
[topology]
[[topology.pools]]
id = "ram"
kind = "ram"
capacity_bytes = "64GiB"
floor_bytes = "4GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "ram"
[policies.server]
priority = 4
evictable = false
[[workloads]]
name = "server"
charges = {{ host = "40GiB" }}
[workloads.launch]
argv = ["{program}"]
"""

JOBS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("ann-1", {"thread": "ann", "queue_priority": 1, "estimate_s": 90.0, "wait_s": 50.0}),
    ("ann-2", {"thread": "ann", "queue_priority": 9, "estimate_s": 40.0, "wait_s": 40.0}),
    ("bob-1", {"thread": "bob", "queue_priority": 6, "estimate_s": 5.0, "wait_s": 45.0}),
    ("server", {"estimate_s": 60.0, "wait_s": 35.0}),
)
ORDERS = {
    "fifo": ["ann-1", "ann-2", "bob-1", "server"],
    "priority": ["ann-2", "bob-1", "server", "ann-1"],
    "shortest": ["bob-1", "ann-2", "server", "ann-1"],
    "fair_share": ["bob-1", "server", "ann-1", "ann-2"],
    "deadline": ["server", "ann-2", "bob-1", "ann-1"],
}


@dataclass
class Daemon:
    client: BallastClient
    url: str
    log: Path
    env: dict[str, str]

    def ballast(self, *arguments: str) -> str:
        command = [sys.executable, "-m", "ballastd", *arguments, "--url", self.url]
        done = subprocess.run(  # noqa: S603
            command, env=self.env, capture_output=True, text=True, timeout=60, check=False
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    def mcp(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        params = {"name": name, "arguments": arguments}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        found: dict[str, Any] = self.client.call("POST", "/mcp", body)["result"]
        assert not found["isError"], found
        content: dict[str, Any] = found["structuredContent"]
        return content

    def waiting(self) -> int:
        return len(self.client.call("GET", "/status").get("queue", {}).get("waiting", ()))


@pytest.fixture
def daemon(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Daemon]:
    config = tmp_path / "ballastd.toml"
    program = Path(sys.executable).as_posix()
    config.write_text(CONFIG.format(policy=request.param, program=program), encoding="utf-8")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BALLAST", "T3CODE"))}
    env |= {"XDG_CONFIG_HOME": str(tmp_path / "home"), "HOME": str(tmp_path / "home")}
    log = tmp_path / "daemon.log"
    command = [sys.executable, "-m", "ballastd", "serve", "--fake", "--config", str(config)]
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603
            [*command, "--port", str(port)], env=env, stdout=output, stderr=output
        )
    try:
        url = f"http://127.0.0.1:{port}"
        client = BallastClient(url=url, timeout=30.0)
        until = time.monotonic() + 120
        while True:
            try:
                client.call("GET", "/health")
                break
            except DaemonUnreachable:
                assert process.poll() is None, log.read_text(encoding="utf-8")
                assert time.monotonic() < until, log.read_text(encoding="utf-8")
                time.sleep(0.1)
        yield Daemon(client, url, log, env)
    finally:
        process.terminate()
        process.wait(30)


def observed(daemon: Daemon) -> list[str]:
    """Puts all jobs into the queue while the pool is full, then empties it."""
    call = daemon.client.call
    blocker = call("POST", "/reservations", {"size": "50GiB", "owner": "blocker"})["reservation"]
    seen = daemon.log.stat().st_size
    failures: list[BaseException] = []

    def job(name: str, given: dict[str, Any]) -> None:
        body = {"owner": name, **given}
        try:
            if name == "server":
                body = {**body, "workload": "server"}
                held = call("POST", "/leases", body, timeout=90)["lease"]["lease_id"]
                call("DELETE", f"/leases/{held}", {"owner": name})
                return
            body["identity"] = {"thread_id": body.pop("thread")}
            made = call("POST", "/reservations", {**body, "size": "40GiB"}, timeout=90)
            held = made["reservation"]["reservation_id"]
            call("DELETE", f"/reservations/{held}", {"owner": name})
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)

    threads = []
    for number, each in enumerate(JOBS):
        threads.append(threading.Thread(target=job, args=each))
        threads[-1].start()
        until = time.monotonic() + 30
        while daemon.waiting() <= number:
            assert time.monotonic() < until, failures
            time.sleep(0.02)
    call("DELETE", f"/reservations/{blocker['reservation_id']}", {"owner": "blocker"})
    for thread in threads:
        thread.join(90)
    assert failures == []
    lines = daemon.log.read_bytes()[seen:].decode()
    started = re.findall(r"event=(?:reservation\.create|lease\.acquire) .*?owner=(\S+)", lines)
    return [name for name in started if name != "blocker"]


@pytest.mark.parametrize("daemon", ["deadline"], indirect=True)
def test_config_cli_and_mcp_each_change_who_starts_first(daemon: Daemon) -> None:
    """``fair_share`` comes after ``shortest``, in which ann had the last turn: so bob, who had
    his before that, now goes first."""
    found = {"deadline": observed(daemon)}
    daemon.ballast("advanced", "set", "queue_policy=priority")
    found["priority"] = observed(daemon)
    assert json.loads(daemon.ballast("queue", "--json"))["policy"] == "priority"
    daemon.mcp("set_advanced_settings", {"queue_policy": "shortest"})
    found["shortest"] = observed(daemon)
    daemon.ballast("advanced", "set", "queue_policy=fair_share")
    found["fair_share"] = observed(daemon)
    daemon.mcp("set_advanced_settings", {"queue_policy": "fifo"})
    found["fifo"] = observed(daemon)
    print(json.dumps(found, indent=1))
    assert found == ORDERS
    daemon.ballast("advanced", "reset", "queue_policy")
    settings = daemon.mcp("get_advanced_settings", {})["settings"]
    policy = next(each for each in settings if each["name"] == "queue_policy")
    assert (policy["value"], policy["source"]) == ("deadline", "config")
