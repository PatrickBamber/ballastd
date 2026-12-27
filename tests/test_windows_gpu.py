"""Windows GPU probe: registry inventory, PDH counters and how they are joined."""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Mapping
from typing import Any

import pytest

from ballastd.errors import ProbeError
from ballastd.probes import GpuMemory, GpuVendor, HardwareDetector, WindowsGpuProbe
from ballastd.probes.protocol import GpuProcessMemory
from ballastd.probes.windows_gpu import (
    ADAPTER_DEDICATED,
    PROCESS_DEDICATED,
    PROCESS_LOCAL,
    Adapter,
    CounterItem,
    DirectXAdapter,
    PdhCounters,
    match_adapters,
    parse_adapter_instance,
    parse_number,
    parse_process_instance,
    parse_vendor,
    read_class_adapters,
)
from ballastd.topology import PoolKind
from tests.windows_fakes import GIB, FakeKey, FakePdh, FakeRegistry, driver_entry, registry

RADEON = "AMD Radeon RX 9070 XT"
RADEON_VRAM = 17095983104
DGPU, IGPU, SOFTWARE = 0x1_390747F7, 0xC1A2, 0xC0DE
Rows = list[tuple[str, int, int]]


def luid_text(luid: int) -> str:
    return f"luid_0x{luid >> 32:08X}_0x{luid & 0xFFFFFFFF:08X}_phys_0"


def adapter_rows(**used: int) -> Rows:
    luids = {"dgpu": DGPU, "igpu": IGPU, "software": SOFTWARE}
    return [(luid_text(luids[name]), 0, value) for name, value in used.items()]


def process_rows(*rows: tuple[int, int, int]) -> Rows:
    return [(f"pid_{pid}_{luid_text(luid)}", 0, value) for pid, luid, value in rows]


class NoNvidia:
    def __init__(self, *cards: GpuMemory) -> None:
        self.cards = cards
        self.asked = 0

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        self.asked += 1
        return self.cards

    def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
        return tuple(
            GpuProcessMemory(vendor=c.vendor, index=c.index, pid=9, used_bytes=GIB)
            for c in self.cards
        )


def probe(
    reg: FakeRegistry,
    counters: Mapping[str, Rows],
    nvidia: NoNvidia | None = None,
) -> WindowsGpuProbe:
    fallback = nvidia or NoNvidia()
    pdh = FakePdh(counters)
    return WindowsGpuProbe(
        registry=lambda: reg,
        counters=PdhCounters(lambda _: pdh.library()),
        nvidia=fallback,
        nvidia_processes=fallback,
        nvidia_driver=lambda: None,
    )


def one_radeon(directx: Mapping[str, int] | None = None) -> FakeRegistry:
    return registry({"0000": driver_entry(RADEON, "VEN_1002&DEV_7550", RADEON_VRAM)}, directx)


def test_parse_instances() -> None:
    name = "luid_0x00000001_0x390747f7_phys_0"
    assert parse_adapter_instance(name) == DGPU
    assert parse_process_instance(f"pid_27308_{name}") == (27308, DGPU)
    assert parse_process_instance(f"pid_27308_{name}#1") == (27308, DGPU)


@pytest.mark.parametrize(
    "name", ["", "_Total", "pid_x_luid_0x0_0x1_phys_0", "pid_0_luid_0x0_0x1_phys_0", "luid_1_2"]
)
def test_parse_rejects_other_instances(name: str) -> None:
    assert parse_process_instance(name) is None
    assert parse_adapter_instance(name) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (RADEON_VRAM, RADEON_VRAM),
        (RADEON_VRAM.to_bytes(8, "little"), RADEON_VRAM),
        (b"", None),
        (0, None),
        (-1, None),
        (True, None),
        ("16 GB", None),
        (None, None),
    ],
)
def test_parse_number(value: object, expected: int | None) -> None:
    assert parse_number(value) == expected


@pytest.mark.parametrize(
    ("texts", "vendor"),
    [
        ((r"PCI\VEN_1002&DEV_7550",), GpuVendor.AMD),
        ((r"pci\ven_10de&dev_2684",), GpuVendor.NVIDIA),
        ((r"PCI\VEN_8086&DEV_E20B",), GpuVendor.INTEL),
        ((None, "Advanced Micro Devices, Inc."), GpuVendor.AMD),
        ((None, None, "NVIDIA GeForce RTX 4090"), GpuVendor.NVIDIA),
        ((None, "Intel Corporation"), GpuVendor.INTEL),
        ((r"PCI\VEN_1AF4&DEV_1050", "NVIDIA lookalike"), None),
        ((r"ROOT\BasicDisplay", "Microsoft"), None),
        ((), None),
    ],
)
def test_parse_vendor(texts: tuple[object, ...], vendor: GpuVendor | None) -> None:
    assert parse_vendor(*texts) is vendor


def test_class_entries_skip_unreadable_foreign_and_unnamed_keys() -> None:
    reg = registry(
        {
            "Properties": None,
            "Configuration": driver_entry("not an adapter", "VEN_1002"),
            "0001": driver_entry("Microsoft Basic Display Adapter", "none"),
            "0002": driver_entry(RADEON, "VEN_1002&DEV_7550", RADEON_VRAM.to_bytes(8, "little")),
            "0003": {"HardwareInformation.qwMemorySize": GIB},
        }
    )
    assert read_class_adapters(reg) == (Adapter(RADEON, GpuVendor.AMD, RADEON_VRAM),)


def test_missing_64_bit_size_falls_back_to_the_capped_one() -> None:
    entry = driver_entry("NVIDIA Quadro", "VEN_10DE") | {
        "HardwareInformation.MemorySize": (2 * GIB).to_bytes(4, "little")
    }
    (adapter,) = read_class_adapters(registry({"0000": entry}))
    assert adapter.vram_total == 2 * GIB
    (unknown,) = read_class_adapters(registry({"0000": driver_entry("NVIDIA X", "VEN_10DE")}))
    assert not unknown.discrete


def test_a_driver_entry_is_asked_only_for_what_is_used() -> None:
    many = {f"Setting{n}": n for n in range(60)}
    reg = registry({"0000": many | driver_entry(RADEON, "VEN_1002", RADEON_VRAM)}, {RADEON: DGPU})
    asked = []
    query = reg.QueryValueEx

    def note(key: FakeKey, name: str) -> tuple[object, int]:
        asked.append(name)
        return query(key, name)

    reg.QueryValueEx = note  # type: ignore[method-assign]
    (adapter,) = read_class_adapters(reg)
    assert (adapter.name, adapter.vendor, adapter.vram_total) == (
        RADEON,
        GpuVendor.AMD,
        RADEON_VRAM,
    )
    assert len(asked) == len(set(asked)) <= 5


def test_missing_class_key_is_a_probe_error() -> None:
    with pytest.raises(ProbeError, match="display adapters"):
        read_class_adapters(FakeRegistry({}))


def test_total_beyond_4_gib_and_usage_of_a_sole_radeon() -> None:
    gpus = probe(one_radeon(), {ADAPTER_DEDICATED: adapter_rows(dgpu=3 * GIB, software=0)})
    (card,) = gpus.read_gpu_memory()
    assert (card.selector, card.name) == ("amd:0", RADEON)
    assert (card.vram_total, card.vram_used) == (RADEON_VRAM, 3 * GIB)
    assert not card.shared_memory


@pytest.mark.parametrize(
    ("name", "device", "selector"),
    [
        ("NVIDIA GeForce RTX 4090", "VEN_10DE&DEV_2684", "nvidia:0"),
        ("Intel(R) Arc(TM) B580 Graphics", "VEN_8086&DEV_E20B", "intel:0"),
    ],
)
def test_other_vendors(name: str, device: str, selector: str) -> None:
    fallback = NoNvidia()
    reg = registry({"0000": driver_entry(name, device, 24 * GIB)}, {name: DGPU})
    (card,) = probe(reg, {ADAPTER_DEDICATED: adapter_rows(dgpu=GIB)}, fallback).read_gpu_memory()
    assert card.selector == selector
    assert fallback.asked == (selector != "nvidia:0")


def hybrid(directx: Mapping[str, int] | None) -> FakeRegistry:
    return registry(
        {
            "0000": driver_entry("AMD Radeon(TM) Graphics", "VEN_1002&DEV_13C0", GIB // 2),
            "0001": driver_entry(RADEON, "VEN_1002&DEV_7550", RADEON_VRAM),
        },
        directx,
    )


COUNTERS: Mapping[str, Rows] = {
    ADAPTER_DEDICATED: adapter_rows(igpu=GIB // 4, dgpu=5 * GIB, software=0),
    PROCESS_LOCAL: process_rows((100, DGPU, 4 * GIB), (100, IGPU, GIB // 8), (200, DGPU, 0)),
    PROCESS_DEDICATED: process_rows((100, DGPU, 6 * GIB), (300, DGPU, GIB)),
}


def test_directx_luids_tell_a_discrete_card_from_an_integrated_one() -> None:
    gpus = probe(hybrid({"AMD Radeon(TM) Graphics": IGPU, RADEON: DGPU}), COUNTERS)
    (card,) = gpus.read_gpu_memory()
    assert (card.selector, card.vram_used) == ("amd:0", 5 * GIB)


def test_process_usage_prefers_resident_memory_per_process() -> None:
    gpus = probe(hybrid({"AMD Radeon(TM) Graphics": IGPU, RADEON: DGPU}), COUNTERS)
    rows = {(r.vendor, r.index, r.pid): r.used_bytes for r in gpus.read_gpu_process_memory()}
    assert rows == {(GpuVendor.AMD, 0, 100): 4 * GIB, (GpuVendor.AMD, 0, 300): GIB}


def test_process_usage_falls_back_to_dedicated_usage() -> None:
    counters = {k: v for k, v in COUNTERS.items() if k != PROCESS_LOCAL}
    rows = probe(one_radeon({RADEON: DGPU}), counters).read_gpu_process_memory()
    assert {r.pid: r.used_bytes for r in rows} == {100: 6 * GIB, 300: GIB}


def test_unknown_process_usage_is_reported_as_unknown() -> None:
    name = process_rows((100, DGPU, 0))[0][0]
    counters = {
        ADAPTER_DEDICATED: adapter_rows(dgpu=GIB),
        PROCESS_LOCAL: [(name, 0xC0000BBA, 0)],
    }
    (row,) = probe(one_radeon(), counters).read_gpu_process_memory()
    assert (row.pid, row.used_bytes) == (100, None)


def test_missing_process_counters_are_an_error_not_zero() -> None:
    gpus = probe(one_radeon(), {ADAPTER_DEDICATED: adapter_rows(dgpu=GIB)})
    with pytest.raises(ProbeError, match="per-process"):
        gpus.read_gpu_process_memory()


def test_ambiguous_counters_never_make_a_card_look_free() -> None:
    gpus = probe(hybrid(None), COUNTERS)
    with pytest.raises(ProbeError, match="cannot tell which"):
        gpus.read_gpu_memory()
    cards, warnings = gpus.inventory()
    assert [(c.selector, c.vram_total, c.vram_used) for c in cards] == [("amd:0", RADEON_VRAM, 0)]
    assert any("shown as zero" in w for w in warnings)


def test_missing_adapter_counters_fail_the_probe_but_not_the_inventory() -> None:
    gpus = probe(one_radeon(), {})
    with pytest.raises(ProbeError, match="not available"):
        gpus.read_gpu_memory()
    cards, warnings = gpus.inventory()
    assert cards[0].vram_total == RADEON_VRAM
    assert warnings


def test_removed_cards_are_reported_but_not_offered() -> None:
    reg = registry(
        {
            "0000": driver_entry("NVIDIA GeForce GTX 1080", "VEN_10DE", 8 * GIB),
            "0001": driver_entry(RADEON, "VEN_1002&DEV_7550", RADEON_VRAM),
        },
        {"NVIDIA GeForce GTX 1080": 0x77, RADEON: DGPU},
    )
    cards, warnings = probe(reg, {ADAPTER_DEDICATED: adapter_rows(dgpu=GIB)}).inventory()
    assert [c.selector for c in cards] == ["amd:0"]
    assert warnings == ("NVIDIA GeForce GTX 1080 has a driver but is not active",)


def test_identical_cards_get_one_luid_each() -> None:
    twin = Adapter("NVIDIA GeForce RTX 5090", GpuVendor.NVIDIA, 32 * GIB)
    entries = [DirectXAdapter(twin.name, luid) for luid in (8, 7, 7, 6)]
    matched = match_adapters([twin, twin, twin], entries, {7: 0, 8: 1})
    assert [a.luid for a in matched] == [7, 8]


BIG, SMALL = "AMD Radeon A", "AMD Radeon B"


def two_radeons(directx: Mapping[str, int]) -> WindowsGpuProbe:
    reg = registry(
        {
            "0000": driver_entry(BIG, "VEN_1002", 24 * GIB),
            "0001": driver_entry(SMALL, "VEN_1002", 8 * GIB),
        },
        directx,
    )
    counters = {
        ADAPTER_DEDICATED: [(luid_text(1), 0, 2 * GIB), (luid_text(2), 0, 7 * GIB)],
        PROCESS_LOCAL: process_rows((10, 1, GIB), (20, 2, 6 * GIB)),
    }
    return probe(reg, counters)


@pytest.mark.parametrize(
    "directx", [{BIG: 1, SMALL: 1}, {SMALL: 2}, {BIG: 1}, {BIG: 9, SMALL: 2}, {}]
)
def test_a_luid_with_two_claims_or_none_fails_closed(directx: Mapping[str, int]) -> None:
    gpus = two_radeons(directx)
    with pytest.raises(ProbeError, match="cannot tell which"):
        gpus.read_gpu_memory()
    with pytest.raises(ProbeError, match="cannot tell which"):
        gpus.read_gpu_process_memory()


def test_two_cards_keep_their_own_usage_and_processes() -> None:
    gpus = two_radeons({BIG: 1, SMALL: 2})
    assert [(c.selector, c.vram_available) for c in gpus.read_gpu_memory()] == [
        ("amd:0", 22 * GIB),
        ("amd:1", GIB),
    ]
    assert [(r.index, r.pid) for r in gpus.read_gpu_process_memory()] == [(0, 10), (1, 20)]


def test_a_card_keeps_its_number_when_another_one_is_inactive() -> None:
    reg = registry(
        {
            "0000": driver_entry(BIG, "VEN_1002", 24 * GIB),
            "0001": driver_entry("AMD Radeon(TM) Graphics", "VEN_1002", GIB // 2),
            "0002": driver_entry(SMALL, "VEN_1002", 8 * GIB),
        },
        {SMALL: 2},
    )
    gpus = probe(reg, {ADAPTER_DEDICATED: [(luid_text(2), 0, GIB)]})
    assert [c.selector for c in gpus.read_gpu_memory()] == ["amd:1"]
    assert [c.selector for c in gpus.inventory()[0]] == ["amd:1"]


def test_a_leftover_entry_does_not_take_the_luid_of_the_complete_one() -> None:
    reg = registry(
        {
            "0000": driver_entry(RADEON, "VEN_1002"),
            "0001": driver_entry(RADEON, "VEN_1002", RADEON_VRAM),
        },
        {RADEON: DGPU},
    )
    (card,) = probe(reg, {ADAPTER_DEDICATED: adapter_rows(dgpu=GIB)}).read_gpu_memory()
    assert (card.selector, card.vram_total) == ("amd:0", RADEON_VRAM)


def test_cards_of_one_name_but_different_sizes_are_ambiguous() -> None:
    reg = registry(
        {
            "0000": driver_entry(RADEON, "VEN_1002", 8 * GIB),
            "0001": driver_entry(RADEON, "VEN_1002", 16 * GIB),
        },
        {RADEON: DGPU},
    )
    with pytest.raises(ProbeError, match="cannot tell which"):
        probe(reg, {ADAPTER_DEDICATED: adapter_rows(dgpu=GIB)}).read_gpu_memory()


def test_usage_is_capped_at_the_size_of_the_card() -> None:
    gpus = probe(one_radeon(), {ADAPTER_DEDICATED: adapter_rows(dgpu=64 * GIB)})
    assert gpus.read_gpu_memory()[0].vram_available == 0


def test_nvml_serves_nvidia_cards_windows_does_not_list() -> None:
    tcc = GpuMemory(vendor=GpuVendor.NVIDIA, index=0, vram_total=80 * GIB, vram_used=0)
    gpus = probe(registry({}), {}, NoNvidia(tcc))
    assert gpus.read_gpu_memory() == (tcc,)
    assert [r.pid for r in gpus.read_gpu_process_memory()] == [9]
    assert gpus.inventory() == ((tcc,), ())


def test_pdh_statuses() -> None:
    pdh = FakePdh({ADAPTER_DEDICATED: adapter_rows(dgpu=5)})
    counters = PdhCounters(lambda _: pdh.library())
    assert counters.read([ADAPTER_DEDICATED, PROCESS_LOCAL]) == {
        ADAPTER_DEDICATED: ((luid_text(DGPU), 5),),
        PROCESS_LOCAL: None,
    }
    pdh.array_status = 0x800007D1
    assert counters.read([ADAPTER_DEDICATED]) == {ADAPTER_DEDICATED: ()}
    pdh.array_status = 0xC0000BBA
    assert counters.read([ADAPTER_DEDICATED]) == {ADAPTER_DEDICATED: None}
    pdh.collect_status = 0x800007D5
    with pytest.raises(ProbeError, match="0x800007D5"):
        counters.read([ADAPTER_DEDICATED])
    assert pdh.open_queries == 0


def test_pdh_item_layout_matches_the_sdk() -> None:
    assert ctypes.sizeof(CounterItem) == 24
    assert CounterItem.FmtValue.offset == 8


def test_missing_pdh_library_is_a_probe_error() -> None:
    def missing(_: str) -> Any:
        raise OSError("no pdh.dll")

    with pytest.raises(ProbeError, match=r"no pdh\.dll"):
        PdhCounters(missing).read([ADAPTER_DEDICATED])


@pytest.mark.skipif(sys.platform == "win32", reason="winreg exists here")
def test_inventory_off_windows_only_warns() -> None:
    fallback = NoNvidia()
    cards, warnings = WindowsGpuProbe(nvidia=fallback, nvidia_processes=fallback).inventory()
    assert cards == ()
    assert "registry" in warnings[0]


def test_detection_builds_a_vram_pool_for_a_radeon() -> None:
    gpus = probe(one_radeon(), {ADAPTER_DEDICATED: adapter_rows(dgpu=GIB)})
    report = HardwareDetector(windows=gpus, system="win32", total_memory=lambda: 64 * GIB).detect()
    pools = {p.kind: (p.capacity_bytes, p.device) for p in report.topology.pools}
    assert pools == {PoolKind.RAM: (64 * GIB, None), PoolKind.VRAM: (RADEON_VRAM, "amd:0")}
    assert report.warnings == ()


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
def test_real_windows_inventory_and_counters() -> None:
    gpus = WindowsGpuProbe()
    cards, _ = gpus.inventory()
    for card in cards:
        assert card.vram_total >= GIB
    if cards:
        live = gpus.read_gpu_memory()
        assert [c.selector for c in live] == [c.selector for c in cards]
        assert all(0 <= c.vram_used <= c.vram_total for c in live)
        assert all(row.pid > 0 for row in gpus.read_gpu_process_memory())
