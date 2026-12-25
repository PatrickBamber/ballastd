#!/usr/bin/env python3
"""What the background QoS of a batch job does for a task that has to answer quickly, on a Mac.

    python3 scripts/mac_trial.py BCOORD OUT.csv

A probe wakes up 40 times a second, does a few milliseconds of work and notes how long after its
time it was done. Next to it run twice as many busy processes as there are processors, started
directly or through ``bcoord run`` with each ``macos.batch``. The same without the probe shows
what that costs when nobody else needs the processor. Then a limit of two processors.

The rule for the default, fixed before the first run: of the three levels, the one with the most
batch work next to the probe, among those whose p95 is at most 1.25 times that of the best level.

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
from pathlib import Path

LEVELS = ("nice", "utility", "background")
REPEATS = 5
PROBE_S = 10.0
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
    late: list[float] = []
    begins: list[float] = []
    due = time.monotonic() + 0.2
    end = due + seconds
    while due < end:
        time.sleep(max(0.0, due - time.monotonic()))
        begins.append((time.monotonic() - due) * 1000)
        work(100)
        late.append((time.monotonic() - due) * 1000)
        due = max(due + 0.025, time.monotonic())
    late.sort()
    begins.sort()

    def at(values: list[float], part: float) -> float:
        return round(values[min(len(values) - 1, int(part * len(values)))], 3)

    found = {"p50_ms": at(late, 0.5), "p95_ms": at(late, 0.95), "p99_ms": at(late, 0.99)}
    print(json.dumps({**found, "begin_p95_ms": at(begins, 0.95), "answers": len(late)}))


def main(bcoord: str, out: Path) -> None:
    rows: list[dict[str, object]] = []
    arms = [("alone", True), *((arm, seen) for arm in ("plain", *LEVELS) for seen in (True, False))]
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
            for arm, seen in arms:
                if arm in LEVELS:
                    tell("config", "set", "macos.batch", arm)
                through = [bcoord, "run", "--"] if arm in LEVELS else []
                lasts = str(PROBE_S + 2 * LEAD_S)
                batch = None if arm == "alone" else start(*through, *me, "_crowd", lasts)
                time.sleep(LEAD_S)
                told = answer(start(*quick)) if seen else {}
                did = {} if batch is None else answer(batch)
                row = {"repeat": repeat, "arm": arm, "probe": int(seen)}
                for name in ("p50_ms", "p95_ms", "p99_ms", "begin_p95_ms", "answers"):
                    row[name] = told.get(name, "")
                row["batch_per_s"] = round(did["rate"], 1) if did else ""
                row["batch_cpus"] = round(did["cpus"], 2) if did else ""
                rows.append(row)
                print(row, flush=True)
                time.sleep(1)
        tell("config", "set", "macos.batch", "nice")
        for repeat in range(1, REPEATS + 1):
            did = answer(start(bcoord, "run", "--cpus", "2", "--", *me, "_crowd", "8"))
            row = dict.fromkeys(rows[0], "")
            row |= {"repeat": repeat, "arm": "limit-2", "probe": 0}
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
