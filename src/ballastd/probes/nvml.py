"""NVIDIA snapshots. Process memory is summed across devices by PID."""

import csv
import importlib
import math
import subprocess
from collections.abc import Callable
from typing import Any

from ballastd.errors import ProbeError
from ballastd.probes.linux_uma import count, reading
from ballastd.probes.protocol import GpuMemory, GpuVendor

_MIB = 1024**2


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
            info = api.nvmlDeviceGetMemoryInfo(handle, version=api.nvmlMemory_v2)
            uuid = api.nvmlDeviceGetUUID(handle)
            cards.append(
                GpuMemory(
                    vendor=GpuVendor.NVIDIA,
                    index=index,
                    uuid=uuid.decode() if isinstance(uuid, bytes) else uuid,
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
                "gpu=index,uuid,memory.total,memory.used,memory.free,memory.reserved"
            ):
                idx, uuid, total, used, free, reserved = row
                if total in ("[N/A]", "N/A"):
                    continue
                size, busy, available, held = map(count, (total, used, free, reserved))
                # Independent MiB rounding must never inflate available bytes.
                cards.append(
                    GpuMemory(
                        vendor=GpuVendor.NVIDIA,
                        index=count(idx),
                        uuid=uuid,
                        vram_total=size * _MIB,
                        vram_used=max(busy, size - held - available) * _MIB,
                        vram_reserved=held * _MIB,
                    )
                )
            return tuple(cards)

    def read_process_memory(self) -> dict[int, int]:
        usage: dict[int, int] = {}

        def collect(api: Any, handle: Any, index: int) -> None:
            for entry in api.nvmlDeviceGetComputeRunningProcesses(handle):
                if entry.usedGpuMemory is None:
                    raise ProbeError("compute memory unavailable")
                usage[entry.pid] = usage.get(entry.pid, 0) + entry.usedGpuMemory

        with reading("NVIDIA processes"):
            if self._native(collect):
                return usage
            usage.clear()
            for row in self._query("compute-apps=pid,used_gpu_memory"):
                pid, mib = map(count, row)
                usage[pid] = usage.get(pid, 0) + mib * _MIB
            return usage
