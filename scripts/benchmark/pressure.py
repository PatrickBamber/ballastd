"""Does ballastd keep a second model from pushing the host into swap, and does it show swap?

Everything here is small. Where memory has to look short, a reservation in the isolated daemon
takes the rest of the ledger. Only the capped program ever swaps, slowly, inside its own cgroup,
so that the pressure of the whole host stays below what stops admissions.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ballastd import __version__
from ballastd.client import ApiError
from benchmark.common import (
    GIB,
    MIB,
    cgroup_of,
    meminfo,
    milliseconds,
    now,
    record_run,
    write_csv,
)
from benchmark.isolated import PORT, Daemon, Row, daemon, profile

ALLOCATED_MIB = 768
CAP_MIB = 384
CALM = 30.0


def profiles(work: Path) -> str:
    slow = {"private": 256, "delay-ms": 4000}
    return "".join(
        [
            profile("first-model", PORT + 60, work, slow, 2 * GIB),
            profile("second-model", PORT + 61, work, {"private": 256}, 2 * GIB),
            profile("under-declared", PORT + 62, work, {"private": 1024}, 256 * MIB),
            profile("vllm-90", PORT + 64, work, {}, GIB, extra=["--gpu-memory-utilization", "0.9"]),
            profile("vllm-1", PORT + 65, work, {}, GIB, extra=["--gpu-memory-utilization=0.01"]),
            profile("vllm-unset", PORT + 66, work, {}, GIB),
            profile("capped", PORT + 63, work, {"private": ALLOCATED_MIB, "touch": 1}, GIB),
        ]
    )


def stall(path: Path) -> dict[str, float]:
    found = {}
    for line in path.read_text().splitlines():
        kind, *pairs = line.split()
        values = dict(pair.split("=") for pair in pairs)
        found[f"{kind}_avg10"] = float(values["avg10"])
        found[f"{kind}_us"] = float(values["total"])
    return found


def refusal(host: Daemon, name: str) -> str:
    try:
        lease = host.acquire(name, approved_victims=[])
    except ApiError as error:
        return str(error.response.data["error"]["code"])
    host.release(lease)
    return "admitted"


def room(host: Daemon) -> int:
    return int(host.client.call("GET", "/status")["pools"][0]["admissible_bytes"])


def gate(host: Daemon, rounds: int) -> list[Row]:
    """A second model that does not fit, at rest and while the first one still loads."""
    rows: list[Row] = []

    def note(number: int, case: str, answer: str, expected: bool, ms: float) -> None:
        swap = meminfo("SwapTotal") - meminfo("SwapFree")
        rows.append(
            {
                "round": number,
                "case": case,
                "answer": answer,
                "as_expected": int(expected),
                "ms": ms,
                "swap_used_bytes": swap,
            }
        )

    for number in range(1, rounds + 1):
        filler = host.reserve(room(host) - GIB)
        begun = time.monotonic()
        answer = refusal(host, "second-model")
        note(number, "does-not-fit", answer, answer != "admitted", milliseconds(begun))
        host.unreserve(filler)

        filler = host.reserve(room(host) - 3 * GIB)
        body = {"workload": "first-model", "owner": "benchmark"}
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(host.client.call, "POST", "/leases", body)
            time.sleep(1.5)
            plan = host.client.call("POST", "/plan", {"workload": "second-model"})
            loading = not first.done()
            answer = "refused" if not plan["feasible"] else "admitted"
            note(number, "first-still-loads", answer, loading and answer == "refused", 0.0)
            lease = first.result()["lease"]
        host.release(lease)
        host.unreserve(filler)
    return rows


def undeclared(host: Daemon) -> Row:
    """A program that takes four times its charge: admitted, but is it noticed?"""
    before = room(host)
    lease = host.acquire("under-declared")
    time.sleep(5)
    status = host.client.call("GET", "/status")
    load = next(x for x in status["workloads"] if x["workload_id"] == lease["workload_id"])
    plan = host.client.call("POST", "/optimise/plan", {})
    kinds = sorted({item["kind"] for item in plan["advice"]})
    host.release(lease)
    return {
        "charge_bytes": sum(load["charges"].values()),
        "usage_bytes": sum(load["usage"].values()),
        "state": load["state"],
        "room_lost_bytes": before - status["pools"][0]["admissible_bytes"],
        "advice": " ".join(kinds),
    }


def swapping(host: Daemon, seconds: float) -> list[Row]:
    """Cap one program below its size, let it touch its memory, and compare what is visible."""
    rows: list[Row] = []
    lease = host.acquire("capped")
    group = cgroup_of(lease["pid"])
    time.sleep(3)
    begun, capped = time.monotonic(), False
    try:
        while (at := time.monotonic() - begun) < seconds:
            if at > 2 and not capped:
                (group / "memory.high").write_text(str(CAP_MIB * MIB))
                os.kill(lease["pid"], signal.SIGUSR1)
                capped = True
            whole, own = stall(Path("/proc/pressure/memory")), stall(group / "memory.pressure")
            status = host.client.call("GET", "/status")
            load = status["workloads"][0]
            rows.append(
                {
                    "t_s": round(at, 2),
                    "capped": int(capped),
                    "resident_bytes": int((group / "memory.current").read_text()),
                    "swapped_bytes": int((group / "memory.swap.current").read_text()),
                    "ballastd_usage_bytes": sum(load["usage"].values()),
                    "ballastd_debt_bytes": load["outstanding_bytes"],
                    "ballastd_some_avg10": status["psi"]["some_avg10"],
                    "ballastd_thrashing": int(status["psi"]["thrashing"]),
                    "host_some_avg10": whole["some_avg10"],
                    "host_full_avg10": whole["full_avg10"],
                    "scope_some_avg10": own["some_avg10"],
                    "scope_some_us": int(own["some_us"]),
                    "swap_named_in_status": int("swap" in str(status).lower()),
                }
            )
            if whole["some_avg10"] > CALM:
                print("stopped early: the pressure of the host rises too far")
                break
            time.sleep(0.2)
    finally:
        (group / "memory.high").write_text("max")
        host.release(lease)
    return rows


def asks(host: Daemon) -> list[Row]:
    """The real command line on a vLLM command whose memory share is, or is not, free."""
    rows: list[Row] = []
    flag = "--gpu-memory-utilization"
    ballast = [sys.executable, "-m", "ballastd"]
    for name, case in (("vllm-90", "too-much"), ("vllm-1", "enough"), ("vllm-unset", "no-flag")):
        url = ["--url", f"http://127.0.0.1:{PORT}"]
        plan = subprocess.run([*ballast, "plan", name, *url], capture_output=True, text=True)
        lease = ["lease", "acquire", name, *url, "--owner", "benchmark"]
        taken = subprocess.run([*ballast, *lease], capture_output=True, text=True)
        print(plan.stdout + plan.stderr + taken.stdout + taken.stderr)
        rows.append(
            {
                "case": case,
                "plan_exit": plan.returncode,
                "plan_warns": int(flag in plan.stdout + plan.stderr),
                "acquire_exit": taken.returncode,
                "acquire_warns": int(flag in taken.stdout + taken.stderr),
            }
        )
    host.client.call("POST", "/drain", {})
    return rows


def main(out: Path, *, quick: bool) -> None:
    started = now()
    with daemon(profiles) as host:
        write_csv(out / "raw" / "gate.csv", gate(host, 1 if quick else 10))
        write_csv(out / "raw" / "warning.csv", asks(host))
        write_csv(out / "raw" / "undeclared.csv", [undeclared(host)])
        write_csv(out / "raw" / "swap.csv", swapping(host, 6 if quick else 15))
    record_run(out, "pressure", started, ballastd_version=__version__)
