"""The platforms. The rest of the program knows only :class:`Backend`."""

from __future__ import annotations

import sys

from ballastd_coord.platforms.base import AS_IT_IS, Backend, Limiter, Memory
from ballastd_coord.platforms.fallback import FallbackNice
from ballastd_coord.platforms.linux import LinuxCgroup
from ballastd_coord.platforms.macos import MacosQos

__all__ = [
    "AS_IT_IS",
    "Backend",
    "FallbackNice",
    "Limiter",
    "LinuxCgroup",
    "MacosQos",
    "Memory",
    "detect",
]


def detect(platform: str = sys.platform) -> Backend:
    """The best that works here."""
    if platform == "darwin":
        return MacosQos()
    if platform.startswith("linux") and LinuxCgroup.works():
        return LinuxCgroup()
    return FallbackNice()
