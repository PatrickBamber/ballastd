"""A macOS host for tests: made-up ``sysctl`` figures, canned ``vm_stat`` output, a made-up
swap volume and the real ``/bin/ps``."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ballastd.errors import ProbeError
from ballastd.probes import MacosPressureProbe, MacosUnifiedMemoryProbe, ProcessGroupProbe

GIB = 2**30
PAGE = 16384
MAC_BOOT = "6F1C2C1E-0000-4000-8000-0000000000AB"

VM_STAT = """\
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                              100000.
Pages active:                            700000.
Pages inactive:                          400000.
Pages speculative:                        20000.
Pages throttled:                              0.
Pages wired down:                        200000.
Pages purgeable:                           5000.
File-backed pages:                       500000.
"Translation faults":                 987654321.
Pages copy-on-write:                   12345678.
Pages occupied by compressor:             90000.
Swapins:                                      0.
Swapouts:                                     0.
"""
AVAILABLE_PAGES = 520000
"""Free + speculative + inactive; the purgeable pages may be on the inactive list. The other
two estimates of the probe (file-backed pages, the kernel's percentage) are higher."""


def done(stdout: str = "", rc: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout, stderr)


class Disk(NamedTuple):
    total: int
    free: int


@dataclass
class FakeMac:
    vm_stat: str = VM_STAT
    sysctl: dict[str, str] = field(
        default_factory=lambda: {
            "hw.memsize": str(32 * GIB),
            "vm.pagesize": str(PAGE),
            "kern.bootsessionuuid": MAC_BOOT,
            "hw.optional.arm64": "1",
            "machdep.cpu.brand_string": "Apple M2 Max",
            "kern.memorystatus_level": "72",
        }
    )
    disks: dict[str, Disk] = field(
        default_factory=lambda: {"/System/Volumes/VM": Disk(500 * GIB, 100 * GIB)}
    )
    """What ``statvfs`` says about each path; another path does not exist."""
    directories: dict[str, list[str]] = field(
        default_factory=lambda: {"/System/Volumes/VM": ["kernelcore"]}
    )
    ps: subprocess.CompletedProcess[str] | None = None
    """Canned ``ps`` result; ``None`` runs the real ``ps``."""
    unreadable: set[str] = field(default_factory=set)
    """Keys that exist and cannot be read."""
    calls: list[list[str]] = field(default_factory=list)
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    clock: Callable[[], float] = time.time

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert isinstance(argv, list)
        assert not kwargs.get("shell")
        self.calls.append(argv)
        if argv[0] == "/usr/bin/vm_stat":
            return done(self.vm_stat)
        assert argv[0] == "/bin/ps"
        if self.ps is not None:
            return self.ps
        return self.run(argv, **kwargs)

    def _value(self, name: str) -> str | None:
        if name in self.unreadable:
            raise ProbeError(f"{name} cannot be read")
        return self.sysctl.get(name)

    def integer(self, name: str) -> int | None:
        value = self._value(name)
        if value is None:
            return None
        if not value.isdecimal():
            raise ProbeError(f"{name} is not a number")
        return int(value)

    def text(self, name: str) -> str | None:
        return self._value(name)

    def swap_usage(self) -> tuple[int, int] | None:
        """``vm.swapusage`` as ``total/used`` in bytes."""
        value = self._value("vm.swapusage")
        if value is None:
            return None
        total, slash, used = value.partition("/")
        if not slash:
            raise ProbeError("vm.swapusage has another layout")
        return int(total), int(used)

    def disk(self, path: str) -> Disk:
        if path not in self.disks:
            raise FileNotFoundError(path)
        return self.disks[path]

    def listdir(self, path: str) -> list[str]:
        if path not in self.directories:
            raise FileNotFoundError(path)
        return self.directories[path]

    def pressure(self) -> MacosPressureProbe:
        return MacosPressureProbe(self, sysctl=self, disk=self.disk, listdir=self.listdir)

    def memory(self) -> MacosUnifiedMemoryProbe:
        return MacosUnifiedMemoryProbe(self, self)

    def groups(self) -> ProcessGroupProbe:
        return ProcessGroupProbe(self.memory(), runner=self, clock=self.clock)


def calm_mac() -> FakeMac:
    """One whose memory guard sees nothing to refuse."""
    found = FakeMac()
    found.sysctl |= {
        "kern.memorystatus_vm_pressure_level": "1",
        "vm.compressor.swapper.swapfile_cnt": "0",
        "vm.swapusage": "0/0",
    }
    return found
