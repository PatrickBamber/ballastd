#!/usr/bin/env python3
"""What the background QoS of a batch job does for a task that has to answer quickly, on a Mac.

    python3 scripts/mac_trial.py BCOORD OUT.csv

The probe answers one request after the other. Each is work for four threads, so it needs
processors at once, and it notes how long every answer took. Next to it run twice as many busy
processes as there are processors, started directly or through ``bcoord run`` with each
``macos.batch``. Then limits of one and two processors, for a batch job with ``nice``.

The rules were fixed before the first run of this version:

- The default is, of the three levels, the one with the most batch work next to the probe, among
  those whose p95 is at most 1.25 times that of the best level.
- A limit holds if the median use is at most 1.25 times the limit.

The first version had the first rule, too, but its probe slept between short pieces of work on one
thread. Alone it was no faster than next to a crowd, so it could not show any harm. This one
decides.

Needs only the standard library. It writes in a temporary directory with a HOME of its own.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LEVELS = ("nice", "utility", "background")
REPEATS = 5
PROBE_S = 6.0
LEAD_S = 2.0
BLOCK = b"x" * 65536


def work(count: int) -> None:
    for _ in range(count):
        hashlib.sha256(BLOCK).digest()


def burn(seconds: float) -> None:
    began, done = time.monotonic(), 0
    while time.monotonic() - began < seconds:
        work(20)
        done += 20
    print(done / (time.monotonic() - began))


def crowd(seconds: float) -> None:
    """Busy processes, and at the end what they did per second and how many processors they used."""
    argv = [sys.executable, __file__, "_burn", str(seconds)]
    began = time.monotonic()
    many = [
        subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
        for _ in range(2 * (os.cpu_count() or 1))
    ]
    rate = sum(float(each.communicate()[0]) for each in many)
    used = os.times()
    cpus = (used.children_user + used.children_system) / (time.monotonic() - began)
    print(json.dumps({"rate": rate, "cpus": cpus}))


def probe(seconds: float) -> None:
    took: list[float] = []
    end = time.monotonic() + seconds
    with ThreadPoolExecutor(4) as pool:
        while (began := time.monotonic()) < end:
            list(pool.map(work, [200] * 4))
            took.append((time.monotonic() - began) * 1000)
    took.sort()

    def at(part: float) -> float:
        return round(took[min(len(took) - 1, int(part * len(took)))], 3)

    found = {"p50_ms": at(0.5), "p95_ms": at(0.95), "p99_ms": at(0.99), "answers": len(took)}
    print(json.dumps(found))


def main(bcoord: str, out: Path) -> None:
    rows: list[dict[str, object]] = []
    arms = ["alone", "plain", *LEVELS]
    order = random.Random(1)
    with tempfile.TemporaryDirectory(prefix="bcoord-trial-") as home:
        env = {**os.environ, "HOME": home}
        env = {k: v for k, v in env.items() if k not in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
        me = [sys.executable, str(Path(__file__).resolve())]

        def tell(*arguments: str) -> None:
            subprocess.run([bcoord, *arguments], env=env, check=True, stdout=subprocess.DEVNULL)

        def start(*argv: str) -> subprocess.Popen[str]:
            return subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, text=True)

        def answer(process: subprocess.Popen[str]) -> dict[str, float]:
            found: dict[str, float] = json.loads(process.communicate()[0])
            return found

        tell("enable")
        tell("config", "set", "limits.allowed", "true")
        quick = [bcoord, "run", "--class", "latency", "--", *me, "_probe", str(PROBE_S)]
        for repeat in range(1, REPEATS + 1):
            order.shuffle(arms)
            for arm in arms:
                if arm in LEVELS:
                    tell("config", "set", "macos.batch", arm)
                through = [bcoord, "run", "--"] if arm in LEVELS else []
                lasts = str(PROBE_S + 2 * LEAD_S)
                batch = None if arm == "alone" else start(*through, *me, "_crowd", lasts)
                time.sleep(LEAD_S)
                told = answer(start(*quick))
                did = {} if batch is None else answer(batch)
                row: dict[str, object] = {"repeat": repeat, "arm": arm}
                row |= told
                row["batch_per_s"] = round(did["rate"], 1) if did else ""
                row["batch_cpus"] = round(did["cpus"], 2) if did else ""
                rows.append(row)
                print(row, flush=True)
                time.sleep(1)
        tell("config", "set", "macos.batch", "nice")
        for repeat in range(1, REPEATS + 1):
            for limit in ("1", "2"):
                did = answer(start(bcoord, "run", "--cpus", limit, "--", *me, "_crowd", "6"))
                row = dict.fromkeys(rows[0], "") | {"repeat": repeat, "arm": f"limit-{limit}"}
                row |= {"batch_per_s": round(did["rate"], 1), "batch_cpus": round(did["cpus"], 2)}
                rows.append(row)
                print(row, flush=True)
    with out.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    if sys.argv[1] == "_burn":
        burn(float(sys.argv[2]))
    elif sys.argv[1] == "_crowd":
        crowd(float(sys.argv[2]))
    elif sys.argv[1] == "_probe":
        probe(float(sys.argv[2]))
    else:
        main(sys.argv[1], Path(sys.argv[2]))
