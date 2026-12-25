"""Hides secrets and home folders in a command line before people see it. Pure, linear time.

A secret belongs in the environment, not in ``argv``; this is for those who put it there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

__all__ = ["MASK", "homeless", "masked"]

MASK = "[hidden]"

_WORD = (
    r"(?:(?:(?<![a-z0-9])|(?<=\A-[a-z]))"
    r"(?:(?:access|api|auth|bearer|hf|refresh)[-_]?tokens?|token|apikeys?|secretkey|keys?|secrets?"
    r"|authorization|bearer|credentials?|pass|passphrase|passwd|passwords?)"
    r"|(?-i:(?<=[A-Za-z0-9])(?:Authorization|Credentials?|Keys?|Passwords?|Secrets?|Token)))"
)
_NAMED_RE = re.compile(rf"{_WORD}\Z", re.IGNORECASE)
_VALUE_RE = re.compile(rf"({_WORD}\\*[\"']?\s*[=:]\s*|\bbearer\s).*", re.IGNORECASE | re.DOTALL)
_USER_RE = re.compile(r"(?<=://)[^\s/]+@")
_HOMES = (
    r"(?:/var)?/(?:home|Users)/[^/\\\s:\"',;]+"
    r"|[A-Za-z]:[\\/]+Users[\\/]+(?:[^/\\:\"',;]+(?=[/\\])|[^/\\\s:\"',;]+)"
)
_FLAG_RE = re.compile(r"--[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*(?:=.*)?|-[A-Za-z]", re.DOTALL)


def masked(argv: Iterable[str]) -> tuple[str, ...]:
    """Hides the rest of an argument after the name of a secret, whatever its format, and
    after a flag with such a name every argument up to the next flag."""
    shown: list[str] = []
    hiding = False
    for argument in argv:
        if hiding and not _FLAG_RE.fullmatch(argument):
            shown.append(MASK)
            continue
        flag = argument.partition("=")[0]
        hiding = flag.startswith("-") and _NAMED_RE.search(flag) is not None
        shown.append(_VALUE_RE.sub(rf"\g<1>{MASK}", _USER_RE.sub(f"{MASK}@", argument)))
    return tuple(shown)


def _own_home() -> str:
    with suppress(RuntimeError):
        return str(Path.home())
    return ""


def homeless(argv: Iterable[str], home: str | None = None) -> tuple[str, ...]:
    """Writes ``~`` for a home folder, as its path tells the name of a user: the one of this
    process (``home``), and whatever lies where systems keep them. ``/root`` names nobody."""
    own = (_own_home() if home is None else home).rstrip("/\\")
    known = "" if own in {"", "/root"} else rf"{re.escape(own)}(?![\w.-])|"
    pattern = re.compile(known + _HOMES, re.IGNORECASE)

    def short(found: re.Match[str]) -> str:
        nested = found.start() > 0 and re.match(r"[\w.-]", found.string[found.start() - 1])
        return "/~" if nested else "~"

    return tuple(pattern.sub(short, argument) for argument in argv)
