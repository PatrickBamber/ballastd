#!/usr/bin/env python3
"""The local release verification: one command for what a release needs to pass.

Run it through ``scripts/verify-release.sh`` or ``scripts/verify-release.ps1``, which supply the
development environment with the extras that CI uses. It needs only the standard library itself.
Every step runs even when an earlier one failed, and the exit code is 1 when any step failed.

Lint and types cover the whole tree on purpose, as CI does. The docs drift step runs the existing
tests that compare the documentation with the code, as there is no checker script for that. They
run again as part of the full suite. The release package check refuses files that git does not
track, so stage new files before you run it.

The workflows in ``.github/workflows`` are read with a small parser of the YAML that they use. It
refuses whatever it does not understand, so that nothing can hide from the check.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol, Self

ROOT = Path(__file__).resolve().parent.parent
PUBLISH_EXCEPTION = ("publish.yml", "publish", "id-token", "write")
"""The one job that may ask for more than to read: file, job, permission and its value."""

DOC_TESTS = (
    "tests/test_formal_docs.py",
    "tests/test_plugins.py",
    "tests/test_settings_parity.py",
    "tests/test_demo.py::test_the_documentation_names_the_demo_workloads",
    "tests/test_host_guard_daemon.py::test_the_reference_has_a_row_for_every_setting",
    "tests/test_release_package.py::test_the_readme_promises_pypi_only_when_the_release_is_ready",
)
HISTORY_HINT = (
    "History check not run. Run it with: python scripts/check_hygiene.py --history "
    "(or pass --strict-history to verify-release)."
)

_SPACE = " \t"
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufeff\ud800-\udfff]")
_INDICATORS = ",[]{}#&*!|>'\"%@`"
_BLOCK_HEADER = re.compile(r"([|>])([1-9][+-]?|[+-][1-9]?)?")
_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}

_LOCAL_ACTION = re.compile(r"\./[A-Za-z0-9_./-]+")
_PINNED_ACTION = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}")
_VERSION_COMMENT = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
_PYTEST_COUNT = (
    r"\d+ (?:(?:subtests )?(?:passed|failed|skipped)|xfailed|xpassed|deselected|warnings?|errors?)"
)
_PYTEST_SUMMARY = re.compile(
    rf"(?:no tests ran|{_PYTEST_COUNT}(?:, {_PYTEST_COUNT})*)"
    r" in \d+\.\d+s(?: \((?:\d+ days?, )?\d+:\d\d:\d\d\))?"
)
_PYTEST_FAILURES = re.compile(r"(?:^|, )(\d+) (?:subtests )?(?:failed|errors?)\b")


class YamlError(ValueError):
    """Text that is not in the part of YAML that is understood here."""


class Key(str):
    """The key of a mapping, which also knows its line."""

    line: int

    def __new__(cls, text: str, line: int) -> Self:
        key = super().__new__(cls, text)
        key.line = line
        return key


@dataclass(frozen=True)
class Scalar:
    """A value as text, with its line and the comment behind it. Nothing is typed."""

    text: str
    line: int
    plain: bool
    comment: str


Node = dict[str, "Node"] | list["Node"] | Scalar


def _is_dash(text: str) -> bool:
    return text == "-" or text.startswith(("- ", "-\t"))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _fold(lines: Sequence[str]) -> str:
    """Join the lines of a ``>`` block as YAML does."""
    text = ""
    empty = 0
    more_before: bool | None = None
    for line in lines:
        if not line:
            empty += 1
            continue
        more = line[0] in _SPACE
        if more_before is None:
            text = "\n" * empty
        elif more or more_before:
            text += "\n" * (empty + 1)
        else:
            text += "\n" * empty or " "
        text += line
        empty = 0
        more_before = more
    return text


class _Parser:
    """Reads the lines once, from the top. ``row`` is the first line not yet consumed."""

    def __init__(self, text: str) -> None:
        self.lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
        if self.lines[-1] == "":
            self.lines.pop()
        self.row = 0
        for row, line in enumerate(self.lines):
            if _CONTROL.search(line):
                raise self.error("control character or unusual line break", row)

    def error(self, message: str, row: int | None = None) -> YamlError:
        return YamlError(f"line {(self.row if row is None else row) + 1}: {message}")

    def peek(self) -> int:
        """Skip blank and comment lines. The indent of the next line, or -1 at the end."""
        while self.row < len(self.lines):
            line = self.lines[self.row]
            content = line.lstrip(_SPACE)
            if not content or content.startswith("#"):
                self.row += 1
                continue
            indent = _indent(line)
            if line[indent] == "\t":
                raise self.error("tab in the indentation")
            if indent == 0 and re.match(r"(---|\.\.\.)([ \t]|$)", line):
                raise self.error("only one document is allowed")
            return indent
        return -1

    def document(self) -> Node:
        first = 0
        while first < len(self.lines) and self.lines[first].lstrip(_SPACE)[:1] in ("", "#"):
            first += 1
        if first < len(self.lines) and re.fullmatch(r"---([ \t]+(#.*)?)?", self.lines[first]):
            self.row = first + 1
        indent = self.peek()
        if indent < 0:
            raise self.error("empty document")
        node = self.node(indent, -1)
        if self.peek() >= 0:
            raise self.error("bad indentation or unexpected text")
        return node

    def node(self, indent: int, parent: int) -> Node:
        """The value that begins on the current line."""
        text = self.lines[self.row][indent:]
        if _is_dash(text):
            return self.sequence(indent)
        if self.split_key(text) is not None:
            return self.mapping(indent)
        return self.inline(indent, parent)

    def sequence(self, indent: int) -> list[Node]:
        items: list[Node] = []
        while True:
            found = self.peek()
            if found > indent:
                raise self.error("bad indentation")
            if found < indent or not _is_dash(self.lines[self.row][indent:]):
                return items
            items.append(self.item(indent))

    def item(self, indent: int) -> Node:
        """One entry of a sequence. A dash before a mapping or a dash counts as indentation."""
        line = self.lines[self.row]
        rest = line[indent + 1 :].lstrip(_SPACE)
        column = len(line) - len(rest)
        if not rest or rest.startswith("#"):
            return self.after(indent + 1, indent, same_indent=False)
        if _is_dash(rest) or self.split_key(rest) is not None:
            self.lines[self.row] = line[:indent] + " " + line[indent + 1 :]
            return self.node(column, indent)
        return self.inline(column, indent)

    def mapping(self, indent: int) -> dict[str, Node]:
        entries: dict[str, Node] = {}
        while True:
            found = self.peek()
            if found > indent:
                raise self.error("bad indentation")
            if found < indent:
                return entries
            line = self.lines[self.row]
            split = self.split_key(line[indent:])
            if split is None:
                if _is_dash(line[indent:]):
                    return entries
                raise self.error("expected a key")
            key, length = split
            if key in entries:
                raise self.error(f"duplicate key {str(key)!r}")
            rest = line[indent + length :].lstrip(_SPACE)
            if not rest or rest.startswith("#"):
                entries[key] = self.after(indent + length, indent, same_indent=True)
            else:
                entries[key] = self.inline(len(line) - len(rest), indent)

    def after(self, column: int, parent: int, *, same_indent: bool) -> Node:
        """The value on the lines below a key or a dash, or an empty one."""
        line = self.row
        comment = self.end(column)
        indent = self.peek()
        if indent > parent:
            return self.node(indent, parent)
        if same_indent and indent == parent and _is_dash(self.lines[self.row][indent:]):
            return self.sequence(indent)
        return Scalar("", line + 1, True, comment)

    def check_start(self, text: str) -> None:
        if not text or text[0] in _INDICATORS or re.match(r"[-?:]([ \t]|$)", text):
            raise self.error(f"not supported here: {text[:20]!r}")

    def split_key(self, text: str) -> tuple[Key, int] | None:
        """The key at the start of ``text`` and the length up to its colon, if there is one."""
        if text[:1] in ('"', "'"):
            name, end = self.quoted(text)
            colon = re.compile(r"[ \t]*:(?=[ \t]|$)").match(text, end)
            if colon is None:
                return None
            end = colon.end()
        else:
            if text[:1] in ("[", "{"):
                return None
            colon = re.search(r":(?=[ \t]|$)", re.split(r"[ \t]#", text)[0])
            if colon is None:
                return None
            name, end = text[: colon.start()].rstrip(_SPACE), colon.end()
            self.check_start(name)
        if name == "<<":
            raise self.error("merge keys are not supported")
        return Key(name, self.row + 1), end

    def quoted(self, text: str) -> tuple[str, int]:
        """Decode the quoted scalar at the start of ``text``; also give its length."""
        quote = text[0]
        parts: list[str] = []
        at = 1
        while at < len(text):
            char = text[at]
            if char == quote:
                if quote == "'" and text[at + 1 : at + 2] == "'":
                    parts.append(quote)
                    at += 2
                    continue
                return "".join(parts), at + 1
            if char == "\\" and quote == '"':
                decoded, at = self.escape(text, at + 1)
                parts.append(decoded)
                continue
            parts.append(char)
            at += 1
        raise self.error("unclosed quote, or a quoted value on several lines")

    def escape(self, text: str, at: int) -> tuple[str, int]:
        letter = text[at : at + 1]
        if letter in _ESCAPES:
            return _ESCAPES[letter], at + 1
        size = _HEX_ESCAPES.get(letter, 0)
        digits = text[at + 1 : at + 1 + size]
        if size and len(digits) == size and re.fullmatch("[0-9A-Fa-f]+", digits):
            code = int(digits, 16)
            if code <= sys.maxunicode and not 0xD800 <= code <= 0xDFFF:
                return chr(code), at + 1 + size
        raise self.error("unknown escape in a quoted value")

    def end(self, column: int) -> str:
        """Consume the rest of the line, which may only be a comment. Returns its text."""
        line = self.lines[self.row]
        rest = line[column:]
        content = rest.lstrip(_SPACE)
        spaced = content != rest or column == 0 or line[column - 1] in _SPACE
        if content and not (content.startswith("#") and spaced):
            raise self.error(f"unexpected text: {content[:20]!r}")
        self.row += 1
        return content[1:].strip()

    def inline(self, column: int, parent: int) -> Node:
        """A value that begins at ``column`` of the current line."""
        text = self.lines[self.row][column:]
        row = self.row + 1
        if text[0] in "|>":
            return self.block(column, parent)
        if text[0] in "[{":
            node, after = self.flow(column, parent)
            self.end(after)
            return node
        if text[0] in "\"'":
            value, length = self.quoted(text)
            return Scalar(value, row, False, self.end(column + length))
        value = re.split(r"[ \t]#", text)[0].rstrip(_SPACE)
        self.check_start(value)
        if re.search(r":([ \t]|$)", value):
            raise self.error("a mapping is not allowed here")
        return Scalar(value, row, True, self.end(column + len(value)))

    def block(self, column: int, parent: int) -> Scalar:
        """A ``|`` or ``>`` scalar: the lines below, indented more than ``parent``."""
        row = self.row
        header = _BLOCK_HEADER.match(self.lines[row], column)
        if header is None:
            raise self.error("bad block header")
        comment = self.end(header.end())
        style, marks = header.group(1), header.group(2) or ""
        digit = marks.strip("+-")
        parent = max(parent, 0)
        indent = parent + int(digit) if digit else self.block_indent(parent)
        content: list[str] = []
        while self.row < len(self.lines):
            line = self.lines[self.row]
            found = _indent(line)
            if found >= indent:
                content.append(line[indent:])
            elif not line.strip(" "):
                content.append("")
            elif found <= parent or line[found] == "#":
                break
            else:
                raise self.error("bad indentation in a block")
            self.row += 1
        trailing = 0
        while content and not content[-1]:
            content.pop()
            trailing += 1
        text = "\n".join(content) if style == "|" else _fold(content)
        if "+" in marks:
            text += "\n" * (trailing + bool(content))
        elif "-" not in marks and content:
            text += "\n"
        return Scalar(text, row + 1, False, comment)

    def block_indent(self, parent: int) -> int:
        """The indent of a block without an indentation digit: that of its first text."""
        blank = 0
        for line in self.lines[self.row :]:
            found = _indent(line)
            if line.strip(" "):
                if found <= parent:
                    break
                if blank > found:
                    raise self.error("bad indentation in a block")
                return found
            blank = max(blank, found)
        return max(parent + 1, blank)

    def skip(self, column: int, parent: int) -> int:
        """Inside brackets: go on to the next character, over comments and line ends."""
        while True:
            line = self.lines[self.row]
            content = line[column:].lstrip(_SPACE)
            column = len(line) - len(content)
            comment = content.startswith("#") and (column == 0 or line[column - 1] in _SPACE)
            if content and not comment:
                return column
            self.row += 1
            if self.row >= len(self.lines):
                raise self.error("unclosed bracket", self.row - 1)
            line = self.lines[self.row]
            column = _indent(line)
            content = line[column:]
            if not content or content[0] == "#":
                continue
            if content[0] == "\t" or column < parent + (content[0] not in "]}"):
                raise self.error("bad indentation inside brackets")

    def flow(self, column: int, parent: int) -> tuple[Node, int]:
        """A value inside brackets, or the brackets themselves; also where it ends."""
        first = self.lines[self.row][column]
        if first == "[":
            return self.flow_sequence(column + 1, parent)
        if first == "{":
            return self.flow_mapping(column + 1, parent)
        return self.flow_scalar(column)

    def flow_scalar(self, column: int) -> tuple[Scalar, int]:
        line = self.lines[self.row]
        text = line[column:]
        plain = text[0] not in "\"'"
        if plain:
            stop = re.search(r"[,\[\]{}]|:(?=[ \t,\[\]{}]|$)|[ \t]#", text)
            value = text[: stop.start() if stop else len(text)].rstrip(_SPACE)
            self.check_start(value)
            if value.startswith(":") or "?" in value:
                raise self.error("quote this value inside brackets")
            length = len(value)
        else:
            value, length = self.quoted(text)
        comment = re.match(r"[ \t,\]}]*(?<=[ \t])#(.*)", line[column + length :])
        note = comment.group(1).strip() if comment else ""
        return Scalar(value, self.row + 1, plain, note), column + length

    def separator(self, column: int, parent: int, closing: str) -> int:
        column = self.skip(column, parent)
        char = self.lines[self.row][column]
        if char == ",":
            return self.skip(column + 1, parent)
        if char != closing:
            raise self.error(f"expected ',' or '{closing}'")
        return column

    def flow_sequence(self, column: int, parent: int) -> tuple[list[Node], int]:
        items: list[Node] = []
        column = self.skip(column, parent)
        while self.lines[self.row][column] != "]":
            item, column = self.flow(column, parent)
            items.append(item)
            column = self.separator(column, parent, "]")
        return items, column + 1

    def flow_mapping(self, column: int, parent: int) -> tuple[dict[str, Node], int]:
        entries: dict[str, Node] = {}
        column = self.skip(column, parent)
        while self.lines[self.row][column] != "}":
            name, column = self.flow(column, parent)
            if not isinstance(name, Scalar) or name.text == "<<":
                raise self.error("this key is not supported")
            if name.text in entries:
                raise self.error(f"duplicate key {name.text!r}")
            key_row = self.row
            column = self.skip(column, parent)
            if self.row != key_row or self.lines[self.row][column] != ":":
                raise self.error("expected ':' behind the key, on its line")
            line = self.row + 1
            column = self.skip(column + 1, parent)
            value: Node = Scalar("", line, True, "")
            if self.lines[self.row][column] not in ",}":
                value, column = self.flow(column, parent)
            entries[Key(name.text, name.line)] = value
            column = self.separator(column, parent, "}")
        return entries, column + 1


def parse_yaml(text: str) -> Node:
    """The tree of one YAML document, or ``YamlError`` for anything not understood."""
    parser = _Parser(text)
    try:
        return parser.document()
    except RecursionError:
        raise parser.error("nested too deeply") from None


def _line(key: str) -> int:
    return key.line if isinstance(key, Key) else 0


def _action_findings(where: str, value: Node) -> tuple[list[str], list[str]]:
    if not isinstance(value, Scalar):
        return [f"{where}: uses is not a plain value"], []
    text = value.text
    if ".." not in text.split("@")[0].split("/"):
        if _LOCAL_ACTION.fullmatch(text):
            return [], []
        if _PINNED_ACTION.fullmatch(text):
            if _VERSION_COMMENT.fullmatch(value.comment):
                return [], []
            return [], [f"{where}: {text} has no '# vX.Y.Z' comment"]
    return [f"{where}: {text!r} is not pinned to a full commit SHA"], []


def _miswritten(key: str, *names: str) -> str | None:
    """The one of ``names`` that ``key`` is but for its capitals, or None."""
    folded = key.casefold()
    return folded if folded in names and key != folded else None


def _case_problems(name: str, mapping: Mapping[str, Node], *names: str) -> list[str]:
    """Keys that no other rule would look at, because they are written with capitals."""
    return [
        f"{name}:{_line(key)}: key {str(key)!r} must be written {meant!r}"
        for key in mapping
        if (meant := _miswritten(key, *names)) is not None
    ]


def _actions(name: str, node: Node) -> tuple[list[str], list[str]]:
    """Check every ``uses``, however deep, and how ``uses`` and ``permissions`` are written."""
    problems: list[str] = []
    notes: list[str] = []
    if isinstance(node, Scalar):
        return problems, notes
    if isinstance(node, dict):
        problems += _case_problems(name, node, "uses", "permissions")
    pairs = node.items() if isinstance(node, dict) else (("", item) for item in node)
    for key, value in pairs:
        if key.casefold() == "uses":
            found, noted = _action_findings(f"{name}:{_line(key)}", value)
            problems += found
            notes += noted
        found, noted = _actions(name, value)
        problems += found
        notes += noted
    return problems, notes


def _texts(node: Node) -> dict[str, str] | None:
    """A mapping of plain values as text, or None for anything else. The keys keep their lines."""
    if not isinstance(node, dict):
        return None
    texts = {key: value.text for key, value in node.items() if isinstance(value, Scalar)}
    return texts if len(texts) == len(node) else None


def _line_of(mapping: Mapping[str, Node], name: str) -> int:
    """The line of the key ``name``, or 1 where there is none."""
    return next((_line(key) for key in mapping if key == name), 1)


def _is_command(node: Node) -> bool:
    """Whether the value of ``run`` is text that is not blank. An unquoted null is no text."""
    if not isinstance(node, Scalar):
        return False
    null = node.plain and node.text in ("~", "null", "Null", "NULL")
    return bool(node.text.strip()) and not null


def _step_problems(name: str, job: str, body: Mapping[str, Node]) -> list[str]:
    """Steps that are no list of mappings, or that do nothing.

    Only a job that calls a reusable workflow may have no steps. ``steps`` and ``uses`` count here
    however they are written, as capitals are a problem of their own.
    """
    if "steps" not in body:
        if {"steps", "uses"} & {key.casefold() for key in body}:
            return []
        return [f"{name}:{_line(job)}: job {job}: has neither steps nor uses"]
    where = f"{name}:{_line_of(body, 'steps')}: job {job}"
    steps = body["steps"]
    if not isinstance(steps, list) or not steps:
        return [f"{where}: steps must be a list with at least one step"]
    problems: list[str] = []
    for number, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            problems.append(f"{where}: step {number} is not a mapping")
        elif "run" in step:
            if not _is_command(step["run"]):
                problems.append(f"{where}: step {number}: run must be a command that is not empty")
        elif "uses" not in {key.casefold() for key in step}:
            problems.append(f"{where}: step {number} has neither uses nor run")
    return problems


def _job_problems(name: str, job: str, body: Node) -> list[str]:
    where = f"{name}:{_line(job)}: job {job}"
    if not isinstance(body, dict):
        return [f"{where} is not a mapping"]
    problems = _case_problems(name, body, "steps") + _step_problems(name, job, body)
    if "permissions" not in body:
        return problems
    granted = _texts(body["permissions"])
    if granted is None:
        line = _line_of(body, "permissions")
        return [*problems, f"{name}:{line}: job {job}: permissions must be a mapping"]
    file, excepted, permission, level = PUBLISH_EXCEPTION
    for key, value in granted.items():
        reads = key == "contents" and value in ("read", "none")
        allowed = (name, job, key, value) == (file, excepted, permission, level)
        if not (reads or allowed):
            problems.append(f"{name}:{_line(key)}: job {job}: may not ask for {key}: {value}")
    return problems


def workflow_problems(name: str, text: str) -> tuple[list[str], list[str]]:
    """What is wrong with one workflow file, and what is only worth a note.

    Every action must be local or pinned to a full commit SHA. A missing ``# vX.Y.Z`` comment
    is only a note: the SHA is what fixes the code that runs, the comment is for people.
    A key that a rule looks for is a problem if it is written with capitals.
    """
    try:
        tree = parse_yaml(text)
    except YamlError as error:
        return [f"{name}: {error}"], []
    if not isinstance(tree, dict):
        return [f"{name}:1: the workflow is not a mapping"], []
    problems, notes = _actions(name, tree)
    problems += _case_problems(name, tree, "jobs")
    if _texts(tree.get("permissions", [])) != {"contents": "read"}:
        line = _line_of(tree, "permissions")
        problems.append(f"{name}:{line}: top-level permissions must be exactly 'contents: read'")
    jobs = tree.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        line = _line_of(tree, "jobs")
        problems.append(f"{name}:{line}: jobs must be a mapping with at least one job")
        return problems, notes
    for job, body in jobs.items():
        problems += _job_problems(name, job, body)
    return problems, notes


def check_workflows(root: Path) -> tuple[list[str], list[str]]:
    """Problems and notes of every workflow below ``root``. None at all is a problem."""
    folder = root / ".github" / "workflows"
    paths = sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")])
    problems: list[str] = [] if paths else ["no workflow file in .github/workflows"]
    notes: list[str] = []
    for path in paths:
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as error:
            problems.append(f"{path.name}:1: cannot be read: {error}")
            continue
        found, noted = workflow_problems(path.name, text)
        problems += found
        notes += noted
    return problems, notes


@dataclass(frozen=True)
class Completed:
    """The exit code and the output of one program."""

    code: int
    output: str


class Runner(Protocol):
    """Starts a program from a list of arguments, never through a shell."""

    def __call__(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None
    ) -> Completed: ...


@dataclass(frozen=True)
class Result:
    """How one step went."""

    ok: bool
    detail: str = ""
    output: str = ""
    seconds: float = 0.0


Lane = tuple[tuple[str, ...], Callable[[], list[Result]]]
"""The names of the steps that run one after another, and what runs them."""


async def _communicate(argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None) -> Completed:
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=None if env is None else dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    code = 1 if process.returncode is None else process.returncode
    return Completed(code, output.decode("utf-8", "replace").replace("\r\n", "\n"))


def execute(argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None) -> Completed:
    """Run a program and give its exit code and all of its output; 127 if it cannot start."""
    try:
        return asyncio.run(_communicate(argv, cwd, env))
    except OSError as error:
        return Completed(127, f"could not start {argv[0]}: {error}\n")


def guarded(call: Callable[[], list[Result]], count: int = 1) -> list[Result]:
    """Run a step and time it. One that raises fails, as often as it had results to give."""
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as one:
        future = one.submit(call)
    seconds = time.monotonic() - started
    error = future.exception()
    if error is not None:
        failed = Result(False, f"{type(error).__name__}: {error}", seconds=seconds)
        return [failed] * count
    return [
        Result(made.ok, made.detail, made.output, made.seconds or seconds)
        for made in future.result()
    ]


def program(
    root: Path, run: Runner, args: Sequence[str], env: Mapping[str, str] | None = None
) -> list[Result]:
    """A step that is one run of this Python."""
    done = run([sys.executable, *args], root, env)
    return [Result(done.code == 0, f"exit code {done.code}", done.output)]


def pytest_counts(output: str) -> tuple[int, str]:
    """How many tests passed, and the closing line of pytest, such as ``3 passed in 2.00s``.

    Only the last line that is not empty counts. If that is no summary of pytest, nothing passed,
    whatever an earlier line says.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return 0, "pytest printed no summary"
    last = lines[-1].strip("= ")
    if _PYTEST_SUMMARY.fullmatch(last) is None:
        return 0, f"the last line is no summary of pytest: {last}"
    passed = re.search(r"(?:^|, )(\d+) passed\b", last)
    return int(passed[1]) if passed else 0, last


def pytest_failures(summary: str) -> int:
    """How many failures and errors a closing line of pytest counts, also those of subtests."""
    return sum(int(count) for count in _PYTEST_FAILURES.findall(summary))


def pytest_step(root: Path, run: Runner, args: Sequence[str]) -> list[Result]:
    """Run pytest without ``PYTEST_ADDOPTS``, which could narrow what is meant to run.

    At least one test has to pass: a run where all were skipped proves nothing. A summary that
    counts a failure or an error fails the step, whatever the exit code says.
    """
    env = {name: value for name, value in os.environ.items() if name != "PYTEST_ADDOPTS"}
    done = run([sys.executable, "-m", "pytest", "-q", *args], root, env)
    passed, counts = pytest_counts(done.output)
    ok = done.code == 0 and passed > 0 and pytest_failures(counts) == 0
    return [Result(ok, f"exit code {done.code}: {counts}", done.output)]


def workflow_step(root: Path) -> list[Result]:
    """The check of the workflow files, in this process."""
    problems, notes = check_workflows(root)
    lines = [f"problem: {line}" for line in problems] + [f"note: {line}" for line in notes]
    detail = f"{len(problems)} problem(s), {len(notes)} note(s)"
    return [Result(not problems, detail, "".join(f"{line}\n" for line in lines))]


def smoke_step(root: Path, run: Runner, dist: Path) -> list[Result]:
    """Upgrade and uninstall with the one wheel that the package check built."""
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        return [Result(False, f"expected one wheel from the package check, found {len(wheels)}")]
    return program(root, run, ["scripts/smoke_upgrade_uninstall.py", "--wheel", str(wheels[0])])


def package_lane(root: Path, run: Runner) -> list[Result]:
    """Build and check the package in a temporary folder, then upgrade with its wheel."""
    with tempfile.TemporaryDirectory(prefix="verify-release-", ignore_cleanup_errors=True) as made:
        folder = Path(made).resolve()
        if folder.is_relative_to(root.resolve()):
            raise RuntimeError(f"the temporary folder {folder} is inside the checkout")
        dist = folder / "dist"
        check = ["scripts/check_release_package.py", "--out-dir", str(dist)]
        built = guarded(partial(program, root, run, check))[0]
        smoked = guarded(partial(smoke_step, root, run, dist))[0]
    if folder.exists():
        detail = f"the temporary folder is still there: {folder}"
        built = Result(False, detail, built.output, built.seconds)
    return [built, smoked]


def lanes(root: Path, run: Runner, strict_history: bool) -> list[Lane]:
    """Every step but the full suite, in the order of their numbers."""

    def script(*args: str) -> Callable[[], list[Result]]:
        return partial(program, root, run, args)

    chosen: list[Lane] = [
        (("ruff check",), script("-m", "ruff", "check", ".")),
        (("ruff format",), script("-m", "ruff", "format", "--check", ".")),
        (("mypy",), script("-m", "mypy")),
        (("working-tree hygiene",), script("scripts/check_hygiene.py")),
        (("benchmark stamps",), script("scripts/check_benchmark_stamp.py")),
        (("benchmark log",), script("scripts/check_benchmarks.py")),
        (("workflow pins",), partial(workflow_step, root)),
        (
            ("docs drift",),
            partial(pytest_step, root, run, ["-p", "no:cacheprovider", *DOC_TESTS]),
        ),
        (("release package", "upgrade and uninstall"), partial(package_lane, root, run)),
    ]
    if strict_history:
        history = script("scripts/check_hygiene.py", "--history")
        chosen.append((("history hygiene",), history))
    return chosen


def report(number: int, name: str, result: Result) -> str:
    """Print the output of a step and its line, and return the line."""
    print(f"\n== {number} {name} ==")
    if result.output:
        print(result.output.rstrip("\n"))
    line = f"{'PASS' if result.ok else 'FAIL'} {number} {name} ({result.seconds:.1f}s)"
    if result.detail:
        line += f" - {result.detail}"
    print(line, flush=True)
    return line


def verify(root: Path, run: Runner, strict_history: bool) -> list[tuple[bool, str]]:
    """Run all steps and report each: whether it passed, and its line.

    The other steps run at the same time, to save time. The full suite runs alone after them,
    because some of its tests measure time and would fail on a busy machine.
    """
    done: list[tuple[bool, str]] = []
    chosen = lanes(root, run, strict_history)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(guarded, call, len(names)) for names, call in chosen]
        for (names, _), future in zip(chosen, futures, strict=True):
            for name, result in zip(names, future.result(), strict=True):
                done.append((result.ok, report(len(done) + 1, name, result)))
    print("\nThe full test suite runs now. It takes minutes and prints at its end.", flush=True)
    suite = guarded(partial(pytest_step, root, run, ["-n", "4", "--dist", "loadfile"]))[0]
    done.append((suite.ok, report(len(done) + 1, "full test suite", suite)))
    return done


def main(argv: Sequence[str] | None = None, root: Path = ROOT, run: Runner = execute) -> int:
    """Run every step and report. 0 when all passed, 1 otherwise, 2 for bad arguments."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        prog="verify-release", description="Local release verification.", allow_abbrev=False
    )
    parser.add_argument(
        "--strict-history", action="store_true", help="also scan the whole git history"
    )
    options = parser.parse_args(argv)
    done = verify(root, run, options.strict_history)
    print("\n== summary ==")
    for _, line in done:
        print(line)
    if not options.strict_history:
        print(HISTORY_HINT)
    failed = sum(not ok for ok, _ in done)
    print(f"Overall: FAIL ({failed} of {len(done)} steps failed)" if failed else "Overall: PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
