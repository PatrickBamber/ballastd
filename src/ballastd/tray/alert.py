"""Say something to a user who started the tray without a terminal."""

from __future__ import annotations

import ctypes
import shutil
import subprocess

from ballastd import hostos

__all__ = ["alert"]

_TITLE = "ballastd"
_INFORMATION = 0x40
_FOREGROUND = 0x10000
_SCRIPT = (
    "on run argv",
    "display dialog (item 1 of argv) with title (item 2 of argv) "
    'buttons {"OK"} default button "OK"',
    "end run",
)


def alert(text: str) -> None:
    """Never fails: this is the last way to say why there is no icon."""
    try:
        if hostos.is_windows():
            user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
            user32.MessageBoxW(None, text, _TITLE, _INFORMATION | _FOREGROUND)
        elif hostos.is_macos():
            lines = [part for line in _SCRIPT for part in ("-e", line)]
            _run(["/usr/bin/osascript", *lines, "--", text, _TITLE])
        elif (program := shutil.which("notify-send")) is not None:
            _run([program, "--", _TITLE, text])
    except (OSError, subprocess.SubprocessError, AttributeError):
        return


def _run(command: list[str]) -> None:
    subprocess.run(command, capture_output=True, check=False, timeout=600)  # noqa: S603
