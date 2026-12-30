#!/usr/bin/env python3
"""Scan git-tracked files for personal paths, private/CGNAT IPs, secrets, and private names.

With ``--history`` it scans the commits and blobs that are reachable from the branches of
``origin`` and from ``HEAD`` instead of the files of the work tree.

The private names are not in this repository, also not as hashes. The name check reads keyed
hashes from ``names.sha256`` and ``names.key`` in the ``privacy-scan`` directory of the user's
configuration. Without that list, as in CI, it is skipped with a notice.

Stdlib only. Exits 0 if clean, 1 if any finding is detected, 2 on usage/git errors.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import warnings
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

_NAMES_HEADER = "# privacy-scan names v2 hmac"
_REPO_NAME = "ballastd"

# Private LAN (RFC 1918), Tailscale/CGNAT (RFC 6598), and link-local (RFC 3927) IPv4 networks.
_DISALLOWED_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network((0x0A000000, 8)),  # RFC 1918 /8
    ipaddress.IPv4Network((0xAC100000, 12)),  # RFC 1918 /12
    ipaddress.IPv4Network((0xC0A80000, 16)),  # RFC 1918 /16
    ipaddress.IPv4Network((0x64400000, 10)),  # RFC 6598 CGNAT / Tailscale
    ipaddress.IPv4Network((0xA9FE0000, 16)),  # RFC 3927 link-local
)

_IPV4_RE = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9]|\.\d)")
_IPV6_RE = re.compile(
    r"(?i)(?<!\w)f(?:[cd][0-9a-f]{2}|e[89ab][0-9a-f])(?::[0-9a-f]{0,4}){2,8}(?!\w)"
)
_WORD_RE = re.compile(r"[^\W_]+")

# Patterns are assembled from segments so this script does not match its own source.
_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("personal_home_path", re.compile(r"(?<![A-Za-z0-9_])/" + r"home" + r"/[A-Za-z0-9._-]+")),
    ("personal_home_path", re.compile(r"(?<![A-Za-z0-9_])/" + r"Users" + r"/[A-Za-z0-9._-]+")),
    (
        "windows_user_path",
        re.compile(
            r"(?i)(?<!\w)(?:[a-z]:|/mnt/[a-z]|(?<!:)[\\/]{2,}[^\\/\s]+(?:[\\/]+[^\\/\s]+)+)"
            r"[\\/]+(?:Users|Documents and Settings)[\\/]+[^\s\\/\"'<>|:*?{}$%`]"
        ),
    ),
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gitlab_token", re.compile(r"\bgl" + r"pat-[\w-]{20,}")),
    (
        "private_key_block",
        re.compile(
            r"-----"
            + r"BEGIN "
            + r"(?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?"
            + r"PRIVATE KEY-----"
        ),
    ),
    ("github_token", re.compile(r"\b" + r"gh" + r"[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github_token", re.compile(r"\b" + r"github" + r"_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\b" + r"A[KS]" + r"IA[0-9A-Z]{16}\b")),
    ("api_secret_key", re.compile(r"\b" + r"sk" + r"-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\b" + r"xox" + r"[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\b" + r"AI" + r"za[0-9A-Za-z_-]{35}\b")),
    ("hf_token", re.compile(r"\b" + r"hf" + r"_[A-Za-z0-9]{20,}\b")),
    (
        "url_credentials",
        re.compile(r"https?://" + r"[^/\s:@\"']+:[^/\s@\"']+@" + r"[A-Za-z0-9.-]+"),
    ),
)


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    rule: str
    detail: str

    def format(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.detail}"


@dataclass(frozen=True, slots=True)
class PrivateNames:
    """Keyed hashes of names that must not be published."""

    digests: frozenset[str] = frozenset()
    key: bytes = b""


NO_NAMES = PrivateNames()


def _names_file() -> Path:
    """The place where the ``privacy-scan`` tool of the computer keeps its list."""
    env = os.environ
    if chosen := env.get("PRIVACY_SCAN_NAMES"):
        return Path(chosen).expanduser()
    if home := env.get("PRIVACY_SCAN_HOME"):
        return Path(home).expanduser() / "names.sha256"
    if config := env.get("XDG_CONFIG_HOME"):
        return Path(config).expanduser() / "privacy-scan" / "names.sha256"
    if os.name == "nt" and (appdata := env.get("APPDATA")):
        return Path(appdata) / "privacy-scan" / "names.sha256"
    return Path("~/.config/privacy-scan/names.sha256").expanduser()


def _read_private(path: Path, what: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"the private {what} cannot be read: {type(exc).__name__}") from None


def load_names(*, every_scope: bool = False) -> PrivateNames:
    """The private list, or :data:`NO_NAMES` if this computer has none.

    A list that cannot be used is an error, because a skipped check would look like a clean one.
    An entry may name the repositories that it is for; ``every_scope`` takes all entries.
    """
    path = _names_file()
    if not os.path.lexists(path):
        return NO_NAMES
    header, *rows = _read_private(path, "name list").splitlines() or [""]
    if not header.startswith(_NAMES_HEADER):
        raise RuntimeError("the private name list has an unknown format")
    chosen = os.environ.get("PRIVACY_SCAN_KEY_FILE")
    key_file = Path(chosen).expanduser() if chosen else path.with_name("names.key")
    key = _read_private(key_file, "key file").strip()
    entries = [row.strip().lower() for row in rows if row.strip() and not row.startswith("#")]
    if not key or not entries:
        raise RuntimeError("the private name list or its key file is empty")
    digests = set()
    for entry in entries:
        digest, _, scope = entry.partition("\t")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError("the private name list has an entry that is not a hash")
        if every_scope or not scope or _REPO_NAME in map(str.strip, scope.split(",")):
            digests.add(digest)
    return PrivateNames(frozenset(digests), key.encode())


def note_skipped_names() -> None:
    """Say so if the name check cannot run on this computer."""
    if load_names() is NO_NAMES:
        print("hygiene note: name check skipped, no private name list here", file=sys.stderr)


@lru_cache(maxsize=2**18)
def name_digest(name: str, key: bytes) -> str:
    """The keyed hash of a name without its case, spaces and punctuation."""
    text = unicodedata.normalize("NFKC", name).casefold()
    joined = "".join(_WORD_RE.findall(text))
    return hmac.new(key, f"c:{joined}".encode(), hashlib.sha256).hexdigest()


def _has_private_name(line: str, names: PrivateNames) -> bool:
    """Looks at one to three neighbouring words, forwards and backwards."""
    if not names.digests:
        return False
    for text in (line, line[::-1]):
        words = _WORD_RE.findall(unicodedata.normalize("NFKC", text))
        for width in (1, 2, 3):
            for start in range(len(words) - width + 1):
                name = "".join(words[start : start + width])
                if name_digest(name, names.key) in names.digests:
                    return True
    return False


def _check_ipv4(line: str, path: str, lineno: int) -> list[Finding]:
    findings: list[Finding] = []
    for match in _IPV4_RE.finditer(line):
        try:
            addr = ipaddress.IPv4Address(match.group(0))
        except ValueError:
            continue
        for net in _DISALLOWED_NETWORKS:
            if addr in net:
                findings.append(
                    Finding(
                        path,
                        lineno,
                        "private_or_cgnat_ip",
                        f"disallowed IPv4 address in {net.with_prefixlen}",
                    )
                )
                break
    return findings


def _ip_findings(line: str, path: str, lineno: int) -> list[Finding]:
    findings = _check_ipv4(line, path, lineno)
    for match in _IPV6_RE.finditer(line):
        try:
            candidate = match[0]
            if not candidate.endswith("::"):
                candidate = candidate.removesuffix(":")
            address = ipaddress.IPv6Address(candidate)
        except ValueError:
            continue
        if address.is_link_local or address.packed[0] in (252, 253):
            findings.append(Finding(path, lineno, "private_ipv6", "local IPv6 address"))
    return findings


def _literal_value(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _literal_value(node.left)
        right = _literal_value(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _literal_ips(text: str, path: str) -> list[Finding]:
    """Python folds implicit concatenations while parsing. Never execute source."""
    if not ("'" in text or '"' in text) or not ("." in text or ":" in text):
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    findings = []
    pending: list[ast.AST] = [tree]
    while pending:
        node: ast.AST = pending.pop()
        if isinstance(node, (ast.BinOp, ast.Constant)):
            value = _literal_value(node)
            if value is not None:
                findings.extend(_ip_findings(value, path, node.lineno))
                continue
        pending.extend(ast.iter_child_nodes(node))
    return findings


def _line_hits(
    line: str,
    names: PrivateNames,
) -> tuple[tuple[str, str], ...]:
    """The rules that one line breaks, as (rule, detail). They depend on the line only."""
    hits: list[tuple[str, str]] = []
    for rule, pattern in _PATH_PATTERNS:
        if pattern.search(line):
            hits.append((rule, "disallowed local user path"))
    hits.extend((found.rule, found.detail) for found in _ip_findings(line, "", 0))
    for rule, pattern in _SECRET_PATTERNS:
        if pattern.search(line):
            hits.append((rule, "potential secret or credential"))
    if _has_private_name(line, names):
        hits.append(("private_name", "matched a private name"))
    return tuple(hits)


def scan_text(
    text: str,
    path: str = "<memory>",
    *,
    names: PrivateNames | None = None,
) -> list[Finding]:
    """Scan UTF-8 text line by line and return all hygiene findings.

    ``names`` is the private list of this computer if it is not given.
    """
    names = load_names() if names is None else names
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        findings.extend(
            Finding(path, lineno, rule, detail) for rule, detail in _line_hits(line, names)
        )
    findings.extend(_literal_ips(text, path))
    return list(dict.fromkeys(findings))


def _is_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:8192]


def scan_paths(
    paths: Iterable[Path],
    *,
    root: Path | None = None,
) -> list[Finding]:
    """Scan the given files on disk, skipping binary files and missing paths."""
    findings: list[Finding] = []
    names = load_names()
    for file_path in paths:
        if not file_path.is_file():
            continue
        raw = file_path.read_bytes()
        if _is_binary(raw):
            continue
        label = str(file_path.relative_to(root)) if root is not None else str(file_path)
        text = raw.decode("utf-8", errors="replace")
        findings.extend(scan_text(text, label, names=names))
    return findings


def _git(repo_root: Path, *args: str) -> str:
    return _git_bytes(repo_root, *args).decode("utf-8", errors="surrogateescape")


def _git_bytes(repo_root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable not found on PATH")
    proc = subprocess.run(  # noqa: S603 - fixed git invocation without shell
        [git, *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        input=stdin,
    )
    return proc.stdout


def git_tracked_files(repo_root: Path) -> list[Path]:
    entries = [p for p in _git(repo_root, "ls-files", "-z").split("\0") if p]
    return [repo_root / entry for entry in entries]


def scan_repo(repo_root: Path) -> list[Finding]:
    """Scan all git-tracked files in ``repo_root``."""
    return scan_paths(git_tracked_files(repo_root), root=repo_root)


_APACHE_2 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
_NOREPLY = re.compile(
    r"(?:noreply@github\.com|(?:[0-9]+\+)?[a-z0-9-]+(?:\[bot\])?@users\.noreply\.github\.com)",
    re.ASCII | re.IGNORECASE,
)


def check_licences(root: Path, tracked: list[Path]) -> list[Finding]:
    findings = []
    for name in ("LICENSE", "NOTICE"):
        path = root / name
        data = b""
        if path in tracked and path.is_file() and not path.is_symlink():
            data = path.read_bytes().replace(b"\r\n", b"\n")
        if name == "LICENSE" and hashlib.sha256(data).hexdigest() != _APACHE_2:
            findings.append(Finding(name, 1, "apache_license", "expected Apache-2.0 text"))
        if name == "NOTICE" and not data.strip():
            findings.append(Finding(name, 1, "notice", "missing or empty NOTICE"))
    return findings


def check_commits(root: Path, base: str | None) -> list[Finding]:
    revision = f"{base}..HEAD" if base else "HEAD"
    history = _git(root, "log", "--format=%H%x00%ae%x00%ce", "--end-of-options", revision, "--")
    findings = []
    for row in history.splitlines():
        commit, author, committer = row.split("\0")
        for role, email in (("author", author), ("committer", committer)):
            if not _NOREPLY.fullmatch(email):
                findings.append(Finding(commit, 1, f"{role}_email", "expected GitHub noreply"))
    return findings


_BASELINE = Path("scripts") / "hygiene_history_baseline.json"
_BASELINE_RULES = frozenset(
    ("url_credentials", "private_ipv6", "windows_user_path", "personal_home_path")
)
_OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_RAW_DATA_SUFFIXES = (".csv", ".tsv", ".jsonl", ".ndjson", ".parquet")
_PERSONAL_EMAIL = re.compile(
    r"(?i)[a-z0-9._%+-]+@(?:gmail|googlemail)\.com(?![a-z0-9-]|\.[a-z0-9])"
)
_RAW_CHANGE = re.compile(
    rb":[0-7]{6} ([0-7]{6}) [0-9a-f]{40,64} ([0-9a-f]{40,64}) [A-Z]",
)
_IDENTITY = re.compile(rb"([^<>]*)<([^<>]*)> -?[0-9]+ [+-][0-9]+")
_GITLINK = b"160000"
_UNSCANNED_HEADERS = frozenset((b"tree", b"parent", b"gpgsig", b"gpgsig-sha256"))
_CHUNK_BYTES = 16 * 1024 * 1024
_POOL_BYTES = 4 * 1024 * 1024
_MAX_WORKERS = 4


@dataclass(frozen=True, slots=True)
class HistoryReport:
    findings: list[Finding]
    commits: int
    blobs: int
    refs: int
    reviewed: int
    binary: int
    stale: list[str]

    def scope(self) -> str:
        return f"{self.commits} commit(s) and {self.blobs} blob(s), {self.refs} ref(s)"


@dataclass(slots=True)
class _History:
    """What one history scan has seen. Each line and path is judged once."""

    names: PrivateNames
    paths: dict[str, set[str]]
    baseline: dict[tuple[str, str], str]
    findings: list[Finding] = field(default_factory=list)
    lines: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    path_hits: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    used: set[tuple[str, str]] = field(default_factory=set)
    reviewed: int = 0
    binary: int = 0

    def line_findings(self, text: str, label: str) -> list[Finding]:
        found: list[Finding] = []
        for lineno, line in enumerate(text.splitlines(), 1):
            hits = self.lines.get(line)
            if hits is None:
                hits = _line_hits(line, self.names)
                self.lines[line] = hits
            found.extend(Finding(label, lineno, rule, detail) for rule, detail in hits)
        return found

    def hits_of_path(self, path: str) -> tuple[tuple[str, str], ...]:
        hits = self.path_hits.get(path)
        if hits is None:
            found = scan_text(path, names=self.names)
            hits = tuple(dict.fromkeys((item.rule, item.detail) for item in found))
            self.path_hits[path] = hits
        return hits

    def shown(self, path: str) -> str:
        return "<path withheld>" if self.hits_of_path(path) else _printable(path)

    def label(self, object_id: str) -> str:
        paths = sorted(self.paths.get(object_id, ()))
        if not paths:
            return f"{object_id} <unknown path>"
        more = f" (+{len(paths) - 1} more paths)" if len(paths) > 1 else ""
        return f"{object_id} {self.shown(paths[0])}{more}"

    def check_paths(self) -> None:
        for object_id, paths in sorted(self.paths.items()):
            for path in sorted(paths):
                label = f"{object_id} {self.shown(path)}"
                self.findings.extend(
                    Finding(label, 1, rule, "in the path name")
                    for rule, _ in self.hits_of_path(path)
                )

    def check_raw_data(self, blob: str) -> None:
        for path in sorted(self.paths.get(blob, ())):
            if path.lower().endswith(_RAW_DATA_SUFFIXES):
                label = f"{blob} {self.shown(path)}"
                self.findings.append(Finding(label, 1, "raw_data_file", "raw data file"))

    def check_blob(self, blob: str, text: str, literal: list[tuple[int, str, str]]) -> None:
        label = self.label(blob)
        found = self.line_findings(text, label)
        found.extend(Finding(label, *hit) for hit in literal)
        for finding in dict.fromkeys(found):
            key = (blob, finding.rule)
            if self.baseline.get(key) in self.paths.get(blob, ()):
                self.used.add(key)
                self.reviewed += 1
            else:
                self.findings.append(finding)

    def check_binary(self, blob: str, raw: bytes) -> None:
        """Only secrets are looked for, as chance matches the other rules in packed data."""
        self.binary += 1
        text = raw.replace(b"\x00", b"").decode("utf-8", errors="replace")
        self.findings.extend(
            Finding(self.label(blob), 1, rule, "potential secret or credential in a binary file")
            for rule in dict.fromkeys(rule for rule, _ in _SECRET_PATTERNS)
            if any(name == rule and pattern.search(text) for name, pattern in _SECRET_PATTERNS)
        )

    def check_message(self, text: str, label: str) -> None:
        found = self.line_findings(text, label)
        found.extend(Finding(label, *hit) for hit in _literal_hits(text))
        for lineno, line in enumerate(text.splitlines(), 1):
            if _PERSONAL_EMAIL.search(line):
                found.append(Finding(label, lineno, "personal_email", "personal mail address"))
        self.findings.extend(dict.fromkeys(found))

    def check_commit(self, commit: str, raw: bytes) -> None:
        label = f"commit {commit}"
        head, separator, message = raw.partition(b"\n\n")
        headers: list[list[bytes]] = []
        for line in head.removesuffix(b"\n").split(b"\n"):
            if line.startswith(b" ") and headers:
                headers[-1][1] += b"\n" + line[1:]
                continue
            key, space, value = line.partition(b" ")
            if not key or not space:
                raise RuntimeError(f"malformed header in {label}")
            headers.append([key, value])
        for role in ("author", "committer"):
            values = [value for key, value in headers if key == role.encode()]
            match = _IDENTITY.fullmatch(values[0]) if len(values) == 1 else None
            if match is None:
                raise RuntimeError(f"malformed {role} header in {label}")
            name, email = (part.decode("utf-8", errors="replace") for part in match.groups())
            if not _NOREPLY.fullmatch(email):
                self.findings.append(Finding(label, 1, f"{role}_email", "expected GitHub noreply"))
            self.check_message(name.strip(), label)
            self.findings.extend(self.line_findings(email, label))
        for key, value in headers:
            if key not in _UNSCANNED_HEADERS and key not in (b"author", b"committer"):
                self.check_message(value.decode("utf-8", errors="replace"), label)
        if separator:
            self.check_message(message.decode("utf-8", errors="replace"), label)


def _blob_text(raw: bytes) -> str | None:
    """The text of a blob, also of UTF-16 with its mark, or ``None`` for a binary file."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    return None if _is_binary(raw) else raw.decode("utf-8", errors="replace")


def _printable(text: str) -> str:
    """ASCII on one line, with nothing that a CI log could read as a command."""
    escaped = text.encode("unicode_escape").decode("ascii")
    return escaped.replace("::", ":\\x3a").replace("##[", "#\\x23[")


def _literal_hits(text: str) -> list[tuple[int, str, str]]:
    """``_literal_ips`` without the warnings that old source gives, in plain tuples."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return [(found.line, found.rule, found.detail) for found in _literal_ips(text, "")]


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def load_baseline(path: Path) -> dict[tuple[str, str], str]:
    """Reviewed findings as ``{(blob, rule): path}``. Anything unexpected is an error."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"baseline is not valid JSON: {_printable(str(exc))}") from exc
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "entries"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or not isinstance(data["entries"], list)
    ):
        raise RuntimeError('baseline must be {"version": 1, "entries": [...]}')
    baseline: dict[tuple[str, str], str] = {}
    for number, entry in enumerate(data["entries"], 1):
        if (
            not isinstance(entry, dict)
            or set(entry) != {"blob", "rule", "path", "reason"}
            or not all(isinstance(value, str) and value.strip() for value in entry.values())
            or not _OBJECT_ID.fullmatch(entry["blob"])
        ):
            raise RuntimeError(f"baseline entry {number} is malformed")
        if entry["rule"] not in _BASELINE_RULES:
            raise RuntimeError(f"baseline entry {number}: this rule can never be baselined")
        key = (entry["blob"], entry["rule"])
        if key in baseline:
            raise RuntimeError(f"baseline entry {number} is a duplicate")
        baseline[key] = entry["path"]
    return baseline


def _history_git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    return _git_bytes(root, "--no-replace-objects", *args, stdin=stdin)


def _object_index(root: Path) -> dict[str, tuple[str, int]]:
    """Type and size of each object of the history.

    ``HEAD`` is included because a pull request from a fork is not under ``origin/*``.
    """
    listed = _history_git(
        root, "rev-list", "--objects", "--no-object-names", "--remotes=origin", "HEAD", "--"
    )
    asked = listed.decode("ascii", errors="replace").split()
    if not asked or not all(_OBJECT_ID.fullmatch(item) for item in asked):
        raise RuntimeError("unexpected output of git rev-list")
    reply = _history_git(root, "cat-file", "--batch-check", stdin=_id_lines(asked))
    rows = reply.split(b"\n")
    if rows.pop() != b"" or len(rows) != len(asked):
        raise RuntimeError("unexpected output of git cat-file --batch-check")
    index = {}
    for object_id, row in zip(asked, rows, strict=True):
        parts = row.decode("ascii", errors="replace").split(" ")
        if (
            len(parts) != 3
            or parts[0] != object_id
            or parts[1] not in ("blob", "tree", "commit", "tag")
            or not parts[2].isdigit()
        ):
            raise RuntimeError(f"object {object_id} is missing or unreadable")
        index[object_id] = (parts[1], int(parts[2]))
    return index


def _id_lines(ids: Sequence[str]) -> bytes:
    return "".join(f"{item}\n" for item in ids).encode("ascii")


def _chunks(index: dict[str, tuple[str, int]]) -> Iterator[list[str]]:
    chunk: list[str] = []
    total = 0
    for object_id, (kind, size) in index.items():
        if kind == "tree":
            continue
        if chunk and total + size > _CHUNK_BYTES:
            yield chunk
            chunk, total = [], 0
        chunk.append(object_id)
        total += size
    if chunk:
        yield chunk


def _contents(
    root: Path, index: dict[str, tuple[str, int]], chunk: Sequence[str]
) -> Iterator[tuple[str, str, bytes]]:
    reply = _history_git(root, "cat-file", "--batch", stdin=_id_lines(chunk))
    offset = 0
    for object_id in chunk:
        kind, size = index[object_id]
        header = f"{object_id} {kind} {size}\n".encode("ascii")
        start = offset + len(header)
        end = start + size
        if reply[offset:start] != header or reply[end : end + 1] != b"\n":
            raise RuntimeError(f"unexpected output of git cat-file for object {object_id}")
        yield object_id, kind, reply[start:end]
        offset = end + 1
    if offset != len(reply):
        raise RuntimeError("output of git cat-file left over")


def _blob_paths(root: Path, index: dict[str, tuple[str, int]]) -> dict[str, set[str]]:
    """Each path that each blob or gitlink of the history ever had."""
    commits = _history_git(root, "rev-list", "--remotes=origin", "HEAD", "--")
    reply = _history_git(
        root,
        "diff-tree",
        "--stdin",
        "-r",
        "-m",
        "--root",
        "--no-renames",
        "--no-commit-id",
        "--ignore-submodules=none",
        "-z",
        "--raw",
        "--no-abbrev",
        stdin=commits,
    )
    fields = reply.split(b"\0")
    if fields.pop() != b"" or len(fields) % 2:
        raise RuntimeError("unexpected output of git diff-tree")
    paths: dict[str, set[str]] = {}
    for header, name in zip(fields[::2], fields[1::2], strict=True):
        match = _RAW_CHANGE.fullmatch(header)
        if match is None or not name:
            raise RuntimeError("unexpected output of git diff-tree")
        mode, object_id = match[1], match[2].decode("ascii")
        if not object_id.strip("0"):
            continue
        if mode != _GITLINK and index.get(object_id, ("",))[0] != "blob":
            raise RuntimeError(f"object {object_id} of a tree is not a listed blob")
        paths.setdefault(object_id, set()).add(name.decode("utf-8", errors="surrogateescape"))
    return paths


def _scan_objects(root: Path, index: dict[str, tuple[str, int]], history: _History) -> None:
    """Parsing as Python takes most of the time, so a large history does it in processes."""
    workers = min(_MAX_WORKERS, os.cpu_count() or 1)
    large = sum(size for kind, size in index.values() if kind == "blob") > _POOL_BYTES
    with ExitStack() as stack:
        pool = None
        if large and workers > 1:
            pool = stack.enter_context(ProcessPoolExecutor(max_workers=workers))
        for chunk in _chunks(index):
            blobs: list[tuple[str, str]] = []
            for object_id, kind, raw in _contents(root, index, chunk):
                if kind == "commit":
                    history.check_commit(object_id, raw)
                elif kind == "tag":
                    text = raw.decode("utf-8", errors="replace")
                    history.check_message(text, f"tag {object_id}")
                else:
                    history.check_raw_data(object_id)
                    decoded = _blob_text(raw)
                    if decoded is None:
                        history.check_binary(object_id, raw)
                    else:
                        blobs.append((object_id, decoded))
            texts = [text for _, text in blobs]
            literal = (
                map(_literal_hits, texts)
                if pool is None
                else pool.map(_literal_hits, texts, chunksize=16)
            )
            for (object_id, text), hits in zip(blobs, literal, strict=True):
                history.check_blob(object_id, text, hits)


def scan_history(
    root: Path,
    *,
    allow_shallow: bool = False,
    names: PrivateNames | None = None,
) -> HistoryReport:
    """Scan all that is reachable from ``refs/remotes/origin/*`` and ``HEAD``."""
    if _history_git(root, "rev-parse", "--is-shallow-repository").strip() != b"false":
        if not allow_shallow:
            raise RuntimeError("shallow clone: fetch the full history or use --allow-shallow")
        print("hygiene check warning: shallow clone, the scan is partial", file=sys.stderr)
    grafts = _history_git(root, "rev-parse", "--git-path", "info/grafts").decode("utf-8").strip()
    if (root / grafts).exists():
        raise RuntimeError("a grafts file hides part of the history: remove it first")
    listed = _history_git(root, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/")
    refs = [ref for ref in listed.split() if ref != b"refs/remotes/origin/HEAD"]
    if not refs:
        raise RuntimeError("no refs under refs/remotes/origin/: fetch the branches first")
    index = _object_index(root)
    names = load_names() if names is None else names
    history = _History(names, _blob_paths(root, index), load_baseline(root / _BASELINE))
    history.check_paths()
    _scan_objects(root, index, history)
    stale = []
    for blob, rule in sorted(set(history.baseline) - history.used):
        path = history.shown(history.baseline[blob, rule])
        stale.append(f"{blob} {path}: [{rule}]")
    kinds = [kind for kind, _ in index.values()]
    return HistoryReport(
        findings=history.findings,
        commits=kinds.count("commit"),
        blobs=kinds.count("blob"),
        refs=len(refs),
        reviewed=history.reviewed,
        binary=history.binary,
        stale=stale,
    )


def _report_history(report: HistoryReport) -> int:
    for entry in report.stale:
        print(f"hygiene note: baseline entry suppresses nothing: {entry}")
    if report.findings:
        for finding in report.findings:
            print(finding.format(), file=sys.stderr)
        print(
            f"history check failed: {len(report.findings)} finding(s) across {report.scope()}",
            file=sys.stderr,
        )
        return 1
    print(
        f"history check ok: 0 findings across {report.scope()}; "
        f"{report.reviewed} reviewed finding(s) in the baseline, "
        f"{report.binary} binary blob(s) checked for paths and secrets only"
    )
    return 0


def _report_error(exc: Exception) -> int:
    message = str(exc)
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        message += " " + _printable(exc.stderr.decode("utf-8", errors="replace").strip())
    print(f"hygiene check error: {message}", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check git-tracked files for OSS hygiene violations."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Optional explicit file paths to scan (defaults to git-tracked files).",
    )
    parser.add_argument("--base", help="Check base..HEAD identities (default: all history)")
    parser.add_argument("--root", type=Path, help="Git checkout to inspect")
    parser.add_argument(
        "--history",
        action="store_true",
        help="Scan the history of origin's branches and HEAD instead of the files",
    )
    parser.add_argument(
        "--allow-shallow",
        action="store_true",
        help="With --history: scan a shallow clone, though that is partial",
    )
    args = parser.parse_args(argv)
    if args.history and (args.paths or args.base):
        parser.error("--history cannot be combined with paths or --base")
    if args.allow_shallow and not args.history:
        parser.error("--allow-shallow requires --history")
    if args.paths and args.base:
        parser.error("--base requires a repository scan")
    repo_root = args.root.resolve() if args.root else Path(__file__).resolve().parent.parent
    try:
        note_skipped_names()
        if args.history:
            return _report_history(scan_history(repo_root, allow_shallow=args.allow_shallow))
        if args.paths:
            findings = scan_paths(args.paths)
            count = len(args.paths)
        else:
            tracked = git_tracked_files(repo_root)
            findings = scan_paths(tracked, root=repo_root)
            findings.extend(check_licences(repo_root, tracked))
            findings.extend(check_commits(repo_root, args.base))
            count = len(tracked)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        return _report_error(exc)
    if findings:
        for finding in findings:
            print(finding.format(), file=sys.stderr)
        print(
            f"hygiene check failed: {len(findings)} finding(s) in {count} file(s)",
            file=sys.stderr,
        )
        return 1
    print(f"hygiene check ok: 0 findings across {count} file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
