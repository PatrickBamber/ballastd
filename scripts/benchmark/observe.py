"""Record what Auto Optimise would have to decide from, on a machine in real use. Read only.

It sends ``GET /status`` with the read token and nothing else, so it cannot stop anything: the
daemon refuses every change with that token. One line of JSON per sample. Needs only the
standard library, and runs beside any daemon since 0.6.1.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

EVERY_S: Final = 5.0


def read_token(env_file: Path) -> str:
    """Only the read token. A file without one is an error: the other token could change things."""
    found = re.search(
        r"""^BALLASTD_READ_TOKEN=["']?([^"'\s,]+)""", env_file.read_text(), re.MULTILINE
    )
    if found is None:
        raise SystemExit("there is no BALLASTD_READ_TOKEN in that file")
    return found.group(1)


def fetch(url: str, token: str) -> dict[str, Any]:
    request = urllib.request.Request(
        f"{url}/status", headers={"Authorization": f"Bearer {token}"}, method="GET"
    )
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with direct.open(request, timeout=4) as answer:
        found: dict[str, Any] = json.load(answer)
    return found


def sample(status: dict[str, Any], at: float) -> dict[str, Any]:
    """What matters of one answer: no owner, address, path, lease or identifier of the machine."""
    return {
        "at": round(at, 1),
        "age_s": status["last_sweep_age_s"],
        "failed": status["last_sweep_error"] is not None,
        "busy": bool(
            status["stopping"]
            or status["inflight"]
            or status["unverified"]
            or status["inconsistent"]
            or any(status["starting"].values())
        ),
        "pools": {
            pool["pool"]: {
                "capacity": pool["capacity_bytes"],
                "room": pool["admissible_bytes"],
                "available": pool["observed_available_bytes"],
                "floor": pool["floor_bytes"],
            }
            for pool in status["pools"]
        },
        "domains": {d: pool["pool"] for pool in status["pools"] for d in pool["domains"]},
        "workloads": [
            {
                "id": each["workload_id"],
                "name": each["spec_name"],
                "state": each["state"],
                "use": each["use"] and each["use"]["state"],
                "last_used_s": each["use"] and each["use"]["last_used_s"],
                "reclaimable": bool(each["use"] and each["use"]["reclaimable"]),
                "reason": each["use"] and each["use"]["reason"],
                "charges": each["charges"],
                "usage": each["usage"],
                "start_s": each["typical_start_s"],
            }
            for each in status["workloads"]
        ],
    }


def record(url: str, token: str, out: Path, hours: float) -> None:
    """A failed question is recorded as one: a gap must not look like a quiet time."""
    end = time.time() + hours * 3600
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as file:
        while (at := time.time()) < end:
            try:
                line = sample(fetch(url, token), at)
            except (OSError, ValueError, KeyError) as exc:
                line = {"at": round(at, 1), "error": type(exc).__name__}
            file.write(json.dumps(line, separators=(",", ":")) + "\n")
            file.flush()
            time.sleep(max(0.0, EVERY_S - (time.time() - at)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8091")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--hours", type=float, default=24.0)
    args = parser.parse_args()
    if urlsplit(args.url).hostname not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("only a daemon on this machine")
    record(args.url, read_token(args.env_file), args.out, args.hours)


if __name__ == "__main__":
    main()
