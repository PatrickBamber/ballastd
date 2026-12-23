"""Which commit an installation was built from, if it was installed from git."""

from __future__ import annotations

import json
import re
from importlib.metadata import PackageNotFoundError, distribution

__all__ = ["build_commit", "commit_of"]

_COMMIT_RE = re.compile(r"[0-9a-f]{40,64}")


def commit_of(direct_url: str | None) -> str | None:
    """The commit in a ``direct_url.json`` (PEP 610). Its URL can be private: never returned."""
    try:
        commit = json.loads(direct_url or "")["vcs_info"]["commit_id"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        return None
    return commit[:12]


def build_commit() -> str | None:
    try:
        return commit_of(distribution("ballastd").read_text("direct_url.json"))
    except (PackageNotFoundError, OSError, UnicodeDecodeError):
        return None
