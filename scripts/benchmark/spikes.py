"""Which cheap method sees a short memory spike? Host memory, CUDA memory and vLLM's KV cache."""

from __future__ import annotations

import os
import random
import signal
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ballastd import __version__
from ballastd.client import ApiError
from benchmark import speed
from benchmark.common import (
    GIB,
    MIB,
    cgroup_of,
    gpu_by_pid,
    milliseconds,
    now,
    record_run,
    working_set,
    write_csv,
)
from benchmark.isolated import PORT, Daemon, Row, daemon, profile

SPIKE_MIB = 512
HOST_MS = (50, 200, 1000, 3000)
CUDA_MS = (200, 1000)
TRACE_S = 0.02
STARTS = threading.Lock()


def profiles(work: Path) -> str:
    text = ""
    for index, ms in enumerate(HOST_MS):
        sizes = {"spike": SPIKE_MIB, "spike-ms": ms}
        text += profile(f"host-{ms}", PORT + 40 + index, work, sizes, GIB)
    for index, ms in enumerate(CUDA_MS):
        sizes = {"cuda": 0, "spike": SPIKE_MIB, "spike-ms": ms, "spike-on-gpu": 1}
        text += profile(f"cuda-{ms}", PORT + 50 + index, work, sizes, GIB)
    return text


def usage_of(host: Daemon, workload: str) -> tuple[int, int]:
    """Usage at the last sweep, and the highest that the daemon has seen."""
    for load in host.client.call("GET", "/status")["workloads"]:
        if load["workload_id"] == workload:
            return sum(load["usage"].values()), sum(load["pool_peak_bytes"].values())
    raise LookupError(workload)


def together(host: Daemon, tries: int) -> list[Row]:
    """Four small programs asked for at the same moment, with far more memory than they need."""
    rows: list[Row] = []
    names = [f"host-{ms}" for ms in HOST_MS]

    def start(name: str) -> tuple[str, dict[str, object] | None]:
        try:
            return "started", host.acquire(name)
        except ApiError as error:
            return error.code, None

    with ThreadPoolExecutor(len(names)) as pool:
        for number in range(1, tries + 1):
            for answer, lease in list(pool.map(start, names)):
                rows.append({"round": number, "answer": answer})
                if lease is not None:
                    host.release(lease)
    return rows


def one_spike(host: Daemon, name: str, delay: float) -> Row:
    with STARTS:
        lease = host.acquire(name)
    pid, ms = lease["pid"], int(name.partition("-")[2])
    group, on_gpu = cgroup_of(pid), name.startswith("cuda")
    time.sleep(4.5 + delay)
    base, _ = usage_of(host, lease["workload_id"])
    bare = working_set(group)
    trace: list[int] = []
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(TRACE_S):
            trace.append(gpu_by_pid().get(pid, 0) if on_gpu else working_set(group))

    with (group / "memory.peak").open("r+") as peak, ThreadPoolExecutor(1) as pool:
        peak.write("reset\n")
        peak.flush()
        gpu_bare = gpu_by_pid().get(pid, 0) if on_gpu else 0
        watching = pool.submit(watch)
        os.kill(pid, signal.SIGUSR1)
        time.sleep(ms / 1000 + 3)
        stop.set()
        watching.result()
        peak.seek(0)
        begun = time.perf_counter()
        kernel = int(peak.read())
        cost = (time.perf_counter() - begun) * 1e6
    _, seen = usage_of(host, lease["workload_id"])
    host.release(lease)
    return {
        "kind": "cuda" if on_gpu else "host",
        "spike_ms": ms,
        "spike_bytes": SPIKE_MIB * MIB,
        "held_ms": round((host.event(pid, "spike-end") - host.event(pid, "spike-start")) * 1000, 1),
        "sweep_peak_bytes": seen - base,
        "kernel_peak_bytes": kernel - bare,
        "trace_peak_bytes": max(trace) - (gpu_bare if on_gpu else bare),
        "trace_samples": len(trace),
        "kernel_read_us": round(cost, 1),
    }


def memory(rounds: int) -> tuple[list[Row], list[Row]]:
    order, rows = random.Random(3), []
    names = [f"host-{ms}" for ms in HOST_MS] + [f"cuda-{ms}" for ms in CUDA_MS]
    with daemon(profiles) as host, ThreadPoolExecutor(len(names)) as pool:
        for number in range(1, rounds + 1):
            jobs = [pool.submit(one_spike, host, name, order.uniform(0, 2)) for name in names]
            rows += [{"round": number, **job.result()} for job in jobs]
        return rows, together(host, 2 * rounds)


def cache(model: str, rounds: int) -> list[Row]:
    """Fill part of the KV cache of the running model for a moment, reading /metrics all along."""
    rows: list[Row] = []
    words = "one two three four five six seven eight nine ten " * 900
    for number in range(1, rounds + 1):
        speed.wait_until_free()
        time.sleep(1)
        tokens = speed.counter("prompt_tokens_total")
        begun = time.monotonic()
        with ThreadPoolExecutor(1) as pool:
            asked = pool.submit(speed.ask, model, f"{uuid.uuid4()} {words} Count on.", 8)
            while time.monotonic() - begun < 6:
                reading = time.monotonic()
                filled = speed.counter("kv_cache_usage_perc")
                rows.append(
                    {
                        "round": number,
                        "t_ms": milliseconds(begun),
                        "read_ms": milliseconds(reading),
                        "kv_share": round(filled, 5),
                        "prompt_tokens": 0,
                    }
                )
                time.sleep(0.05)
            asked.result()
        rows[-1]["prompt_tokens"] = int(speed.counter("prompt_tokens_total") - tokens)
    return rows


def main(out: Path, model: str, *, quick: bool) -> None:
    started = now()
    found, starts = memory(1 if quick else 10)
    write_csv(out / "raw" / "spikes.csv", found)
    write_csv(out / "raw" / "together.csv", starts)
    if "VLLM_PORT_KEY" in os.environ:
        write_csv(out / "raw" / "kv_spikes.csv", cache(model, 1 if quick else 5))
    record_run(out, "spikes", started, ballastd_version=__version__)
