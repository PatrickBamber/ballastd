"""macOS: quality of service, ``nice``, the memory pressure of the kernel, and a limiter.

Nothing here needs root. A process gives itself the background state (``PRIO_DARWIN_BG``) or lets
``taskpolicy`` clamp it, and all that it starts inherits that.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Final

from ballastd_coord.config import Config
from ballastd_coord.platforms.base import AS_IT_IS, Limiter, Memory, output, very_nice

__all__ = ["DutyCycle", "MacosQos", "group_seconds", "parse_memory", "share"]

_PRIO_DARWIN_PROCESS: Final = 4
_PRIO_DARWIN_BG: Final = 0x1000
_STOP: Final[int] = getattr(signal, "SIGSTOP", 0)
_CONTINUE: Final[int] = getattr(signal, "SIGCONT", 0)
_SYSCTL: Final = (
    "hw.memsize",
    "kern.memorystatus_level",
    "kern.memorystatus_vm_pressure_level",
)
_NORMAL: Final = 1
_PRESSURE: Final = {2: "warning", 4: "critical"}
_UNREAD: Final = "the memory pressure of macOS cannot be read, so it is not checked"
_GIVES: Final = {
    "background": "background QoS (efficiency cores, slower disk access) and nice 19",
    "utility": "utility QoS and nice 19",
    "nice": "nice 19",
}


def parse_memory(pages: str, kernel: str) -> Memory:
    """From ``vm_stat`` and ``sysctl``.

    Available is what macOS can hand out without compressing or swapping: free, purgeable and
    file-backed pages. File-backed ones include the speculative ones. The percentage of the
    kernel also counts memory that programs use now, so it is only an upper bound.
    """
    found = dict(re.findall(r'^"?([A-Za-z -]+)"?:\s+(\d+)\.?$', pages, re.MULTILINE))
    page = re.search(r"page size of (\d+) bytes", pages)
    figures = kernel.split()
    names = ("Pages free", "Pages purgeable", "File-backed pages")
    problem, bound, level = None, None, None
    if len(figures) == len(_SYSCTL) and all(each.isdigit() for each in figures):
        size, percent, level = map(int, figures)
        bound = size * percent // 100
        if level in _PRESSURE:
            problem = f"macOS reports memory pressure ({_PRESSURE[level]})"
    notice = None if level == _NORMAL or level in _PRESSURE else _UNREAD
    if page is None or any(name not in found for name in names):
        return Memory(None, problem, notice)
    available = int(page[1]) * sum(int(found[name]) for name in names)
    return Memory(available if bound is None else min(available, bound), problem, notice)


def group_seconds(text: str, group: int) -> float:
    """The processor time of a process group in a list of ``pgid time``."""
    total = 0.0
    for line in text.splitlines():
        cells = line.split()
        if len(cells) != 2 or cells[0] != str(group):
            continue
        with suppress(ValueError):
            seconds = 0.0
            days, _, clock = cells[1].rpartition("-")
            for part in clock.split(":"):
                seconds = seconds * 60 + float(part)
            total += seconds + 86400 * int(days or 0)
    return total


def share(cpus: float, used_s: float, ran_s: float) -> float | None:
    """The part of the time in which the group may run, from what it used while it did run.
    ``None`` if that says nothing, for example because a process ended and took its time along.
    ``ps`` counts in hundredths of a second, so nothing used may be almost one of them."""
    if used_s < 0 or ran_s <= 0:
        return None
    return min(1.0, max(0.02, cpus * ran_s / max(used_s, 0.01)))


class DutyCycle:
    """Lets a process group run and pause several times a second, so that on average it uses no more
    than ``cpus`` processors. Always lets it go on at the end. Looks at a job that it holds back
    while that is paused, so that looking gives it no extra time. A pause follows from how long
    the job really ran: with many processes, a short turn lasts longer than was asked for. Until
    the first look it expects a job that keeps every processor busy."""

    SLICE_S: Final = 0.1
    MEASURE_S: Final = 0.5
    LONGEST_PAUSE_S: Final = 1.0

    def __init__(self, cpus: float, used: Callable[[int], float | None]) -> None:
        self._cpus = cpus
        self._used = used

    def watch(self, process: subprocess.Popen[bytes]) -> int:
        group, paused = process.pid, False
        part = min(1.0, self._cpus / (os.cpu_count() or 1))
        before, ran = self._used(group), 0.0
        next_look = time.monotonic() + self.MEASURE_S
        try:
            while True:
                began = time.monotonic()
                with suppress(subprocess.TimeoutExpired):
                    return process.wait(self.SLICE_S * part)
                if part < 1:
                    paused = True
                    self._send(group, _STOP)
                    turn = time.monotonic() - began
                    ran += turn
                    pause = min(self.LONGEST_PAUSE_S, turn * (1 - part) / part)
                    goes_on = time.monotonic() + pause
                looks = time.monotonic() >= next_look
                now = self._used(group) if looks else None
                if paused:
                    time.sleep(max(0.0, goes_on - time.monotonic()))
                    self._send(group, _CONTINUE)
                    paused = False
                else:
                    ran += time.monotonic() - began
                if looks:
                    if now is not None and before is not None:
                        part = share(self._cpus, now - before, ran) or part
                    before, ran = now, 0.0
                    next_look = time.monotonic() + self.MEASURE_S
        finally:
            if paused:
                self._send(group, _CONTINUE)

    @staticmethod
    def _send(group: int, number: int) -> None:
        if sys.platform != "win32":
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(group, number)


def _used(group: int) -> float | None:
    text = output(["/bin/ps", "-A", "-o", "pgid=", "-o", "time="])
    return None if text is None else group_seconds(text, group)


class MacosQos:
    name = "macos-qos"
    limits = "pausing the job for part of the time"

    def gives(self, kind: str, config: Config) -> str:
        return _GIVES[config.macos_batch] if kind == "batch" else "default QoS"

    def prefix(self, weight: int, cpus: float | None) -> list[str]:
        del weight, cpus
        return []

    def adopt(self, weight: int, cpus: float | None) -> bool:
        del weight, cpus
        return True

    def treatment(self, kind: str, config: Config) -> str:
        return config.macos_batch if kind == "batch" else "default"

    def become(self, treatment: str, command: Sequence[str]) -> list[str]:
        if treatment == AS_IT_IS:
            return list(command)
        background = treatment == "background"
        if sys.platform != "win32":
            with suppress(OSError):
                os.setpriority(_PRIO_DARWIN_PROCESS, 0, _PRIO_DARWIN_BG if background else 0)
        if treatment != "default":
            very_nice()
        clamp = ["/usr/sbin/taskpolicy", "-c", "utility"] if treatment == "utility" else []
        return [*clamp, *command]

    def limiter(self, cpus: float) -> Limiter | None:
        return DutyCycle(cpus, _used)

    def memory(self) -> Memory:
        pages = output(["/usr/bin/vm_stat"])
        kernel = output(["/usr/sbin/sysctl", "-n", *_SYSCTL])
        return parse_memory(pages or "", kernel or "")
