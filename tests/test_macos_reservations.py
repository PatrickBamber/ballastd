"""Reservations on macOS: process trees, private memory, swap and pressure.

The last tests read a real Mac, one of them through a daemon of its own on a free port.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ballastd.client import ApiError, BallastClient, DaemonUnreachable
from ballastd.errors import ProbeError
from ballastd.orchestrator import ProbeSweepSource
from ballastd.orchestrator.attribution import AttributedHold
from ballastd.probes import MacosPrivateMemory, MacosUnifiedMemoryProbe, ProcessGroupProbe
from ballastd.probes.macos_uma import parse_swap_counters
from ballastd.probes.process_group import group_scope, parse_lstart, parse_ps_tree, trees
from ballastd.probes.protocol import TreeProbe
from ballastd.reservation import PidTarget
from ballastd.topology import Topology
from tests.fake_mac import GIB, VM_STAT, FakeMac, done

T0 = "Tue Dec 22 09:05:01 2026"
START = parse_lstart(T0)
MIB = 2**20
on_a_mac = pytest.mark.skipif(sys.platform != "darwin", reason="needs a real Mac")

FAMILIES = [
    (100, 1, 100, 10),
    (101, 100, 100, 700),
    (102, 101, 102, 300),
    (200, 1, 100, 900),
    (300, 101, 300, 50),
    (301, 300, 300, 400),
    (400, 100, 400, 5000),
    (401, 400, 401, 6000),
    (500, 1, 500, 8000),
]
"""``pid, parent, group, KiB``. 300 is a target inside the tree of 100; 400 leads the
process group of a workload, and 401 is a child of that in a group of its own."""


def listing(rows: list[tuple[int, int, int, int]] = FAMILIES) -> str:
    return "".join(f"{pid} {parent} {pgid} S {kib} {T0}\n" for pid, parent, pgid, kib in rows)


def target(pid: int, start: int = START) -> PidTarget:
    return PidTarget(pid=pid, start_time_ticks=start)


class Private:
    def __init__(self, figures: dict[int, int | None]) -> None:
        self.figures = figures

    def private_bytes(self, pid: int, started: int) -> int | None:
        assert started == START
        return self.figures.get(pid)


def probe(private: Private | None, text: str | None = None) -> ProcessGroupProbe:
    mac = FakeMac(ps=done(listing() if text is None else text))
    return ProcessGroupProbe(mac.memory(), runner=mac, private=private)


def test_every_process_belongs_to_its_nearest_target_only() -> None:
    targets = {"outer": target(100), "inner": target(300), "other": target(200)}
    found = trees(parse_ps_tree(listing()), targets, {400})
    assert {key: [m.pid for m in members] for key, members in found.items()} == {
        "outer": [100, 101, 102],
        "inner": [300, 301],
        "other": [200],
    }


def test_a_target_that_ended_or_is_in_a_workload_is_absent() -> None:
    targets = {
        "gone": target(999),
        "later": target(200, START + 1),
        "workload": target(400),
    }
    assert trees(parse_ps_tree(listing()), targets, {400}) == {}
    zombie = f"200 1 200 Z 0 {T0}\n"
    assert trees(parse_ps_tree(zombie), {"z": target(200)}, set()) == {}


def test_a_circle_of_parents_ends() -> None:
    rows = [(7, 8, 7, 1), (8, 7, 7, 1), (9, 1, 9, 1)]
    found = trees(parse_ps_tree(listing(rows)), {"r": target(9)}, set())
    assert [m.pid for m in found["r"]] == [9]


def test_a_row_that_cannot_be_read_is_left_out() -> None:
    text = f"junk\n5 1 5 S - {T0}\n6 x 6 S 1 {T0}\n7 1 7 S 1 {T0}\n8 1 8 S\n"
    assert list(parse_ps_tree(text)) == [7]


def test_private_memory_of_all_targets_adds_up() -> None:
    groups = probe(Private({100: 1, 101: 20, 102: 300, 200: 4000, 300: 7, 301: 70, 400: 10**9}))
    assert isinstance(groups, TreeProbe)
    targets = {"outer": target(100), "inner": target(300), "other": target(200)}
    scope = group_scope(400, START)
    assert groups.read_trees(targets, (scope,)) == {"outer": 321, "inner": 77, "other": 4000}
    assert groups.read_trees({}, ()) == {}


def test_a_child_that_cannot_be_read_is_not_credited() -> None:
    groups = probe(Private({100: 1, 101: None, 102: 300}))
    assert groups.read_trees({"r": target(100)}, ()) == {"r": 301}


@pytest.mark.parametrize("private", [None, Private({})])
def test_only_the_largest_is_credited_where_pages_may_be_shared(private: Private | None) -> None:
    targets = {"outer": target(100), "other": target(200)}
    scope = group_scope(400, START)
    assert probe(private).read_trees(targets, (scope,)) == {"other": 900 * 1024}


def test_resident_memory_is_used_for_one_target_next_to_private_figures() -> None:
    targets = {"a": target(100), "b": target(200), "c": target(500)}
    groups = probe(Private({100: 5}))
    scope = group_scope(400, START)
    assert groups.read_trees(targets, (scope,)) == {"a": 5, "c": 8000 * 1024}


def sweep_source(groups: ProcessGroupProbe) -> ProbeSweepSource:
    return ProbeSweepSource(
        Topology.unified(capacity_bytes=32 * GIB, floor_bytes=0),
        groups.host,
        groups,
        targets=groups,
        targets_share_pages=True,
        trees=groups,
        swap=groups.host,
    )


def test_a_sweep_credits_every_reservation_and_never_fails_for_one() -> None:
    sizes = {100: 3 * MIB, 200: 5 * MIB}

    def ps(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "-A" in argv:
            return done(listing())
        return done(f"{argv[-1]} {argv[-1]} S 1 {T0}\n")

    mac = FakeMac(run=ps)
    private = Private({100: sizes[100], 200: sizes[200]})
    groups = ProcessGroupProbe(mac.memory(), runner=mac, private=private)
    holds = {f"r{pid}": AttributedHold("unified", target(pid)) for pid in sizes}
    assert sweep_source(groups).read({}, holds).held == {"r100": 3 * MIB, "r200": 5 * MIB}
    mac.run = lambda *_a, **_k: done(rc=2)
    found = sweep_source(groups).read({}, holds)
    assert found.held == {}
    assert found.available["unified"] > 0


def test_swap_counters_are_bytes() -> None:
    found = parse_swap_counters("Swapins:    3.\nSwapouts:   5.\n", 16384)
    assert (found.in_bytes, found.out_bytes) == (3 * 16384, 5 * 16384)
    with pytest.raises(ProbeError):
        parse_swap_counters("Swapins: 3.\n", 16384)


def test_no_swap_files_yet_is_a_figure_and_unreadable_swap_is_not() -> None:
    mac = FakeMac(vm_stat=VM_STAT + "Swapouts: 0.\n")
    source = sweep_source(mac.groups())
    assert source.read({}).swap is None
    mac.sysctl["vm.swapusage"] = "0/0"
    swap = source.read({}).swap
    assert swap is not None
    assert (swap.total_bytes, swap.used_bytes) == (0, 0)
    assert swap.moved is not None


@pytest.mark.parametrize(
    ("raw", "level"), [("1", "normal"), ("2", "warning"), ("4", "critical"), ("3", None)]
)
def test_pressure_level(raw: str, level: str | None) -> None:
    mac = FakeMac()
    mac.sysctl |= {
        "kern.memorystatus_vm_pressure_level": raw,
        "kern.memorystatus_level": "52",
    }
    if level is None:
        with pytest.raises(ProbeError):
            mac.memory().read_system_pressure()
        return
    found = mac.memory().read_system_pressure()
    assert (found.level, found.available_percent) == (level, 52)


LEVEL, PERCENT = "kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"


SWAPINS = "vm.compressor.swapper.swapins_total"
SWAPOUTS = "vm.compressor.swapper.swapouts_total"


def test_pressure_is_read_without_running_a_program() -> None:
    mac = FakeMac()
    mac.sysctl |= {LEVEL: "2", PERCENT: "41"}
    found = mac.memory().read_system_pressure()
    assert (found.level, found.available_percent) == ("warning", 41)
    assert mac.calls == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (LEVEL, ""),
        (LEVEL, "normal"),
        (PERCENT, ""),
        (PERCENT, "plenty"),
        (PERCENT, "-5"),
        (PERCENT, "5.5"),
        (PERCENT, "101"),
    ],
)
def test_pressure_needs_two_valid_figures(key: str, value: str) -> None:
    mac = FakeMac()
    mac.sysctl |= {LEVEL: "1", PERCENT: "52", key: value}
    with pytest.raises(ProbeError):
        mac.memory().read_system_pressure()


@pytest.mark.parametrize("missing", [LEVEL, PERCENT])
def test_pressure_is_unknown_if_one_value_does_not_exist(missing: str) -> None:
    mac = FakeMac()
    mac.sysctl |= {LEVEL: "1", PERCENT: "52"}
    del mac.sysctl[missing]
    with pytest.raises(ProbeError, match="has no"):
        mac.memory().read_system_pressure()


@pytest.mark.parametrize("key", [LEVEL, PERCENT])
def test_pressure_is_unknown_if_one_value_cannot_be_read(key: str) -> None:
    mac = FakeMac()
    mac.sysctl |= {LEVEL: "1", PERCENT: "52"}
    mac.unreadable.add(key)
    with pytest.raises(ProbeError, match="cannot be read"):
        mac.memory().read_system_pressure()


def test_swap_counters_come_from_the_keys_without_running_vm_stat() -> None:
    mac = FakeMac()
    mac.sysctl |= {SWAPINS: "3", SWAPOUTS: "5"}
    found = mac.memory().read_swap_counters()
    assert (found.in_bytes, found.out_bytes) == (3 * 16384, 5 * 16384)
    assert mac.calls == []


@pytest.mark.parametrize("missing", [SWAPINS, SWAPOUTS])
def test_swap_counters_come_from_vm_stat_if_a_key_is_missing(missing: str) -> None:
    mac = FakeMac(vm_stat="Swapins: 7.\nSwapouts: 9.\n")
    mac.sysctl |= {SWAPINS: "3", SWAPOUTS: "5"}
    del mac.sysctl[missing]
    found = mac.memory().read_swap_counters()
    assert (found.in_bytes, found.out_bytes) == (7 * 16384, 9 * 16384)


@pytest.mark.parametrize("key", [SWAPINS, SWAPOUTS])
def test_an_unreadable_swap_counter_is_an_error(key: str) -> None:
    mac = FakeMac()
    mac.sysctl |= {SWAPINS: "3", SWAPOUTS: "5"}
    mac.unreadable.add(key)
    with pytest.raises(ProbeError):
        mac.memory().read_swap_counters()


def test_private_memory_is_unknown_without_the_library(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ballastd.hostos.is_macos", lambda: False)
    assert MacosPrivateMemory().private_bytes(os.getpid(), 0) is None


@on_a_mac
def test_real_swap_and_pressure() -> None:
    mac = MacosUnifiedMemoryProbe()
    info = mac.read_meminfo()
    assert info.swap_on_demand
    assert 0 <= info.swap_free <= info.swap_total
    assert mac.read_swap_counters().in_bytes >= 0
    assert mac.read_system_pressure().level in ("normal", "warning", "critical")


@on_a_mac
def test_shared_pages_are_nobodys_private_memory() -> None:
    """64 MiB are shared with a child, 32 MiB belong to the child alone."""
    code = (
        "import mmap, os, sys, time\n"
        f"shared = mmap.mmap(-1, {64 * MIB})\n"
        "shared.write(b'x' * len(shared))\n"
        "ready, go = os.pipe()\n"
        "kid = os.fork()\n"
        "if kid == 0:\n"
        "    total = sum(shared[::4096])\n"
        f"    own = bytearray({32 * MIB})\n"
        "    own[::4096] = b'x' * (len(own) // 4096)\n"
        "    os.write(go, b'x')\n"
        "    time.sleep(60)\n"
        "    os._exit(0)\n"
        "os.read(ready, 1)\n"
        "print(kid, flush=True)\n"
        "sys.stdin.read()\n"
        "os.kill(kid, 9)\n"
    )
    parent = subprocess.Popen(  # noqa: S603
        [sys.executable, "-W", "ignore", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert parent.stdout is not None
        kid = int(parent.stdout.readline())
        groups, reader = ProcessGroupProbe(), MacosPrivateMemory()
        alone = [
            reader.private_bytes(pid, groups.read_start_time(pid)) for pid in (parent.pid, kid)
        ]
        assert alone[0] is not None
        assert alone[0] < 32 * MIB
        assert alone[1] is not None
        assert 32 * MIB <= alone[1] < 64 * MIB
        row = groups.process(kid)
        assert row is not None
        assert row.rss_bytes > 96 * MIB
        assert reader.private_bytes(kid, 1) is None
        assert reader.private_bytes(1, 1) is None
    finally:
        parent.communicate(timeout=20)


@on_a_mac
def test_pages_of_a_mapped_file_are_not_credited(tmp_path: Path) -> None:
    """Shared memory widens the footprint, so its cap alone would let file pages in."""
    model = tmp_path / "model"
    model.write_bytes(os.urandom(MIB) * 64)
    code = (
        "import mmap, sys\n"
        "file = open(sys.argv[1], 'rb')\n"
        "model = mmap.mmap(file.fileno(), 0, prot=mmap.PROT_READ)\n"
        "total = sum(model[::4096])\n"
        f"shared = mmap.mmap(-1, {64 * MIB}, flags=mmap.MAP_SHARED | mmap.MAP_ANON)\n"
        "for at in range(0, len(shared), 4096): shared[at] = 1\n"
        "print('ready', flush=True)\n"
        "sys.stdin.read()\n"
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code, str(model)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        process.stdout.readline()
        groups = ProcessGroupProbe()
        row = groups.process(process.pid)
        assert row is not None
        assert row.started is not None
        assert row.rss_bytes > 128 * MIB
        private = MacosPrivateMemory().private_bytes(process.pid, row.started)
        assert private is not None
        assert private < 96 * MIB
    finally:
        process.communicate(timeout=20)


def eventually(check: Callable[[], Any], timeout: float = 30.0) -> Any:
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)
    return found


@pytest.fixture
def daemon(tmp_path: Path) -> Iterator[tuple[BallastClient, dict[str, str]]]:
    """A real daemon for native processes, away from the one this Mac may already run."""
    config = tmp_path / "ballastd.toml"
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    config.write_text(
        'state_dir = "state"\n'
        '[daemon]\ndriver = "process"\nsweep_interval_s = 0.5\n'
        "[topology]\n"
        f'pools = [{{ id = "unified", kind = "unified", capacity_bytes = {memory},'
        f" floor_bytes = {MIB} }}]\n"
        'domains = [{ id = "host", kind = "host", pool = "unified" }]\n',
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BALLAST", "XDG_"))}
    env["HOME"] = str(tmp_path)
    log = tmp_path / "daemon.log"
    with log.open("wb") as out:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "ballastd", "serve", "--config", str(config), "--port", "0"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    try:
        url = eventually(lambda: address(process, log))
        client = BallastClient(url, timeout=30)
        eventually(lambda: ready(client))
        yield client, env
    finally:
        process.terminate()
        process.wait(timeout=30)


def address(process: subprocess.Popen[bytes], log: Path) -> str | None:
    text = log.read_text(encoding="utf-8")
    assert process.poll() is None, text
    for word in text.split():
        if word.startswith("http://127.0.0.1:") and not word.startswith("http://127.0.0.1:0"):
            return word.rstrip("/.,)")
    return None


def ready(client: BallastClient) -> bool:
    try:
        return bool(client.call("GET", "/ready")["ready"])
    except (ApiError, DaemonUnreachable):
        return False


@on_a_mac
def test_two_jobs_at_once_are_both_credited_by_a_real_daemon(
    daemon: tuple[BallastClient, dict[str, str]],
) -> None:
    """Each job allocates in a child of COMMAND, as with ``uv run`` or a shell."""
    client, env = daemon
    job = (
        "import os, time\n"
        f"b = bytearray({96 * MIB})\n"
        "b[::4096] = b'x' * (len(b) // 4096)\n"
        "parent = os.getppid()\n"
        "while os.getppid() == parent: time.sleep(0.1)\n"
    )
    wrapper = (
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, '-c', {job!r}], stderr=subprocess.DEVNULL)\n"
    )
    command = [sys.executable, "-m", "ballastd", "reserve", "128MiB", "--url", client.target]
    command += ["--no-evict", "--wait", "30", "--", sys.executable, "-c", wrapper]
    jobs = [
        subprocess.Popen(command, env=env, stderr=subprocess.PIPE, text=True)  # noqa: S603
        for _ in range(2)
    ]
    try:

        def both_measured() -> Any:
            assert [each.poll() for each in jobs] == [None, None]
            status = client.call("GET", "/status")
            used = [r["usage_bytes"] or 0 for r in status["reservations"]]
            return status if len(used) == 2 and min(used) >= 96 * MIB else None

        status = eventually(both_measured, 60)
        (pool,) = status["pools"]
        assert pool["reserved_bytes"] == 256 * MIB
        assert pool["unattributed_reserved_bytes"] == 0
        assert pool["reservation_debt_bytes"] <= 64 * MIB
        assert {r["attribution"] for r in status["reservations"]} == {"pid"}

        assert pool["swap"]["total_bytes"] >= pool["swap"]["used_bytes"] >= 0
        assert status["psi"]["level"] in ("normal", "warning", "critical")
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_status"}}
        told = json.loads(json.dumps(client.call("POST", "/mcp", call)))
        content = told["result"]["structuredContent"]
        assert content["pools"][0]["swap"] is not None
        assert content["psi"]["level"] is not None
    finally:
        for each in jobs:
            each.terminate()
        said = [each.communicate(timeout=30)[1] for each in jobs]
    assert all("attributed" in text and "unattributed" not in text for text in said), said
    assert client.call("GET", "/reservations") == []
