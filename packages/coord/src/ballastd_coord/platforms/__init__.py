"""The platforms. The rest of the program knows only :class:`Backend`."""

from __future__ import annotations

import sys
from typing import Final

from ballastd_coord.platforms.base import AS_IT_IS, Backend, Limiter, Memory
from ballastd_coord.platforms.fallback import FallbackNice
from ballastd_coord.platforms.linux import LinuxCgroup
from ballastd_coord.platforms.macos import MacosQos
from ballastd_coord.platforms.windows import WindowsPriority

__all__ = [
    "AS_IT_IS",
    "Backend",
    "FallbackNice",
    "Limiter",
    "LinuxCgroup",
    "MacosQos",
    "Memory",
    "WindowsPriority",
    "detect",
    "named",
]

_BACKENDS: Final = (LinuxCgroup, MacosQos, WindowsPriority, FallbackNice)


def detect(platform: str = sys.platform) -> Backend:
    """The best that works here."""
    if platform == "darwin":
        return MacosQos()
    if platform == "win32":
        return WindowsPriority()
    if platform.startswith("linux") and LinuxCgroup.works():
        return LinuxCgroup()
    return FallbackNice()


def named(name: str) -> Backend:
    """The one that :func:`detect` found before, without trying again what works."""
    return next(backend() for backend in _BACKENDS if backend.name == name)
