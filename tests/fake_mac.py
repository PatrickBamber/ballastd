"""A macOS host for tests: canned ``sysctl``/``vm_stat`` output and the real ``/bin/ps``."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ballastd.probes import MacosUnifiedMemoryProbe, ProcessGroupProbe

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
"Translation faults":                 987654321.
Pages copy-on-write:                   12345678.
Pages occupied by compressor:             90000.
Swapins:                                      0.
"""
AVAILABLE_PAGES = 520000
"""Free + speculative + inactive; the purgeable pages may be on the inactive list."""


def done(stdout: str = "", rc: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout, stderr)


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
        }
    )
    ps: subprocess.CompletedProcess[str] | None = None
    """Canned ``ps`` result; ``None`` runs the real ``ps``."""
    calls: list[list[str]] = field(default_factory=list)
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert isinstance(argv, list)
        assert not kwargs.get("shell")
        self.calls.append(argv)
        if argv[0] == "/usr/bin/vm_stat":
            return done(self.vm_stat)
        if argv[:2] == ["/usr/sbin/sysctl", "-n"]:
            known = "".join(f"{self.sysctl[name]}\n" for name in argv[2:] if name in self.sysctl)
            unknown = [name for name in argv[2:] if name not in self.sysctl]
            if unknown:
                return done(known, rc=1, stderr=f"sysctl: unknown oid '{unknown[0]}'")
            return done(known)
        assert argv[0] == "/bin/ps"
        if self.ps is not None:
            return self.ps
        return self.run(argv, **kwargs)

    def memory(self) -> MacosUnifiedMemoryProbe:
        return MacosUnifiedMemoryProbe(self)

    def groups(self) -> ProcessGroupProbe:
        return ProcessGroupProbe(self.memory(), runner=self)
