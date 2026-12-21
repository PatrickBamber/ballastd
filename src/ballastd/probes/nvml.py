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
import importlib
import math
import subprocess
from collections.abc import Callable
from typing import Any

from ballastd.errors import ProbeError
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


def _text(value: Any) -> str | None:
    if isinstance(value, bytes):
        value = value.decode()
    return value.strip() or None if isinstance(value, str) else None


class NvmlProbe:
    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        timeout: float = 5,
        *,
        use_nvml: bool = True,
    ):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ProbeError("invalid timeout")
        self.runner = runner
        self.timeout = timeout
        self.use_nvml = use_nvml

    def _native(self, collect: Callable[[Any, Any, int], None]) -> bool:
        if not self.use_nvml:
            return False
        try:
            api = importlib.import_module("pynvml")
            try:
                api.nvmlInit()
                try:
                    for index in range(api.nvmlDeviceGetCount()):
                        collect(api, api.nvmlDeviceGetHandleByIndex(index), index)
                finally:
                    api.nvmlShutdown()
            except api.NVMLError:
                return False
        except (ImportError, OSError, AttributeError, TypeError):
            return False
        return True

    def _query(self, query: str) -> list[list[str]]:
        try:
            result = self.runner(
                ["nvidia-smi", "--query-" + query, "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError:
            return []
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise ProbeError("NVIDIA inspection failed") from exc
        if result.returncode:
            if result.returncode in (9, 12) or "No devices were found" in result.stdout:
                return []
            raise ProbeError("nvidia-smi query failed")
        return list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        cards = []

        def collect(api: Any, handle: Any, index: int) -> None:
            uuid = _text(api.nvmlDeviceGetUUID(handle))
            try:
                name = _text(api.nvmlDeviceGetName(handle))
            except api.NVMLError:
                name = None
            try:
                info = api.nvmlDeviceGetMemoryInfo(handle, version=api.nvmlMemory_v2)
            except api.NVMLError_NotSupported:
                # No dedicated framebuffer: a unified-memory GPU (e.g. GB10).
                cards.append(_shared(index, uuid, name))
                return
            cards.append(
                GpuMemory(
                    vendor=GpuVendor.NVIDIA,
                    index=index,
                    uuid=uuid,
                    name=name,
                    vram_total=info.total,
                    vram_reserved=info.reserved,
                    vram_used=info.total - info.free - info.reserved,
                )
            )

        with reading("NVIDIA memory"):
            if self._native(collect):
                return tuple(cards)
            cards.clear()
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
        rows: list[GpuProcessMemory] = []

        def collect(api: Any, handle: Any, index: int) -> None:
            for entry in api.nvmlDeviceGetComputeRunningProcesses(handle):
                rows.append(_process_row(index, entry.pid, entry.usedGpuMemory))

        with reading("NVIDIA processes"):
            if self._native(collect):
                return tuple(rows)
            rows.clear()
            index_of = {g.uuid: g.index for g in self.read_gpu_memory() if g.uuid is not None}
            for gpu_uuid, pid, mib in self._query("compute-apps=gpu_uuid,pid,used_memory"):
                if gpu_uuid not in index_of:
                    raise ProbeError("compute process on an unknown GPU")
                used = None if mib in _UNAVAILABLE else count(mib) * _MIB
                rows.append(_process_row(index_of[gpu_uuid], count(pid), used))
            return tuple(rows)

    def read_process_memory(self) -> dict[int, int]:
        """Device memory per PID, summed across GPUs; an unknown figure raises."""
        usage: dict[int, int] = {}
        for row in self.read_gpu_process_memory():
            if row.used_bytes is None:
                raise ProbeError("compute memory unavailable")
            usage[row.pid] = usage.get(row.pid, 0) + row.used_bytes
        return usage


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
