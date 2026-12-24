"""What a failed start printed, kept in the state directory for the person who looks for the reason.

Only the last failure of each profile stays. The text can hold secrets, so it is in a file that
only this user can read, and never in a log, a message or an answer of the API.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

__all__ = ["DIRECTORY", "keep"]

DIRECTORY: Final = "failed-starts"
_MOST: Final = 256 * 1024


def keep(state_dir: Path, spec_name: str, text: str) -> str:
    """Write the end of ``text``; returns where, relative to the state directory's name."""
    folder = state_dir / DIRECTORY
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"{spec_name}.log"
    fresh = folder / f".{spec_name}.new"
    fresh.unlink(missing_ok=True)
    fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(text.encode("utf-8", "replace")[-_MOST:])
    fresh.replace(path)
    return f"{DIRECTORY}/{path.name} in the state directory"
