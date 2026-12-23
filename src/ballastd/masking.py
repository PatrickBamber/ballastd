"""Hides what looks like a secret in a command line before people see it. Pure, linear time.

A secret belongs in the environment, not in ``argv``; this is for those who put it there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

__all__ = ["MASK", "masked"]

MASK = "[hidden]"

_WORDS = (
    "accesstoken|apikey|authorization|authtoken|bearer|credentials?|key|passphrase|passwd|password"
    "|secretkey|secret|token"
)
_LAST_WORD_RE = re.compile(rf"(?i)(?:{_WORDS})")
_NAME = rf"(?<![a-z0-9])(?:{_WORDS})[\"']?\s{{0,9}}[=:]\s{{0,9}}"
_QUOTED_RE = re.compile(rf"({_NAME}\")(?:[^\"\\]|\\.)*|({_NAME}')(?:[^'\\]|\\.)*", re.I)
_PLAIN_RE = re.compile(rf"({_NAME}(?:(?:bearer|basic)\s+)?)[^\s&;\"']+", re.I)
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)[^\s\"']+")
_USER_RE = re.compile(r"(?<=://)[^\s/@]+@")
_FLAG_RE = re.compile(r"--[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*(?:=.*)?|-[A-Za-z]", re.DOTALL)


def _names_secret(name: str) -> bool:
    return _LAST_WORD_RE.fullmatch(re.split(r"[-_.]", name)[-1]) is not None


def _quoted(found: re.Match[str]) -> str:
    return f"{found[1] or found[2]}{MASK}"


def _within(argument: str) -> str:
    text = _USER_RE.sub(f"{MASK}@", argument)
    text = _QUOTED_RE.sub(_quoted, text)
    text = _PLAIN_RE.sub(rf"\g<1>{MASK}", text)
    return _BEARER_RE.sub(rf"\g<1>{MASK}", text)


def masked(argv: Iterable[str]) -> tuple[str, ...]:
    """Everything after a flag that names a secret is hidden up to the next flag, since some
    take several values."""
    shown: list[str] = []
    hiding = False
    for argument in argv:
        if hiding and not _FLAG_RE.fullmatch(argument):
            shown.append(MASK)
            continue
        name, equals, _ = argument.partition("=")
        secret = _names_secret(name)
        hiding = secret and argument.startswith("-")
        shown.append(f"{name}={MASK}" if secret and equals else _within(argument))
    return tuple(shown)
