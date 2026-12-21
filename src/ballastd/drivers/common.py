"""Shared argv execution, containment checks and readiness."""

import math
import re
import socket
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from ballastd.drivers.protocol import ExitStatus
from ballastd.errors import DriverError, ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.probes import CgroupV2Probe


@contextmanager
def operation(action: str) -> Iterator[None]:
    try:
        yield
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ProbeError,
        subprocess.SubprocessError,
        OverflowError,
    ) as exc:
        raise DriverError(f"{action} failed") from exc


def validate_argv(argv: tuple[str, ...]) -> None:
    if (
        not isinstance(argv, tuple)
        or not argv
        or any(not isinstance(a, str) or not a or "\0" in a for a in argv)
    ):
        raise DriverError("invalid argv")


def name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", value):
        raise DriverError("invalid target name")
    return value


class Runtime:
    def __init__(
        self,
        *,
        probe: CgroupV2Probe | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        timeout: float = 10,
    ):
        if not math.isfinite(timeout) or timeout <= 0:
            raise DriverError("invalid timeout")
        self.timeout = timeout
        self.runner = runner
        self.probe = probe or CgroupV2Probe()

    def call(self, *argv: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        """Run ``argv`` (no shell) and return the completed process, whatever its exit code."""
        validate_argv(argv)
        with operation(argv[0]):
            return self.runner(
                list(argv),
                capture_output=True,
                text=True,
                timeout=self.timeout if timeout is None else timeout,
                check=False,
            )

    def run(self, *argv: str, timeout: float | None = None) -> str:
        result = self.call(*argv, timeout=timeout)
        with operation(argv[0]):
            if result.returncode != 0:
                raise DriverError(f"{argv[0]} exited with {result.returncode}")
            return result.stdout.strip()

    def is_alive(self, process: ProcessIdentity) -> bool:
        with operation("process inspection"):
            return self.probe.is_alive(process)

    def is_drained(self, process: ProcessIdentity) -> bool:
        with operation("release verification"):
            return self.probe.is_drained(process.cgroup_path)

    def _terminal_drained(self, process: ProcessIdentity) -> bool:
        # Only after positive terminal state from the service manager. A failed
        # read of membership or events in an existing scope remains an error.
        with operation("terminal scope inspection"):
            return self.probe.scope_removed(process.cgroup_path) or self.probe.is_drained(
                process.cgroup_path
            )

    def exit_status(self, process: ProcessIdentity) -> ExitStatus | None:
        return None

    def is_ready(
        self,
        process: ProcessIdentity,
        *,
        http: str | None = None,
        tcp: tuple[str, int] | None = None,
        command: tuple[str, ...] | None = None,
    ) -> bool:
        if not self.is_alive(process):
            return False
        try:
            if command is not None:
                validate_argv(command)
                self.run(*command)
            if tcp is not None:
                with socket.create_connection(tcp, timeout=self.timeout):
                    pass
            if http is not None:
                url = urlsplit(http)
                if url.scheme not in ("http", "https") or not url.hostname:
                    raise DriverError("invalid readiness URL")
                cls = HTTPSConnection if url.scheme == "https" else HTTPConnection
                conn = cls(url.hostname, url.port, timeout=self.timeout)
                try:
                    conn.request("GET", (url.path or "/") + ("?" + url.query if url.query else ""))
                    if not 200 <= conn.getresponse().status < 300:
                        return False
                finally:
                    conn.close()
        except (DriverError, OSError, ValueError, HTTPException):
            return False
        return self.is_alive(process)
