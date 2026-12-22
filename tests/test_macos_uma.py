"""macOS unified memory: ``vm_stat``/``sysctl`` parsing, detection and ``init``."""

from __future__ import annotations

import socket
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
    read_unix_sockets,
)
from ballastd.probes.protocol import GpuVendor
from tests.fake_mac import AVAILABLE_PAGES, GIB, MAC_BOOT, PAGE, VM_STAT, FakeMac


def test_parse_vm_stat_counts_only_obtainable_pages() -> None:
    assert parse_vm_stat(VM_STAT) == VmStat(page_size=PAGE, available_pages=AVAILABLE_PAGES)


def vm_stat(*, free: int, inactive: int, speculative: int, purgeable: int) -> str:
    return (
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
        f"Pages free: {free}.\nPages inactive: {inactive}.\n"
        f"Pages speculative: {speculative}.\nPages purgeable: {purgeable}.\n"
    )


def test_purgeable_pages_on_the_inactive_list_are_counted_once() -> None:
    """2 GiB free, 6 GiB inactive of which 4 GiB are purgeable: 8 GiB, not 12."""
    gib = GIB // PAGE
    text = vm_stat(free=2 * gib, inactive=6 * gib, speculative=0, purgeable=4 * gib)
    got = available_bytes(parse_vm_stat(text), page_size=PAGE, total=32 * GIB)
    assert got == 8 * GIB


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
    assert free + speculative + inactive <= parse_vm_stat(text).available_pages <= distinct


def test_parse_vm_stat_without_page_size_in_header() -> None:
    text = VM_STAT.replace("(page size of 16384 bytes)", "")
    assert parse_vm_stat(text) == VmStat(None, AVAILABLE_PAGES)


@pytest.mark.parametrize(
    "row", ["Pages free:", "Pages inactive:", "Pages speculative:", "Pages purgeable:"]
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
    got = available_bytes(VmStat(PAGE, pages), page_size=PAGE, total=total)
    assert got == min(total, pages * PAGE)
    assert 0 <= got <= total


@pytest.mark.parametrize(("page_size", "total"), [(0, GIB), (-1, GIB), (PAGE, 0), (4096, GIB)])
def test_available_refuses_inconsistent_geometry(page_size: int, total: int) -> None:
    with pytest.raises(ProbeError):
        available_bytes(VmStat(PAGE, 1), page_size=page_size, total=total)


def test_probe_reads_total_and_available() -> None:
    mac = FakeMac()
    probe = mac.memory()
    assert isinstance(probe, MemInfoProbe)
    info = probe.read_meminfo()
    assert (info.mem_total, info.mem_available) == (32 * GIB, AVAILABLE_PAGES * PAGE)
    probe.read_meminfo()
    assert mac.calls == [
        ["/usr/sbin/sysctl", "-n", "hw.memsize"],
        ["/usr/sbin/sysctl", "-n", "vm.pagesize"],
        ["/usr/bin/vm_stat"],
        ["/usr/bin/vm_stat"],
    ]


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
        MacosUnifiedMemoryProbe(runner).read_meminfo()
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
    assert config.topology.pools[0].floor_bytes > 0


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


NETSTAT = """Active LOCAL (UNIX) domain sockets
Address          Type   Recv-Q Send-Q            Inode             Conn             Refs \
         Nextref Addr
2bc014bb142772f3 stream      0      0                0 7c353e01dfeecc9c                0 \
               0
de224f4710385800 stream      0      0 7641dd857fbb14da                0                0 \
               0 /tmp/a b.sock
"""


def test_unix_sockets_are_listed_with_their_whole_path() -> None:
    def run(code: int, text: str) -> frozenset[str]:
        done = subprocess.CompletedProcess([], code, text, "")
        return read_unix_sockets(lambda *_, **__: done)

    assert "/tmp/a b.sock" in run(0, NETSTAT)
    assert not any("7c353e01dfeecc9c" in path for path in run(0, NETSTAT))
    for code, text in ((1, NETSTAT), (0, "")):
        with pytest.raises(ProbeError):
            run(code, text)


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the real macOS tools")
def test_a_bound_unix_socket_is_listed_until_it_is_closed(short_path: Path) -> None:
    path = str(short_path / "a b.sock")
    with socket.socket(socket.AF_UNIX) as bound:
        bound.bind(path)
        assert path in read_unix_sockets()
    assert path not in read_unix_sockets()
