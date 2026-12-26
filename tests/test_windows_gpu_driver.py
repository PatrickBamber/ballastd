"""Windows: NVIDIA's own figures for free memory, and which cards make a pool."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from click.testing import CliRunner

from ballastd import cli
from ballastd.doctor import describe_gpu, hardware_summary
from ballastd.errors import ProbeError
from ballastd.hostsetup import detected_config
from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import WorkloadState
from ballastd.probes import GpuMemory, GpuVendor, HardwareDetector, WindowsGpuProbe
from ballastd.probes.windows_gpu import (
    ADAPTER_DEDICATED,
    DIRECTX_KEY,
    DISPLAY_CLASS_KEY,
    PdhCounters,
)
from ballastd.topology import PoolKind
from tests.windows_fakes import GIB, FakePdh, FakeRegistry, driver_entry

MIB = 1024**2
RTX = "NVIDIA GeForce RTX 3080 Laptop GPU"
UHD = "Intel(R) UHD Graphics"
ARC = "Intel(R) Arc(TM) B580 Graphics"
RADEON = "AMD Radeon(TM) Graphics"

Driver = Callable[[], tuple[GpuMemory, ...] | None]
_DEVICES = {"NVIDIA": "VEN_10DE&DEV_249C", "AMD": "VEN_1002&DEV_13C0"}


class Empty:
    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        return ()


def nvml(name: str, free_mib: int, reserved_mib: int = 209, index: int = 0) -> GpuMemory:
    return GpuMemory(
        vendor=GpuVendor.NVIDIA,
        index=index,
        name=name,
        vram_total=16384 * MIB,
        vram_reserved=reserved_mib * MIB,
        vram_used=(16384 - reserved_mib - free_mib) * MIB,
    )


class Host:
    """Windows with these cards as ``(name, size)`` and the PDH bytes of each."""

    def __init__(
        self, *cards: tuple[str, int], used: tuple[int, ...] = (), driver: Driver | None = None
    ) -> None:
        classes = {
            f"{n:04}": driver_entry(name, _device(name), size)
            for n, (name, size) in enumerate(cards)
        }
        luids = [0x100 + n for n in range(len(cards))]
        self.registry = _registry(classes, cards, luids)
        self.used = list(used or (0,) * len(cards))
        self.luids = luids
        self.driver = driver
        self.asked = 0

    def _ask(self) -> tuple[GpuMemory, ...] | None:
        self.asked += 1
        return None if self.driver is None else self.driver()

    def probe(self) -> WindowsGpuProbe:
        def library(_: str) -> object:
            rows = [
                (f"luid_0x00000000_0x{luid:08X}_phys_0", 0, value)
                for luid, value in zip(self.luids, self.used, strict=True)
            ]
            return FakePdh({ADAPTER_DEDICATED: rows}).library()

        return WindowsGpuProbe(
            registry=lambda: self.registry,
            counters=PdhCounters(library),
            nvidia=Empty(),
            nvidia_driver=self._ask,
        )


def _device(name: str) -> str:
    return _DEVICES.get(name.split(" ", maxsplit=1)[0], "VEN_8086&DEV_9A60")


def _registry(
    classes: Mapping[str, Mapping[str, object]],
    cards: tuple[tuple[str, int], ...],
    luids: list[int],
) -> FakeRegistry:
    """Like :func:`tests.windows_fakes.registry`, but two cards may share a name."""
    directx = {
        f"{{{n}}}": {"Description": name, "AdapterLuid": luids[n]}
        for n, (name, _) in enumerate(cards)
    }
    return FakeRegistry({DISPLAY_CLASS_KEY: classes, DIRECTX_KEY: directx})


def laptop(driver: Driver | None, used_mib: float = 0) -> Host:
    return Host(
        (UHD, 2 * GIB),
        (RTX, 16 * GIB),
        used=(0, int(used_mib * MIB)),
        driver=driver,
    )


def rtx(cards: tuple[GpuMemory, ...]) -> GpuMemory:
    (card,) = [c for c in cards if c.vendor is GpuVendor.NVIDIA]
    return card


@pytest.mark.parametrize(
    ("free", "counted_free"), [(16175, 16384), (13987, 14190.8), (9891, 10094.7)]
)
def test_free_memory_is_never_above_what_the_driver_says(free: int, counted_free: float) -> None:
    host = laptop(lambda: (nvml(RTX, free),), 16384 - counted_free)
    card = rtx(host.probe().read_gpu_memory())
    assert card.vram_reserved == 209 * MIB
    assert (free - 6) * MIB < card.vram_available <= free * MIB
    assert host.asked == 1


def test_the_drivers_figure_counts_where_the_counters_say_less() -> None:
    card = rtx(laptop(lambda: (nvml(RTX, 9891),)).probe().read_gpu_memory())
    assert card.vram_available == 9891 * MIB


def test_a_higher_pdh_figure_wins() -> None:
    card = rtx(laptop(lambda: (nvml(RTX, 16000),), 4096).probe().read_gpu_memory())
    assert card.vram_used == 4096 * MIB


def test_without_the_driver_only_pdh_counts() -> None:
    def broken() -> None:
        raise ProbeError("gone")

    for driver in (None, broken):
        card = rtx(laptop(driver, 2048).probe().read_gpu_memory())
        assert (card.vram_reserved, card.vram_used) == (0, 2048 * MIB)


def test_the_reserved_memory_is_kept_when_the_driver_stops_answering() -> None:
    answers: list[tuple[GpuMemory, ...] | None] = [(nvml(RTX, 16175),), None, ()]
    probe = laptop(lambda: answers.pop(0)).probe()
    assert [rtx(probe.read_gpu_memory()).vram_reserved for _ in range(3)] == [209 * MIB] * 3


def twins(*rows: GpuMemory) -> list[tuple[int, int]]:
    host = Host((RTX, 16 * GIB), (RTX, 16 * GIB), used=(GIB, 2 * GIB), driver=lambda: rows)
    cards = host.probe().read_gpu_memory()
    return [(c.vram_reserved // MIB, c.vram_available // MIB) for c in cards]


def test_of_cards_of_one_name_the_busier_gets_the_least_free_memory() -> None:
    assert twins(nvml(RTX, 100, 209), nvml(RTX, 200, 300, 1)) == [(300, 200), (300, 100)]
    assert twins(nvml(RTX, 200, 300), nvml(RTX, 100, 209, 1)) == [(300, 200), (300, 100)]


def test_if_the_driver_lists_another_number_of_them_all_get_the_least() -> None:
    assert twins(nvml(RTX, 100)) == [(209, 100), (209, 100)]


def detect(host: Host, *, include_integrated: bool = False) -> tuple[list[tuple[str, str]], str]:
    report = HardwareDetector(
        windows=host.probe(),
        system="win32",
        total_memory=lambda: 64 * GIB,
        include_integrated=include_integrated,
    ).detect()
    pools = [(p.id, str(p.device)) for p in report.topology.pools if p.kind is PoolKind.VRAM]
    return pools, detected_config(report)


def test_the_integrated_card_of_a_laptop_makes_no_pool() -> None:
    host = laptop(lambda: (nvml(RTX, 16175),))
    pools, text = detect(host)
    assert pools == [("gpu0-vram", "nvidia:0")]
    assert f"capacity_bytes = {16384 * MIB}" in text
    assert f"intel:0 {UHD} (integrated, uses system RAM, no pool)" in text
    assert text.index("GPU: nvidia:0") < text.index("GPU: intel:0")


def test_the_override_puts_the_integrated_card_last() -> None:
    pools, text = detect(laptop(None), include_integrated=True)
    assert pools == [("gpu0-vram", "nvidia:0"), ("gpu1-vram", "intel:0")]
    assert "no pool" not in text


def test_a_running_daemon_still_reads_the_integrated_card() -> None:
    cards = laptop(None).probe().read_gpu_memory()
    assert [(c.selector, c.integrated) for c in cards] == [("nvidia:0", False), ("intel:0", True)]
    assert any(c.matches("intel:0") for c in cards)


A, B = "NVIDIA A", "NVIDIA B"


@pytest.mark.parametrize(
    ("cards", "driver", "expected"),
    [
        (((UHD, 2), (RTX, 16)), (nvml(RTX, 16000),), ["nvidia:0", "intel:0"]),
        (((UHD, 2), (RTX, 16)), None, ["nvidia:0", "intel:0"]),
        (
            ((UHD, 2), (ARC, 8), (A, 16), (B, 16)),
            (nvml(B, 16000), nvml(A, 16000, index=1)),
            ["nvidia:1", "nvidia:0", "intel:1", "intel:0"],
        ),
    ],
)
def test_live_readings_list_the_cards_in_the_order_of_the_inventory(
    cards: tuple[tuple[str, int], ...],
    driver: tuple[GpuMemory, ...] | None,
    expected: list[str],
) -> None:
    """The registry lists the integrated card first; each card keeps its own usage."""
    used = tuple((n + 1) * GIB for n in range(len(cards)))
    sized = tuple((name, size * GIB) for name, size in cards)
    probe = Host(*sized, used=used, driver=lambda: driver).probe()
    inventory, warnings = probe.inventory()
    live = probe.read_gpu_memory()
    assert warnings == ()
    assert [c.selector for c in inventory] == expected
    assert [c.selector for c in live] == expected
    assert live == inventory
    assert {c.name: c.vram_used for c in live} == dict(
        zip((name for name, _ in cards), used, strict=True)
    )


def test_only_an_integrated_card() -> None:
    report = HardwareDetector(
        windows=Host((UHD, 2 * GIB)).probe(), system="win32", total_memory=lambda: 64 * GIB
    ).detect()
    assert report.topology.is_unified
    assert [p.kind for p in report.topology.pools] == [PoolKind.UNIFIED]
    assert [c.integrated for c in report.gpus] == [True]
    assert "no pool" in describe_gpu(report.gpus[0])
    assert hardware_summary(report)["gpus"][0]["integrated"] is True


@pytest.mark.parametrize(
    ("name", "integrated"),
    [
        ("Intel(R) UHD Graphics 770", True),
        ("Intel(R) HD Graphics 630", True),
        ("Intel(R) Iris(R) Xe Graphics", True),
        ("Intel(R) Arc(TM) Graphics", True),
        ("Intel(R) Arc(TM) 140V GPU", True),
        ("Intel(R) Arc(TM) A770 Graphics", False),
        ("Intel(R) Arc(TM) A370M Graphics", False),
        ("Intel(R) Arc(TM) Pro A40 Graphics", False),
        ("Intel(R) Arc(TM) B580 Graphics", False),
        ("Intel(R) Iris(R) Xe MAX Graphics", False),
        ("Intel(R) Data Center GPU Flex 170", False),
        ("Intel(R) Server GPU", False),
        ("Intel(R) DG1", False),
    ],
)
def test_which_intel_cards_are_integrated(name: str, integrated: bool) -> None:
    (card,) = Host((name, 8 * GIB)).probe().read_gpu_memory()
    assert card.integrated is integrated


def test_an_amd_carve_out_is_a_pool() -> None:
    (card,) = Host((RADEON, 2 * GIB)).probe().read_gpu_memory()
    assert not card.integrated


def test_nvidia_comes_first_in_the_order_of_the_driver() -> None:
    a, b = "NVIDIA A", "NVIDIA B"
    rows = (nvml(b, 100), nvml(a, 100, index=1))
    host = Host((ARC, 8 * GIB), (a, 16 * GIB), (b, 16 * GIB), driver=lambda: rows)
    pools, _ = detect(host)
    assert pools == [
        ("gpu0-vram", "nvidia:1"),
        ("gpu1-vram", "nvidia:0"),
        ("gpu2-vram", "intel:0"),
    ]


@pytest.mark.parametrize(
    ("flags", "expected"), [([], False), (["--include-integrated-gpus"], True)]
)
def test_init_has_the_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str], expected: bool
) -> None:
    seen: list[bool] = []
    real = HardwareDetector

    def detector(*_: object, include_integrated: bool = False) -> HardwareDetector:
        seen.append(include_integrated)
        return real(windows=laptop(None).probe(), system="win32", total_memory=lambda: 64 * GIB)

    monkeypatch.setattr("ballastd.probes.HardwareDetector", detector)
    result = CliRunner().invoke(
        cli.main,
        ["init", "--detect", "--sys-root", str(tmp_path), *flags],
    )
    assert result.exit_code == 0, result.output
    assert seen == [expected]


def test_a_detected_pool_takes_every_reading_while_the_reserved_part_changes() -> None:
    """209 MiB were reserved when idle and 204 MiB under load. A pool of the size that was free
    at detection would make the ledger refuse the second reading as impossible."""
    report = HardwareDetector(
        windows=laptop(lambda: (nvml(RTX, 16175, 209),)).probe(),
        system="win32",
        total_memory=lambda: 64 * GIB,
    ).detect()
    used = 6289 * MIB
    loaded = laptop(lambda: (nvml(RTX, 16384 - 204 - 6289, 204),), 6289).probe()
    ledger = ChargeLedger(report.topology)
    ledger.restore("job", WorkloadState.RUNNING, {"gpu0": 8 * GIB})
    available = {"ram": 32 * GIB, "gpu0-vram": rtx(loaded.read_gpu_memory()).vram_available}
    ledger.apply_sweep(ProbeSweep(1, 1, available, {"job": {"gpu0": used}}))
    assert ledger.pool_headroom("gpu0-vram").observed_available == (16384 - 204) * MIB - used
