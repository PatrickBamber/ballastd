"""Shows that waiting ``bcoord run`` jobs start in the order that the policy of ballastd says.

It needs ``bcoord`` (switched on) and ``ballast`` on the path, and ``BALLAST_URL`` with the address
of a daemon made for this test: it fills the memory of that daemon and changes its queue policy.
``smoke.sh`` starts such a daemon. Exit code 0: every order was right.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

MIB = 1024**2
JOBS = (
    ("ann-1", ["--thread", "ann", "--priority", "1", "--estimate", "90", "--max-wait", "600"]),
    ("ann-2", ["--thread", "ann", "--priority", "9", "--estimate", "40", "--max-wait", "400"]),
    ("bob-1", ["--thread", "bob", "--priority", "6", "--estimate", "5", "--max-wait", "500"]),
)
ORDERS = {
    "fifo": ["ann-1", "ann-2", "bob-1"],
    "priority": ["ann-2", "bob-1", "ann-1"],
    "shortest": ["bob-1", "ann-2", "ann-1"],
    "fair_share": ["bob-1", "ann-1", "ann-2"],
    "deadline": ["ann-2", "bob-1", "ann-1"],
}
WRITE = "import sys; open(sys.argv[1], 'a').write(sys.argv[2] + '\\n')"


def call(method: str, path: str, body: dict[str, object] | None = None) -> Any:
    request = urllib.request.Request(  # noqa: S310
        os.environ["BALLAST_URL"] + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as answer:  # noqa: S310
        return json.load(answer)


def status() -> str:
    done = subprocess.run(["bcoord", "status"], capture_output=True, text=True, check=True)  # noqa: S607
    return done.stdout


def waiting() -> int:
    shown = status()
    return sum(f"waiting: {name}" in shown for name, _ in JOBS)


def observed(policy: str, room: int, log: Path) -> list[str]:
    command = ["ballast", "advanced", "set", f"queue_policy={policy}", "queue_ageing_s=0"]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
    given = {"size": f"{room - 64}MiB", "owner": "blocker", "ttl_s": 600}
    made = call("POST", "/reservations", given)["reservation"]
    running = []
    try:
        for number, (name, options) in enumerate(JOBS, 1):
            run = ["bcoord", "run", "--mem", f"{room * 6 // 10}M", "--label", name, *options]
            run += ["--", sys.executable, "-c", WRITE, str(log), name]
            running.append(subprocess.Popen(run, stderr=subprocess.DEVNULL))
            until = time.monotonic() + 120
            while waiting() < number:
                if time.monotonic() > until:
                    raise SystemExit(f"{name} does not wait:\n{status()}")
                time.sleep(0.3)
    finally:
        call("DELETE", f"/reservations/{made['reservation_id']}", {"owner": "blocker"})
    codes = [each.wait(600) for each in running]
    if any(codes):
        raise SystemExit(f"{policy}: the jobs ended with {codes}")
    return log.read_text(encoding="utf-8").split()


def main() -> int:
    command = ["bcoord", "config", "set", "queue.ageing_s", "0"]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
    pools = call("GET", "/status")["pools"]
    ram = next(pool for pool in pools if pool["kind"] in ("ram", "unified"))
    room = ram["admissible_bytes"] // MIB
    right = True
    with tempfile.TemporaryDirectory() as directory:
        for policy, expected in ORDERS.items():
            found = observed(policy, room, Path(directory) / f"{policy}.log")
            right = right and found == expected
            verdict = "" if found == expected else "  WRONG"
            print(f"{policy}: {' '.join(found)}{verdict}", flush=True)
    return 0 if right else 1


if __name__ == "__main__":
    sys.exit(main())
