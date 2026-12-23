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
_ASSIGNED_RE = re.compile(
    rf"(?i)((?<![a-z0-9])(?:{_WORDS})[\"']?[=:]\s*[\"']?(?:(?:bearer|basic)\s+)?)[^\s&,;\"']+"
)
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)[^\s\"']+")
_USER_RE = re.compile(r"(?<=://)[^\s/@]+@")


def _names_secret(name: str) -> bool:
    return _LAST_WORD_RE.fullmatch(re.split(r"[-_.]", name)[-1]) is not None


def masked(argv: Iterable[str]) -> tuple[str, ...]:
    shown: list[str] = []
    hide_next = False
    for argument in argv:
        name, equals, _ = argument.partition("=")
        if hide_next:
            shown.append(MASK)
            hide_next = False
        elif equals and _names_secret(name):
            shown.append(f"{name}={MASK}")
        else:
            hide_next = argument.startswith("-") and _names_secret(argument)
            text = _USER_RE.sub(f"{MASK}@", argument)
            text = _ASSIGNED_RE.sub(rf"\g<1>{MASK}", text)
            shown.append(_BEARER_RE.sub(rf"\g<1>{MASK}", text))
    return tuple(shown)
