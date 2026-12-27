"""macOS unified memory: ``vm_stat``/``sysctl`` parsing, detection and ``init``."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.config import load_config
from ballastd.errors import ProbeError
from ballastd.hostsetup import detected_config
from ballastd.probes import AppleGpuProbe, HardwareDetector, MacosUnifiedMemoryProbe, MemInfoProbe
from ballastd.probes.macos_uma import (
    TOOL_ENV,
    VmStat,
    available_bytes,
    parse_vm_stat,
)
from ballastd.probes.protocol import GpuVendor
from tests.fake_mac import AVAILABLE_PAGES, GIB, MAC_BOOT, PAGE, VM_STAT, FakeMac


def test_parse_vm_stat_counts_only_obtainable_pages() -> None:
    assert parse_vm_stat(VM_STAT) == VmStat(PAGE, AVAILABLE_PAGES, 90000)


def vm_stat(
    *, free: int, inactive: int, speculative: int, purgeable: int, file_backed: int = 10**9
) -> str:
    return (
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        f"Pages free: {free}.\nPages inactive: {inactive}.\n"
        f"Pages speculative: {speculative}.\nPages purgeable: {purgeable}.\n"
        f"File-backed pages: {file_backed}.\nPages occupied by compressor: 0.\n"
    )


def test_purgeable_pages_on_the_inactive_list_are_counted_once() -> None:
    """2 GiB free, 6 GiB inactive of which 4 GiB are purgeable: 8 GiB, not 12."""
    gib = GIB // PAGE
    text = vm_stat(free=2 * gib, inactive=6 * gib, speculative=0, purgeable=4 * gib)
    got = available_bytes(parse_vm_stat(text), page_size=PAGE, total=32 * GIB, percent=100)
    assert got == 8 * GIB


def test_anonymous_inactive_pages_are_not_counted_as_obtainable() -> None:
    text = vm_stat(free=100, inactive=1000, speculative=10, purgeable=20, file_backed=200)
    assert parse_vm_stat(text).available_pages == 320


@pytest.mark.parametrize("percent", [100, 10, 0])
def test_the_lowest_of_the_three_estimates_wins(percent: int) -> None:
    """Figures of a 16 GiB Mac; the percentage of the kernel is only a bound."""
    text = vm_stat(free=5385, inactive=364870, speculative=3911, purgeable=5319, file_backed=372031)
    got = available_bytes(parse_vm_stat(text), page_size=PAGE, total=16 * GIB, percent=percent)
    assert got == min(374166 * PAGE, 16 * GIB * percent // 100)


@pytest.mark.parametrize("percent", [-1, 101])
def test_available_refuses_an_impossible_percentage(percent: int) -> None:
    with pytest.raises(ProbeError):
        available_bytes(VmStat(PAGE, 1), page_size=PAGE, total=GIB, percent=percent)


@given(
    free=st.integers(0, 10**7),
    speculative=st.integers(0, 10**7),
    inactive=st.integers(0, 10**7),
    purgeable_inactive=st.integers(0, 10**7),
    purgeable_active=st.integers(0, 10**7),
)
def test_available_never_exceeds_the_distinct_pages(
    free: int, speculative: int, inactive: int, purgeable_inactive: int, purgeable_active: int
) -> None:
    overlap = min(inactive, purgeable_inactive)
    text = vm_stat(
        free=free,
        inactive=inactive,
        speculative=speculative,
        purgeable=overlap + purgeable_active,
    )
    distinct = free + speculative + inactive + purgeable_active
    found = parse_vm_stat(text).available_pages
    assert free + speculative + inactive <= found <= distinct


def test_parse_vm_stat_without_page_size_in_header() -> None:
    text = VM_STAT.replace("(page size of 16384 bytes)", "")
    assert parse_vm_stat(text) == VmStat(None, AVAILABLE_PAGES, 90000)


@pytest.mark.parametrize(
    "row",
    [
        "Pages free:",
        "Pages inactive:",
        "Pages speculative:",
        "Pages purgeable:",
        "File-backed pages:",
        "Pages occupied by compressor:",
    ],
)
def test_parse_vm_stat_requires_every_counter_exactly_once(row: str) -> None:
    kept = [line for line in VM_STAT.splitlines() if not line.startswith(row)]
    with pytest.raises(ProbeError):
        parse_vm_stat("\n".join(kept))
    with pytest.raises(ProbeError):
        parse_vm_stat(VM_STAT + f"{row} 1.\n")


@pytest.mark.parametrize("value", ["", ".", "-5.", "1.5.", "12abc.", "0x10.", "1e3."])
def test_parse_vm_stat_rejects_malformed_counters(value: str) -> None:
    with pytest.raises(ProbeError):
        parse_vm_stat(VM_STAT.replace("100000.", value))


def test_parse_vm_stat_rejects_empty_output() -> None:
    with pytest.raises(ProbeError):
        parse_vm_stat("")


@given(pages=st.integers(0, 2**40), total=st.integers(1, 2**45))
def test_available_is_clamped_to_total(pages: int, total: int) -> None:
    got = available_bytes(VmStat(PAGE, pages), page_size=PAGE, total=total, percent=100)
    assert got == min(total, pages * PAGE)
    assert 0 <= got <= total


@pytest.mark.parametrize(("page_size", "total"), [(0, GIB), (-1, GIB), (PAGE, 0), (4096, GIB)])
def test_available_refuses_inconsistent_geometry(page_size: int, total: int) -> None:
    with pytest.raises(ProbeError):
        available_bytes(VmStat(PAGE, 1), page_size=page_size, total=total, percent=100)


def test_probe_reads_total_and_available() -> None:
    mac = FakeMac()
    probe = mac.memory()
    assert isinstance(probe, MemInfoProbe)
    info = probe.read_meminfo()
    assert (info.mem_total, info.mem_available) == (32 * GIB, AVAILABLE_PAGES * PAGE)
    del mac.sysctl["hw.memsize"], mac.sysctl["vm.pagesize"]
    mac.sysctl["kern.memorystatus_level"] = "1"
    mac.sysctl["vm.swapusage"] = "100/40"
    again = probe.read_meminfo()
    assert (again.mem_total, again.mem_available) == (32 * GIB, 32 * GIB // 100)
    assert (again.swap_total, again.swap_free) == (100, 60)
    assert mac.calls == [["/usr/bin/vm_stat"], ["/usr/bin/vm_stat"]]


@pytest.mark.parametrize("value", [None, "", "-1", "101", "much"])
def test_probe_fails_closed_without_the_percentage_of_the_kernel(value: str | None) -> None:
    mac = FakeMac()
    del mac.sysctl["kern.memorystatus_level"]
    if value is not None:
        mac.sysctl["kern.memorystatus_level"] = value
    with pytest.raises(ProbeError):
        mac.memory().read_meminfo()


def test_unreadable_swap_is_absent_and_warned_about_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mac = FakeMac()
    probe = mac.memory()
    assert not probe.read_meminfo().swap_on_demand
    probe.read_meminfo()
    mac.sysctl["vm.swapusage"] = "1048576/0"
    assert probe.read_meminfo().swap_on_demand
    probe.read_meminfo()
    said = [r.message for r in caplog.records if r.name == "ballastd.probes.macos_uma"]
    assert said == [
        "swap cannot be read; it is left out of the memory figures",
        "swap can be read again",
    ]


@pytest.mark.parametrize(
    "key", ["hw.memsize", "vm.pagesize", "kern.memorystatus_level", "kern.bootsessionuuid"]
)
def test_probe_fails_closed_on_an_unreadable_key(key: str) -> None:
    mac = FakeMac()
    mac.unreadable.add(key)
    probe = mac.memory()
    read = probe.read_boot_id if key == "kern.bootsessionuuid" else probe.read_meminfo
    with pytest.raises(ProbeError):
        read()


def test_probe_normalises_the_boot_session_id() -> None:
    assert FakeMac().memory().read_boot_id() == MAC_BOOT.lower()


@pytest.mark.parametrize("name", ["hw.memsize", "vm.pagesize"])
@pytest.mark.parametrize("value", [None, "", "0", "-1", "many"])
def test_probe_fails_closed_on_bad_sysctl(name: str, value: str | None) -> None:
    mac = FakeMac()
    del mac.sysctl[name]
    if value is not None:
        mac.sysctl[name] = value
    with pytest.raises(ProbeError):
        mac.memory().read_meminfo()


@pytest.mark.parametrize("value", [None, "", "not-a-uuid"])
def test_boot_id_fails_closed(value: str | None) -> None:
    mac = FakeMac()
    del mac.sysctl["kern.bootsessionuuid"]
    if value is not None:
        mac.sysctl["kern.bootsessionuuid"] = value
    with pytest.raises(ProbeError):
        mac.memory().read_boot_id()


@pytest.mark.parametrize("fault", [FileNotFoundError(), subprocess.TimeoutExpired("vm_stat", 5)])
def test_probe_reports_a_missing_or_hanging_tool(fault: Exception) -> None:
    seen: list[dict[str, Any]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs)
        raise fault

    with pytest.raises(ProbeError, match="cannot run"):
        MacosUnifiedMemoryProbe(runner, FakeMac()).read_meminfo()
    assert seen[0]["env"] == TOOL_ENV
    assert seen[0]["timeout"] > 0


def detector(mac: FakeMac) -> HardwareDetector:
    return HardwareDetector(
        Path("/nonexistent-proc"),
        Path("/nonexistent-sys"),
        apple=AppleGpuProbe(mac),
        system="darwin",
        total_memory=lambda: 32 * GIB,
    )


def test_apple_silicon_is_one_unified_pool_with_its_gpu(tmp_path: Path) -> None:
    report = detector(FakeMac()).detect()
    (gpu,) = report.gpus
    assert (gpu.vendor, gpu.name, gpu.shared_memory) == (GpuVendor.APPLE, "Apple M2 Max", True)
    assert report.topology.is_unified
    assert report.topology.domain_ids == ("host", "gpu0")
    assert report.topology.pools[0].capacity_bytes == 32 * GIB
    assert report.warnings == ()
    path = tmp_path / "ballastd.toml"
    path.write_text(detected_config(report, driver="process"), encoding="utf-8")
    text = path.read_text(encoding="utf-8")
    assert "Apple M2 Max (shared system memory)" in text
    assert "own process group" in text
    assert "template for a Linux host" not in text
    config = load_config(path)
    assert config.daemon.driver == "process"
    assert config.topology.pools[0].floor_bytes == 2 * GIB
    assert "ballast advanced show" in text


def test_intel_mac_has_no_shared_gpu() -> None:
    mac = FakeMac()
    del mac.sysctl["hw.optional.arm64"]
    report = detector(mac).detect()
    assert report.gpus == ()
    assert report.topology.is_unified


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the real macOS tools")
def test_probe_on_a_real_mac() -> None:
    probe = MacosUnifiedMemoryProbe()
    info = probe.read_meminfo()
    assert 0 < info.mem_available <= info.mem_total
    assert probe.read_boot_id() == MacosUnifiedMemoryProbe().read_boot_id()
