"""Hides what looks like a secret in a command line before people see it. Pure, linear time.

A secret belongs in the environment, not in ``argv``; this is for those who put it there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

__all__ = ["MASK", "masked"]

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
