"""Read-only host report for init and doctor."""

from dataclasses import dataclass
from pathlib import Path

from ballastd.errors import ProbeError
from ballastd.probes.cgroup_v2 import CgroupV2Probe
from ballastd.probes.linux_uma import LinuxUMAProbe, reading
from ballastd.probes.nvml import NvmlProbe
from ballastd.probes.protocol import GpuMemory, GpuMemoryProbe
from ballastd.probes.rocm_sysfs import RocmSysfsProbe
from ballastd.topology import Topology


@dataclass(frozen=True)
class HardwareReport:
    boot_id: str
    cgroup_v2: bool
    dmem: bool
    psi: bool
    gpus: tuple[GpuMemory, ...]
    topology: Topology
    warnings: tuple[str, ...]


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
    def __init__(
        self,
        proc_root: Path = Path("/proc"),
        sys_root: Path = Path("/sys"),
        *,
        nvidia: GpuMemoryProbe | None = None,
    ):
        self.proc = LinuxUMAProbe(proc_root)
        self.groups = CgroupV2Probe(Path(sys_root) / "fs/cgroup", proc_root)
        self.sources = (nvidia or NvmlProbe(), RocmSysfsProbe(sys_root))

    def detect(self) -> HardwareReport:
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
        )
