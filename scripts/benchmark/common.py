"""Raw files, percentiles and reading the host's own counters."""

from __future__ import annotations

import csv
import json
import math
import os
import platform
import re
import subprocess
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GIB = 1 << 30
MIB = 1 << 20
CGROUPS = Path("/sys/fs/cgroup")
REPO = Path(__file__).resolve().parents[2]


def percentile(values: Iterable[float], percent: float) -> float:
    """Nearest rank: always one of the values, never interpolated."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("no values")
    return ordered[max(1, math.ceil(percent / 100 * len(ordered))) - 1]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def run(argv: Sequence[str], *, timeout: float = 60.0) -> str:
    done = subprocess.run(list(argv), check=True, capture_output=True, text=True, timeout=timeout)
    return done.stdout.strip()


def write_csv(path: Path, rows: Sequence[Mapping[str, object]]) -> None:
    """Write one raw file. A failed suite leaves no file, rather than half of one."""
    if not rows:
        raise ValueError(f"no rows for {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{path.name}: {len(rows)} rows")


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def outside(out: Path) -> Path:
    """Raw data is private: refuse to write it into the public repository."""
    found = out.expanduser().resolve()
    if found.is_relative_to(REPO):
        raise ValueError("raw data belongs outside this repository")
    return found


def record_run(out: Path, suite: str, started: str, **facts: object) -> None:
    """Add what a suite ran on, and when, to ``run.json``. Nothing that names the machine."""
    path = out / "run.json"
    data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {"suites": {}}
    git = ["git", "-C", str(REPO)]
    data["suites"][suite] = {
        "started": started,
        "ended": now(),
        "harness_commit": run([*git, "rev-parse", "HEAD"]),
        "harness_modified": bool(
            run([*git, "status", "--porcelain", "--", "scripts/benchmark", "src"])
        ),
        **facts,
    }
    data["host"] = {
        "machine": platform.machine(),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "cpus": len(Path("/proc/cpuinfo").read_text().split("processor\t")) - 1,
        "memory_total_bytes": meminfo("MemTotal"),
        "gpu": run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"]),
    }
    write_json(path, data)


def meminfo(key: str) -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        if name == key:
            return int(rest.split()[0]) * 1024
    raise KeyError(key)


def cgroup_of(pid: int) -> Path:
    line = Path(f"/proc/{pid}/cgroup").read_text().strip().splitlines()[-1]
    return CGROUPS / line.partition("::")[2].lstrip("/")


def working_set(group: Path) -> int:
    current = int((group / "memory.current").read_text())
    stat = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    return max(0, current - int(stat["inactive_file"]) - int(stat["active_file"]))


def gpu_by_pid() -> dict[int, int]:
    """What ``nvidia-smi`` says each compute process holds."""
    held: dict[int, int] = {}
    query = ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"]
    for line in run(query).splitlines():
        pid, used = (part.strip() for part in line.split(","))
        held[int(pid)] = held.get(int(pid), 0) + int(used) * MIB
    return held


def file_cache(group: Path) -> int:
    stat = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    return int(stat["inactive_file"]) + int(stat["active_file"])


def started_at(pid: int) -> float:
    """When the kernel made the process, on the monotonic clock, to within one tick."""
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    asleep = time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
    return int(fields[19]) / os.sysconf("SC_CLK_TCK") - asleep


def pids_of(group: Path) -> set[int]:
    return {int(pid) for file in group.rglob("cgroup.procs") for pid in file.read_text().split()}


def cpu_seconds(pid: int, ticks: int) -> float:
    """CPU time of a process and of its children that have ended."""
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    return sum(int(value) for value in fields[11:15]) / ticks


def rollup(pid: int) -> tuple[int, int]:
    """RSS and PSS in bytes."""
    text = Path(f"/proc/{pid}/smaps_rollup").read_text()
    found = dict(re.findall(r"^(Rss|Pss):\s+(\d+) kB$", text, re.MULTILINE))
    return int(found["Rss"]) * 1024, int(found["Pss"]) * 1024


def milliseconds(since: float) -> float:
    return round((time.monotonic() - since) * 1000, 3)
