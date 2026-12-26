#!/usr/bin/env python3
"""Check ``docs/benchmarks``: summaries only, nothing private, no raw data.

With ``--data`` (the private raw data) also that every decimal figure follows from it.
Exits 0 if clean, 1 if there is a finding.
"""

from __future__ import annotations

import argparse
import getpass
import json
import re
import socket
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_hygiene
from benchmark import report

ROOT = Path(__file__).resolve().parents[1] / "docs" / "benchmarks"
REPO = ROOT.parents[1]
GUIDES = {"README.md", "METHODOLOGY.md"}
RAW_SUFFIXES = {".csv", ".tsv", ".jsonl", ".ndjson", ".log", ".parquet", ".db", ".sqlite"}
RAW_LINE = re.compile(r"^\s*(?:[^|,]*,){4,}[^|,]*$")
MOST_RAW_LINES = 5
MOST_ROWS = 40
OWNER_HASHES = frozenset({"f558c0f4523dd215831f9393b9f620db7d3ccbd26085604d3c11eee95e422ffd"})
OWNER_LENGTHS = (13,)
PUBLIC_URL = re.compile(r"https://(?:github\.com|raw\.githubusercontent\.com)/PatrickBamber/", re.I)
PRIVATE = {
    "email_address": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "private_ipv6": re.compile(r"\b(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):[0-9a-f:]+", re.I),
    "private_host_name": re.compile(r"\b[\w-]+\.(?:ts\.net|local|lan|internal|home\.arpa)\b", re.I),
    "machine_host_name": re.compile(r"\b(?:spark|gx10|promaxgb10)-[0-9a-f]{4}\b", re.I),
    "mac_address": re.compile(r"\b(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b", re.I),
    "machine_or_boot_id": re.compile(
        r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|\b[0-9a-f]{32}\b", re.I
    ),
    "private_path": re.compile(r"(?<![\w.])(?:/(?:root|tmp|mnt|media|srv|run/user)/|~/)\S+"),
    "bearer_token": re.compile(
        r"\bBearer\s+[\w.~+/-]{8,}|_(?:TOKEN|KEY)[\"']?\s*[=:]\s*[\"']?[\w.~+/-]{8,}"
    ),
}
DECIMAL = re.compile(r"(?:(?<=[\s|(])-)?(?<![\w.])\d+\.\d+(?![\w]|\.\d)")


def privacy(text: str, name: str, words: Iterable[str] = ()) -> Iterator[str]:
    """``words``: further names that must not occur, such as those of this machine."""
    text = PUBLIC_URL.sub("", text)
    for finding in check_hygiene.scan_text(text, name):
        yield finding.format()
    for finding in check_hygiene.scan_text(
        text, name, blocked_hashes=OWNER_HASHES, substring_lengths=OWNER_LENGTHS
    ):
        if finding.rule == "blocked_org_name":
            yield f"{name}:{finding.line}: [user_name] names the owner of the machine"
    for number, line in enumerate(text.splitlines(), 1):
        for rule, pattern in PRIVATE.items():
            if pattern.search(line):
                yield f"{name}:{number}: [{rule}]"
        for word in words:
            if word.lower() in line.lower():
                yield f"{name}:{number}: [this_machine] a name of this machine or user"


def numbers(data: object) -> Iterator[float]:
    if isinstance(data, bool):
        return
    if isinstance(data, int | float):
        yield float(data)
    elif isinstance(data, dict):
        for value in data.values():
            yield from numbers(value)
    elif isinstance(data, list):
        for value in data:
            yield from numbers(value)


def untraced(text: str, known: set[float]) -> list[str]:
    """Decimal figures in ``text`` that are no rounding of a known one."""
    missing = []
    for found in DECIMAL.findall(text):
        places = len(found.partition(".")[2])
        if not any(f"{value:.{places}f}" == found for value in known):
            missing.append(found)
    return missing


def raw_text(text: str, name: str) -> Iterator[str]:
    """Raw data pasted into a page: lines of comma-separated values, JSON records, long tables."""
    lines = text.splitlines()
    values = [line for line in lines if RAW_LINE.match(line) and re.search(r"\d,.*\d,", line)]
    records = [line for line in lines if re.match(r'^\s*[{\[]\s*["{\[\d]', line)]
    if len(values) > MOST_RAW_LINES or len(records) > MOST_RAW_LINES:
        yield f"{name}: [raw_data] holds records instead of a summary"
    rows = 0
    for line in lines:
        rows = rows + 1 if line.startswith("|") else 0
        if rows == MOST_ROWS + 3:
            yield f"{name}: [raw_data] a table of more than {MOST_ROWS} rows is no summary"


def tracked_raw(repo: Path) -> Iterator[str]:
    for path in check_hygiene.git_tracked_files(repo):
        name = path.relative_to(repo)
        if path.suffix.lower() in RAW_SUFFIXES or name.parts[0] == "bench-data":
            yield f"{name}: [raw_data] raw files are kept privately"


def follows(page: Path, data: Path) -> Iterator[str]:
    """Compare a page with the private data of its run."""
    run = data / page.stem
    if not (run / "raw").is_dir():
        yield f"{page.name}: [no_data] nothing in the private data"
        return
    summary, expected = report.results(run)
    text = page.read_text(encoding="utf-8")
    if expected not in text:
        yield f"{page.name}: [stale] its results do not follow from the raw data"
    known = set(numbers(summary)) | set(numbers(json.loads((run / "run.json").read_text())))
    for figure in untraced(text.replace(expected, ""), known):
        yield f"{page.name}: [untraced] {figure} is not in the data"


def check(root: Path, words: Iterable[str] = (), data: Path | None = None) -> list[str]:
    words = tuple(words)
    findings: list[str] = []
    index = (root / "README.md").read_text(encoding="utf-8")
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        findings += privacy(name, name, words)
        if path.is_symlink() or not path.is_file() or path.suffix != ".md":
            findings.append(f"{name}: [raw_data] only summaries (.md) belong here")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        findings += privacy(text, name, words)
        findings += raw_text(text, name)
        if name in GUIDES:
            continue
        if f"({name})" not in index:
            findings.append(f"README.md: [index] {name} is not listed")
        if report.START not in text or report.END not in text:
            findings.append(f"{name}: [incomplete] has no computed results")
        elif data is not None:
            findings += follows(path, data)
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--this-machine",
        action="store_true",
        help="also search for the host and user name of this computer",
    )
    parser.add_argument("--data", type=Path, help="the private raw data, one folder per run")
    args = parser.parse_args()
    words = (socket.gethostname(), getpass.getuser()) if args.this_machine else ()
    findings = [*check(ROOT, words, args.data), *tracked_raw(REPO)]
    for finding in findings:
        print(finding, file=sys.stderr)
    print(f"benchmark check: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
