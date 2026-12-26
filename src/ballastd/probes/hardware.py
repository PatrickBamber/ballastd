"""Read-only host report for init and doctor."""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ballastd.errors import ProbeError
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.host_memory import native_total_memory
from ballastd.probes.linux_uma import LinuxUMAProbe, reading
from ballastd.probes.macos_uma import AppleGpuProbe
from ballastd.probes.nvml import NvmlProbe
from ballastd.probes.protocol import GpuMemory, GpuMemoryProbe
from ballastd.probes.rocm_sysfs import RocmSysfsProbe
from ballastd.probes.windows_gpu import WindowsGpuProbe
from ballastd.topology import Topology


@dataclass(frozen=True)
class HardwareReport:
    boot_id: str | None  # None off Linux (no /proc boot id)
    cgroup_v2: bool
    dmem: bool
    psi: bool
    gpus: tuple[GpuMemory, ...]
    topology: Topology
    warnings: tuple[str, ...]
    system: str = "linux"  # sys.platform of the inspected host


class AllGpus:
    """NVIDIA + AMD GPU memory in one read; fails only if every source fails."""

    def __init__(self, sources: tuple[GpuMemoryProbe, ...] | None = None) -> None:
        self._sources = sources if sources is not None else (NvmlProbe(), RocmSysfsProbe())

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        cards: list[GpuMemory] = []
        errors: list[str] = []
        for source in self._sources:
            try:
                cards.extend(source.read_gpu_memory())
            except ProbeError as exc:
                errors.append(str(exc))
        if not cards and len(errors) == len(self._sources):
            raise ProbeError("; ".join(errors))
        return tuple(cards)


class HardwareDetector:
    """``include_integrated`` also makes a VRAM pool of an integrated GPU (an override)."""

    def __init__(
        self,
        proc_root: Path = Path("/proc"),
        sys_root: Path = Path("/sys"),
        *,
        nvidia: GpuMemoryProbe | None = None,
        apple: GpuMemoryProbe | None = None,
        windows: WindowsGpuProbe | None = None,
        system: str | None = None,
        total_memory: Callable[[], int] = native_total_memory,
        include_integrated: bool = False,
    ):
        self.proc = LinuxUMAProbe(proc_root)
        self.groups = CgroupV2Probe(Path(sys_root) / "fs/cgroup", proc_root)
        self.sources = (nvidia or NvmlProbe(), RocmSysfsProbe(sys_root))
        self.nvidia = self.sources[0]
        self.apple = apple or AppleGpuProbe()
        self.windows = windows
        self.system = system
        self.total_memory = total_memory
        self.include_integrated = include_integrated

    def detect(self) -> HardwareReport:
        system = sys.platform if self.system is None else self.system
        if not system.startswith("linux"):
            return self._detect_native(system)
        ram = self.proc.read_meminfo().mem_total
        warnings = []
        cards: list[GpuMemory] = []
        for source in self.sources:
            try:
                cards.extend(source.read_gpu_memory())
            except ProbeError as exc:
                warnings.append(str(exc))
        try:
            self.proc.read_memory_pressure()
            psi = True
        except ProbeError as exc:
            psi = False
            warnings.append(str(exc))
        vram = {}
        gtt = {}
        shared = []
        for i, card in enumerate(cards):
            capacity = card.vram_total - card.vram_reserved
            if card.shared_memory:
                shared.append(f"gpu{i}")
            elif capacity:
                vram[f"gpu{i}"] = (card.selector, capacity, 0)
            if card.gtt_total is not None:
                gtt[f"gtt{i}"] = card.selector
        with reading("topology"):
            if vram:
                topology = Topology.split(
                    ram_bytes=ram, ram_floor_bytes=0, vram=vram, gtt_domains=gtt
                )
            elif shared:
                # Unified-memory GPUs allocate from the same physical pool as the host.
                topology = Topology.unified(
                    capacity_bytes=ram, floor_bytes=0, gpu_domains=tuple(shared)
                )
            else:
                topology = Topology.unified(capacity_bytes=ram, floor_bytes=0)
        return HardwareReport(
            self.proc.read_boot_id(),
            self.groups.available,
            self.groups.has_dmem,
            psi,
            tuple(cards),
            topology,
            tuple(warnings),
            system,
        )

    def _native_gpus(self, system: str) -> tuple[tuple[GpuMemory, ...], tuple[str, ...]]:
        if system == "win32":
            return (self.windows or WindowsGpuProbe(nvidia=self.nvidia)).inventory()
        gpus = self.apple if system == "darwin" else self.nvidia
        try:
            return gpus.read_gpu_memory(), ()
        except ProbeError as exc:
            return (), (str(exc),)

    def _detect_native(self, system: str) -> HardwareReport:
        """Inventory without procfs/sysfs: RAM from the OS, GPUs via NVML/nvidia-smi and,
        on Windows, from the registry (any vendor).

        macOS has no NVIDIA driver: there the only GPU is that of Apple Silicon, which
        shares the host's memory.

        PSI, cgroup v2 and dmem are Linux-only and reported as absent.

        On Windows a VRAM pool has the full size of its card. What the driver reserves
        changes with the load, and a pool made smaller by one reading of it could later hold
        less than is available and in use together, which the ledger refuses as impossible.
        The reserved part is missing from what each sweep finds available instead.
        """
        ram = self.total_memory()
        cards, warnings = self._native_gpus(system)
        pooled = [
            card
            for card in cards
            if not card.shared_memory
            and (self.include_integrated or not card.integrated)
            and card.vram_total - card.vram_reserved
        ]
        vram = {
            f"gpu{i}": (
                card.selector,
                card.vram_total - (0 if system == "win32" else card.vram_reserved),
                0,
            )
            for i, card in enumerate(pooled)
        }
        unified = [card for card in cards if card.shared_memory]
        shared = tuple(f"gpu{i}" for i in range(len(unified)))
        with reading("topology"):
            if vram:
                topology = Topology.split(ram_bytes=ram, ram_floor_bytes=0, vram=vram)
            elif shared:
                topology = Topology.unified(capacity_bytes=ram, floor_bytes=0, gpu_domains=shared)
            else:
                topology = Topology.unified(capacity_bytes=ram, floor_bytes=0)
        return HardwareReport(None, False, False, False, cards, topology, warnings, system)
