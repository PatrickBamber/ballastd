"""``amd-smi`` as a fallback for processes whose DRM fdinfo ballastd cannot read.

``amd-smi process --json`` numbers GPUs in its own order, so ``amd-smi list
--json`` supplies the PCI address behind each number.

Its per-process figures are weaker than fdinfo's: ``amd-smi`` reads the same
files but adds up every descriptor, without the ``drm-client-id`` that tells
duplicates apart, so a process that duplicated its descriptor is reported several
times over. :class:`~ballastd.probes.usage.AmdGpuUsage` bounds them accordingly.
It also runs as the same user as ballastd, so it often knows no more.
"""

import json
import math
import subprocess
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from ballastd.errors import ProbeError

__all__ = ["AmdSmi", "AmdSmiProcess"]

_UNITS = {
    "B": 1,
    "KB": 10**3,
    "MB": 10**6,
    "GB": 10**9,
    "KIB": 2**10,
    "MIB": 2**20,
    "GIB": 2**30,
}


@dataclass(frozen=True, slots=True)
class AmdSmiProcess:
    pid: int
    pdev: str
    vram_bytes: int
    gtt_bytes: int


def _lower_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return {key.lower(): value for key, value in pairs}


def _whole(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("expected an unsigned integer")
    return value


def _bytes(figure: Any) -> int:
    """``{"value": 4096, "unit": "B"}``, or a bare number of bytes."""
    if isinstance(figure, dict):
        return _whole(figure["value"]) * _UNITS[figure["unit"].upper()]
    return _whole(figure)


def _process(row: Any, pdev: str) -> AmdSmiProcess | None:
    """One entry of ``process_list``; ``None`` if it states no usable figures."""
    try:
        info = row["process_info"]
        memory = info["memory_usage"]
        return AmdSmiProcess(
            pid=_whole(info["pid"]),
            pdev=pdev,
            vram_bytes=_bytes(memory["vram_mem"]),
            gtt_bytes=_bytes(memory["gtt_mem"]),
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


class AmdSmi:
    """Runs ``amd-smi`` (argv only, short timeout) and never raises.

    It is slow to start, so after a run that failed or knew none of the processes
    asked about, it is not tried again for ``retry_s`` seconds.
    """

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        timeout: float = 3,
        *,
        retry_s: float = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ProbeError("invalid timeout")
        self._runner = runner
        self._timeout = timeout
        self._retry_s = retry_s
        self._clock = clock
        self._not_before = -math.inf

    def read_processes(self, pids: Collection[int]) -> tuple[AmdSmiProcess, ...] | None:
        """What each of ``pids`` holds on each GPU, or ``None`` if ``amd-smi`` cannot tell."""
        if not pids or self._clock() < self._not_before:
            return None
        found: tuple[AmdSmiProcess, ...] = ()
        try:
            processes = self._query("process")
            address = {_whole(gpu["gpu"]): gpu["bdf"].lower() for gpu in self._query("list")}
            found = tuple(
                process
                for gpu in processes
                for row in gpu["process_list"]
                if (process := _process(row, address[_whole(gpu["gpu"])])) is not None
                and process.pid in pids
            )
        except (
            OSError,
            subprocess.SubprocessError,
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
            RecursionError,
        ):
            found = ()
        if not found:
            self._not_before = self._clock() + self._retry_s
            return None
        return found

    def _query(self, command: str) -> list[Any]:
        result = self._runner(
            ["amd-smi", command, "--json"],
            capture_output=True,
            text=True,
            timeout=self._timeout,
            check=False,
        )
        if result.returncode:
            raise ValueError(f"amd-smi {command} failed")
        output = json.loads(result.stdout, object_pairs_hook=_lower_keys)
        gpus = output["gpu_data"] if isinstance(output, dict) else output
        if not isinstance(gpus, list):
            raise TypeError(f"unexpected amd-smi {command} output")
        return gpus
