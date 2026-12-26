"""NVIDIA snapshots.

Unified-memory GPUs (e.g. the GB10 of DGX Spark) have no dedicated VRAM:
NVML refuses ``nvmlDeviceGetMemoryInfo`` and ``nvidia-smi`` reports every
memory counter as ``[N/A]``. Such a GPU is still reported, flagged
``shared_memory`` with zero VRAM counters, so inventory (``doctor``,
``init --detect``) shows it without inventing a VRAM pool. Per-process figures
*are* reported there: memory a process allocates through the driver, taken from
system RAM but charged to no cgroup (see :mod:`ballastd.probes.usage`).
"""

import csv
import math
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress

from ballastd.errors import ProbeError
from ballastd.probes.libnvml import Card, LibNvml, NvmlUnavailable
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.protocol import GpuMemory, GpuProcessMemory, GpuVendor

_MIB = 1024**2
#: ``nvidia-smi`` spellings of a counter the device does not have.
_UNAVAILABLE = frozenset(
    {
        "[N/A]",
        "N/A",
        "[Not Supported]",
        "Not Supported",
        "[Insufficient Permissions]",
        "Insufficient Permissions",
    }
)


class NvmlProbe:
    """``missing_for_s``: how long ``nvidia-smi`` counts as not installed once it was not found.
    Looking for it goes through all of ``PATH``. A probe that has ever run it looks each time."""

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        timeout: float = 5,
        *,
        use_nvml: bool = True,
        missing_for_s: float = 0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ProbeError("invalid timeout")
        self.runner = runner
        self.timeout = timeout
        self.library = LibNvml() if use_nvml else None
        self._missing_for_s = missing_for_s
        self._clock = clock
        self._ran = False
        self._missing_until = -math.inf

    @property
    def direct(self) -> bool:
        """Readings come from the library itself, so they are cheap."""
        return self.library is not None and self.library.loaded

    def busy(self) -> bool | None:
        """Whether a GPU computed lately. Never asks ``nvidia-smi``; ``None``: not known."""
        if self.library is None:
            return None
        try:
            return self.library.busy()
        except NvmlUnavailable:
            return None

    def read_direct(self) -> tuple[GpuMemory, ...] | None:
        """The cards as the library sees them, in its order. Never asks ``nvidia-smi``;
        ``None``: the library is not there or did not answer."""
        if self.library is None:
            return None
        try:
            return tuple(_card(card) for card in self.library.cards())
        except (NvmlUnavailable, ValueError):
            return None

    def _query(self, query: str) -> list[list[str]]:
        if self._clock() < self._missing_until:
            return []
        try:
            result = self.runner(
                ["nvidia-smi", "--query-" + query, "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError:
            if not self._ran:
                self._missing_until = self._clock() + self._missing_for_s
            return []
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise ProbeError("NVIDIA inspection failed") from exc
        self._ran = True
        if result.returncode:
            if result.returncode in (9, 12) or "No devices were found" in result.stdout:
                return []
            raise ProbeError("nvidia-smi query failed")
        return list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        with reading("NVIDIA memory"):
            if self.library is not None:
                with suppress(NvmlUnavailable):
                    return tuple(_card(card) for card in self.library.cards())
            cards = []
            for row in self._query(
                "gpu=index,uuid,memory.total,memory.used,memory.free,memory.reserved,name"
            ):
                idx, uuid, total, used, free, reserved, *rest = row
                # The name is last so a comma inside it cannot shift the counters.
                name = ",".join(rest).strip() or None
                if total in _UNAVAILABLE:
                    cards.append(_shared(count(idx), uuid, name))
                    continue
                held = 0 if reserved in _UNAVAILABLE else count(reserved)
                size, busy, available = map(count, (total, used, free))
                # Independent MiB rounding must never inflate available bytes.
                cards.append(
                    GpuMemory(
                        vendor=GpuVendor.NVIDIA,
                        index=count(idx),
                        uuid=uuid,
                        name=name,
                        vram_total=size * _MIB,
                        vram_used=max(busy, size - held - available) * _MIB,
                        vram_reserved=held * _MIB,
                    )
                )
            return tuple(cards)

    def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
        """Device memory per process *per GPU* (a process on two GPUs yields two rows).

        An unknown per-process figure (``[N/A]``) is a row with ``used_bytes=None``,
        never zero usage.
        """
        with reading("NVIDIA processes"):
            if self.library is not None:
                with suppress(NvmlUnavailable):
                    return tuple(
                        _process_row(p.index, p.pid, p.used_bytes) for p in self.library.processes()
                    )
            rows: list[GpuProcessMemory] = []
            index_of = {g.uuid: g.index for g in self.read_gpu_memory() if g.uuid is not None}
            for gpu_uuid, pid, mib in self._query("compute-apps=gpu_uuid,pid,used_memory"):
                if gpu_uuid not in index_of:
                    raise ProbeError("compute process on an unknown GPU")
                used = None if mib in _UNAVAILABLE else count(mib) * _MIB
                rows.append(_process_row(index_of[gpu_uuid], count(pid), used))
            return tuple(rows)


def _card(card: Card) -> GpuMemory:
    if card.memory is None:
        return _shared(card.index, card.uuid, card.name)
    total, reserved, free = card.memory
    return GpuMemory(
        vendor=GpuVendor.NVIDIA,
        index=card.index,
        uuid=card.uuid,
        name=card.name,
        vram_total=total,
        vram_reserved=reserved,
        vram_used=total - free - reserved,
    )


def _shared(index: int, uuid: str | None, name: str | None) -> GpuMemory:
    return GpuMemory(
        vendor=GpuVendor.NVIDIA,
        index=index,
        uuid=uuid,
        name=name,
        shared_memory=True,
        vram_total=0,
        vram_used=0,
    )


def _process_row(index: int, pid: int, used: int | None) -> GpuProcessMemory:
    return GpuProcessMemory(vendor=GpuVendor.NVIDIA, index=index, pid=pid, used_bytes=used)
