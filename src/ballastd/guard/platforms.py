"""The guard's view of the system this daemon runs on."""

from __future__ import annotations

from ballastd import hostos
from ballastd.guard import control, host, processes
from ballastd.guard.model import GuardHost

__all__ = ["host_for_this_system"]


def host_for_this_system() -> GuardHost | None:
    """``None`` on a system the guard does not support."""
    if not (hostos.is_linux() or hostos.is_macos() or hostos.is_windows()):
        return None
    return GuardHost(host.for_this_system(), processes.for_this_system(), control.for_this_system())
