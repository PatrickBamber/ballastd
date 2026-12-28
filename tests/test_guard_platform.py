"""Host readings, process lists and process control of the memory guard.

Parsers and fakes run on every OS. The last tests act on a child they start, on the OS
that runs them.
"""

from __future__ import annotations

import calendar
import ctypes
import os
import platform
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from ballastd import hostos
from ballastd.errors import ProbeError
from ballastd.guard import control, holds, host, platforms, processes
from ballastd.guard.ancestry import Ancestry
from ballastd.guard.model import ControlError, ProcessGone, ProcessKey, ProcessRow
from ballastd.guard.windows import (
    BELOW_NORMAL_PRIORITY_CLASS,
    IDLE_PRIORITY_CLASS,
    GuardKernel32,
    GuardMemory,
    ProcessDetail,
    SystemThreadInformation,
    _SystemProcessRecord,
)
from ballastd.win32 import PhysicalMemory
from tests.fake_mac import PAGE, Disk, FakeMac
from tests.windows_fakes import FakeWindows

GIB = 1024**3
MIB = 1024**2
BOOT = "11111111-2222-3333-4444-555555555555"


def done(argv: list[str], stdout: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, code, stdout, "")


def put(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())


def linux_host_files(root: Path, *, psi: bool = True) -> None:
    put(
        root,
        "meminfo",
        "MemTotal: 16000 kB\nMemAvailable: 4000 kB\nSwapTotal: 8000 kB\nSwapFree: 5000 kB\n",
    )
    if psi:
        put(
            root,
            "pressure/memory",
            "some avg10=12.50 avg60=1.00 avg300=0.10 total=5\n"
            "full avg10=2.25 avg60=0.50 avg300=0.00 total=2\n",
        )


def test_linux_host(tmp_path: Path) -> None:
    linux_host_files(tmp_path)
    reading = host.LinuxHost(tmp_path, clock=lambda: 7).read_host()
    assert (reading.at_ns, reading.total, reading.available) == (7, 16000 * 1024, 4000 * 1024)
    assert reading.swap_used == 3000 * 1024
    assert (reading.psi_some, reading.psi_full, reading.problems) == (12.5, 2.25, ())


def test_linux_host_without_psi_says_so_and_without_meminfo_fails(tmp_path: Path) -> None:
    linux_host_files(tmp_path, psi=False)
    reading = host.LinuxHost(tmp_path).read_host()
    assert reading.psi_some is None
    assert reading.psi_full is None
    assert "pressure stall" in reading.problems[0]
    put(tmp_path, "pressure/memory", "nonsense\n")
    broken = host.LinuxHost(tmp_path).read_host()
    assert broken.psi_some is None
    assert "pressure stall" in broken.problems[0]
    (tmp_path / "meminfo").unlink()
    with pytest.raises(ProbeError):
        host.LinuxHost(tmp_path).read_host()


def mac_figures() -> FakeMac:
    mac = FakeMac()
    mac.sysctl |= {
        "hw.memsize": str(16 * GIB),
        "kern.memorystatus_level": "40",
        "kern.memorystatus_vm_pressure_level": "2",
        "vm.compressor.segment.total": "500",
        "vm.compressor.segment.limit": "1000",
        "vm.compressor.swapper.swapfile_cnt": "1",
        "vm.compressor.swapper.swapouts_total": "0",
        "vm.swapusage": f"{4 * GIB}/{GIB}",
    }
    mac.disks = {"/System/Volumes/VM": Disk(500 * GIB, 9 * GIB)}
    return mac


def mac_host(mac: FakeMac) -> host.MacosHost:
    return host.MacosHost(mac, sysctl=mac, disk=mac.disk, listdir=mac.listdir, clock=lambda: 5)


def test_macos_host_reads_the_figures_of_the_kernel() -> None:
    mac = mac_figures()
    reading = mac_host(mac).read_host()
    assert (reading.at_ns, reading.total) == (5, 16 * GIB)
    assert reading.available == 16 * GIB * 40 // 100
    assert (reading.swap_used, reading.kernel_level) == (GIB, "warning")
    assert reading.compressor_percent == 50.0
    assert reading.swap_disk_free == 9 * GIB
    assert reading.problems == ()
    assert [argv[0] for argv in mac.calls] == ["/usr/bin/vm_stat"]


def test_macos_host_falls_back_to_the_share_of_ram() -> None:
    mac = mac_figures()
    del mac.sysctl["vm.compressor.segment.total"]
    del mac.sysctl["vm.compressor.segment.limit"]
    reading = mac_host(mac).read_host()
    assert reading.compressor_percent == 100 * 90000 * PAGE / (16 * GIB)
    assert "share of RAM" in reading.problems[0]


def test_one_failing_macos_figure_keeps_the_others() -> None:
    mac = mac_figures()
    mac.unreadable = {"vm.swapusage", "kern.memorystatus_vm_pressure_level"}
    mac.disks = {}
    reading = mac_host(mac).read_host()
    assert reading.swap_used is None
    assert reading.kernel_level is None
    assert reading.swap_disk_free is None
    assert reading.compressor_percent == 50.0
    assert reading.available > 0
    assert len(reading.problems) == 3


def test_macos_host_without_available_memory_fails() -> None:
    mac = mac_figures()
    mac.unreadable = {"kern.memorystatus_level"}
    with pytest.raises(ProbeError):
        mac_host(mac).read_host()


class MemoryApi(GuardKernel32):
    def __init__(self, memory: GuardMemory | OSError) -> None:
        super().__init__()
        self.memory = memory

    def guard_memory(self) -> GuardMemory:
        if isinstance(self.memory, OSError):
            raise self.memory
        return self.memory


def test_windows_host() -> None:
    physical = PhysicalMemory(32 * GIB, 8 * GIB, 40 * GIB, 10 * GIB)
    reading = host.WindowsHost(MemoryApi(GuardMemory(physical, False)), clock=lambda: 3).read_host()
    assert (reading.commit_limit, reading.commit_available) == (40 * GIB, 10 * GIB)
    assert not reading.commit_of_process
    assert reading.problems == ()
    assert reading.swap_used is None

    reading = host.WindowsHost(MemoryApi(GuardMemory(physical, True))).read_host()
    assert reading.commit_of_process
    assert "job limit" in reading.problems[0]

    with pytest.raises(ProbeError):
        host.WindowsHost(MemoryApi(OSError("no"))).read_host()


@pytest.mark.parametrize("performance", [True, False])
def test_windows_memory_says_whose_commit_figures_it_has(performance: bool) -> None:
    fake = FakeWindows()
    if not performance:
        fake.performance = "missing"
    api = GuardKernel32(lambda _: fake.library(), lambda: fake.error)
    found = api.guard_memory()
    assert found.commit_of_process is not performance
    assert found.physical.total == 64 * GIB


def linux_process(
    root: Path,
    pid: int,
    *,
    comm: str = "python3",
    state: str = "S",
    parent: int = 1,
    started: int = 500,
    uid: int = 1000,
    argv: tuple[str, ...] = ("/srv/venv/bin/python3", "-m", "pytest"),
    threads: tuple[int, ...] = (),
) -> None:
    fields = [state, str(parent), *["0"] * 17, str(started), "0"]
    put(root, f"{pid}/stat", f"{pid} ({comm}) {' '.join(fields)}\n")
    put(root, f"{pid}/status", f"Name:\t{comm}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nRssAnon:\t2 kB\n")
    put(root, f"{pid}/cmdline", "".join(f"{item}\0" for item in argv))
    for tid in (pid, *threads):
        (root / f"{pid}/task/{tid}").mkdir(parents=True, exist_ok=True)


def test_linux_table(tmp_path: Path) -> None:
    linux_process(tmp_path, 10, comm="a) b", state="T")
    linux_process(tmp_path, 11, uid=0, argv=())
    linux_process(tmp_path, 12, state="Z")
    linux_process(tmp_path, 13, comm="very-long-progr", argv=("/srv/bin/very-long-program",))
    (tmp_path / "14").mkdir()
    put(tmp_path, "sys/kernel/random/boot_id", BOOT + "\n")
    table = processes.LinuxProcessTable(tmp_path, euid=1000)
    rows = {row.key.pid: row for row in table.read()}
    assert set(rows) == {10, 11, 13}
    first = rows[10]
    assert (first.name, first.paused, first.mine, first.memory) == ("a) b", True, True, 2048)
    assert first.argv == ("/srv/venv/bin/python3", "-m", "pytest")
    assert first.key == ProcessKey(10, 500)
    assert first.parent == 1
    assert (rows[11].mine, rows[11].argv) == (False, ())
    assert rows[13].name == "very-long-program"
    assert table.started(10) == 500
    assert table.started(12) is None
    assert table.started(99) is None
    assert table.boot_id() == BOOT
    assert table.key_of(10) == ProcessKey(10, 500)
    assert table.key_of(99) is None
    assert table.recorded(10, 400, BOOT) == ProcessKey(10, 400)
    assert table.recorded(10, 500, "another") is None, "ticks count from the boot"


def damage(root: Path, pid: int, name: str, how: str) -> None:
    """Leaves the process there, but what ``name`` says of it cannot be read any more."""
    path = root / str(pid) / name
    path.unlink()
    if how == "refused":
        path.mkdir()
    else:
        path.write_bytes(b"")


@pytest.mark.parametrize("how", ["refused", "garbled"])
def test_linux_a_process_that_cannot_be_read_is_not_taken_for_ended(
    tmp_path: Path, how: str
) -> None:
    linux_process(tmp_path, 10)
    linux_process(tmp_path, 11)
    damage(tmp_path, 10, "stat", how)
    table = processes.LinuxProcessTable(tmp_path, euid=1000)
    with pytest.raises(ProbeError):
        table.started(10)
    assert [row.key.pid for row in table.read()] == [11]
    damage(tmp_path, 11, "status", how)
    assert table.started(11) == 500
    assert table.read() == ()


class FakeLinuxCalls(control.LinuxCalls):
    def __init__(self) -> None:
        super().__init__("x86_64")
        self.sent: list[tuple[int, int]] = []
        self.io: dict[int, int] = {}
        self.sched: dict[int, int] = {}
        self.nice: dict[int, int] = {}
        self.open: list[int] = []

    def getpid(self) -> int:
        return 4000

    def geteuid(self) -> int:
        return 1000

    def can_signal(self) -> bool:
        return True

    def pidfd_open(self, pid: int) -> int:
        self.open.append(pid)
        return pid

    def pidfd_send_signal(self, pidfd: int, number: int) -> None:
        self.sent.append((pidfd, number))

    def close(self, fd: int) -> None:
        self.open.remove(fd)

    def ioprio_get(self, tid: int) -> int:
        return self.io.get(tid, 0)

    def ioprio_set(self, tid: int, value: int) -> None:
        self.io[tid] = value

    def get_scheduler(self, tid: int) -> int:
        return self.sched.get(tid, 0)

    def set_scheduler(self, tid: int, policy: int) -> None:
        self.sched[tid] = policy

    def get_nice(self, tid: int) -> int:
        return self.nice.get(tid, 0)

    def set_nice(self, tid: int, value: int) -> None:
        if value < self.nice.get(tid, 0):
            raise PermissionError("not allowed")
        self.nice[tid] = value


def test_linux_signals_go_through_a_proven_pidfd(tmp_path: Path) -> None:
    linux_process(tmp_path, 10)
    calls = FakeLinuxCalls()
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    guard.pause(key)
    guard.resume(key)
    guard.terminate(key)
    stop, cont = getattr(signal, "SIGSTOP", 19), getattr(signal, "SIGCONT", 18)
    assert calls.sent == [(10, stop), (10, cont), (10, signal.SIGTERM)]
    assert calls.open == []
    assert guard.pause_problem() is None


@pytest.mark.parametrize("call", ["pause", "resume", "terminate", "lower", "restore"])
def test_linux_control_refuses_without_touching(tmp_path: Path, call: str) -> None:
    linux_process(tmp_path, 10)
    linux_process(tmp_path, 11, uid=0)
    linux_process(tmp_path, 4000)
    calls = FakeLinuxCalls()
    guard = control.LinuxControl(tmp_path, calls=calls)

    def run(key: ProcessKey) -> None:
        match call:
            case "lower":
                guard.lower(key, nice=True)
            case "restore":
                guard.restore(key, {"sched": 0})
            case _:
                getattr(guard, call)(key)

    for key in (ProcessKey(10, 501), ProcessKey(99, 1)):
        with pytest.raises(ProcessGone):
            run(key)
    for key in (ProcessKey(11, 500), ProcessKey(1, 500), ProcessKey(4000, 500)):
        with pytest.raises(ControlError) as refused:
            run(key)
        assert not isinstance(refused.value, ProcessGone)
    assert calls.sent == []
    assert calls.open == []
    assert calls.io == {}
    assert calls.sched == {}
    assert calls.nice == {}


@pytest.mark.parametrize("name", ["stat", "status"])
@pytest.mark.parametrize("how", ["refused", "garbled"])
def test_linux_a_record_stays_until_its_process_can_be_read_again(
    tmp_path: Path, name: str, how: str
) -> None:
    linux_process(tmp_path, 10)
    linux_process(tmp_path, 11, started=501)
    linux_process(tmp_path, 12, state="Z")
    calls = FakeLinuxCalls()
    calls.sched = {10: 3}
    guard = control.LinuxControl(tmp_path, calls=calls)
    held = holds.Hold(ProcessKey(10, 500), BOOT, True, True, {"sched": 0})
    ended = [holds.Hold(ProcessKey(pid, 500), BOOT, True) for pid in (11, 12, 99)]
    damage(tmp_path, 10, name, how)
    left, problems = holds.release([held, *ended], guard, BOOT)
    assert left == (held,)
    assert len(problems) == 1
    assert calls.sent == []
    if how == "refused":
        (tmp_path / "10" / name).rmdir()
    linux_process(tmp_path, 10)
    assert holds.release(left, guard, BOOT) == ((), ())
    assert calls.sent == [(10, getattr(signal, "SIGCONT", 18))]
    assert calls.sched == {10: 0}
    assert calls.open == []


class ReusedCalls(FakeLinuxCalls):
    """The PID goes to a later process once the pidfd is open."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root

    def pidfd_open(self, pid: int) -> int:
        handle = super().pidfd_open(pid)
        linux_process(self.root, pid, started=501)
        return handle


def test_linux_pid_reuse_behind_the_pidfd_sends_nothing(tmp_path: Path) -> None:
    linux_process(tmp_path, 10)
    calls = ReusedCalls(tmp_path)
    guard = control.LinuxControl(tmp_path, calls=calls)
    with pytest.raises(ProcessGone):
        guard.terminate(ProcessKey(10, 500))
    assert calls.sent == []
    assert calls.open == []


def test_linux_lower_and_restore_thread_by_thread(tmp_path: Path) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = FakeLinuxCalls()
    calls.sched = {15: 3, 16: 1}
    calls.io = {15: (2 << 13) | 4}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    previous = guard.lower(key, nice=True)
    assert calls.io == {10: 3 << 13, 15: 3 << 13, 16: 3 << 13}
    assert calls.sched == {10: 3, 15: 3, 16: 1}
    assert calls.nice == {10: 10, 15: 10, 16: 10}
    assert previous["sched"] == 0
    assert previous["sched:15"] == 3
    assert guard.lower(key, nice=True) == {}
    guard.restore(key, previous)
    assert calls.io == {10: 0, 15: (2 << 13) | 4, 16: 0}
    assert calls.sched == {10: 0, 15: 3, 16: 1}
    assert calls.nice == {10: 10, 15: 10, 16: 10}


class ReusedThreadCalls(FakeLinuxCalls):
    """During the call ``at`` a thread ends, and its ID goes to a later process."""

    def __init__(self, root: Path, at: tuple[str, int], *, tid: int = 15, late: bool = False):
        super().__init__()
        self.root = root
        self.at: tuple[str, int] | None = at
        self.tid = tid
        self.late = late
        self.own = (0, 0, 0)
        """I/O class, scheduler and niceness of the later process."""

    def _reuse(self, name: str, tid: int, *, late: bool = False) -> None:
        if self.at != (name, tid) or self.late != late:
            return
        self.at = None
        if self.tid != 10:
            (self.root / f"10/task/{self.tid}").rmdir()
        linux_process(self.root, self.tid, started=501)
        self.io[self.tid], self.sched[self.tid], self.nice[self.tid] = self.own

    def ioprio_get(self, tid: int) -> int:
        self._reuse("ioprio_get", tid)
        return super().ioprio_get(tid)

    def ioprio_set(self, tid: int, value: int) -> None:
        self._reuse("ioprio_set", tid)
        super().ioprio_set(tid, value)
        self._reuse("ioprio_set", tid, late=True)

    def get_scheduler(self, tid: int) -> int:
        self._reuse("get_scheduler", tid)
        return super().get_scheduler(tid)

    def set_scheduler(self, tid: int, policy: int) -> None:
        self._reuse("set_scheduler", tid)
        super().set_scheduler(tid, policy)
        self._reuse("set_scheduler", tid, late=True)

    def of(self, tid: int) -> tuple[int, int]:
        return self.io.get(tid, 0), self.sched.get(tid, 0)


@pytest.mark.parametrize("tid", [10, 15])
@pytest.mark.parametrize(
    ("name", "late"),
    [
        ("ioprio_get", False),
        ("ioprio_set", False),
        ("ioprio_set", True),
        ("get_scheduler", False),
        ("set_scheduler", False),
        ("set_scheduler", True),
    ],
)
def test_linux_a_reused_thread_id_is_not_left_lowered(
    tmp_path: Path, name: str, late: bool, tid: int
) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = ReusedThreadCalls(tmp_path, (name, tid), late=late)
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    previous = guard.lower(key, nice=False)
    assert calls.at is None
    assert calls.of(15) == (0, 0)
    assert calls.of(10) == calls.of(16) == (3 << 13, 3)
    guard.restore(key, previous)
    assert calls.of(10) == calls.of(15) == calls.of(16) == (0, 0)


@pytest.mark.parametrize("at", [("ioprio_get", 10), ("ioprio_get", 15), ("ioprio_set", 10)])
def test_linux_restore_leaves_a_reused_thread_id_alone(tmp_path: Path, at: tuple[str, int]) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = ReusedThreadCalls(tmp_path, at)
    calls.own = (3 << 13, 3, 12)
    pending, calls.at = calls.at, None
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    previous = guard.lower(key, nice=False)
    calls.at = pending
    guard.restore(key, previous)
    assert calls.at is None
    assert calls.of(15) == (3 << 13, 3)
    assert calls.of(10) == calls.of(16) == (0, 0)


def test_linux_a_process_replaced_while_it_is_lowered_is_not_left_lowered(tmp_path: Path) -> None:
    linux_process(tmp_path, 10)
    calls = ReusedThreadCalls(tmp_path, ("ioprio_set", 10), tid=10)
    guard = control.LinuxControl(tmp_path, calls=calls)
    assert guard.lower(ProcessKey(10, 500), nice=True) == {}
    assert calls.at is None
    assert calls.of(10) == (0, 0)
    assert calls.nice == {10: 0}


class UnreadableCalls(FakeLinuxCalls):
    """The process cannot be read any more once a thread is lowered."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root

    def ioprio_set(self, tid: int, value: int) -> None:
        super().ioprio_set(tid, value)
        if value:
            damage(self.root, 10, "stat", "garbled")


def test_linux_a_thread_that_cannot_be_proven_after_lowering_gets_its_priority_back(
    tmp_path: Path,
) -> None:
    linux_process(tmp_path, 10, threads=(15,))
    calls = UnreadableCalls(tmp_path)
    guard = control.LinuxControl(tmp_path, calls=calls)
    with pytest.raises(ControlError) as failed:
        guard.lower(ProcessKey(10, 500), nice=False)
    assert not isinstance(failed.value, ProcessGone)
    assert calls.io == {10: 0}
    assert calls.sched == {}


class ForeignCalls(ReusedThreadCalls):
    """The later process belongs to another user."""

    def ioprio_set(self, tid: int, value: int) -> None:
        super().ioprio_set(tid, value)
        if self.at is None and tid == self.tid:
            self.io[tid] = 0
            raise PermissionError("not allowed")


def test_linux_a_thread_id_reused_by_another_user_does_not_stop_the_others(tmp_path: Path) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = ForeignCalls(tmp_path, ("ioprio_set", 15))
    guard = control.LinuxControl(tmp_path, calls=calls)
    assert guard.lower(ProcessKey(10, 500), nice=False) == {"io": 0, "sched": 0}
    assert calls.of(15) == (0, 0)
    assert calls.of(10) == calls.of(16) == (3 << 13, 3)


class StubbornCalls(FakeLinuxCalls):
    """One thread whose scheduler cannot be set back while it is ``stubborn``."""

    stubborn = True

    def set_scheduler(self, tid: int, policy: int) -> None:
        if self.stubborn and tid == 15 and policy == 0:
            raise PermissionError("not allowed")
        super().set_scheduler(tid, policy)


def test_linux_restore_tries_every_thread_and_then_tells(tmp_path: Path) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = StubbornCalls()
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    peeked = guard.peek(key, nice=True)
    assert calls.io == calls.sched == calls.nice == {}
    assert guard.lower(key, nice=True) == peeked
    with pytest.raises(ControlError):
        guard.restore(key, peeked)
    assert calls.io == {10: 0, 15: 3 << 13, 16: 0}, "15 stays idle, which tells it is lowered"
    assert calls.sched == {10: 0, 15: 3, 16: 0}
    assert guard.peek(ProcessKey(10, 500), nice=False) != {}
    calls.stubborn = False
    guard.restore(key, peeked)
    assert calls.io == calls.sched == {10: 0, 15: 0, 16: 0}


class StartingCalls(FakeLinuxCalls):
    """Right after the call ``at`` that thread starts another, which inherits what it has.

    With ``ends`` it ends after that; with ``endless`` each new one does the same."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.at: tuple[str, int] | None = None
        self.ends = False
        self.endless = False
        self.last = 20

    def start(self, creator: int) -> None:
        self.last += 1
        (self.root / f"10/task/{self.last}").mkdir()
        for values in (self.io, self.sched, self.nice):
            values[self.last] = values.get(creator, 0)
        if self.ends:
            (self.root / f"10/task/{creator}").rmdir()

    def _called(self, name: str, tid: int) -> None:
        if self.at == (name, tid):
            self.at = None
            self.start(tid)
            if self.endless:
                self.at = name, self.last

    def ioprio_get(self, tid: int) -> int:
        value = super().ioprio_get(tid)
        self._called("ioprio_get", tid)
        return value

    def ioprio_set(self, tid: int, value: int) -> None:
        super().ioprio_set(tid, value)
        self._called("ioprio_set", tid)

    def set_scheduler(self, tid: int, policy: int) -> None:
        super().set_scheduler(tid, policy)
        self._called("set_scheduler", tid)

    def of(self, tid: int) -> tuple[int, int]:
        return self.io.get(tid, 0), self.sched.get(tid, 0)


def lowered_process(root: Path) -> tuple[StartingCalls, control.LinuxControl, holds.Hold]:
    linux_process(root, 10, threads=(15, 16))
    calls = StartingCalls(root)
    guard = control.LinuxControl(root, calls=calls)
    key = ProcessKey(10, 500)
    return calls, guard, holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))


@pytest.mark.parametrize("ends", [False, True])
@pytest.mark.parametrize("name", ["ioprio_get", "ioprio_set"])
@pytest.mark.parametrize("creator", [15, 16])
def test_linux_a_thread_started_while_its_process_is_restored_is_restored_too(
    tmp_path: Path, creator: int, name: str, ends: bool
) -> None:
    calls, guard, hold = lowered_process(tmp_path)
    calls.at, calls.ends = (name, creator), ends
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.last == 21
    assert calls.of(21) == (0, 0)
    assert calls.of(10) == calls.of(31 - creator) == (0, 0)


@pytest.mark.parametrize("name", ["ioprio_set", "set_scheduler"])
@pytest.mark.parametrize("creator", [10, 15])
def test_linux_a_thread_started_while_its_process_is_lowered_is_restored_later(
    tmp_path: Path, creator: int, name: str
) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = StartingCalls(tmp_path)
    calls.at = name, creator
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    previous = guard.lower(key, nice=False)
    assert calls.last == 21
    assert calls.of(21) != (0, 0)
    assert holds.release([holds.Hold(key, BOOT, False, True, previous)], guard, BOOT) == ((), ())
    assert all(calls.of(tid) == (0, 0) for tid in (10, 15, 16, 21))


def test_linux_a_record_stays_while_lowered_threads_keep_starting_others(tmp_path: Path) -> None:
    calls, guard, hold = lowered_process(tmp_path)
    calls.at, calls.ends, calls.endless = ("ioprio_get", 15), True, True
    left, problems = holds.release([hold], guard, BOOT)
    assert left == (hold,)
    assert len(problems) == 1
    assert "threads" in problems[0]
    calls.at = None
    assert holds.release(left, guard, BOOT) == ((), ())
    assert calls.of(10) == calls.of(16) == calls.of(calls.last) == (0, 0)


def test_linux_threads_that_end_after_they_were_restored_do_not_keep_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In each pass another starts, and each one ends before it is looked at a second time."""
    calls, guard, hold = lowered_process(tmp_path)
    for tid in (10, 15, 16):
        put(tmp_path, f"10/task/{tid}/stat", (tmp_path / "10/stat").read_text())
    born, looks = guard._born, dict.fromkeys((10, 15, 16), 0)

    def looked(key: ProcessKey, tid: int) -> int | None:
        task = tmp_path / "10/task"
        looks[tid] = looks.get(tid, 0) + 1
        if tid == 10:
            put(task, f"{100 + looks[tid]}/stat", (tmp_path / "10/stat").read_text())
        elif looks[tid] == 2:
            (task / f"{tid}/stat").unlink()
            (task / f"{tid}").rmdir()
        return born(key, tid)

    monkeypatch.setattr(guard, "_born", looked)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert looks[15] == looks[16] == 2
    assert all(calls.of(tid) == (0, 0) for tid in (10, 15, 16))


def test_linux_a_thread_missing_from_a_list_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux leaves 16 out because 15 ends while it is listed."""
    calls, guard, hold = lowered_process(tmp_path)
    whole = guard._threads
    lists = [[10, 15], [10]]
    (tmp_path / "10/task/15").rmdir()
    monkeypatch.setattr(guard, "_threads", lambda key: lists.pop(0) if lists else whole(key))
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(10) == calls.of(16) == (0, 0)


def test_linux_a_thread_that_lowers_itself_after_it_was_restored_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, guard, hold = lowered_process(tmp_path)
    whole, lists = guard._threads, 0

    def listed(key: ProcessKey) -> list[int]:
        nonlocal lists
        lists += 1
        if lists == 3:
            assert calls.of(15) == (0, 0)
            calls.sched[15] = 3
        return whole(key)

    monkeypatch.setattr(guard, "_threads", listed)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert lists > 3
    assert calls.of(15) == (0, 3)
    assert calls.of(10) == calls.of(16) == (0, 0)


def test_linux_a_lowered_thread_that_becomes_the_main_one_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It replaced the program: all others end, and it takes the ID of the process."""
    calls, guard, hold = lowered_process(tmp_path)
    read = guard._read

    def replaced(key: ProcessKey, tid: int, get: Callable[[int], int | None]) -> int | None:
        if tid == 15 and (tmp_path / "10/task/15").exists():
            assert calls.of(10) == (0, 0)
            calls.io[10], calls.sched[10] = calls.of(15)
            for other in (15, 16):
                (tmp_path / f"10/task/{other}").rmdir()
        return read(key, tid, get)

    monkeypatch.setattr(guard, "_read", replaced)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(10) == (0, 0)


@pytest.mark.parametrize("started", [None, 501])
def test_linux_a_process_that_ends_while_it_is_restored_is_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: int | None
) -> None:
    """With ``started`` a later process gets its PID, and is not touched."""
    calls, guard, hold = lowered_process(tmp_path)
    whole, lists = guard._threads, 0

    def listed(key: ProcessKey) -> list[int]:
        nonlocal lists
        lists += 1
        if lists == 3:
            (tmp_path / "10").rename(tmp_path / "ended")
            if started is not None:
                linux_process(tmp_path, 10, started=started, threads=(17,))
                calls.io[10] = calls.io[17] = 3 << 13
        return whole(key)

    monkeypatch.setattr(guard, "_threads", listed)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert lists >= 3
    if started is not None:
        assert calls.io[10] == calls.io[17] == 3 << 13


@pytest.mark.parametrize("policy", [1, 5])
def test_linux_a_new_thread_does_not_get_a_policy_that_nobody_lowered(
    tmp_path: Path, policy: int
) -> None:
    """The main thread is real-time or idle; a worker that was lowered starts another."""
    linux_process(tmp_path, 10, threads=(15,))
    calls = StartingCalls(tmp_path)
    calls.sched = {10: policy}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    previous = guard.lower(key, nice=False)
    calls.start(15)
    assert calls.of(21) == (3 << 13, 3)
    assert holds.release([holds.Hold(key, BOOT, False, True, previous)], guard, BOOT) == ((), ())
    assert calls.sched == {10: policy, 15: 0, 21: 0}


def at_list(guard: control.LinuxControl, number: int, act: Callable[[], None]) -> Callable[[], int]:
    """Runs ``act`` right before the threads are listed for the ``number``-th time. Gives back
    how often they were listed."""
    whole, lists = guard._threads, 0

    def listed(key: ProcessKey) -> list[int]:
        nonlocal lists
        lists += 1
        if lists == number:
            act()
        return whole(key)

    guard.__dict__["_threads"] = listed
    return lambda: lists


@pytest.mark.parametrize("chosen", [(0, 3), (3 << 13, 0), (3 << 13, 3)])
def test_linux_a_main_thread_that_lowers_itself_after_it_was_restored_is_left_alone(
    tmp_path: Path, chosen: tuple[int, int]
) -> None:
    calls, guard, hold = lowered_process(tmp_path)
    put(tmp_path, "10/maps", "the program")

    def choose() -> None:
        assert calls.of(10) == (0, 0)
        calls.io[10], calls.sched[10] = chosen

    lists = at_list(guard, 3, choose)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert lists() > 3
    assert calls.of(10) == chosen
    assert calls.of(15) == calls.of(16) == (0, 0)


def test_linux_a_main_thread_that_lowers_itself_and_replaces_the_program_is_left_alone(
    tmp_path: Path,
) -> None:
    calls, guard, hold = lowered_process(tmp_path)
    put(tmp_path, "10/maps", "the program")

    def replace() -> None:
        calls.sched[10] = 3
        put(tmp_path, "10/maps", "")

    at_list(guard, 3, replace)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(10) == (0, 3)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("main", [0, 3])
def test_linux_a_lowered_thread_that_replaces_the_program_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main: int, late: bool
) -> None:
    """It has the ID of the main one, whose own scheduler may have been ``SCHED_BATCH``. With
    ``late`` the memory of the old program goes only after that."""
    linux_process(tmp_path, 10, threads=(15,))
    put(tmp_path, "10/maps", "the program")
    calls = StartingCalls(tmp_path)
    calls.sched = {10: main}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    hold = holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))
    born = guard._born

    def replaced(key: ProcessKey, tid: int) -> int | None:
        if tid == 15 and (tmp_path / "10/task/15").exists():
            assert calls.of(10) == (0, main)
            calls.io[10], calls.sched[10] = calls.of(15)
            (tmp_path / "10/task/15").rmdir()
            if not late:
                put(tmp_path, "10/maps", "")
        return born(key, tid)

    monkeypatch.setattr(guard, "_born", replaced)
    monkeypatch.setattr(time, "sleep", lambda _: put(tmp_path, "10/maps", ""))
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(10) == (0, 0)


def test_linux_a_thread_of_a_lowered_one_is_restored_if_the_main_one_was_batch(
    tmp_path: Path,
) -> None:
    """16 was ``SCHED_BATCH`` and idle before, like the main one, and stays so."""
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = StartingCalls(tmp_path)
    calls.sched, calls.io = {10: 3, 16: 3}, {10: 3 << 13, 15: (2 << 13) | 6, 16: 3 << 13}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    peeked = guard.peek(key, nice=False)
    previous = guard.lower(key, nice=False)
    assert previous == peeked
    at_list(guard, 2, lambda: calls.start(15))
    assert holds.release([holds.Hold(key, BOOT, False, True, previous)], guard, BOOT) == ((), ())
    assert calls.of(10) == calls.of(16) == (3 << 13, 3)
    assert calls.of(15) == calls.of(21) == ((2 << 13) | 6, 0)


def test_linux_a_record_that_does_not_tell_which_thread_was_lowered_stays(tmp_path: Path) -> None:
    """An earlier version did not list 16, which was like the main one, or started later."""
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = FakeLinuxCalls()
    calls.sched = {10: 3, 15: 3, 16: 3}
    guard = control.LinuxControl(tmp_path, calls=calls)
    hold = holds.Hold(ProcessKey(10, 500), BOOT, False, True, {"sched": 3, "sched:15": 0})
    left, problems = holds.release([hold], guard, BOOT)
    assert left == (hold,)
    assert "thread 16" in problems[0]
    assert calls.sched == {10: 3, 15: 0, 16: 3}
    (tmp_path / "10/task/16").rmdir()
    assert holds.release(left, guard, BOOT) == ((), ())


def test_linux_a_later_thread_keeps_the_batch_it_chose(tmp_path: Path) -> None:
    """It starts after all others were restored, and is not on the first list after that."""
    calls, guard, hold = lowered_process(tmp_path)

    def choose() -> None:
        calls.start(10)
        assert calls.of(21) == (0, 0)
        calls.sched[21] = 3

    at_list(guard, 4, choose)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(21) == (0, 3)
    assert calls.of(10) == calls.of(15) == calls.of(16) == (0, 0)


def test_linux_a_record_stays_if_a_later_thread_may_have_chosen_batch(tmp_path: Path) -> None:
    """It is on the first list after the others were restored, so it may have started before
    that. The next attempt does not take it for a lowered one either."""
    calls, guard, hold = lowered_process(tmp_path)

    def choose() -> None:
        calls.start(10)
        calls.sched[21] = 3

    at_list(guard, 3, choose)
    left: tuple[holds.Hold, ...] = (hold,)
    for _ in range(2):
        left, problems = holds.release(left, guard, BOOT)
        assert left == (hold,)
        assert "thread 21" in problems[0]
        assert calls.of(21) == (0, 3)
        assert calls.of(10) == calls.of(15) == calls.of(16) == (0, 0)
    (tmp_path / "10/task/21").rmdir()
    assert holds.release(left, guard, BOOT) == ((), ())


def test_linux_a_later_thread_that_is_idle_and_batch_is_restored(tmp_path: Path) -> None:
    """A lowered thread started it while others were restored already."""
    calls, guard, hold = lowered_process(tmp_path)

    def inherit() -> None:
        calls.start(10)
        calls.io[21], calls.sched[21] = 3 << 13, 3

    at_list(guard, 3, inherit)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(21) == (0, 0)


def test_linux_a_thread_that_changed_its_io_class_while_lowered_is_restored(tmp_path: Path) -> None:
    """Nothing was restored before it is seen, so it has ``SCHED_BATCH`` from a lowered one."""
    calls, guard, hold = lowered_process(tmp_path)
    calls.start(15)
    calls.io[21] = 5
    assert calls.of(21) == (5, 3)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(21) == (5, 0)


@pytest.mark.parametrize("at", [1, 3])
def test_linux_a_later_batch_thread_of_a_process_that_was_idle_before(
    tmp_path: Path, at: int
) -> None:
    """Its I/O class tells nothing. Only before the first restoration is it known to be lowered."""
    linux_process(tmp_path, 10)
    calls = StartingCalls(tmp_path)
    calls.io = {10: 3 << 13}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    hold = holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))

    def start() -> None:
        calls.start(10)
        calls.sched[21] = 3

    at_list(guard, at, start)
    left, problems = holds.release([hold], guard, BOOT)
    if at == 1:
        assert (left, problems) == ((), ())
        assert calls.sched == {10: 0, 21: 0}
    else:
        assert left == (hold,)
        assert "thread 21" in problems[0]
        assert calls.sched == {10: 0, 21: 3}


def test_linux_a_later_thread_that_is_about_to_end_is_no_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has no I/O class any more. What it started before is still found."""
    calls, guard, hold = lowered_process(tmp_path)

    def start() -> None:
        calls.start(10)
        calls.sched[21] = 3

    def end(_: float) -> None:
        if (tmp_path / "10/task/21").exists():
            calls.start(21)
            calls.io[22] = 3 << 13
            (tmp_path / "10/task/21").rmdir()

    at_list(guard, 3, start)
    monkeypatch.setattr(time, "sleep", end)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.last == 22
    assert calls.of(22) == (0, 0)


@pytest.mark.parametrize("by_worker", [True, False])
def test_linux_the_program_is_replaced_while_the_threads_are_first_listed(
    tmp_path: Path, by_worker: bool
) -> None:
    """The main thread was ``SCHED_BATCH`` before and stays so if it did that itself."""
    linux_process(tmp_path, 10, threads=(15,))
    put(tmp_path, "10/maps", "the program")
    calls = StartingCalls(tmp_path)
    calls.sched = {10: 3}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    hold = holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))

    def replace() -> None:
        if by_worker:
            calls.io[10], calls.sched[10] = calls.of(15)
        (tmp_path / "10/task/15").rmdir()
        put(tmp_path, "10/maps", "")

    at_list(guard, 1, replace)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(10) == (0, 0 if by_worker else 3)


def test_linux_a_program_replaced_before_it_was_lowered_is_restored_as_it_was(
    tmp_path: Path,
) -> None:
    linux_process(tmp_path, 10, threads=(15,))
    put(tmp_path, "10/maps", "the new program")
    calls = FakeLinuxCalls()
    calls.sched = {10: 3}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    hold = holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.sched == {10: 3, 15: 0}


def replaced_before(
    root: Path,
    main: tuple[int, int],
    worker: tuple[int, int],
    *,
    program: str | None = "the new program",
    by_worker: bool = True,
) -> tuple[StartingCalls, control.LinuxControl, holds.Hold]:
    """Threads 10 and 15 had these I/O classes and schedulers and were lowered. Then one of them
    replaced the program, or 15 just ended if that is still ``the program``. With ``None`` the
    program can never be told."""
    linux_process(root, 10, threads=(15,))
    if program is not None:
        put(root, "10/task/10/auxv", "the program")
    calls = StartingCalls(root)
    calls.io, calls.sched = {10: main[0], 15: worker[0]}, {10: main[1], 15: worker[1]}
    guard = control.LinuxControl(root, calls=calls)
    key = ProcessKey(10, 500)
    peeked = guard.peek(key, nice=False)
    previous = guard.lower(key, nice=False)
    assert previous == peeked
    if by_worker:
        calls.io[10], calls.sched[10] = calls.of(15)
    (root / "10/task/15").rmdir()
    if program is not None:
        put(root, "10/task/10/auxv", program)
    return (
        calls,
        control.LinuxControl(root, calls=calls),
        holds.Hold(key, BOOT, False, True, previous),
    )


@pytest.mark.parametrize("program", ["the new program", None])
@pytest.mark.parametrize(("main", "worker"), [(0, 3), (3, 0)])
def test_linux_a_record_stays_if_it_does_not_tell_who_replaced_the_program(
    tmp_path: Path, main: int, worker: int, program: str | None
) -> None:
    """Nor does a later attempt change the scheduler. It is over once that is not lowered."""
    calls, guard, hold = replaced_before(tmp_path, (0, main), (0, worker), program=program)
    left: tuple[holds.Hold, ...] = (hold,)
    for _ in range(2):
        left, problems = holds.release(left, guard, BOOT)
        assert left == (hold,)
        assert "sched" in problems[0]
        assert calls.of(10) == (0, 3)
    calls.sched[10] = 0
    assert holds.release(left, guard, BOOT) == ((), ())
    assert calls.of(10) == (0, 0)


@pytest.mark.parametrize(
    ("main", "worker", "left_idle"),
    [
        ((0, 5), (0, 0), False),
        ((0, 0), (0, 5), False),
        ((0, 0), ((3 << 13) | 7, 0), False),
        ((3 << 13, 0), (0, 0), True),
        ((0, 0), (4, 0), True),
    ],
)
def test_linux_a_thread_that_replaced_the_program_gets_its_own_priority_back(
    tmp_path: Path, main: tuple[int, int], worker: tuple[int, int], left_idle: bool
) -> None:
    """Or keeps its own. If the threads had different I/O classes and it now has what both would
    have, it stays idle and that is told."""
    calls, guard, hold = replaced_before(tmp_path, main, worker)
    left, problems = holds.release([hold], guard, BOOT)
    if left_idle:
        assert left == (hold,)
        assert "io" in problems[0]
        assert calls.of(10) == (3 << 13, worker[1])
    else:
        assert (left, problems) == ((), ())
        assert calls.of(10) == worker


@pytest.mark.parametrize("main", [0, 3])
def test_linux_a_worker_that_only_ended_does_not_keep_the_record(tmp_path: Path, main: int) -> None:
    calls, guard, hold = replaced_before(
        tmp_path, (0, main), (0, 3 - main), program="the program", by_worker=False
    )
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.of(10) == (0, main)


@pytest.mark.parametrize("fixed", ["sys/kernel/randomize_va_space", "10/task/10/personality"])
def test_linux_a_program_without_random_addresses_is_not_recorded(
    tmp_path: Path, fixed: str
) -> None:
    """The same file would look the same after it was started again."""
    put(tmp_path, fixed, "0" if fixed.startswith("sys") else "00040000")
    _, guard, hold = replaced_before(tmp_path, (0, 0), (0, 3), program="the program")
    assert control._PROGRAM not in hold.previous
    left, problems = holds.release([hold], guard, BOOT)
    assert left == (hold,)
    assert "sched" in problems[0]


def test_linux_a_thread_of_a_lowered_one_that_ended_is_not_left_silently(tmp_path: Path) -> None:
    """The main thread was never lowered, and the program cannot be told."""
    linux_process(tmp_path, 10, threads=(15,))
    calls = StartingCalls(tmp_path)
    calls.sched = {10: 5}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    hold = holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))
    calls.ends = True
    calls.start(15)
    assert calls.of(21) == (3 << 13, 3)
    left, problems = holds.release([hold], guard, BOOT)
    assert left == (hold,)
    assert "sched" in problems[0]
    assert calls.sched[10] == 5


def test_linux_a_recorded_program_is_not_that_of_a_child() -> None:
    previous = {"io": 0, "sched": 0, "sched:15": 3, control._PROGRAM: 7}
    assert holds.shared(previous) == {"io": 0, "sched": 0}


def test_linux_a_worker_that_was_batch_and_replaces_the_program_later_is_not_raised(
    tmp_path: Path,
) -> None:
    """While the threads are first listed."""
    linux_process(tmp_path, 10, threads=(15,))
    put(tmp_path, "10/maps", "the program")
    put(tmp_path, "10/task/10/auxv", "the program")
    calls = StartingCalls(tmp_path)
    calls.sched = {15: 3}
    guard = control.LinuxControl(tmp_path, calls=calls)
    key = ProcessKey(10, 500)
    hold = holds.Hold(key, BOOT, False, True, guard.lower(key, nice=False))

    def replace() -> None:
        (tmp_path / "10/task/15").rmdir()
        put(tmp_path, "10/maps", "")
        put(tmp_path, "10/task/10/auxv", "the new program")

    at_list(guard, 1, replace)
    left, problems = holds.release([hold], guard, BOOT)
    assert left == (hold,)
    assert "sched" in problems[0]
    assert calls.of(10) == (0, 3)


def lstart(second: int) -> str:
    return time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(second))


BEGUN = calendar.timegm((2026, 12, 22, 9, 5, 1))


class FakeLibproc:
    def __init__(self, processes: Mapping[int, tuple[int, int, int]]) -> None:
        self.processes = dict(processes)
        """``{pid: (user, start in microseconds, footprint)}``."""

    def proc_pidinfo(self, pid: int, _: int, __: int, ref: Any, size: int) -> int:
        if pid not in self.processes:
            return 0
        user, begun, _footprint = self.processes[pid]
        info = ref._obj
        info.numbers[5] = user
        info.numbers[7] = user
        info.start_s, info.start_us = divmod(begun, 1_000_000)
        return size

    def proc_pid_rusage(self, pid: int, _: int, ref: Any) -> int:
        ref._obj.footprint = self.processes[pid][2]
        return 0


class FakePs:
    def __init__(self) -> None:
        self.rows = [
            (100, 1, 501, "S", 1000, "/Applications/My App.app/Contents/MacOS/My App", " --x y"),
            (101, 100, 501, "T", 2000, "python", " -m pytest"),
            (102, 1, 0, "Ss", 3000, "/sbin/launchd", ""),
            (103, 1, 501, "Z", 0, "(python)", ""),
        ]

    def kill(self, pid: int, number: int) -> None:
        """What the system says of ``pid``, whatever ``ps`` does."""
        assert number == 0
        if all(row[0] != pid for row in self.rows):
            raise ProcessLookupError

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if "-p" in argv:
            pid = int(argv[argv.index("-p") + 1])
            for row in self.rows:
                if row[0] == pid:
                    return done(argv, f"{row[2]} {row[2]} {row[3]} {lstart(BEGUN)}\n")
            return done(argv, "", 1)
        if "comm=" in argv:
            return done(argv, "".join(f"{row[0]:5} {row[5]}\n" for row in self.rows))
        lines = [
            f"{pid:5} {ppid:5} {uid:4} {uid:4} {stat} {rss} {lstart(BEGUN)} {name}{rest}\n"
            for pid, ppid, uid, stat, rss, name, rest in self.rows
        ]
        return done(argv, "".join(lines))


def mac_identity(ps: FakePs) -> processes.MacosIdentity:
    library = FakeLibproc(
        {100: (501, BEGUN * 1_000_000 + 42, 5 * MIB), 102: (0, BEGUN * 1_000_000 + 7, MIB)}
    )
    identity = processes.MacosIdentity(ps, library=library, euid=501)
    identity.kill = ps.kill
    return identity


def test_macos_table() -> None:
    ps = FakePs()
    mac = FakeMac()
    mac.sysctl["kern.bootsessionuuid"] = BOOT.upper()
    table = processes.MacosProcessTable(ps, identity=mac_identity(ps), sysctl=mac)
    rows = {row.key.pid: row for row in table.read()}
    assert set(rows) == {100, 101, 102}
    app = rows[100]
    assert app.name == "My App"
    assert app.mine
    assert not app.paused
    assert app.argv == ("/Applications/My App.app/Contents/MacOS/My App", "--x", "y")
    assert app.key.started == BEGUN * 1_000_000 + 42
    assert app.memory == 5 * MIB
    assert rows[101].paused
    assert rows[101].memory == 2000 * 1024
    assert rows[101].argv == ("python", "-m", "pytest")
    assert rows[102].mine is False
    assert rows[102].key.started == BEGUN * 1_000_000
    for pid, row in rows.items():
        assert table.started(pid) == row.key.started
    assert table.started(103) is None
    assert table.started(999) is None
    assert table.boot_id() == BOOT


class FakeMacCalls(control.MacosCalls):
    def __init__(self) -> None:
        self.signals: list[tuple[int, int]] = []
        self.priorities: list[tuple[int, int, int]] = []
        self.nice = 0

    def getpid(self) -> int:
        return 4000

    def kill(self, pid: int, number: int) -> None:
        self.signals.append((pid, number))

    def get_priority(self, which: int, who: int) -> int:
        return self.nice

    def set_priority(self, which: int, who: int, value: int) -> None:
        self.priorities.append((which, who, value))
        if which == 0:
            self.nice = value


def listed(ps: FakePs, identity: processes.MacosIdentity, pid: int = 100) -> ProcessKey:
    """The key of ``pid`` as the process list gives it."""
    rows = processes.MacosProcessTable(ps, identity=identity).read()
    return next(row.key for row in rows if row.key.pid == pid)


def test_macos_control() -> None:
    ps = FakePs()
    calls = FakeMacCalls()
    identity = mac_identity(ps)
    guard = control.MacosControl(ps, identity=identity, calls=calls)
    key = ProcessKey(100, BEGUN * 1_000_000 + 42)
    guard.pause(key)
    guard.resume(key)
    guard.terminate(key)
    assert [pid for pid, _ in calls.signals] == [100, 100, 100]
    assert guard.peek(key, nice=True) == {"background": 0, "nice": 0}
    assert calls.priorities == []
    previous = guard.lower(key, nice=True)
    assert previous == {"background": 0, "nice": 0}
    assert calls.priorities == [(4, 100, 0x1000), (0, 100, 10)]
    del calls.priorities[:]
    guard.restore(key, previous)
    assert calls.priorities == [(4, 100, 0), (0, 100, 0)]
    calls.signals.clear()
    with pytest.raises(ProcessGone):
        guard.pause(ProcessKey(100, BEGUN))
    with pytest.raises(ControlError, match="another user"):
        guard.pause(listed(ps, identity, 102))
    with pytest.raises(ControlError):
        guard.pause(ProcessKey(1, BEGUN))
    assert calls.signals == []


EXACT = BEGUN * 1_000_000 + 42


def stopped_mac() -> tuple[FakePs, processes.MacosIdentity]:
    """PID 100 is stopped, and ``libproc`` does not answer for it."""
    ps = FakePs()
    ps.rows[0] = (*ps.rows[0][:3], "T", *ps.rows[0][4:])
    identity = mac_identity(ps)
    del identity.library.processes[100]
    return ps, identity


def test_macos_a_record_stays_while_libproc_does_not_answer() -> None:
    ps, identity = stopped_mac()
    calls = FakeMacCalls()
    guard = control.MacosControl(ps, identity=identity, calls=calls)
    held = holds.Hold(ProcessKey(100, EXACT), BOOT, True, True, {"background": 0})
    left, problems = holds.release([held], guard, BOOT)
    assert left == (held,)
    assert len(problems) == 1
    assert calls.signals == []
    assert calls.priorities == []
    identity.library.processes[100] = (501, EXACT, 5 * MIB)
    assert holds.release(left, guard, BOOT) == ((), ())
    assert calls.signals == [(100, getattr(signal, "SIGCONT", 19))]
    assert calls.priorities == [(4, 100, 0)]


def test_macos_the_ledger_knows_only_the_second_of_a_start() -> None:
    ps = FakePs()
    table = processes.MacosProcessTable(ps, identity=mac_identity(ps))
    recorded = table.recorded(100, BEGUN, "another")
    assert recorded is not None
    rows = {row.key.pid: row.key for row in table.read()}
    assert rows[100].exact
    assert recorded.may_be(rows[100])
    assert not recorded.may_be(rows[101])
    assert not recorded.may_be(ProcessKey(100, EXACT + 1_000_000, exact=True))
    assert not ProcessKey(100, EXACT + 1).may_be(ProcessKey(100, EXACT))
    assert table.key_of(100) == rows[100]
    other = table.key_of(101)
    assert other is not None
    assert (other.started, other.exact) == (BEGUN * 1_000_000, False)
    assert table.key_of(4242) is None


@pytest.mark.parametrize("exact", [True, False])
def test_macos_a_workloads_child_that_was_read_to_the_second_stays_untouchable(
    exact: bool,
) -> None:
    """``libproc`` did not answer for it in one of two lists, and its parent then ended."""
    ps = FakePs()
    identity = mac_identity(ps)
    table = processes.MacosProcessTable(ps, identity=identity)
    declared = [ProcessKey(100, BEGUN * 1_000_000, exact=False)]
    known = identity.library.processes
    answer = (501, EXACT + 5, MIB)
    if exact:
        known[101] = answer
    ancestry = Ancestry(1)
    ancestry.trace(table, table.read(), declared, lambda _: False)
    assert {100, 101} <= ancestry.untouchable
    del known[100]
    if exact:
        del known[101]
    else:
        known[101] = answer
    ps.rows = [(ps.rows[1][0], 1, *ps.rows[1][2:])]
    ancestry.trace(table, table.read(), (), lambda key: key.pid == 100)
    assert 101 in ancestry.untouchable


def test_macos_the_table_does_not_take_a_whole_second_for_another_process() -> None:
    ps, identity = stopped_mac()
    table = processes.MacosProcessTable(ps, identity=identity)
    key = ProcessKey(100, EXACT)
    with pytest.raises(ProbeError):
        table.lives(key)
    rows = {row.key.pid: row for row in table.read()}
    assert (rows[100].mine, rows[100].unsure) == (False, True)
    assert (rows[102].mine, rows[102].unsure) == (False, False)
    identity.library.processes[100] = (501, EXACT, 5 * MIB)
    assert table.lives(key)
    row = next(row for row in table.read() if row.key == key)
    assert (row.mine, row.unsure) == (True, False)


@pytest.mark.parametrize("how", ["ended", "zombie", "later second", "same second"])
def test_macos_a_process_that_is_gone_is_forgotten(how: str) -> None:
    ps, identity = stopped_mac()
    key = ProcessKey(100, EXACT)
    if how == "ended":
        del ps.rows[0]
    elif how == "zombie":
        ps.rows[0] = (*ps.rows[0][:3], "Z", *ps.rows[0][4:])
    elif how == "later second":
        key = ProcessKey(100, EXACT - 1_000_000)
    else:
        identity.library.processes[100] = (501, EXACT + 1, 5 * MIB)
    calls = FakeMacCalls()
    guard = control.MacosControl(ps, identity=identity, calls=calls)
    assert holds.release([holds.Hold(key, BOOT, True)], guard, BOOT) == ((), ())
    assert calls.signals == []
    assert not processes.MacosProcessTable(ps, identity=identity).lives(key)


@pytest.mark.parametrize("answers", [False, True])
def test_macos_a_record_in_whole_seconds_can_be_released(tmp_path: Path, answers: bool) -> None:
    """It was written while only ``ps`` told the start time."""
    ps, identity = stopped_mac()
    library, identity.library = identity.library, None
    key = listed(ps, identity)
    identity.library = library
    assert key == ProcessKey(100, BEGUN * 1_000_000)
    if answers:
        identity.library.processes[100] = (501, EXACT, 5 * MIB)
    calls = FakeMacCalls()
    guard = control.MacosControl(ps, identity=identity, calls=calls)
    held = holds.Hold(key, BOOT, True, True, {"background": 0})
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([held])
    assert holds.release(journal.load()[0], guard, BOOT) == ((), ())
    assert calls.signals == [(100, getattr(signal, "SIGCONT", 19))]
    assert calls.priorities == [(4, 100, 0)]
    assert processes.MacosProcessTable(ps, identity=identity).lives(key)


@pytest.mark.parametrize("code", [0, 1])
def test_macos_a_ps_that_fails_does_not_say_that_a_process_ended(code: int) -> None:
    """``ps`` answers just so for a PID that nobody has."""
    ps, identity = stopped_mac()

    def failing(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        problem = "ps: sysctl: Cannot allocate memory"
        return subprocess.CompletedProcess(argv, code, "", problem)

    identity._runner = failing
    calls = FakeMacCalls()
    guard = control.MacosControl(identity=identity, calls=calls)
    held = holds.Hold(ProcessKey(100, EXACT), BOOT, True)
    left, problems = holds.release([held], guard, BOOT)
    assert left == (held,)
    assert len(problems) == 1
    assert calls.signals == []
    table = processes.MacosProcessTable(ps, identity=identity)
    with pytest.raises(ProbeError):
        table.lives(held.key)
    with pytest.raises(ProbeError):
        table.started(100)
    identity.library.processes[100] = (501, EXACT, 5 * MIB)
    assert holds.release(left, guard, BOOT) == ((), ())
    assert calls.signals == [(100, getattr(signal, "SIGCONT", 19))]
    del identity.library.processes[100], ps.rows[0]
    assert not table.lives(held.key)
    assert holds.release([held], guard, BOOT) == ((), ())
    assert len(calls.signals) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="signal 0 is something else on Windows")
def test_macos_the_system_tells_whether_a_process_is_gone() -> None:
    identity = processes.MacosIdentity(
        lambda argv, **_: done(argv, "", 1), library=FakeLibproc({}), euid=501
    )
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait(30)
    assert identity.look(ended.pid) is None
    with pytest.raises(ProbeError):
        identity.look(os.getpid())

    def refused(pid: int, number: int) -> None:
        raise PermissionError(1, "not permitted")

    identity.kill = refused
    with pytest.raises(ProbeError):
        identity.look(ended.pid)


@pytest.mark.parametrize("saved", [False, True])
def test_macos_an_exact_start_that_ends_in_zeros_is_compared_exactly(
    tmp_path: Path, saved: bool
) -> None:
    ps, identity = stopped_mac()
    whole = BEGUN * 1_000_000
    identity.library.processes[100] = (501, whole, 5 * MIB)
    held = holds.Hold(listed(ps, identity), BOOT, True)
    assert held.key == ProcessKey(100, whole)
    if saved:
        journal = holds.Journal(tmp_path / holds.FILE_NAME)
        journal.save([held])
        (held,) = journal.load()[0]
    calls = FakeMacCalls()
    guard = control.MacosControl(ps, identity=identity, calls=calls)
    table = processes.MacosProcessTable(ps, identity=identity)
    assert table.lives(held.key)
    identity.library.processes[100] = (501, whole + 42, 5 * MIB)
    assert not table.lives(held.key)
    assert holds.release([held], guard, BOOT) == ((), ())
    assert calls.signals == []
    del identity.library.processes[100]
    with pytest.raises(ProbeError):
        table.lives(held.key)
    left, problems = holds.release([held], guard, BOOT)
    assert (left, len(problems)) == ((held,), 1)
    assert calls.signals == []


def test_macos_a_record_that_does_not_say_how_exact_it_is(tmp_path: Path) -> None:
    """An earlier build wrote none of that down. In doubt nothing is sent and nothing lost."""
    ps, identity = stopped_mac()
    whole = BEGUN * 1_000_000
    journal = holds.Journal(tmp_path / holds.FILE_NAME)
    journal.save([holds.Hold(ProcessKey(100, whole), BOOT, True)])
    assert "exact" not in journal.path.read_text()
    records, problem = journal.load()
    assert problem is None
    calls = FakeMacCalls()
    guard = control.MacosControl(ps, identity=identity, calls=calls)
    for begun in (None, whole + 42):
        if begun is not None:
            identity.library.processes[100] = (501, begun, 5 * MIB)
        left, problems = holds.release(records, guard, BOOT)
        assert (left, len(problems)) == (records, 1)
        assert calls.signals == []
    identity.library.processes[100] = (501, whole, 5 * MIB)
    assert holds.release(records, guard, BOOT) == ((), ())
    assert calls.signals == [(100, getattr(signal, "SIGCONT", 19))]


class FakeWindowsApi:
    """Processes as ``{pid: (created, user, class)}``."""

    def __init__(self) -> None:
        self.alive: dict[int, tuple[int, bytes, int]] = {
            8: (100, b"me", 0x20),
            12: (200, b"other", 0x20),
            16: (300, b"me", IDLE_PRIORITY_CLASS),
        }
        self.listed: list[ProcessDetail] = []
        self.states: set[int] = set()
        self.closed: list[int] = []
        self.ended: list[int] = []
        self.commands: list[int] = []
        self.pausable = True

    def process_details(self) -> tuple[ProcessDetail, ...]:
        return tuple(self.listed)

    def open_process(self, pid: int) -> int | None:
        return pid if pid in self.alive else None

    def open_with(self, pid: int, _: int) -> int | None:
        return self.open_process(pid)

    def current_process(self) -> int:
        return -1

    def created_at(self, process: int) -> int:
        return self.alive[process][0]

    def running(self, process: int) -> bool:
        return True

    def user_sid(self, process: int) -> bytes:
        return b"me" if process == -1 else self.alive[process][1]

    def command_line(self, process: int) -> str:
        self.commands.append(process)
        return "python.exe -m pytest"

    def split_command_line(self, text: str) -> tuple[str, ...]:
        return tuple(text.split())

    def priority_class(self, process: int) -> int:
        return self.alive[process][2]

    def set_priority_class(self, process: int, priority: int) -> None:
        created, user, _ = self.alive[process]
        self.alive[process] = (created, user, priority)

    def terminate_process(self, process: int, exit_code: int = 1) -> None:
        self.ended.append(process)

    def can_change_process_state(self) -> bool:
        return self.pausable

    def suspend_process(self, process: int) -> int:
        self.states.add(1000 + process)
        return 1000 + process

    def resume_process(self, state: int, process: int) -> None:
        assert state == 1000 + process

    def close(self, handle: int) -> None:
        self.discard(handle)

    def discard(self, handle: int) -> None:
        self.states.discard(handle)


def detail(pid: int, parent: int, created: int, memory: int = 1) -> ProcessDetail:
    return ProcessDetail(pid, parent, created, "Python.EXE", memory, False)


def test_windows_table() -> None:
    api = FakeWindowsApi()
    api.listed = [detail(0, 0, 0), detail(8, 16, 100), detail(12, 8, 200), detail(16, 0, 300)]
    table = processes.WindowsProcessTable(api, boot_id=lambda: BOOT)
    rows = {row.key.pid: row for row in table.read()}
    assert set(rows) == {8, 12, 16}
    assert table.recorded(8, 100, "another") == rows[8].key, "a creation time is a date"
    assert table.key_of(8) == rows[8].key
    assert rows[8].parent == 0, "the parent is younger than the child, so its PID was reused"
    assert rows[12].parent == 8
    assert rows[8].name == "Python"
    assert rows[8].argv == ("python.exe", "-m", "pytest")
    assert rows[8].mine
    assert not rows[12].mine
    assert rows[12].argv == ()
    table.read()
    assert sorted(api.commands) == [8, 16]
    assert table.started(8) == 100
    assert table.started(99) is None
    assert table.boot_id() == BOOT


def test_windows_a_process_that_may_not_be_opened_is_looked_up_in_the_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = FakeWindowsApi()
    api.listed = [detail(8, 0, 100)]
    table = processes.WindowsProcessTable(api, boot_id=lambda: BOOT)

    def refused(*_: Any) -> Any:
        raise OSError("access denied")

    monkeypatch.setattr(api, "open_process", refused)
    assert table.started(8) == 100
    assert table.started(99) is None
    monkeypatch.setattr(api, "process_details", refused)
    with pytest.raises(ProbeError):
        table.started(8)


def test_macos_a_ps_that_was_killed_does_not_say_that_a_process_ended() -> None:
    identity = processes.MacosIdentity(
        lambda argv, **_: done(argv, "", -9), library=FakeLibproc({}), euid=501
    )
    with pytest.raises(ProbeError):
        identity.look(100)
    with pytest.raises(ControlError) as refused:
        control.MacosControl(identity=identity).resume(ProcessKey(100, 1))
    assert not isinstance(refused.value, ProcessGone)


def test_windows_table_spends_a_bounded_time_on_new_processes() -> None:
    api = FakeWindowsApi()
    api.listed = [detail(8, 0, 100, memory=1), detail(16, 0, 300, memory=9)]
    ticks = iter(range(100))
    table = processes.WindowsProcessTable(api, budget_s=1.0, clock=lambda: float(next(ticks)))
    first = {row.key.pid: row.mine for row in table.read()}
    assert first == {8: False, 16: True}
    assert all(row.mine for row in table.read())


def test_windows_process_list_parser() -> None:
    record, thread = _SystemProcessRecord, SystemThreadInformation
    name = "My Tool.exe".encode("utf-16-le")
    second = ctypes.sizeof(record) + 2 * ctypes.sizeof(thread)
    buffer = ctypes.create_string_buffer(second + ctypes.sizeof(record) + 64)
    text = second + ctypes.sizeof(record)
    ctypes.memmove(ctypes.addressof(buffer) + text, name, len(name))
    first = record.from_buffer(buffer)
    first.NextEntryOffset, first.NumberOfThreads = second, 2
    for index in range(2):
        each = thread.from_buffer(buffer, ctypes.sizeof(record) + index * ctypes.sizeof(thread))
        each.ThreadState, each.WaitReason = 5, 5
    other = record.from_buffer(buffer, second)
    other.UniqueProcessId, other.InheritedFromUniqueProcessId = 40, 8
    other.CreateTime, other.WorkingSetPrivateSize = 77, 4096
    other.ImageName.Length = other.ImageName.MaximumLength = len(name)
    other.ImageName.Buffer = ctypes.addressof(buffer) + text
    found = list(GuardKernel32._process_details(buffer))
    assert (found[0].name, found[0].suspended) == ("", True)
    assert found[1] == ProcessDetail(40, 8, 77, "My Tool.exe", 4096, False)


def test_windows_control() -> None:
    api = FakeWindowsApi()
    guard = control.WindowsControl(api, pid=4000)
    key = ProcessKey(8, 100)
    guard.pause(key)
    guard.pause(key)
    assert api.states == {1008}
    guard.resume(key)
    guard.resume(key)
    assert api.states == set()
    guard.pause(key)
    guard.close()
    assert api.states == set()

    assert guard.peek(key, nice=False) == {"priority_class": 0x20}
    assert api.alive[8][2] == 0x20
    previous = guard.lower(key, nice=False)
    assert previous == {"priority_class": 0x20}
    assert api.alive[8][2] == BELOW_NORMAL_PRIORITY_CLASS
    guard.restore(key, previous)
    assert api.alive[8][2] == 0x20
    assert guard.lower(ProcessKey(16, 300), nice=False) == {}
    assert api.alive[16][2] == IDLE_PRIORITY_CLASS

    guard.terminate(key)
    assert api.ended == [8]
    for wrong in (ProcessKey(8, 101), ProcessKey(99, 1)):
        with pytest.raises(ProcessGone):
            guard.terminate(wrong)
    for refused in (ProcessKey(4, 1), ProcessKey(12, 200), ProcessKey(4000, 1)):
        with pytest.raises(ControlError):
            guard.terminate(refused)
    assert api.ended == [8]

    api.pausable = False
    assert guard.pause_problem() is not None
    with pytest.raises(ControlError, match="not possible"):
        guard.pause(key)


def test_windows_forgets_the_state_of_a_process_that_ended() -> None:
    api = FakeWindowsApi()
    guard = control.WindowsControl(api, pid=4000)
    key = ProcessKey(8, 100)
    guard.pause(key)
    del api.alive[8]
    guard.forget(key)
    assert api.states == set()
    guard.forget(key)


def test_platforms() -> None:
    found = platforms.host_for_this_system()
    assert found is not None
    assert found.control.outlives_daemon is not hostos.is_windows()
    assert found.sampler.read_host().total > 0


class OnlyThese(GuardKernel32):
    """The real calls, with a process list cut to some PIDs, which keeps the test quick."""

    def __init__(self, *pids: int) -> None:
        super().__init__()
        self.pids = pids

    def process_details(self) -> tuple[ProcessDetail, ...]:
        return tuple(each for each in super().process_details() if each.pid in self.pids)


CHILD = """
import os, sys, time
print(os.getpid(), flush=True)
with open(sys.argv[1], "ab", buffering=0) as out:
    for _ in range(3000):
        out.write(b".")
        time.sleep(0.02)
"""


class Child:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.launcher = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(path)], stdout=subprocess.PIPE, text=True
        )
        assert self.launcher.stdout is not None
        self.pid = int(self.launcher.stdout.readline())

    def size(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0

    def grows(self) -> bool:
        before, deadline = self.size(), time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.size() > before:
                return True
            time.sleep(0.02)
        return False

    def stands_still(self) -> bool:
        time.sleep(0.2)
        before = self.size()
        time.sleep(0.5)
        return self.size() == before

    def end(self) -> None:
        if not hostos.is_windows() and self.pid != self.launcher.pid:
            raise AssertionError("the child is not the process that was started")
        self.launcher.kill()
        self.launcher.wait(10)
        if self.launcher.stdout is not None:
            self.launcher.stdout.close()


@pytest.fixture
def child(tmp_path: Path) -> Iterator[Child]:
    started = Child(tmp_path / "ticks")
    try:
        assert started.grows()
        yield started
    finally:
        started.end()


def real_row(child: Child) -> Callable[[], ProcessRow]:
    table = (
        processes.WindowsProcessTable(OnlyThese(child.pid, os.getpid()), budget_s=60)
        if hostos.is_windows()
        else processes.for_this_system()
    )

    def row() -> ProcessRow:
        return next(each for each in table.read() if each.key.pid == child.pid)

    return row


def test_real_child_is_listed(child: Child) -> None:
    row = real_row(child)()
    assert row.mine
    assert not row.paused
    assert row.memory > 0
    assert row.name.lower().startswith("python")
    assert str(child.path) in row.argv
    assert row.key.started == processes.started(child.pid)


def test_real_pause_stops_progress_and_resume_continues_it(child: Child) -> None:
    guard = control.for_this_system()
    began = processes.started(child.pid)
    assert began is not None
    assert guard.pause_problem() is None
    key, row = ProcessKey(child.pid, began), real_row(child)
    try:
        guard.pause(key)
        assert child.stands_still()
        assert row().paused
        guard.resume(key)
        assert child.grows()
        assert not row().paused
        previous = guard.lower(key, nice=False)
        assert child.grows()
        guard.restore(key, previous)
        guard.resume(key)
    finally:
        guard.close()


def test_real_wrong_start_time_touches_nothing(child: Child) -> None:
    guard = control.for_this_system()
    began = processes.started(child.pid)
    assert began is not None
    wrong = ProcessKey(child.pid, began - 1)
    for call in (guard.pause, guard.resume, guard.terminate):
        with pytest.raises(ProcessGone):
            call(wrong)
    with pytest.raises(ProcessGone):
        guard.lower(wrong, nice=False)
    assert child.grows()


def test_real_terminate_ends_the_child(child: Child) -> None:
    guard = control.for_this_system()
    began = processes.started(child.pid)
    assert began is not None
    guard.terminate(ProcessKey(child.pid, began))
    child.launcher.wait(10)
    assert processes.started(child.pid) is None


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows resumes on close")
def test_closing_the_control_resumes(child: Child) -> None:
    guard = control.WindowsControl()
    began = processes.started(child.pid)
    assert began is not None
    guard.pause(ProcessKey(child.pid, began))
    assert child.stands_still()
    guard.close()
    assert child.grows()


@pytest.mark.linux
@pytest.mark.skipif(sys.platform != "linux", reason="needs pidfd and /proc")
def test_real_linux_lower_and_restore(child: Child) -> None:
    guard = control.LinuxControl()
    calls = control.LinuxCalls()
    began = processes.started(child.pid)
    assert began is not None
    key = ProcessKey(child.pid, began)
    policy, niceness = calls.get_scheduler(child.pid), calls.get_nice(child.pid)
    previous = guard.lower(key, nice=False)
    assert calls.get_scheduler(child.pid) == (3 if policy == 0 else policy)
    assert calls.get_nice(child.pid) == niceness
    assert child.grows()
    guard.restore(key, previous)
    assert calls.get_scheduler(child.pid) == policy
    with pytest.raises(ProcessGone):
        guard.lower(ProcessKey(child.pid, began + 1), nice=True)
    assert calls.get_nice(child.pid) == niceness


def main_thread_ended(
    root: Path, pid: int = 10, *, others: Mapping[int, str], started: int = 500, count: int = 0
) -> None:
    """The main thread is a zombie; ``others`` are the states of the other threads."""
    linux_process(root, pid, state="Z", started=started, threads=tuple(others), argv=())
    count = count or 1 + len(others)
    for at, tid, state in (
        (f"{pid}", pid, "Z"),
        *((f"{pid}/task/{tid}", tid, state) for tid, state in {pid: "Z", **others}.items()),
    ):
        fields = [state, "1", *["0"] * 15, str(count), "0", str(started), "0"]
        put(root, f"{at}/stat", f"{tid} (python3) {' '.join(fields)}\n")
    for tid in others:
        put(root, f"{pid}/task/{tid}/status", "Uid:\t1000\t1000\t1000\t1000\nRssAnon:\t2 kB\n")
        put(root, f"{pid}/task/{tid}/cmdline", "python3\0-m\0pytest\0")


def test_linux_a_process_lives_while_any_thread_does(tmp_path: Path) -> None:
    linux_process(tmp_path, 10, threads=(15, 16))
    calls = FakeLinuxCalls()
    guard = control.LinuxControl(tmp_path, calls=calls)
    table = processes.LinuxProcessTable(tmp_path, euid=1000)
    key = ProcessKey(10, 500)
    previous = guard.lower(key, nice=False)
    main_thread_ended(tmp_path, others={15: "Z", 16: "T"})
    assert table.lives(key)
    (row,) = table.read()
    assert (row.key, row.mine, row.paused, row.memory) == (key, True, True, 2048)
    assert row.argv == ("python3", "-m", "pytest")
    assert holds.release([holds.Hold(key, BOOT, True, True, previous)], guard, BOOT) == ((), ())
    assert calls.sent == [(10, getattr(signal, "SIGCONT", 18))]
    assert calls.io[16] == calls.sched[16] == 0


@pytest.mark.parametrize("others", [{}, {15: "Z"}, {15: "X", 16: "Z"}])
def test_linux_a_process_without_a_living_thread_is_forgotten(
    tmp_path: Path, others: dict[int, str]
) -> None:
    main_thread_ended(tmp_path, others=others)
    calls = FakeLinuxCalls()
    guard = control.LinuxControl(tmp_path, calls=calls)
    table = processes.LinuxProcessTable(tmp_path, euid=1000)
    hold = holds.Hold(ProcessKey(10, 500), BOOT, True, True, {"sched": 0})
    assert table.started(10) is None
    assert table.read() == ()
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.sent == []


@pytest.mark.parametrize("how", ["refused", "garbled", "unlisted", "uncounted"])
def test_linux_a_record_stays_if_nobody_can_tell_whether_a_thread_lives(
    tmp_path: Path, how: str
) -> None:
    main_thread_ended(tmp_path, others={15: "S"}, count=3 if how == "uncounted" else 0)
    match how:
        case "unlisted":
            (tmp_path / "10/task").rename(tmp_path / "away")
            put(tmp_path, "10/task", "")
        case "uncounted":
            main_thread_ended(tmp_path, others={15: "Z"}, count=3)
        case _:
            damage(tmp_path / "10/task", 15, "stat", how)
    calls = FakeLinuxCalls()
    guard = control.LinuxControl(tmp_path, calls=calls)
    hold = holds.Hold(ProcessKey(10, 500), BOOT, True, True, {"sched": 0})
    left, problems = holds.release([hold], guard, BOOT)
    assert left == (hold,)
    assert len(problems) == 1
    assert calls.sent == []
    with pytest.raises(ProbeError):
        processes.LinuxProcessTable(tmp_path, euid=1000).started(10)


def test_linux_a_later_process_whose_main_thread_ended_is_left_alone(tmp_path: Path) -> None:
    main_thread_ended(tmp_path, others={15: "S"}, started=501)
    calls = FakeLinuxCalls()
    calls.io, calls.sched = {15: 3 << 13}, {15: 3}
    guard = control.LinuxControl(tmp_path, calls=calls)
    hold = holds.Hold(ProcessKey(10, 500), BOOT, True, True, {"io": 0, "sched": 0})
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert calls.sent == []
    assert (calls.io, calls.sched) == ({15: 3 << 13}, {15: 3})


def test_linux_a_pid_reused_while_the_threads_are_read_is_the_later_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_thread_ended(tmp_path, others={15: "S"})
    look = processes._linux_threads

    def reused(root: Path, pid: int) -> tuple[processes.LinuxStat | None, int, frozenset[int]]:
        main_thread_ended(root, others={15: "S"}, started=501)
        return look(root, pid)

    monkeypatch.setattr(processes, "_linux_threads", reused)
    assert processes.LinuxProcessTable(tmp_path, euid=1000).started(10) == 501


LEADER_EXITS = """
import ctypes, platform, sys, threading, time
def work():
    with open(sys.argv[1], "ab", buffering=0) as out:
        for _ in range(3000):
            out.write(b".")
            time.sleep(0.02)
threading.Thread(target=work).start()
sys.stdin.readline()
number = {"x86_64": 60, "aarch64": 93}[platform.machine()]
ctypes.CDLL(None).syscall(ctypes.c_long(number), ctypes.c_long(0))
"""


@pytest.fixture
def leaving(tmp_path: Path) -> Iterator[Child]:
    """A child whose main thread ends when it is told to, while a worker goes on."""
    made = Child.__new__(Child)
    made.path = tmp_path / "ticks"
    made.launcher = subprocess.Popen(
        [sys.executable, "-c", LEADER_EXITS, str(made.path)], stdin=subprocess.PIPE, text=True
    )
    made.pid = made.launcher.pid
    try:
        assert made.grows()
        yield made
    finally:
        if made.launcher.stdin is not None:
            made.launcher.stdin.close()
        made.end()


@pytest.mark.linux
@pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"),
    reason="needs pidfd, /proc and the number of a system call",
)
@pytest.mark.parametrize("pause", ["never", "paused"])
def test_real_linux_a_lowered_worker_is_restored_after_the_main_thread_ended(
    leaving: Child, pause: str
) -> None:
    guard, calls = control.LinuxControl(), control.LinuxCalls()
    root = Path("/proc")
    pid = leaving.pid
    began = processes.started(pid)
    assert began is not None
    key = ProcessKey(pid, began)
    (worker,) = (
        int(each.name) for each in (root / f"{pid}/task").iterdir() if each.name != f"{pid}"
    )

    def of_worker() -> tuple[int, int | None]:
        return calls.get_scheduler(worker), calls.ioprio_get(worker)

    before = of_worker()
    previous = guard.lower(key, nice=False)
    lowered = of_worker()
    assert lowered != before
    assert leaving.launcher.stdin is not None
    leaving.launcher.stdin.write("\n")
    leaving.launcher.stdin.flush()
    deadline = time.monotonic() + 10
    while (stat := processes.linux_stat(root, pid)) is not None and stat.state != "Z":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert stat is not None
    assert of_worker() == lowered
    row = real_row(leaving)
    assert processes.started(pid) == began
    assert str(leaving.path) in row().argv
    assert row().memory > 0
    if pause != "never":
        guard.pause(key)
        assert leaving.stands_still()
        assert row().paused
    hold = holds.Hold(key, BOOT, pause != "never", True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert of_worker() == before
    assert leaving.grows()
    guard.terminate(key)
    leaving.launcher.wait(10)
    assert processes.started(pid) is None


STARTS_THREAD = """
import sys, threading, time
def work():
    with open(sys.argv[1], "ab", buffering=0) as out:
        for _ in range(3000):
            out.write(b".")
            time.sleep(0.02)
sys.stdin.readline()
threading.Thread(target=work, daemon=True).start()
sys.stdin.readline()
"""


@pytest.mark.linux
@pytest.mark.skipif(sys.platform != "linux", reason="needs pidfd and /proc")
def test_real_linux_a_thread_started_during_the_restoration_is_restored_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It starts right after the threads were listed for the first time."""
    guard, calls = control.LinuxControl(), control.LinuxCalls()
    path = tmp_path / "ticks"
    with subprocess.Popen(
        [sys.executable, "-c", STARTS_THREAD, str(path)], stdin=subprocess.PIPE, text=True
    ) as started:
        try:
            began = processes.started(started.pid)
            assert began is not None
            key = ProcessKey(started.pid, began)

            def state(tid: int) -> tuple[int, int | None]:
                return calls.get_scheduler(tid), calls.ioprio_get(tid)

            before = state(key.pid)
            previous = guard.lower(key, nice=False)
            lowered = state(key.pid)
            assert lowered != before
            whole = guard._threads
            inherited: list[tuple[int, int | None]] = []

            def listed(key: ProcessKey) -> list[int]:
                threads = whole(key)
                if not inherited:
                    assert started.stdin is not None
                    started.stdin.write("\n")
                    started.stdin.flush()
                    deadline = time.monotonic() + 10
                    while not path.exists():
                        assert time.monotonic() < deadline
                        time.sleep(0.02)
                    inherited.extend(state(tid) for tid in whole(key) if tid != key.pid)
                return threads

            monkeypatch.setattr(guard, "_threads", listed)
            hold = holds.Hold(key, BOOT, False, True, previous)
            assert holds.release([hold], guard, BOOT) == ((), ())
            assert inherited == [lowered]
            tids = whole(key)
            assert len(tids) == 2
            assert [state(tid) for tid in tids] == [before, before]
        finally:
            started.kill()


ON_COMMAND = """
import os, sys, threading, time
def run(name):
    if name == "batch":
        os.sched_setscheduler(0, os.SCHED_BATCH, os.sched_param(0))
    elif name == "other":
        os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    elif name == "thread":
        threading.Thread(target=follow, daemon=True).start()
        return
    elif name == "batch thread":
        threading.Thread(target=follow, args=("batch",), daemon=True).start()
        return
    elif name == "exec":
        code = "import sys, time; print('done', flush=True); time.sleep(60)"
        os.execv(sys.executable, [sys.executable, "-c", code])
    print("done", threading.get_native_id(), flush=True)
def follow(first=""):
    if first:
        run(first)
        time.sleep(60)
    print("done", threading.get_native_id(), flush=True)
    for line in sys.stdin:
        run(line.strip())
first, _, rest = sys.argv[1].partition(",")
run(first)
if rest:
    threading.Thread(target=follow, daemon=True).start()
    time.sleep(60)
for line in sys.stdin:
    run(line.strip())
"""


class Commanded:
    """A child that does what it is told: in its main thread, or with ``worker`` in another."""

    def __init__(self, first: str, *, worker: bool) -> None:
        self.child = subprocess.Popen(
            [sys.executable, "-c", ON_COMMAND, first + (",worker" if worker else "")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.calls = control.LinuxCalls()
        self.said()
        self.worker = self.said() if worker else 0
        began = processes.started(self.child.pid)
        assert began is not None
        self.key = ProcessKey(self.child.pid, began)

    def said(self) -> int:
        assert self.child.stdout is not None
        word, _, tid = self.child.stdout.readline().strip().partition(" ")
        assert word == "done"
        return int(tid or 0)

    def tell(self, name: str) -> int:
        assert self.child.stdin is not None
        self.child.stdin.write(name + "\n")
        self.child.stdin.flush()
        return self.said()

    def of(self, tid: int) -> tuple[int | None, int]:
        return self.calls.ioprio_get(tid), self.calls.get_scheduler(tid)


@pytest.fixture
def commanded() -> Iterator[Callable[..., Commanded]]:
    made: list[Commanded] = []

    def make(first: str, *, worker: bool) -> Commanded:
        made.append(Commanded(first, worker=worker))
        return made[-1]

    yield make
    for each in made:
        with each.child:
            each.child.kill()


real_linux = pytest.mark.skipif(sys.platform != "linux", reason="needs pidfd and /proc")


@pytest.mark.linux
@real_linux
def test_real_linux_a_main_thread_that_chooses_batch_after_it_was_restored_keeps_it(
    commanded: Callable[..., Commanded],
) -> None:
    child, guard = commanded("other", worker=False), control.LinuxControl()
    main = child.key.pid
    io, _ = child.of(main)
    previous = guard.lower(child.key, nice=False)

    def choose() -> None:
        child.tell("batch")

    at_list(guard, 3, choose)
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert child.of(main) == (io, 3)


@pytest.mark.linux
@real_linux
def test_real_linux_a_thread_started_during_the_restoration_does_not_stay_batch(
    commanded: Callable[..., Commanded], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The main thread was ``SCHED_BATCH`` before, but not the worker that starts it."""
    child, guard = commanded("batch", worker=True), control.LinuxControl()
    child.tell("other")
    main, worker = child.key.pid, child.worker
    before = {tid: child.of(tid) for tid in (main, worker)}
    assert [sched for _, sched in before.values()] == [3, 0]
    previous = guard.lower(child.key, nice=False)
    lowered = child.of(worker)
    started: list[int] = []

    whole = guard._threads

    def listed(key: ProcessKey) -> list[int]:
        threads = whole(key)
        if not started:
            started.append(child.tell("thread"))
            assert child.of(started[0]) == lowered == child.of(worker)
        return threads

    monkeypatch.setattr(guard, "_threads", listed)
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert {tid: child.of(tid) for tid in (main, worker)} == before
    assert child.of(started[0]) == before[worker]


@pytest.mark.linux
@real_linux
@pytest.mark.parametrize("main", ["other", "batch"])
def test_real_linux_a_lowered_worker_that_replaces_the_program_is_restored(
    commanded: Callable[..., Commanded], monkeypatch: pytest.MonkeyPatch, main: str
) -> None:
    """Right after the main thread was restored; it takes over its ID and start time."""
    child, guard = commanded(main, worker=True), control.LinuxControl()
    child.tell("other")
    pid, worker = child.key.pid, child.worker
    before = child.of(worker)
    previous = guard.lower(child.key, nice=False)
    lowered = child.of(worker)
    born = guard._born
    taken: list[tuple[int | None, int]] = []

    def replaced(key: ProcessKey, tid: int) -> int | None:
        if tid == worker and not taken:
            assert child.of(pid) != lowered
            child.tell("exec")
            taken.append(child.of(pid))
        return born(key, tid)

    monkeypatch.setattr(guard, "_born", replaced)
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert taken == [lowered]
    assert processes.started(pid) == child.key.started
    assert child.of(pid) == before


@pytest.mark.linux
@real_linux
def test_real_linux_a_worker_that_chooses_batch_after_the_main_thread_was_restored_keeps_it(
    commanded: Callable[..., Commanded], monkeypatch: pytest.MonkeyPatch
) -> None:
    child, guard = commanded("other", worker=False), control.LinuxControl()
    main = child.key.pid
    before = child.of(main)
    previous = guard.lower(child.key, nice=False)
    lowered = child.of(main)
    started: list[int] = []
    whole = guard._threads

    def listed(key: ProcessKey) -> list[int]:
        threads = whole(key)
        if not started and child.of(main) == before != lowered:
            started.append(child.tell("batch thread"))
            assert child.of(started[0]) == (before[0], 3)
        return threads

    monkeypatch.setattr(guard, "_threads", listed)
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert child.of(main) == before
    assert child.of(started[0]) == (before[0], 3)


@pytest.mark.linux
@real_linux
def test_real_linux_a_lowered_worker_that_replaces_the_program_at_the_first_list_is_restored(
    commanded: Callable[..., Commanded],
) -> None:
    """The main thread was ``SCHED_BATCH`` before."""
    child, guard = commanded("batch", worker=True), control.LinuxControl()
    child.tell("other")
    pid, before = child.key.pid, child.of(child.worker)
    previous = guard.lower(child.key, nice=False)
    lowered = child.of(child.worker)
    descriptors = len(list(Path("/proc/self/fd").iterdir()))

    def replace() -> None:
        child.tell("exec")
        assert child.of(pid) == lowered

    at_list(guard, 1, replace)
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert child.of(pid) == before
    assert len(list(Path("/proc/self/fd").iterdir())) == descriptors


@pytest.mark.linux
@real_linux
@pytest.mark.parametrize(("main", "worker"), [("other", "batch"), ("batch", "other")])
def test_real_linux_a_worker_that_replaced_the_program_before_the_restoration_keeps_the_record(
    commanded: Callable[..., Commanded], main: str, worker: str
) -> None:
    """It has the ID and start time of the main thread, but not the scheduler that one had. That
    is noticed by a later daemon too, which has only the record."""
    child, guard = commanded(main, worker=True), control.LinuxControl()
    child.tell(worker)
    pid = child.key.pid
    assert {child.of(pid)[1], child.of(child.worker)[1]} == {0, 3}
    io, _ = child.of(child.worker)
    descriptors = len(list(Path("/proc/self/fd").iterdir()))
    previous = guard.lower(child.key, nice=False)
    lowered = child.of(child.worker)
    child.tell("exec")
    assert child.of(pid) == lowered
    assert processes.started(pid) == child.key.started
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    left: tuple[holds.Hold, ...] = (hold,)
    for later in (guard, control.LinuxControl()):
        left, problems = holds.release(left, later, BOOT)
        assert left == (hold,)
        assert f"process {pid}" in problems[0]
        assert child.of(pid) == (io, 3)
    assert len(list(Path("/proc/self/fd").iterdir())) == descriptors


@pytest.mark.linux
@real_linux
def test_real_linux_a_worker_like_the_main_thread_that_replaced_the_program_is_restored(
    commanded: Callable[..., Commanded],
) -> None:
    child, guard = commanded("other", worker=True), control.LinuxControl()
    before = child.of(child.worker)
    previous = guard.lower(child.key, nice=False)
    child.tell("exec")
    assert child.of(child.key.pid) != before
    hold = holds.Hold(child.key, BOOT, False, True, previous)
    assert holds.release([hold], guard, BOOT) == ((), ())
    assert child.of(child.key.pid) == before
