"""The figures the macOS guard reads: parsing, unsupported against unreadable."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

from ballastd.advancedsettings import AdvancedBook, AdvancedSettings, AdvancedSettingsChange
from ballastd.config import DaemonConfig
from ballastd.doctor import CheckStatus, run_doctor
from ballastd.errors import ProbeError
from ballastd.hostsetup import calibrate, recommend_floor, render_config
from ballastd.probes import (
    AppleGpuProbe,
    HardwareDetector,
    HostPressureProbe,
    MacosPressureProbe,
)
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import HostPressure
from ballastd.topology import Topology
from tests.fake_mac import GIB, PAGE, Disk, FakeMac

VM = "/System/Volumes/VM"
SEGMENTS = "vm.compressor.segment.total"
LIMIT = "vm.compressor.segment.limit"
SWAPFILES = "vm.compressor.swapper.swapfile_cnt"
LEVEL = "kern.memorystatus_vm_pressure_level"
PERCENT = "kern.memorystatus_level"
SWAPOUTS = "vm.compressor.swapper.swapouts_total"
SWAP = "vm.swapusage"
SYSCTL_SIGNALS = ("level", "segments", "swap", "swapfiles", "swapouts")
SIGNALS = ("level", "segments", "swap", "swapfiles", "swapouts", "disk")
on_a_mac = pytest.mark.skipif(sys.platform != "darwin", reason="needs a real Mac")

VM_STAT = """\
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                5385.
Pages active:                            360890.
Pages inactive:                          364870.
Pages speculative:                         3911.
Pages purgeable:                           5319.
File-backed pages:                       372031.
Anonymous pages:                         357640.
Pages stored in compressor:              302005.
Pages occupied by compressor:            143543.
Swapouts:                                     7.
"""


def mac() -> FakeMac:
    found = FakeMac(vm_stat=VM_STAT)
    found.sysctl |= {
        "hw.memsize": str(16 * GIB),
        LEVEL: "1",
        PERCENT: "72",
        SEGMENTS: "101713",
        LIMIT: "838860",
        SWAPFILES: "0",
        SWAP: "0/0",
    }
    return found


def covered(found: HostPressure) -> None:
    """No signal may be silently without a figure: the guard would not refuse for it."""
    figures = {
        "level": found.level,
        "segments": found.segments_limit and found.segments_used,
        "swap": found.swap_used,
        "swapfiles": found.swapfiles,
        "swapouts": found.swapped_out_bytes,
        "disk": found.vm_free,
    }
    for name in SIGNALS:
        assert figures[name] is not None or name in found.errors or name in found.unsupported


def test_real_figures() -> None:
    host = mac()
    probe = host.pressure()
    assert isinstance(probe, HostPressureProbe)
    found = probe.read_host_pressure()
    assert (found.level, found.available_percent) == ("normal", 72)
    assert (found.mem_total, found.mem_available) == (16 * GIB, 374166 * PAGE)
    assert found.compressor_bytes == 143543 * PAGE
    assert (found.segments_used, found.segments_limit) == (101713, 838860)
    assert (found.swap_total, found.swap_used, found.swapfiles) == (0, 0, 0)
    assert found.swapped_out_bytes == 7 * PAGE
    assert (found.vm_total, found.vm_free) == (500 * GIB, 100 * GIB)
    assert (dict(found.errors), found.unsupported) == ({}, ())
    assert host.calls == [["/usr/bin/vm_stat"]]


def test_the_panic_is_readable() -> None:
    host = mac()
    host.sysctl |= {
        LEVEL: "4",
        SEGMENTS: "838861",
        SWAPFILES: "12",
        SWAP: f"{12288 * 2**20}/{1100050 * 2**20 // 100}",
    }
    found = host.pressure().read_host_pressure()
    assert (found.level, found.swapfiles) == ("critical", 12)
    assert (found.segments_used, found.segments_limit) == (838861, 838860)
    assert found.swap_used == 1100050 * 2**20 // 100
    assert not found.errors


@pytest.mark.parametrize("missing", [(SEGMENTS,), (LIMIT,), (SEGMENTS, LIMIT)])
def test_a_missing_compressor_key_is_unsupported(missing: tuple[str, ...]) -> None:
    host = mac()
    for key in missing:
        del host.sysctl[key]
    found = host.pressure().read_host_pressure()
    assert found.unsupported == ("segments",)
    assert (found.segments_used, found.segments_limit) == (None, None)
    assert not found.errors
    covered(found)


def test_swap_files_are_counted_if_the_key_is_missing() -> None:
    host = mac()
    del host.sysctl[SWAPFILES]
    host.directories[VM] = ["swapfile0", "swapfile1", "swapfile12", "kernelcore", "swapfile.tmp"]
    assert host.pressure().read_host_pressure().swapfiles == 3
    del host.directories[VM]
    found = host.pressure().read_host_pressure()
    assert found.swapfiles is None
    assert "swapfiles" in found.errors
    covered(found)


@pytest.mark.parametrize(
    ("key", "value", "signal"),
    [
        (LEVEL, None, "level"),
        (LEVEL, "3", "level"),
        (PERCENT, None, "level"),
        (PERCENT, "101", "level"),
        (SEGMENTS, "many", "segments"),
        (SEGMENTS, "", "segments"),
        (LIMIT, "0", "segments"),
        (LIMIT, "-1", "segments"),
        (SWAPFILES, "x", "swapfiles"),
        (SWAP, None, "swap"),
        (SWAP, "total = ?", "swap"),
        (SWAPOUTS, "many", "swapouts"),
    ],
)
def test_one_bad_row_fails_its_own_signal_only(key: str, value: str | None, signal: str) -> None:
    host = mac()
    host.sysctl.pop(key, None)
    if value is not None:
        host.sysctl[key] = value
    found = host.pressure().read_host_pressure()
    assert set(found.errors) == {signal}
    assert not found.unsupported
    covered(found)


@pytest.mark.parametrize(
    ("key", "signal"),
    [
        (LEVEL, "level"),
        (PERCENT, "level"),
        (SEGMENTS, "segments"),
        (LIMIT, "segments"),
        (SWAP, "swap"),
        (SWAPFILES, "swapfiles"),
        (SWAPOUTS, "swapouts"),
    ],
)
def test_one_unreadable_key_fails_its_own_signal_only(key: str, signal: str) -> None:
    host = mac()
    host.unreadable.add(key)
    found = host.pressure().read_host_pressure()
    assert set(found.errors) == {signal}
    assert not found.unsupported
    covered(found)


def test_no_readable_key_is_an_error_of_every_signal_it_feeds() -> None:
    host = mac()
    probe = host.pressure()
    with_nothing_remembered = host.pressure()
    probe.read_host_pressure()
    host.unreadable |= {*host.sysctl, SWAPOUTS}
    found = probe.read_host_pressure()
    assert set(found.errors) == set(SYSCTL_SIGNALS)
    assert found.mem_total == 16 * GIB
    covered(found)
    with pytest.raises(ProbeError):
        with_nothing_remembered.read_host_pressure()


def test_without_details_no_program_runs_and_every_signal_has_its_figure() -> None:
    host = mac()
    host.sysctl[SWAPOUTS] = "9"
    found = host.pressure().read_host_pressure(details=False)
    assert host.calls == []
    covered(found)
    assert (dict(found.errors), found.unsupported) == ({}, ())
    assert found.swapped_out_bytes == 9 * PAGE
    assert (found.mem_available, found.compressor_bytes) == (None, None)


@pytest.mark.parametrize("details", [True, False])
def test_the_key_of_the_swapouts_goes_before_vm_stat(details: bool) -> None:
    host = mac()
    host.sysctl[SWAPOUTS] = "9"
    found = host.pressure().read_host_pressure(details=details)
    assert found.swapped_out_bytes == 9 * PAGE


@pytest.mark.parametrize("details", [True, False])
def test_swapouts_come_from_vm_stat_if_the_key_is_missing(details: bool) -> None:
    host = mac()
    found = host.pressure().read_host_pressure(details=details)
    assert found.swapped_out_bytes == 7 * PAGE
    assert host.calls == [["/usr/bin/vm_stat"]]
    assert not found.errors


@pytest.mark.parametrize("details", [True, False])
def test_an_unreadable_swapouts_key_is_not_replaced_by_vm_stat(details: bool) -> None:
    host = mac()
    host.unreadable.add(SWAPOUTS)
    found = host.pressure().read_host_pressure(details=details)
    assert set(found.errors) == {"swapouts"}
    assert found.swapped_out_bytes is None
    covered(found)


@pytest.mark.parametrize("vm_stat", ["", VM_STAT.replace("Swapouts:", "Other:")])
def test_swapouts_without_key_or_vm_stat_are_an_error(vm_stat: str) -> None:
    host = mac()
    host.vm_stat = vm_stat
    found = host.pressure().read_host_pressure(details=False)
    assert set(found.errors) == {"swapouts"}
    assert found.swapped_out_bytes is None
    covered(found)


@pytest.mark.parametrize(
    "vm_stat",
    ["", VM_STAT.replace("Swapouts:", "Other:"), VM_STAT + "Swapouts: 1.\n"],
)
def test_swapouts_are_required_exactly_once(vm_stat: str) -> None:
    host = mac()
    host.vm_stat = vm_stat
    found = host.pressure().read_host_pressure()
    assert set(found.errors) == {"swapouts"}
    assert found.swapped_out_bytes is None
    covered(found)


def test_the_root_volume_stands_in_only_if_there_is_no_swap_volume() -> None:
    host = mac()
    host.disks = {"/": Disk(200 * GIB, 3 * GIB)}
    assert host.pressure().read_host_pressure().vm_free == 3 * GIB

    def denied(path: str) -> Disk:
        if path == VM:
            raise PermissionError("/private/secret")
        return Disk(1, 1)

    found = MacosPressureProbe(host, sysctl=host, disk=denied).read_host_pressure()
    assert found.vm_free is None
    assert found.errors["disk"] == "the volume of the swap files cannot be read"
    covered(found)


@on_a_mac
def test_real_host_pressure() -> None:
    found = MacosPressureProbe().read_host_pressure()
    assert not found.errors
    assert found.mem_available is not None
    assert 0 < found.mem_available <= found.mem_total
    assert found.level in ("normal", "warning", "critical")
    covered(found)


@pytest.mark.parametrize(
    ("capacity", "kind", "system", "floor"),
    [
        (16 * GIB, "unified", "darwin", 2 * GIB),
        (16 * GIB, "unified", "linux", 1 * GIB),
        (16 * GIB, "unified", "win32", 1 * GIB),
        (16 * GIB, "ram", "darwin", 1 * GIB),
        (4 * GIB, "unified", "darwin", 1 * GIB),
    ],
)
def test_the_floor_of_a_small_mac_is_higher(
    capacity: int, kind: str, system: str, floor: int
) -> None:
    topology = Topology.model_validate(
        {
            "pools": [{"id": "p", "kind": kind, "capacity_bytes": capacity, "floor_bytes": 0}],
            "domains": [{"id": "host", "kind": "host", "pool": "p"}],
        }
    )
    assert recommend_floor(topology.pools[0], system) == floor
    text = render_config(topology, system=system)
    assert tomllib.loads(text)["topology"]["pools"][0]["floor_bytes"] == floor


@pytest.mark.parametrize(
    ("level", "status", "said"),
    [("1", CheckStatus.OK, "guard is active"), ("9", CheckStatus.WARN, "Cannot be read: level")],
)
def test_doctor_on_macos_names_the_guard(
    tmp_path: Path, level: str, status: CheckStatus, said: str
) -> None:
    host = mac()
    host.sysctl[LEVEL] = level
    del host.sysctl[SEGMENTS]
    detector = HardwareDetector(
        tmp_path / "proc",
        tmp_path / "sys",
        apple=AppleGpuProbe(host),
        system="darwin",
        total_memory=lambda: 16 * GIB,
    )
    report = run_doctor(detector, system="darwin", pressure=host.pressure())
    by_name = {c.name: c for c in report.checks}
    assert "psi" not in by_name
    guard = by_name["pressure_guard"]
    assert guard.status is status
    assert said in guard.detail
    assert "Not offered by this macOS: segments." in guard.detail
    assert by_name["cgroup_v2"].status is CheckStatus.WARN


@pytest.mark.parametrize(("system", "floor"), [("darwin", 2 * GIB), ("linux", 1 * GIB)])
def test_calibrate_uses_the_floor_of_the_system(system: str, floor: int) -> None:
    host = mac()
    host.sysctl[SWAP] = "0/0"
    found = calibrate(
        Topology.unified(capacity_bytes=16 * GIB, floor_bytes=0),
        samples=1,
        meminfo=host.memory(),
        pressure=FakeProbe(),
        system=system,
    )
    assert found.pools[0].recommended_floor_bytes == floor


def test_doctor_on_windows_names_the_commit_limit(tmp_path: Path) -> None:
    detector = HardwareDetector(
        tmp_path / "proc", tmp_path / "sys", system="win32", total_memory=lambda: 16 * GIB
    )
    report = run_doctor(detector, system="win32")
    by_name = {c.name: c for c in report.checks}
    assert "commit limit" in by_name["psi"].detail
    assert "pressure_guard" not in by_name


def test_a_macos_without_any_segment_key_only_loses_that_signal() -> None:
    host = mac()
    del host.sysctl[SEGMENTS], host.sysctl[LIMIT]
    found = host.pressure().read_host_pressure()
    assert found.unsupported == ("segments",)
    assert found.errors == {}
    assert found.level == "normal"


@pytest.mark.parametrize("saved", [False, True])
def test_doctor_says_that_the_guard_is_off(tmp_path: Path, saved: bool) -> None:
    host = mac()
    detector = HardwareDetector(
        tmp_path / "proc",
        tmp_path / "sys",
        apple=AppleGpuProbe(host),
        system="darwin",
        total_memory=lambda: 16 * GIB,
    )
    config = DaemonConfig(
        state_dir=str(tmp_path / "state"),
        topology=Topology.unified(capacity_bytes=16 * GIB, floor_bytes=0),
        advanced=AdvancedSettings(macos_guard=saved),
    )
    if saved:
        (tmp_path / "state").mkdir()
        book = AdvancedBook(config.advanced, tmp_path / "state")
        book.change(AdvancedSettingsChange(macos_guard=False))
    report = run_doctor(detector, system="darwin", config=config, pressure=host.pressure())
    guard = next(c for c in report.checks if c.name == "pressure_guard")
    assert guard.status is CheckStatus.WARN
    assert "guard is off" in guard.detail
