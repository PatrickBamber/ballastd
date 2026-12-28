#!/usr/bin/env python3
"""Check that every benchmark claim names the commit it was measured on.

Claim units, in README.md and ``docs/**/*.md``:

a. Each ``docs/benchmarks/*.md`` but README.md and METHODOLOGY.md is one unit and always
   a claim. Anchor: ``file``.
b. Each data row of the table with a ``Report`` column in docs/benchmarks/README.md is one
   unit. Anchor: the file name of the linked report, or the cells of a row without one.
c. In every other file each heading section (to the next heading of any level; the text
   before the first one is ``(top)``) is a claim if, outside fenced code, one block holds
   both a performance figure and a word of measurement. A block is a paragraph, a list item
   with its continuation lines, or a whole table, with or without outer
   pipes. A paragraph that ends in a colon is read together with the block that follows, or
   with each item of the list that follows. Words inside backticks do not count.

A repeated anchor in one file gets ``#2``, ``#3`` and so on.

A unit is stamped if its text has 7 to 40 lowercase hex digits with a letter and a digit
that name a commit. Without full history (a shallow clone, or no git) only the syntax is
checked. Otherwise ``scripts/benchmark_stamps.json`` needs an entry with a commit and its
evidence, or with a waiver. ``figures`` of an entry is a digest of all numbers of the unit
outside fenced code: prose may be reworded, a changed number needs a new review. A plus,
hyphen or U+2212 directly before a number is part of it, but not one that follows a word,
another number or a unit, as in a range.

Exits 0 if clean, 1 if there is a finding, 2 on an error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_hygiene

REPO = Path(__file__).resolve().parents[1]
SIDECAR = "scripts/benchmark_stamps.json"
LOG = "docs/benchmarks/"
LOG_INDEX = LOG + "README.md"
GUIDES = {LOG_INDEX, LOG + "METHODOLOGY.md"}

FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.*?)\s*#*\s*$")
ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
PIPE = re.compile(r"(?<!\\)\|")
RULE = re.compile(r":?-+:?")
NUMBER = re.compile(
    "(?:(?<![\\w%)\\]}.*`+\u2212\u00d7-])[*_`]*(?P<sign>[+\u2212-]))?"
    r"(?P<value>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)*)"
)
FIGURE = re.compile(
    "\\d\\s?(?:%|\u00d7|x(?![\\w-])|(?:ns|ms|\u00b5s|\u03bcs|s|h|seconds?|minutes?|hours?|times|[KMG]i?B|"
    "tok(?:ens)?(?:/s| per second)?|(?:req|requests|ops|jobs)(?:/s|/min| per second| per minute)|"
    "jobs|calls|MB/s)(?![\\w-]))"
)
WORD = re.compile(
    r"\bmedians?\b|\bp9\d\b|\bpercentiles?\b|\bthroughput\b|\blatency\b[^.]*\b(?:fell|rose|dropped)\b|"
    r"(?<!not )(?<!be )(?<!it is )\bmeasured\b(?! (?:use|usage|private|as used|limits))|"
    r"(?<!new )(?<!not a )\bmeasurements?\b|"
    r"\bbaseline\b|\bslowest\b|\bbenchmark results?\b|"
    r"\btook\b|\bspent\b|\bcost \d|"
    r"\bin (?:a|the) (?:test|trial)\b|\btrial (?:showed|measure)|\bwe saw\b",
    re.IGNORECASE,
)
SHA = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b")
HEX_COMMIT = re.compile(r"[0-9a-f]{7,40}")
HEX_DIGEST = re.compile(r"[0-9a-f]{16}")

Resolver = Callable[[str], bool]


@dataclass(frozen=True)
class Line:
    number: int
    text: str
    fenced: bool


@dataclass(frozen=True)
class Claim:
    file: str
    anchor: str
    line: int
    text: str
    figures: str


@dataclass(frozen=True)
class Entry:
    file: str
    anchor: str
    figures: str
    commit: str | None


@dataclass
class Outcome:
    findings: list[str]
    notes: list[str]
    stamped: int = 0
    by_commit: int = 0
    waived: int = 0


def parse_lines(text: str) -> list[Line]:
    """The lines of a document, each marked if it belongs to a fenced code block."""
    lines: list[Line] = []
    fence = ""
    for number, raw in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
        match = FENCE.match(raw)
        if match and match[1][0] == "`" and "`" in match[2]:
            match = None
        if not fence and match:
            fence = match[1]
            lines.append(Line(number, raw, True))
            continue
        lines.append(Line(number, raw, bool(fence)))
        if fence and match and match[1].startswith(fence) and not match[2].strip():
            fence = ""
    return lines


def digest(lines: Sequence[Line]) -> str:
    numbers = [
        (found["sign"] or "") + found["value"].replace(",", "")
        for line in lines
        if not line.fenced
        for found in NUMBER.finditer(line.text)
    ]
    return hashlib.sha256("\n".join(numbers).encode()).hexdigest()[:16]


def _claim(file: str, anchor: str, lines: Sequence[Line]) -> Claim:
    text = "\n".join(line.text for line in lines)
    return Claim(file, anchor, lines[0].number, text, digest(lines))


def _sections(lines: Sequence[Line]) -> Iterator[tuple[str, list[Line]]]:
    anchor = "(top)"
    body: list[Line] = []
    for line in lines:
        heading = None if line.fenced else HEADING.match(line.text)
        if heading:
            yield anchor, body
            anchor, body = heading[1], []
        body.append(line)
    yield anchor, body


def _cells(row: str) -> list[str]:
    cells = [cell.strip() for cell in PIPE.split(row.strip())]
    if len(cells) > 1 and not cells[0]:
        cells = cells[1:]
    if len(cells) > 1 and not cells[-1]:
        cells = cells[:-1]
    return cells


def _is_rule(cells: Sequence[str]) -> bool:
    return all(RULE.fullmatch(cell) for cell in cells)


def _tables(lines: Sequence[Line]) -> list[int]:
    """For each line the number of its table, or 0 outside of one.

    As on GitHub, a line opens a table if the next one is a delimiter row with as many cells.
    Every line after that is a row, with or without pipes, until a blank line or another kind
    of block. Lines that start with a pipe count as a table without a delimiter row too.
    """
    numbers: list[int] = []
    count = 0
    state = ""
    for index, line in enumerate(lines):
        text = "" if line.fenced or HEADING.match(line.text) else line.text.strip()
        after = lines[index + 1] if index + 1 < len(lines) else None
        rule = after.text.strip() if after and not after.fenced else ""
        if state == "ruled" and text and not ITEM.match(line.text) and not text.startswith(">"):
            pass
        elif (
            text
            and ("|" in rule or ":" in rule)
            and not ITEM.match(rule)
            and _is_rule(_cells(rule))
            and len(_cells(rule)) == len(_cells(text))
        ):
            state = "ruled"
            count += 1
        elif text.startswith("|"):
            count += state != "loose"
            state = "loose"
        else:
            state = ""
        numbers.append(count if state else 0)
    return numbers


def _blocks(lines: Sequence[Line]) -> Iterator[str]:
    block: list[str] = []
    table = 0
    for line, row in zip(lines, _tables(lines), strict=True):
        text = "" if line.fenced or HEADING.match(line.text) else line.text.strip()
        new = row != table and (table or text.startswith("|"))
        if block and (not text or new or ITEM.match(line.text)):
            yield " ".join(block)
            block = []
        if text:
            block.append(text)
            table = row
    if block:
        yield " ".join(block)


def _measures(lines: Sequence[Line]) -> bool:
    lead = ""
    for block in _blocks(lines):
        whole = f"{lead} {block}"
        if FIGURE.search(whole) and WORD.search(re.sub(r"`[^`]*`", " ", whole)):
            return True
        if block.endswith(":"):
            lead = block
        elif not ITEM.match(block):
            lead = ""
    return False


def _rows(lines: Sequence[Line]) -> Iterator[tuple[str, list[Line]]]:
    report: int | None = None
    table = 0
    for line, row in zip(lines, _tables(lines), strict=True):
        if row != table:
            report = None
        table = row
        if not row:
            continue
        cells = _cells(line.text)
        if report is None:
            report = cells.index("Report") if "Report" in cells else None
        elif not _is_rule(cells):
            cell = cells[report] if report < len(cells) else ""
            link = re.search(r"\]\(([^)#]+\.md)", cell)
            yield link[1].rsplit("/", 1)[-1] if link else " | ".join(cells), [line]


def _numbered(units: Iterator[tuple[str, list[Line]]]) -> Iterator[tuple[str, list[Line]]]:
    count: dict[str, int] = {}
    for anchor, body in units:
        count[anchor] = count.get(anchor, 0) + 1
        yield anchor if count[anchor] == 1 else f"{anchor}#{count[anchor]}", body


def claims_of(file: str, text: str) -> list[Claim]:
    """The claim units of one document; ``file`` is its posix path in the repository."""
    lines = parse_lines(text)
    name = file.removeprefix(LOG)
    if file == LOG_INDEX:
        units = _numbered(_rows(lines))
    elif name != file and "/" not in name and file not in GUIDES:
        units = iter([("file", lines)])
    else:
        units = (unit for unit in _numbered(_sections(lines)) if _measures(unit[1]))
    return [_claim(file, anchor, body) for anchor, body in units]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def _entry(raw: object) -> Entry:
    if not isinstance(raw, dict):
        raise ValueError("an entry is not an object")
    values = {key: value for key, value in raw.items() if isinstance(value, str) and value.strip()}
    if len(values) != len(raw):
        raise ValueError("every value of an entry is a text that is not empty")
    common = {"file", "anchor", "figures"}
    if set(values) not in (common | {"commit", "evidence"}, common | {"waiver"}):
        raise ValueError("an entry has file, anchor, figures and commit with evidence, or waiver")
    commit = values.get("commit")
    if commit is not None and not HEX_COMMIT.fullmatch(commit):
        raise ValueError("commit is not 7 to 40 lowercase hex digits")
    if not HEX_DIGEST.fullmatch(values["figures"]):
        raise ValueError("figures is not 16 lowercase hex digits")
    return Entry(values["file"], values["anchor"], values["figures"], commit)


def load_sidecar(path: Path) -> dict[tuple[str, str], Entry]:
    """Raises ``ValueError`` or ``OSError``; a file that is not there holds no entries."""
    if not path.exists():
        return {}
    data = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or set(data) != {"version", "entries"}:
        raise ValueError("the sidecar has version and entries, nothing else")
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("version is not 1")
    if not isinstance(data["entries"], list):
        raise ValueError("entries is not a list")
    entries: dict[tuple[str, str], Entry] = {}
    for raw in data["entries"]:
        entry = _entry(raw)
        if (entry.file, entry.anchor) in entries:
            raise ValueError("two entries have the same file and anchor")
        entries[entry.file, entry.anchor] = entry
    return entries


def _git(root: Path, *args: str) -> str | None:
    try:
        return check_hygiene._git(root, *args).strip("\n")
    except (subprocess.CalledProcessError, RuntimeError, OSError):
        return None


def _documents(root: Path, in_git: bool) -> list[str]:
    if in_git:
        listed = check_hygiene._git(root, "ls-files", "-z").split("\0")
    else:
        listed = [path.relative_to(root).as_posix() for path in root.rglob("*.md")]
    return sorted(
        name
        for name in listed
        if name.endswith(".md")
        and (name == "README.md" or name.startswith("docs/"))
        and (root / name).is_file()
    )


def _resolver(root: Path) -> Resolver:
    known: dict[str, bool] = {}

    def resolves(sha: str) -> bool:
        if sha not in known:
            found = _git(
                root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{sha}^{{commit}}"
            )
            known[sha] = found is not None
        return known[sha]

    return resolves


def _judge(claim: Claim, entry: Entry | None, resolves: Resolver, outcome: Outcome) -> None:
    where = f"{claim.file}:{claim.line}:"
    name = f"file {json.dumps(claim.file)} anchor {json.dumps(claim.anchor)}"
    shas = SHA.findall(claim.text)
    if any(resolves(sha) for sha in shas):
        outcome.stamped += 1
        if entry:
            outcome.notes.append(f"{where} stamped in its text, entry not needed: {name}")
        return
    if entry is None:
        rule, why = "unstamped_claim", "no commit SHA and no sidecar entry"
        if shas:
            rule, why = "unknown_commit", f"{', '.join(shas)} does not resolve to a commit"
    elif entry.figures != claim.figures:
        rule, why = "changed_figures", "the numbers differ from those of the sidecar entry"
    elif entry.commit and not resolves(entry.commit):
        rule, why = "unknown_commit", f"{entry.commit} of the sidecar does not resolve to a commit"
    else:
        outcome.by_commit += entry.commit is not None
        outcome.waived += entry.commit is None
        return
    outcome.findings.append(
        f"{where} [{rule}] {why}; {name}; after a review, figures {json.dumps(claim.figures)}"
    )


def check(root: Path) -> Outcome:
    """Judge every claim unit under ``root``."""
    entries = load_sidecar(root / SIDECAR)
    in_git = _git(root, "rev-parse", "--show-prefix") == ""
    if not in_git and (root / ".git").exists():
        raise ValueError("git cannot read this checkout")
    full = in_git and _git(root, "rev-parse", "--is-shallow-repository") == "false"
    resolves: Resolver = _resolver(root) if full else lambda _sha: True
    outcome = Outcome([], [])
    if not full:
        outcome.notes.append("no full git history: only the syntax of a commit SHA is checked")
    unused = dict(entries)
    for name in _documents(root, in_git):
        for claim in claims_of(name, (root / name).read_bytes().decode("utf-8-sig")):
            unused.pop((claim.file, claim.anchor), None)
            _judge(claim, entries.get((claim.file, claim.anchor)), resolves, outcome)
    for file, anchor in unused:
        outcome.notes.append(f"entry matches no claim: {json.dumps(file)} {json.dumps(anchor)}")
    return outcome


def _ascii(text: str) -> str:
    return text.encode("ascii", "backslashreplace").decode()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO, help="repository to check")
    root: Path = parser.parse_args(argv).root
    try:
        if not root.is_dir():
            raise ValueError(f"{root} is not a directory")
        outcome = check(root)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(_ascii(f"error: {error}"), file=sys.stderr)
        return 2
    for note in outcome.notes:
        print(_ascii(f"note: {note}"))
    for finding in outcome.findings:
        print(_ascii(finding), file=sys.stderr)
    if outcome.findings:
        return 1
    total = outcome.stamped + outcome.by_commit + outcome.waived
    print(
        f"{total} claims: {outcome.stamped} stamped in text, "
        f"{outcome.by_commit} by sidecar commit, {outcome.waived} waived"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
