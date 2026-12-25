"""Linux procfs counters."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import TypeAdapter

from ballastd.errors import ProbeError
from ballastd.lease import BootId
from ballastd.probes.protocol import (
    MemInfo,
    MemoryPressure,
    PressureStall,
    RefaultCounters,
    SwapCounters,
)


@contextmanager
def reading(source: object) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError, IndexError, KeyError, OverflowError) as exc:
        raise ProbeError(f"Cannot read valid data from {source}") from exc


def count(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise ValueError("expected unsigned decimal")
    return int(value)


class LinuxUMAProbe:
    def __init__(self, proc_root: Path = Path("/proc")):
        self.root = Path(proc_root)

    def read_boot_id(self) -> str:
        with reading("boot_id"):
            return TypeAdapter(BootId).validate_python(
                (self.root / "sys/kernel/random/boot_id").read_text().strip()
            )

    def read_meminfo(self) -> MemInfo:
        with reading("meminfo"):
            fields = {}
            for line in (self.root / "meminfo").read_text().splitlines():
                key, _, raw = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree", "Inactive(file)"):
                    value, unit = raw.split()
                    if unit != "kB" or key in fields:
                        raise ValueError(key)
                    fields[key] = count(value) * 1024
            if not fields["MemTotal"]:
                raise ValueError("zero RAM")
            return MemInfo(
                mem_total=fields["MemTotal"],
                mem_available=fields["MemAvailable"],
                swap_total=fields["SwapTotal"],
                swap_free=fields["SwapFree"],
                file_cache=fields.get("Inactive(file)"),
            )

    def read_memory_pressure(self) -> MemoryPressure:
        with reading("pressure/memory"):
            stalls = {}
            for line in (self.root / "pressure/memory").read_text().splitlines():
                label, *pairs = line.split()
                values = dict(pair.split("=") for pair in pairs)
                if label in stalls or len(pairs) != 4:
                    raise ValueError(label)
                stalls[label] = PressureStall(
                    avg10=float(values["avg10"]),
                    avg60=float(values["avg60"]),
                    avg300=float(values["avg300"]),
                    total_us=count(values["total"]),
                )
            return MemoryPressure(some=stalls["some"], full=stalls["full"])

    def read_refaults(self) -> RefaultCounters:
        with reading("vmstat"):
            fields = dict(line.split() for line in (self.root / "vmstat").read_text().splitlines())
            return RefaultCounters(
                workingset_refault_file=count(fields["workingset_refault_file"]),
                workingset_refault_anon=count(fields["workingset_refault_anon"]),
                pgmajfault=count(fields["pgmajfault"]),
            )

    def read_swap_counters(self) -> SwapCounters:
        with reading("vmstat"):
            fields = dict(line.split() for line in (self.root / "vmstat").read_text().splitlines())
            page = os.sysconf("SC_PAGE_SIZE")
            return SwapCounters(
                in_bytes=count(fields["pswpin"]) * page, out_bytes=count(fields["pswpout"]) * page
            )
