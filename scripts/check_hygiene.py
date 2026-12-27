#!/usr/bin/env python3
"""Scan git-tracked files for personal paths, private/CGNAT IPs, secrets, and blocked terms.

Stdlib only. Exits 0 if clean, 1 if any finding is detected, 2 on usage/git errors.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import ipaddress
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_SALT = "ballastd-hygiene-v1:"

# One-way salted SHA-256 digests of normalized (lowercase alphanumeric) blocked org names.
BLOCKED_TERM_HASHES: frozenset[str] = frozenset(
    {
        "3a4ffb06fbb754533c5df319881a6286a21d793e75a22228679930281f4a9eae",
        "725a174d79dac1a3b0c6973663efa8837c992380adc7ff192c7467921ae15031",
        "820131ad60d8213c3c6059b4933f7abbfd17e0afdea549618c8d6f845d6d6cfd",
        "99ab4b8e97eba734f43b456b9288326fba3567095a5d88ed29a697e9d17ce7f4",
    }
)
_BLOCKED_SUBSTRING_LENGTHS: tuple[int, ...] = (8, 12, 13, 20)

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
_WORD_RE = re.compile(r"[a-z0-9]+")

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


def hash_term(text: str) -> str:
    """Return the salted SHA-256 digest of normalized lowercase alphanumeric text."""
    normalized = "".join(_WORD_RE.findall(text.lower()))
    return _digest(normalized)


@lru_cache(maxsize=2**18)
def _digest(candidate: str) -> str:
    """Source text repeats its words, so most of them are hashed once."""
    return hashlib.sha256((_SALT + candidate).encode("utf-8")).hexdigest()


def _check_blocked_terms(
    line: str,
    path: str,
    lineno: int,
    blocked_hashes: frozenset[str],
    substring_lengths: Sequence[int],
) -> list[Finding]:
    if not blocked_hashes:
        return []
    words = _WORD_RE.findall(line.lower())
    if not words:
        return []
    for width in (1, 2, 3):
        for idx in range(len(words) - width + 1):
            candidate = "".join(words[idx : idx + width])
            if _digest(candidate) in blocked_hashes:
                return [Finding(path, lineno, "blocked_org_name", "matched confidential org term")]
    for word in words:
        wlen = len(word)
        for length in substring_lengths:
            if wlen <= length:
                continue
            for idx in range(wlen - length + 1):
                if _digest(word[idx : idx + length]) in blocked_hashes:
                    return [
                        Finding(path, lineno, "blocked_org_name", "matched confidential org term")
                    ]
    return []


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
    except (SyntaxError, ValueError, RecursionError):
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


def scan_text(
    text: str,
    path: str = "<memory>",
    *,
    blocked_hashes: frozenset[str] = BLOCKED_TERM_HASHES,
    substring_lengths: Sequence[int] = _BLOCKED_SUBSTRING_LENGTHS,
) -> list[Finding]:
    """Scan UTF-8 text line by line and return all hygiene findings."""
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for rule, pattern in _PATH_PATTERNS:
            if pattern.search(line):
                findings.append(Finding(path, lineno, rule, "disallowed local user path"))
        findings.extend(_ip_findings(line, path, lineno))
        for rule, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(Finding(path, lineno, rule, "potential secret or credential"))
        findings.extend(_check_blocked_terms(line, path, lineno, blocked_hashes, substring_lengths))
    findings.extend(_literal_ips(text, path))
    return list(dict.fromkeys(findings))


def _is_binary(raw: bytes) -> bool:
    return b"\x00" in raw[:8192]


def scan_paths(
    paths: Iterable[Path],
    *,
    root: Path | None = None,
    blocked_hashes: frozenset[str] = BLOCKED_TERM_HASHES,
) -> list[Finding]:
    """Scan the given files on disk, skipping binary files and missing paths."""
    findings: list[Finding] = []
    for file_path in paths:
        if not file_path.is_file():
            continue
        raw = file_path.read_bytes()
        if _is_binary(raw):
            continue
        label = str(file_path.relative_to(root)) if root is not None else str(file_path)
        text = raw.decode("utf-8", errors="replace")
        findings.extend(scan_text(text, label, blocked_hashes=blocked_hashes))
    return findings


def _git(repo_root: Path, *args: str) -> str:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable not found on PATH")
    proc = subprocess.run(  # noqa: S603 - fixed git invocation without shell
        [git, *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    return proc.stdout.decode("utf-8", errors="surrogateescape")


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
    args = parser.parse_args(argv)
    if args.paths and args.base:
        parser.error("--base requires a repository scan")
    repo_root = args.root.resolve() if args.root else Path(__file__).resolve().parent.parent
    try:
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
        print(f"hygiene check error: {exc}", file=sys.stderr)
        return 2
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
