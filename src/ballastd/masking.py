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
_WEB = r"(?i:https?|wss?)://[^\s/?#\"',;|()<>&=]+(?:/[\w.~%+-]*)+"
_SPACED = r"(?:(?! -)[^/\\:\"',;<>|*?\r\n])+"
"""A name that may hold spaces, as on Windows. A flag after it is not part of it."""
_HOMES = (
    r"(?i:(?:/mnt|/cygdrive)?/[a-z]/+users/+"
    + _SPACED
    + r"|(?:/var)?/(?:home|users)/+(?:\./+)*[^/\\\s:\"',;]+"
    r"|[a-z]:[\\/]+users[\\/]+(?:\.[\\/]+)*" + _SPACED + r"|\\(?:home|users)\\+" + _SPACED + ")"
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


def _own(home: str) -> tuple[str, str] | None:
    """Two patterns for this home folder, however often its separators are repeated: one that
    ends where the name surely does, and one that a blank ends too."""
    trimmed = home.rstrip("/\\")
    if trimmed in {"", "/root"}:
        return None
    windows = "\\" in trimmed or trimmed[1:2] == ":"
    separator = r"[\\/]" if windows else "/"
    parts = re.split(f"{separator}+", trimmed)
    body = f"{separator}+".join(re.escape(part) for part in parts if part)
    if not parts[0]:
        body = separator + body
    if not windows:
        return (f"{body}(?![\\w.-])",) * 2
    return rf"(?i:{body})(?=[\\/:\"',;]|\Z)", rf"(?i:{body})(?![\w.-])"


def homeless(argv: Iterable[str], home: str | None = None) -> tuple[str, ...]:
    """Writes ``~`` for a home folder, as its path tells the name of a user: the one of this
    process (``home``), and whatever lies where systems keep them. ``/root`` names nobody.

    The path of a web address is no folder and stays, unless it holds this very ``home``. A
    Windows name may have spaces, so it goes on to the next separator, quote, flag or the end."""
    own = _own(_own_home() if home is None else home)
    sure, loose = own or (r"(?!)", r"(?!)")
    mine = re.compile(loose)
    pattern = re.compile(f"(?P<web>{_WEB})|{sure}|{_HOMES}|{loose}")

    def short(found: re.Match[str]) -> str:
        nested = found.start() > 0 and re.match(r"[\w.-]", found.string[found.start() - 1])
        return "/~" if nested else "~"

    def replaced(found: re.Match[str]) -> str:
        web = found["web"]
        return short(found) if web is None else mine.sub(short, web)

    return tuple(pattern.sub(replaced, argument) for argument in argv)
