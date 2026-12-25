"""The production daemon, looked at from outside. Only reads: GET, and POST /plan (a dry run)."""

from __future__ import annotations

import os
import random
import time
from pathlib import Path
from typing import Any

from ballastd.client import BallastClient
from ballastd.clientconf import resolve_connection
from benchmark.common import (
    cgroup_of,
    cpu_seconds,
    gpu_by_pid,
    milliseconds,
    now,
    pids_of,
    record_run,
    rollup,
    run,
    working_set,
    write_csv,
)

Row = dict[str, object]


def production() -> BallastClient:
    """The daemon that ``ballast status`` asks, with a token that may only read."""
    connection = resolve_connection("read")
    return BallastClient(connection.url, uds=connection.uds, token=connection.token, timeout=30)


def accuracy(client: BallastClient, samples: int, interval: float) -> list[Row]:
    rows: list[Row] = []
    begun = time.monotonic()
    for index in range(samples):
        time.sleep(max(0.0, begun + index * interval - time.monotonic()))
        status = client.call("GET", "/status")
        gpu = gpu_by_pid()
        leases = {lease["workload_id"]: lease["pid"] for lease in status["leases"]}
        for load in status["workloads"]:
            pid = leases.get(load["workload_id"])
            if load["state"] != "running" or pid is None:
                continue
            group = cgroup_of(pid)
            members = pids_of(group)
            rows.append(
                {
                    "t_s": round(time.monotonic() - begun, 1),
                    "workload": load["spec_name"],
                    "charge_bytes": sum(load["charges"].values()),
                    "ballastd_gpu_bytes": load["memory"]["gpu_bytes"] or 0,
                    "ballastd_host_bytes": load["memory"]["host_bytes"] or 0,
                    "separate_gpu_bytes": sum(gpu.get(member, 0) for member in members),
                    "separate_host_bytes": working_set(group),
                }
            )
    return rows


def overhead(client: BallastClient, pid: int, daemon: str, rounds: int, seconds: int) -> list[Row]:
    ticks = os.sysconf("SC_CLK_TCK")
    rows: list[Row] = []
    for number in range(1, rounds + 1):
        for phase in ("idle", "polled"):
            cpu, begun = cpu_seconds(pid, ticks), time.monotonic()
            for second in range(seconds):
                if phase == "polled":
                    client.call("GET", "/status")
                time.sleep(max(0.0, begun + second + 1 - time.monotonic()))
            wall = time.monotonic() - begun
            rss, pss = rollup(pid)
            rows.append(
                {
                    "daemon": daemon,
                    "round": number,
                    "phase": phase,
                    "wall_s": round(wall, 3),
                    "cpu_s": round(cpu_seconds(pid, ticks) - cpu, 3),
                    "rss_bytes": rss,
                    "pss_bytes": pss,
                }
            )
    return rows


def latency(
    client: BallastClient, daemon: str, workload: str, rounds: int, requests: int
) -> list[Row]:
    rows: list[Row] = []
    calls: list[tuple[str, str, Any]] = [
        ("GET", "/health", None),
        ("GET", "/status", None),
        ("GET", "/workloads", None),
        ("GET", "/profiles", None),
        ("POST", "/plan", {"workload": workload}),
    ]
    order = random.Random(20261225)
    for method, path, body in calls:
        client.request(method, path, body)
    for number in range(1, rounds + 1):
        batch = calls * requests
        order.shuffle(batch)
        for method, path, body in batch:
            begun = time.monotonic()
            answer = client.request(method, path, body)
            if answer.status != 200:
                raise RuntimeError(f"{method} {path} answered {answer.status}")
            rows.append(
                {
                    "daemon": daemon,
                    "round": number,
                    "endpoint": f"{method} {path}",
                    "ms": milliseconds(begun),
                    "status": answer.status,
                }
            )
    return rows


def main(out: Path, *, quick: bool) -> None:
    client, started = production(), now()
    about = client.call("GET", "/about")
    pid = int(run(["systemctl", "--user", "show", "ballastd", "-p", "MainPID", "--value"]))
    profile = client.call("GET", "/status")["workloads"][0]["spec_name"]
    raw = out / "raw"
    write_csv(raw / "live.csv", accuracy(client, 3 if quick else 60, 2 if quick else 5))
    rounds, seconds = (1, 5) if quick else (3, 60)
    write_csv(raw / "overhead_production.csv", overhead(client, pid, "production", rounds, seconds))
    requests = 5 if quick else 200
    write_csv(raw / "api_production.csv", latency(client, "production", profile, rounds, requests))
    record_run(out, "live", started, ballastd_version=about["version"], commit=about["commit"])
