"""What goes before the command of a job so that it gives way to other programs.

Only a priority, never a limit, and nothing that needs root. Each program here starts the next one
in its own place, so the process ID, the signals and the streams stay those of the command, and all
that it starts inherits the priority.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Final

from ballastd import hostos
from ballastd.jobsettings import JobSettings

__all__ = ["cgroup_properties", "command_prefix"]

_TASKPOLICY: Final = "/usr/sbin/taskpolicy"


def command_prefix(settings: JobSettings) -> tuple[str, ...]:
    """``nice``, and on macOS a quality of service, as ``nice`` alone hardly helps there: the
    background state (``PRIO_DARWIN_BG``), or else the milder ``utility`` together with ``nice``."""
    if hostos.is_windows():
        return ()
    quality: tuple[str, ...] = ()
    if hostos.is_macos() and Path(_TASKPOLICY).exists():
        if settings.macos_background:
            quality = (_TASKPOLICY, "-b")
        elif settings.nice:
            quality = (_TASKPOLICY, "-c", "utility")
    nice = shutil.which("nice") if settings.nice else None
    return quality if nice is None else (*quality, nice, "-n", str(settings.nice))


def cgroup_properties(settings: JobSettings) -> tuple[str, ...]:
    """For the systemd scope of the job. 100 is what every other group has."""
    return () if settings.cpu_weight == 100 else (f"CPUWeight={settings.cpu_weight}",)
