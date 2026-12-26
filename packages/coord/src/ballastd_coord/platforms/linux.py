"""Linux with a systemd user session: the weight and the limit of a cgroup, and ``nice``."""

from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path

from ballastd_coord.config import Config
from ballastd_coord.platforms.base import output
from ballastd_coord.platforms.fallback import FallbackNice

__all__ = ["LinuxCgroup"]


def _properties(weight: int, cpus: float | None) -> list[str]:
    options = ["-p", f"CPUWeight={weight}"]
    return options if cpus is None else [*options, "-p", f"CPUQuota={round(cpus * 100)}%"]


def _scope(weight: int, cpus: float | None) -> list[str] | None:
    """Tried with ``true`` first, as a failure later could not be told from one of the command."""
    if shutil.which("systemd-run") is None:
        return None
    base = ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    for options in ([*base, "--expand-environment=no"], base):
        argv = [*options, *_properties(weight, cpus)]
        if output([*argv, "--", "true"]) is not None:
            return [*argv, f"--unit=bcoord-{uuid.uuid4().hex}", "--"]
    return None


def _own_scope() -> str | None:
    """The scope that ``ballast reserve`` made for this process, if it did."""
    try:
        text = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    name = text.strip().rpartition("/")[2]
    return name if re.fullmatch(r"ballast-reserve-[0-9a-f]+\.scope", name) else None


class LinuxCgroup(FallbackNice):
    name = "linux-cgroup"
    limits = "a quota of the cgroup"

    @staticmethod
    def works() -> bool:
        return _scope(100, None) is not None

    def gives(self, kind: str, config: Config) -> str:
        also = " and nice 19" if kind == "batch" else ""
        return f"weight {config.weights[kind]} (100 is normal){also}"

    def prefix(self, weight: int, cpus: float | None) -> list[str]:
        found = _scope(weight, cpus)
        if found is None and cpus is not None:
            raise OSError("systemd does not let this user set a limit")
        return found or []

    def adopt(self, weight: int, cpus: float | None) -> bool:
        scope = _own_scope()
        if scope is not None:
            options = [each for each in _properties(weight, cpus) if each != "-p"]
            command = ["systemctl", "--user", "set-property", "--runtime", scope, *options]
            if output(command) is not None:
                return True
        return cpus is None
