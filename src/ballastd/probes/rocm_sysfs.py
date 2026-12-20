from pathlib import Path

from ballastd.probes.linux_uma import count, reading
from ballastd.probes.protocol import GpuMemory, GpuVendor


class RocmSysfsProbe:
    def __init__(self, sys_root: Path = Path("/sys")):
        self.root = Path(sys_root)

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        cards = []
        with reading("DRM memory"):
            for card in sorted((self.root / "class/drm").glob("card[0-9]*")):
                dev = card / "device"
                if not card.name[4:].isdigit() or not (dev / "mem_info_vram_total").exists():
                    continue
                if (dev / "vendor").exists() and (dev / "vendor").read_text().strip() != "0x1002":
                    continue
                values = [
                    count((dev / f"mem_info_{key}").read_text().strip())
                    for key in ("vram_total", "vram_used", "gtt_total", "gtt_used")
                ]
                cards.append(
                    GpuMemory(
                        vendor=GpuVendor.AMD,
                        index=int(card.name[4:]),
                        pci_bus_id=dev.resolve().name if dev.is_symlink() else None,
                        vram_total=values[0],
                        vram_used=values[1],
                        gtt_total=values[2],
                        gtt_used=values[3],
                    )
                )
        return tuple(cards)
