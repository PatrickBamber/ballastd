"""A second daemon with the same code, started for the benchmark and removed after it.

It has its own systemd unit, delegated cgroup, state directory and loopback port.
"""

from __future__ import annotations

import json
import os
import random
import select
import signal
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ballastd import __version__
from ballastd.client import BallastClient, DaemonUnreachable
from benchmark.common import (
    GIB,
    MIB,
    REPO,
    cgroup_of,
    file_cache,
    meminfo,
    milliseconds,
    now,
    record_run,
    run,
    started_at,
    write_csv,
)
from benchmark.live import latency, overhead

UNIT = "ballastd-benchmark"
PORT = 17499
OWNER = "benchmark"
FILE_MIB = 1024
SMALL = ("small-low", "small-high")
Row = dict[str, object]

SCENARIOS: dict[str, dict[str, int]] = {
    "nothing": {},
    "private-512": {"private": 512},
    "private-2048": {"private": 2048},
    "shared-1024": {"shared": 1024},
    "file-1024": {"file": FILE_MIB},
    "cuda-nothing": {"cuda": 0},
    "cuda-1024": {"cuda": 1024},
    "cuda-2048": {"cuda": 2048},
    "private-1024-cuda-1024": {"private": 1024, "cuda": 1024},
}


def profile(
    name: str,
    port: int,
    work: Path,
    sizes: dict[str, int],
    charge: int,
    *,
    extra: Sequence[str] = (),
) -> str:
    argv = [
        sys.executable,
        str(Path(__file__).with_name("program.py")),
        *("--name", name, "--events", str(work / "events.jsonl"), "--port", str(port)),
    ]
    for kind, size in sizes.items():
        if kind == "file":
            argv += ["--file", str(work / "file")]
        else:
            unit = "-mib" if kind in ("private", "shared", "cuda", "spike") else ""
            argv += [f"--{kind}{unit}", str(size)]
    argv += extra
    return f"""
[[workloads]]
name = "{name}"
charges = {{ gpu0 = {charge} }}
startup_timeout_s = 60.0
stop_grace_s = 10.0
readiness = {{ kind = "tcp", port = {port}, interval_s = 0.1, timeout_s = 1.0 }}
[workloads.launch]
argv = {json.dumps(argv)}
[workloads.launch.env]
PATH = "/usr/bin:/bin"
"""


def config(work: Path) -> str:
    text = f"""state_dir = "state"
[api]
port = {PORT}
links = false
[daemon]
driver = "process"
cgroup_parent = "auto"
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = {meminfo("MemTotal")}
floor_bytes = "6GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"
[[topology.domains]]
id = "gpu0"
kind = "device"
pool = "unified"
"""
    for index, (name, sizes) in enumerate(SCENARIOS.items()):
        text += profile(name, PORT + 1 + index, work, sizes, 3 * GIB)
    for index, name in enumerate(SMALL):
        text += profile(name, PORT + 30 + index, work, {"private": 256}, GIB)
        text += f"[policies.{name}]\npriority = {10 + 40 * index}\n"
    return text


def alive(pid: int) -> bool:
    return Path(f"/proc/{pid}").exists()


@dataclass
class Daemon:
    client: BallastClient
    work: Path

    @property
    def pid(self) -> int:
        return int(run(["systemctl", "--user", "show", UNIT, "-p", "MainPID", "--value"]))

    def wait_ready(self, limit: float = 60.0) -> None:
        end = time.monotonic() + limit
        while time.monotonic() < end:
            try:
                if self.client.request("GET", "/ready", timeout=2).status == 200:
                    return
            except DaemonUnreachable:
                pass
            time.sleep(0.02)
        raise TimeoutError("the isolated daemon is not ready")

    def acquire(self, name: str, **extra: object) -> dict[str, Any]:
        body = {"workload": name, "owner": OWNER, "ttl_s": "never", "idle_ttl_s": "never", **extra}
        answer: dict[str, Any] = self.client.call("POST", "/leases", body)
        lease: dict[str, Any] = answer["lease"]
        return lease

    def release(self, lease: dict[str, Any]) -> None:
        self.client.call("DELETE", f"/leases/{lease['lease_id']}", {"owner": OWNER, "wait": True})

    def reserve(self, size: int) -> str:
        body = {"bytes": size, "owner": OWNER, "evict": False, "ttl_s": 120.0}
        answer = self.client.call("POST", "/reservations", body)
        return str(answer["reservation"]["reservation_id"])

    def unreserve(self, reservation: str) -> None:
        self.client.call("DELETE", f"/reservations/{reservation}", {"owner": OWNER})

    def event(self, pid: int, name: str) -> float:
        for line in (self.work / "events.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row["pid"] == pid and row["event"] == name:
                return float(row["at"])
        raise LookupError(f"{name} of the program")

    def kill_leftovers(self) -> None:
        """End programs of this benchmark that a failed run left, known by their own argument."""
        for entry in Path("/proc").glob("[0-9]*"):
            try:
                command = (entry / "cmdline").read_bytes().decode(errors="replace")
            except OSError:
                continue
            if str(self.work / "events.jsonl") in command.split("\0"):
                print("ended a program that was left over")
                with suppress(ProcessLookupError):
                    os.kill(int(entry.name), signal.SIGKILL)


@contextmanager
def daemon(
    more: Callable[[Path], str] = lambda _: "", properties: Sequence[str] = ()
) -> Iterator[Daemon]:
    with tempfile.TemporaryDirectory(prefix="ballastd-benchmark-") as folder:
        work = Path(folder)
        (work / "ballastd.toml").write_text(config(work) + more(work))
        with (work / "file").open("wb") as file:
            file.write(os.urandom(MIB) * FILE_MIB)
            file.flush()
            os.fsync(file.fileno())
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", PORT)) == 0:
                raise RuntimeError("the port of the benchmark is in use")
        run(
            [
                *("systemd-run", "--user", f"--unit={UNIT}", "--collect", "--quiet"),
                *("-p", "Delegate=yes", "-p", "DelegateSubgroup=supervisor"),
                *("-p", "KillMode=process", "-p", "Restart=always", "-p", "RestartSec=100ms"),
                *("-p", "StartLimitIntervalSec=0", "-p", "NoNewPrivileges=yes"),
                *(part for each in properties for part in ("-p", each)),
                *(sys.executable, "-m", "ballastd", "serve"),
                *("--config", str(work / "ballastd.toml")),
            ]
        )
        found = Daemon(BallastClient(f"http://127.0.0.1:{PORT}", timeout=120), work)
        try:
            found.wait_ready()
            if found.client.call("GET", "/health")["version"] != __version__:
                raise RuntimeError("another daemon answers on the port of the benchmark")
            yield found
        finally:
            try:
                found.client.call("POST", "/drain", {"close": True})
            finally:
                try:
                    run(["systemctl", "--user", "stop", UNIT])
                finally:
                    found.kill_leftovers()


def forget(path: Path) -> None:
    """Drop a file from the cache: its pages belong to the cgroup that reads them first."""
    with path.open("rb") as file:
        os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def ended_at(descriptor: int) -> float:
    """Wait for the process behind a pidfd to end."""
    select.select([descriptor], [], [], 60)
    return time.monotonic()


def known(host: Daemon, rounds: int) -> list[Row]:
    rows: list[Row] = []
    order = random.Random(1)
    for number in range(1, rounds + 1):
        names = list(SCENARIOS)
        order.shuffle(names)
        for name in names:
            if name.startswith("file"):
                forget(host.work / "file")
            before = meminfo("MemAvailable")
            lease = host.acquire(name)
            time.sleep(5)
            held = next(
                load["memory"]
                for load in host.client.call("GET", "/status")["workloads"]
                if load["workload_id"] == lease["workload_id"]
            )
            after = meminfo("MemAvailable")
            cached = file_cache(cgroup_of(lease["pid"]))
            host.release(lease)
            sizes = SCENARIOS[name]
            rows.append(
                {
                    "round": number,
                    "scenario": name,
                    "private_bytes": sizes.get("private", 0) * MIB,
                    "shared_bytes": sizes.get("shared", 0) * MIB,
                    "file_bytes": sizes.get("file", 0) * MIB,
                    "cuda_bytes": sizes.get("cuda", 0) * MIB,
                    "cuda_context": int("cuda" in sizes),
                    "ballastd_gpu_bytes": held["gpu_bytes"] or 0,
                    "ballastd_host_bytes": held["host_bytes"],
                    "file_cache_bytes": cached,
                    "available_drop_bytes": before - after,
                }
            )
    return rows


def _timed(action: Callable[..., Any], *args: Any, **extra: Any) -> tuple[Any, float]:
    begun = time.monotonic()
    result = action(*args, **extra)
    return result, milliseconds(begun)


def lifecycle(host: Daemon, rounds: int) -> list[Row]:
    rows: list[Row] = []
    low, high = SMALL
    for number in range(1, rounds + 1):

        def note(step: str, ms: float, violation: bool = False, own: float = 0.0) -> None:
            rows.append(
                {
                    "round": number,  # noqa: B023
                    "step": step,
                    "ms": ms,
                    "program_ms": round(own, 3),
                    "violation": int(violation),
                }
            )

        def own(pid: int) -> float:
            return (host.event(pid, "ready") - host.event(pid, "start")) * 1000

        lease, ms = _timed(host.acquire, low)
        note("start", ms, not alive(lease["pid"]), own(lease["pid"]))
        renewal = f"/leases/{lease['lease_id']}/renew"
        _, ms = _timed(host.client.call, "POST", renewal, {"owner": OWNER})
        note("renew", ms)
        _, ms = _timed(host.release, lease)
        note("release", ms, alive(lease["pid"]))

        reservation, ms = _timed(host.reserve, GIB)
        note("reserve", ms)
        _, ms = _timed(host.unreserve, reservation)
        note("unreserve", ms)

        victim = host.acquire(low)
        time.sleep(3)
        pool = host.client.call("GET", "/status")["pools"][0]
        filler = host.reserve(pool["admissible_bytes"] - GIB // 2)
        plan = host.client.call("POST", "/plan", {"workload": high})
        descriptor = os.pidfd_open(victim["pid"])
        watcher = ThreadPoolExecutor(1)
        ended = watcher.submit(ended_at, descriptor)
        wrong = plan["victims"] != [victim["workload_id"]]
        winner, ms = _timed(host.acquire, high, approved_victims=plan["victims"])
        early = started_at(winner["pid"]) < ended.result(timeout=60)
        watcher.shutdown()
        os.close(descriptor)
        note("evict-and-start", ms, wrong or early or alive(victim["pid"]), own(winner["pid"]))
        host.unreserve(filler)
        host.release(winner)
    return rows


def recovery(host: Daemon, rounds: int) -> list[Row]:
    rows: list[Row] = []
    for number in range(1, rounds + 1):
        lease = host.acquire(SMALL[0])
        time.sleep(3)
        killed = host.pid
        begun = time.monotonic()
        run(["systemctl", "--user", "kill", "--signal=KILL", "--kill-whom=main", UNIT])
        while alive(killed):
            time.sleep(0.005)
        host.wait_ready()
        ms = milliseconds(begun)
        status = host.client.call("GET", "/status")
        kept = [held["lease_id"] for held in status["leases"]] == [lease["lease_id"]]
        same = [load["workload_id"] for load in status["workloads"]] == [lease["workload_id"]]
        lost = not (kept and same and alive(lease["pid"]))
        rows.append({"round": number, "kill_to_ready_ms": ms, "lost": int(lost)})
        host.release(lease)
    return rows


def main(out: Path, *, quick: bool) -> None:
    started, raw = now(), out / "raw"
    with daemon() as host:
        write_csv(raw / "known.csv", known(host, 1 if quick else 5))
        write_csv(raw / "lifecycle.csv", lifecycle(host, 2 if quick else 20))
        write_csv(raw / "recovery.csv", recovery(host, 2 if quick else 10))
        rounds, seconds = (1, 5) if quick else (3, 30)
        write_csv(
            raw / "overhead_isolated.csv",
            overhead(host.client, host.pid, "isolated", rounds, seconds),
        )
        requests = 5 if quick else 200
        write_csv(
            raw / "api_isolated.csv",
            latency(host.client, "isolated", SMALL[0], rounds, requests),
        )
    commit = run(["git", "-C", str(REPO), "rev-parse", "HEAD:src/ballastd"])
    record_run(out, "isolated", started, ballastd_version=__version__, source_tree=commit)
