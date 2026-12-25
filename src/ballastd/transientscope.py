"""Run a command in its own transient cgroup scope (``systemd-run --user --scope``).

``ballast reserve SIZE -- CMD`` uses this so the daemon can tell CMD's memory
from everyone else's. With ``--scope`` systemd-run moves *itself* into the new
scope and then execs CMD, so the process we started, its PID, its standard
streams, its environment and the signals we send all stay those of CMD.

A user manager is not always there (containers, ``sudo``, minimal hosts, macOS).
:func:`scope_prefix` finds out by running ``true`` in a scope first, because a
systemd-run that failed later could not be told from a CMD that failed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ballastd import hostos
from ballastd.delegation import parse_proc_cgroup
from ballastd.errors import ConfigError

__all__ = ["docker_path", "new_unit", "scope_prefix", "wait_for_scope"]

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

_BASE = ("systemd-run", "--user", "--scope", "--quiet", "--collect")
#: systemd >= 254; without it a ``$`` in CMD's argv may be expanded some day.
_LITERAL = "--expand-environment=no"
_CHECK_TIMEOUT_S = 5.0


def new_unit() -> str:
    """A unit name nobody else uses (without the ``.scope`` suffix)."""
    return f"ballast-reserve-{uuid.uuid4().hex}"


def scope_prefix(
    unit: str, *, properties: tuple[str, ...] = (), runner: Runner = subprocess.run
) -> tuple[str, ...] | None:
    """The argv to put before a command so that it runs in ``<unit>.scope``.

    ``properties`` are left out if systemd does not let this user set them.

    ``None`` if this user cannot create transient scopes here.
    """
    if not hostos.is_linux():
        return None
    wanted = tuple(part for each in properties for part in ("-p", each))
    kinds = [(*_BASE, _LITERAL), _BASE]
    tries = [(*kind, *wanted) for kind in kinds] + (kinds if wanted else [])
    for options in tries:
        check = [*options, f"--unit={new_unit()}", "--", "true"]
        try:
            result = runner(
                check,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_CHECK_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode == 0:
            return (*options, f"--unit={unit}", "--")
    return None


def wait_for_scope(
    pid: int,
    unit: str,
    running: Callable[[], bool],
    *,
    timeout_s: float = 5.0,
    proc_root: Path = Path("/proc"),
) -> str | None:
    """The cgroup path of ``<unit>.scope`` once ``pid`` is in it.

    ``None`` if the process ended first or did not get there in time.
    """
    deadline = time.monotonic() + timeout_s
    while running() and time.monotonic() < deadline:
        try:
            group = parse_proc_cgroup((proc_root / str(pid) / "cgroup").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ConfigError):
            return None
        if group.rpartition("/")[2] == f"{unit}.scope":
            return group
        time.sleep(0.01)
    return None


_DOCKER_PROXY = """
import os
import sys

root = os.path.dirname(__file__)
args = sys.argv[1:]
if args[:1] == ["run"] or args[:2] == ["container", "run"]:
    if not any(arg == "--cidfile" or arg.startswith("--cidfile=") for arg in args):
        try:
            os.mkdir(os.path.join(root, "started"))
        except OSError:
            pass
        else:
            at = 1 if args[0] == "run" else 2
            args[at:at] = ["--cidfile", os.path.join(root, "cid")]
os.execv(docker, ["docker", *args])
"""


def docker_path(directory: Path, docker: str) -> str | None:
    """Intercept only the child's Docker CLI. Never query a host-wide container list."""
    proxy = directory / "docker"
    interpreter = sys.executable
    if any(c.isspace() for c in interpreter) or len(interpreter.encode()) > 240:
        return None
    proxy.write_text(
        f"#!{interpreter} -I\ndocker = {str(Path(docker).absolute())!r}\n" + _DOCKER_PROXY,
        encoding="utf-8",
    )
    proxy.chmod(0o700)
    if not os.access(proxy, os.X_OK):
        return None
    return os.pathsep.join((str(directory), os.environ.get("PATH", os.defpath)))
