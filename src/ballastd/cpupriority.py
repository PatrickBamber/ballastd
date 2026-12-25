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
    """``nice``, and on macOS the background state (``PRIO_DARWIN_BG``) of ``taskpolicy``."""
    if hostos.is_windows():
        return ()
    background: tuple[str, ...] = ()
    if hostos.is_macos() and settings.macos_background and Path(_TASKPOLICY).exists():
        background = (_TASKPOLICY, "-b")
    nice = shutil.which("nice") if settings.nice else None
    return background if nice is None else (*background, nice, "-n", str(settings.nice))


def cgroup_properties(settings: JobSettings) -> tuple[str, ...]:
    """For the systemd scope of the job. 100 is what every other group has."""
    return () if settings.cpu_weight == 100 else (f"CPUWeight={settings.cpu_weight}",)
