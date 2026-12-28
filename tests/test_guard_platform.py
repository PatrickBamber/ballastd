"""Host readings, process lists and process control of the memory guard.

Parsers and fakes run on every OS. The last tests act on a child they start, on the OS
that runs them.
"""

from __future__ import annotations

import calendar
import ctypes
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ballastd import hostos, win32
from ballastd.errors import ProbeError
from ballastd.guard import control, host, platforms, processes
from ballastd.guard.model import ControlError, ProcessGone, ProcessKey, ProcessRow
from ballastd.probes import windows_memory
from ballastd.win32 import (
    BELOW_NORMAL_PRIORITY_CLASS,
    IDLE_PRIORITY_CLASS,
    Kernel32,
    PhysicalMemory,
    ProcessDetail,
)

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
    (tmp_path / "meminfo").unlink()
    with pytest.raises(ProbeError):
        host.LinuxHost(tmp_path).read_host()


VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               65536.
Pages inactive:                           65536.
Pages speculative:                            0.
Pages purgeable:                              0.
Pages occupied by compressor:            262144.
"""
COUNTERS = {
    "vm.compressor_segment_pages_compressed": "300",
    "vm.compressor_segment_pages_compressed_limit": "1000",
    "vm.compressor_bytes_used": str(2 * GIB),
    "vm.compressor_segment_limit": "16384",
    "vm.compressor_segment_alloc_size": str(256 * 1024),
    "vm.swapfileprefix": "/private/var/vm/swapfile",
}


class MacTools:
    def __init__(self, **broken: bool) -> None:
        self.counters = dict(COUNTERS)
        self.broken = broken
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[0].endswith("vm_stat"):
            return done(argv, VM_STAT)
        names = argv[1:]
        if names[0] != "-n":
            lines = [f"{n}: {self.counters[n]}" for n in names if n in self.counters]
            return done(argv, "\n".join(lines), 1 if len(lines) < len(names) else 0)
        answers = {
            "hw.memsize": str(16 * GIB),
            "vm.pagesize": "16384",
            "vm.swapusage": "total = 4096.00M  used = 1024.00M  free = 3072.00M",
        }
        text = answers.get(names[1], "2\n40")
        key = {"vm.swapusage": "swap", "kern.memorystatus_vm_pressure_level": "level"}
        if self.broken.get(key.get(names[1], "")):
            return done(argv, "", 1)
        return done(argv, text)


def mac_host(tools: MacTools, asked: list[str] | None = None) -> host.MacosHost:
    def disk(path: str) -> Any:
        if asked is not None:
            asked.append(path)
        return SimpleNamespace(free=9 * GIB)

    return host.MacosHost(tools, disk_usage=disk)


def test_macos_host_takes_the_higher_compressor_share() -> None:
    tools, asked = MacTools(), list[str]()
    reading = mac_host(tools, asked).read_host()
    assert (reading.total, reading.available) == (16 * GIB, 2 * GIB)
    assert (reading.swap_used, reading.kernel_level) == (GIB, "warning")
    assert reading.compressor_percent == 50.0
    assert reading.swap_disk_free == 9 * GIB
    assert asked == ["/private/var/vm"]
    assert reading.problems == ()


def test_macos_host_spawns_few_tools_per_reading() -> None:
    tools = MacTools()
    sampler = mac_host(tools)
    sampler.read_host()
    tools.calls.clear()
    sampler.read_host()
    assert len(tools.calls) == 4


def test_macos_host_falls_back_to_the_share_of_ram() -> None:
    tools = MacTools()
    tools.counters = {"vm.swapfileprefix": "/private/var/vm/swapfile"}
    reading = mac_host(tools).read_host()
    assert reading.compressor_percent == 25.0
    assert "share of RAM" in reading.problems[0]


def test_one_failing_macos_figure_keeps_the_others() -> None:
    def no_disk(_: str) -> Any:
        raise OSError("gone")

    reading = host.MacosHost(MacTools(swap=True, level=True), disk_usage=no_disk).read_host()
    assert reading.swap_used is None
    assert reading.kernel_level is None
    assert reading.swap_disk_free is None
    assert reading.compressor_percent == 50.0
    assert reading.available == 2 * GIB
    assert len(reading.problems) == 3


class MemoryApi(Kernel32):
    def __init__(self, memory: PhysicalMemory | OSError) -> None:
        super().__init__()
        self.memory = memory

    def physical_memory(self) -> PhysicalMemory:
        if isinstance(self.memory, OSError):
            raise self.memory
        return self.memory


def test_windows_host(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    exact = PhysicalMemory(32 * GIB, 8 * GIB, 40 * GIB, 10 * GIB)
    reading = host.WindowsHost(MemoryApi(exact), clock=lambda: 3).read_host()
    assert (reading.commit_limit, reading.commit_available) == (40 * GIB, 10 * GIB)
    assert not reading.commit_of_process
    assert reading.problems == ()
    assert reading.swap_used is None

    limited = PhysicalMemory(32 * GIB, 8 * GIB, 40 * GIB, 10 * GIB, commit_of_process=True)
    reading = host.WindowsHost(MemoryApi(limited)).read_host()
    assert reading.commit_of_process
    assert "job limit" in reading.problems[0]

    monkeypatch.setattr(windows_memory, "_warned", [])
    with caplog.at_level(logging.WARNING, "ballastd"):
        probe = windows_memory.WindowsMemoryProbe(MemoryApi(limited))
        probe.read_meminfo()
        probe.read_meminfo()
    assert len(caplog.records) == 1

    with pytest.raises(ProbeError):
        host.WindowsHost(MemoryApi(OSError("no"))).read_host()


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

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if argv[0].endswith("sysctl"):
            return done(argv, BOOT.upper())
        if "-p" in argv:
            pid = int(argv[argv.index("-p") + 1])
            for row in self.rows:
                if row[0] == pid:
                    return done(argv, f"{row[2]} {row[3]} {lstart(BEGUN)}\n")
            return done(argv, "", 1)
        if "comm=" in argv:
            return done(argv, "".join(f"{row[0]:5} {row[5]}\n" for row in self.rows))
        lines = [
            f"{pid:5} {ppid:5} {uid:4} {stat} {rss} {lstart(BEGUN)} {name}{rest}\n"
            for pid, ppid, uid, stat, rss, name, rest in self.rows
        ]
        return done(argv, "".join(lines))


def mac_identity(ps: FakePs) -> processes.MacosIdentity:
    library = FakeLibproc(
        {100: (501, BEGUN * 1_000_000 + 42, 5 * MIB), 102: (0, BEGUN * 1_000_000 + 7, MIB)}
    )
    return processes.MacosIdentity(ps, library=library, euid=501)


def test_macos_table() -> None:
    ps = FakePs()
    table = processes.MacosProcessTable(ps, identity=mac_identity(ps))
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

    def getpid(self) -> int:
        return 4000

    def kill(self, pid: int, number: int) -> None:
        self.signals.append((pid, number))

    def get_priority(self, which: int, who: int) -> int:
        return 0

    def set_priority(self, which: int, who: int, value: int) -> None:
        self.priorities.append((which, who, value))


def test_macos_control() -> None:
    ps = FakePs()
    calls = FakeMacCalls()
    guard = control.MacosControl(ps, identity=mac_identity(ps), calls=calls)
    key = ProcessKey(100, BEGUN * 1_000_000 + 42)
    guard.pause(key)
    guard.resume(key)
    guard.terminate(key)
    assert [pid for pid, _ in calls.signals] == [100, 100, 100]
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
        guard.pause(ProcessKey(102, BEGUN * 1_000_000))
    with pytest.raises(ControlError):
        guard.pause(ProcessKey(1, BEGUN))
    assert calls.signals == []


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


def test_windows_table_spends_a_bounded_time_on_new_processes() -> None:
    api = FakeWindowsApi()
    api.listed = [detail(8, 0, 100, memory=1), detail(16, 0, 300, memory=9)]
    ticks = iter(range(100))
    table = processes.WindowsProcessTable(api, budget_s=1.0, clock=lambda: float(next(ticks)))
    first = {row.key.pid: row.mine for row in table.read()}
    assert first == {8: False, 16: True}
    assert all(row.mine for row in table.read())


def test_windows_process_list_parser() -> None:
    record, thread = win32._SystemProcessRecord, win32.SystemThreadInformation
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
    found = list(Kernel32._process_details(buffer))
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


def test_platforms() -> None:
    found = platforms.host_for_this_system()
    assert found is not None
    assert found.control.outlives_daemon is not hostos.is_windows()
    assert found.sampler.read_host().total > 0


class OnlyThese(Kernel32):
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
