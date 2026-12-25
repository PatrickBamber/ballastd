"""Starts and stops of real workloads, from the audit log of the production daemon."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from benchmark.common import now, record_run, run, write_csv

LINE = re.compile(r"^(\S+ \S+) INFO ballastd\.audit event=workload\.(\w+) (.*)$")
FIELD = re.compile(r"(\w+)=(\S+)")
STAMP = "%Y-%m-%d %H:%M:%S,%f"


def durations(text: str, names: set[str]) -> list[dict[str, object]]:
    """One row per finished start or verified stop of the named profiles, without IDs."""
    rows: list[dict[str, object]] = []
    stopping: dict[str, datetime] = {}
    version = ""
    for line in text.splitlines():
        if banner := re.match(r"^ballastd (\S+) listening on ", line):
            version = banner[1]
            stopping.clear()
        if not (match := LINE.match(line)):
            continue
        at, event = datetime.strptime(match[1], STAMP), match[2]
        fields = dict(FIELD.findall(match[3]))
        name, workload = fields.get("spec", ""), fields.get("workload_id", "")
        if name not in names:
            continue
        seconds: float | None = None
        if event == "stopping":
            stopping[workload] = at
        elif event == "ready" and fields.get("readiness", "-") != "-":
            seconds = float(fields["elapsed_s"])
        elif event == "stopped" and workload in stopping and fields.get("release") == "verified":
            seconds = round((at - stopping.pop(workload)).total_seconds(), 3)
        if seconds is not None:
            rows.append(
                {
                    "at": at.isoformat(timespec="seconds"),
                    "ballastd_version": version,
                    "workload": name,
                    "step": "start" if event == "ready" else "stop",
                    "seconds": seconds,
                }
            )
    return rows


def main(out: Path, names: set[str]) -> None:
    started = now()
    text = run(["journalctl", "--user", "-u", "ballastd", "--no-pager", "-o", "cat"])
    write_csv(out / "raw" / "journal.csv", durations(text, names))
    record_run(out, "journal", started)
