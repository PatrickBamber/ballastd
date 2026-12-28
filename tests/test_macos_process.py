"""The macOS process driver with real subprocesses (runs on any POSIX host).

Only ``sysctl`` and ``vm_stat`` are canned; ``ps``, sessions, signals and memory
are the host's own. Only processes these tests started are ever signalled.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ballastd import hostos
from ballastd.api.runtime import (
    Components,
    ServerSettings,
    build_components,
    macos_components,
)
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig, DriverKind
from ballastd.delegation import resolve_config_cgroups
from ballastd.drivers import DispatchDriver, Driver, ExitStatus, Finalizer, ScopeOwner
from ballastd.drivers import macos_process as module
from ballastd.drivers.macos_process import MacosProcessDriver
from ballastd.errors import (
    ConfigError,
    DriverError,
    LaunchRejected,
    PlatformUnsupportedError,
    ProbeError,
)
from ballastd.lease import ProcessIdentity
from ballastd.orchestrator import OrchestratorConfig
from ballastd.probes import ProcessGroupProbe
from ballastd.probes.protocol import ScopeState
from ballastd.workload import LaunchSpec
from tests.asgi import AsgiClient, running
from tests.fake_mac import AVAILABLE_PAGES, GIB, PAGE, FakeMac, calm_mac

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX process groups")

MIB = 2**20
spawn = subprocess.Popen
SLEEP = "import time; time.sleep(120)"
STUBBORN = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"
READY = "print('ready', flush=True); "
FORK_SHARING_PAGES = (
    "import os, sys, time\n"
    f"b = bytearray({128 * MIB})\n"
    "b[::4096] = b'x' * (len(b) // 4096)\n"
    "kid = os.fork()\n"
    "if not kid: b.count(120)\n"
)
"""Fork with 128 MiB resident in both processes.

The parent writes to every page without a temporary copy, which could stay in its RSS.
The child reads every page: macOS maps shared pages into a fork only when it uses them.
"""


def python(code: str, *args: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code, *args)


def family(directory: Path, *, child: str, parent: str) -> tuple[str, ...]:
    """A leader that starts one child in its group, then creates ``up`` once both run."""
    code = (
        "import pathlib, subprocess, sys\n"
        f"kid = subprocess.Popen([sys.executable, '-c', {READY + child!r}],"
        " stdout=subprocess.PIPE)\n"
        "kid.stdout.readline()\n"
        "pathlib.Path(sys.argv[1]).write_text(str(kid.pid))\n"
        f"{parent}\n"
    )
    return python(code, str(directory / "up"))


def wait_for(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


@pytest.fixture
def probe() -> ProcessGroupProbe:
    return FakeMac().groups()


@pytest.fixture
def driver(tmp_path: Path, probe: ProcessGroupProbe) -> Iterator[MacosProcessDriver]:
    made = MacosProcessDriver(tmp_path / "launches", probe=probe)
    yield made
    for child in list(made._children.values()):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=10)


def records(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "launches").iterdir())


def test_driver_satisfies_the_protocols(driver: MacosProcessDriver) -> None:
    assert isinstance(driver, Driver)
    assert isinstance(driver, Finalizer)
    assert isinstance(driver, ScopeOwner)


def test_launch_runs_argv_in_a_group_of_its_own(
    driver: MacosProcessDriver, probe: ProcessGroupProbe, tmp_path: Path
) -> None:
    out = tmp_path / "out.json"
    code = (
        "import json, os, sys, time\n"
        "me = dict(pid=os.getpid(), pgid=os.getpgrp(), sid=os.getsid(0),"
        " argv=sys.argv[2:], env=dict(os.environ), cwd=os.getcwd())\n"
        "open(sys.argv[1] + '.part', 'w').write(json.dumps(me))\n"
        "os.rename(sys.argv[1] + '.part', sys.argv[1])\n"
        "time.sleep(120)\n"
    )
    spec = LaunchSpec(
        argv=python(code, str(out), "a b", "; echo $HOME"), env={"KEY": "v"}, cwd=str(tmp_path)
    )
    process = driver.launch("job", spec)
    wait_for(out.exists)
    seen = json.loads(out.read_text())
    assert seen["pid"] == seen["pgid"] == seen["sid"] == process.pid
    assert seen["pgid"] != os.getpgrp()
    assert seen["argv"] == ["a b", "; echo $HOME"]
    assert (seen["env"]["KEY"], seen["env"]["PATH"]) == ("v", os.defpath)
    assert not [key for key in seen["env"] if key.startswith("BALLASTD_")]
    assert Path(seen["cwd"]) == tmp_path.resolve()
    assert process == probe.identity(process.pid)
    assert driver.is_alive(process)
    assert not driver.is_drained(process)
    assert driver.exit_status(process) is None
    driver.stop(process)
    assert driver.is_drained(process)
    assert not driver.is_alive(process)
    assert probe.scope_state(process.cgroup_path) is ScopeState.REMOVED
    assert records(tmp_path) == []


def test_usage_follows_the_memory_of_every_member(
    driver: MacosProcessDriver, probe: ProcessGroupProbe, tmp_path: Path
) -> None:
    hog = f"import time; b = b'x' * {64 * MIB}; time.sleep(120)"
    code = f"b = b'x' * {32 * MIB}; import time; time.sleep(120)"
    process = driver.launch("job", LaunchSpec(argv=family(tmp_path, child=hog, parent=code)))

    def used() -> int:
        return probe.read_workload_usage("job", process.cgroup_path).usage["host"]

    wait_for((tmp_path / "up").exists)
    wait_for(lambda: sum(m.rss_bytes for m in probe.survivors(process.cgroup_path)) >= 96 * MIB)
    wait_for(lambda: used() >= 64 * MIB)
    assert used() < 96 * MIB, "one member, not the sum"
    driver.stop(process)


def test_pages_shared_by_a_fork_are_counted_once(
    driver: MacosProcessDriver, probe: ProcessGroupProbe, tmp_path: Path
) -> None:
    code = FORK_SHARING_PAGES + "if not kid: open(sys.argv[1], 'w').close()\ntime.sleep(120)\n"
    up = tmp_path / "up"
    process = driver.launch("job", LaunchSpec(argv=python(code, str(up))))
    wait_for(up.exists)
    rss = [m.rss_bytes for m in probe.survivors(process.cgroup_path)]
    assert len(rss) == 2
    assert min(rss) >= 128 * MIB, "both processes have the shared pages resident"
    assert sum(rss) >= 256 * MIB, "ps counts the shared pages twice"
    used = probe.read_workload_usage("job", process.cgroup_path).usage["host"]
    assert 128 * MIB <= used < 192 * MIB
    driver.stop(process)


def test_stop_kills_members_that_ignore_sigterm(
    driver: MacosProcessDriver, probe: ProcessGroupProbe, tmp_path: Path
) -> None:
    argv = family(tmp_path, child=STUBBORN, parent=SLEEP)
    process = driver.launch("job", LaunchSpec(argv=argv))
    wait_for((tmp_path / "up").exists)
    kid = int((tmp_path / "up").read_text())
    driver.request_stop(process)
    wait_for(lambda: not driver.is_alive(process))
    assert not driver.is_drained(process), "the orphaned child still holds memory"
    assert [m.pid for m in probe.survivors(process.cgroup_path)] == [kid]
    assert driver.exit_status(process) is None, "reaping the leader would free its id"
    assert driver._children[process].returncode is None
    with pytest.raises(DriverError):
        driver.finalize(process)
    members = f"{process.pid}-{process.start_time_ticks}.members"
    assert records(tmp_path) == [members, "job.json"]
    driver.stop(process, grace=0.2)
    assert not ProcessGroupProbe.group_exists(process.pid)
    driver.finalize(process)
    assert records(tmp_path) == []


def test_stop_reports_a_group_that_survives(
    driver: MacosProcessDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = driver.launch("job", LaunchSpec(argv=python(SLEEP)))
    driver.timeout = 0.2
    with monkeypatch.context() as patched:
        patched.setattr(driver, "_signal", lambda *_: None)
        with pytest.raises(DriverError, match="survived SIGKILL"):
            driver.stop(process, grace=0)
    assert driver.is_alive(process)


def test_leader_is_reaped_with_the_last_member(driver: MacosProcessDriver, tmp_path: Path) -> None:
    argv = family(tmp_path, child=SLEEP, parent="raise SystemExit(4)")
    process = driver.launch("job", LaunchSpec(argv=argv))
    wait_for((tmp_path / "up").exists)
    wait_for(lambda: not driver.is_alive(process))
    assert not driver.is_drained(process)
    os.kill(int((tmp_path / "up").read_text()), signal.SIGKILL)
    wait_for(lambda: driver.is_drained(process))
    assert driver.exit_status(process) == ExitStatus(returncode=4)
    driver.finalize(process)


def leaderless_group(directory: Path, *, new_session: bool) -> tuple[int, int]:
    """``(pgid, pid)`` of a real, unrelated group whose leader exited but left a child."""
    code = (
        "import os, pathlib, subprocess, sys\n"
        f"kid = subprocess.Popen([sys.executable, '-c', {SLEEP!r}])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(kid.pid))\n"
    )
    up = directory / "unrelated"
    with spawn(
        python(code, str(up)),
        start_new_session=new_session,
        process_group=None if new_session else 0,
    ) as leader:
        assert leader.wait(timeout=10) == 0
    return leader.pid, int(up.read_text())


@pytest.mark.parametrize("new_session", [True, False])
def test_unrelated_group_that_reuses_the_id_is_never_signalled(
    driver: MacosProcessDriver, probe: ProcessGroupProbe, tmp_path: Path, new_session: bool
) -> None:
    """The recorded group is gone, its id was reused, and the new leader has exited.

    A group in its own session cannot be told from the workload's, so it is an error. A
    group in another session is known not to be ours; either way nothing is signalled.
    """
    pgid, bystander = leaderless_group(tmp_path, new_session=new_session)
    try:
        recorded = ProcessIdentity(
            boot_id=probe.host.read_boot_id(),
            pid=pgid,
            start_time_ticks=1,
            cgroup_path=f"/ballast-pgrp/{pgid}-1",
        )
        (tmp_path / "launches").mkdir()
        (tmp_path / "launches/job.json").write_text(recorded.model_dump_json())
        for act in (
            partial(driver.request_stop, recorded),
            partial(driver.kill, recorded),
            partial(driver.stop, recorded, grace=0),
            partial(driver.reclaim_scope, "job"),
        ):
            if new_session:
                with pytest.raises(DriverError):
                    act()
            else:
                with suppress(DriverError):
                    act()
        time.sleep(0.1)
        assert probe.process(bystander) is not None
    finally:
        os.kill(bystander, signal.SIGKILL)


def test_failed_pipe_allocation_leaks_no_descriptor(
    driver: MacosProcessDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    pipe = os.pipe

    def limited() -> tuple[int, int]:
        if opened:
            raise OSError(errno.EMFILE, "Too many open files")
        opened.extend(pipe())
        return opened[0], opened[1]

    with monkeypatch.context() as patched:
        patched.setattr(os, "pipe", limited)
        with pytest.raises(DriverError):
            driver.launch("job", LaunchSpec(argv=python(SLEEP)))
    assert len(opened) == 2
    for fd in opened:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)
    assert driver.reclaim_scope("job")
    assert records(tmp_path) == []


@pytest.mark.parametrize("argv", [python("pass"), ("/nonexistent/server",)])
def test_launch_closes_its_pipes(driver: MacosProcessDriver, argv: tuple[str, ...]) -> None:
    def next_fd() -> int:
        fd = os.open(os.devnull, os.O_RDONLY)
        os.close(fd)
        return fd

    before = next_fd()
    with suppress(DriverError):
        driver.launch("job", LaunchSpec(argv=argv))
    assert next_fd() == before


def test_exit_status_of_a_short_command(driver: MacosProcessDriver) -> None:
    process = driver.launch("job", LaunchSpec(argv=python("raise SystemExit(3)")))
    wait_for(lambda: driver.is_drained(process))
    assert driver.exit_status(process) == ExitStatus(returncode=3)
    driver.stop(process)


def test_failed_exec_leaves_nothing(driver: MacosProcessDriver, tmp_path: Path) -> None:
    with pytest.raises(DriverError):
        driver.launch("job", LaunchSpec(argv=("/nonexistent/server",)))
    assert driver.reclaim_scope("job")
    assert records(tmp_path) == []


def test_missing_cwd_is_rejected_before_anything_ran(driver: MacosProcessDriver) -> None:
    with pytest.raises(LaunchRejected):
        driver.launch("job", LaunchSpec(argv=python(SLEEP), cwd="/nonexistent"))
    assert driver.reclaim_scope("job")


@pytest.mark.parametrize("fault", ["identity", "_write_record"])
def test_argv_never_runs_without_a_launch_record(
    driver: MacosProcessDriver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    def fail(*_: object) -> None:
        raise ProbeError("no")

    monkeypatch.setattr(driver.probe if fault == "identity" else driver, fault, fail)
    ran = tmp_path / "ran"
    code = "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()"
    with pytest.raises(DriverError):
        driver.launch("job", LaunchSpec(argv=python(code, str(ran))))
    assert driver.reclaim_scope("job")
    assert not ran.exists()


@pytest.mark.parametrize("released", [True, False])
def test_helper_runs_argv_only_when_released(tmp_path: Path, released: bool) -> None:
    """End-of-file on the gate is what the helper sees if the daemon dies mid-launch."""
    ran = tmp_path / "ran"
    gate_read, gate_write = os.pipe()
    status_read, status_write = os.pipe()
    helper = [sys.executable, "-I", "-S", "-c", module._HELPER, str(gate_read), str(status_write)]
    with spawn([*helper, "/usr/bin/touch", str(ran)], pass_fds=(gate_read, status_write)) as child:
        os.close(gate_read)
        os.close(status_write)
        if released:
            os.write(gate_write, b"1")
        os.close(gate_write)
        assert child.wait(timeout=10) == 0
    assert os.read(status_read, 1) == b""
    os.close(status_read)
    assert ran.exists() is released


def test_restarted_daemon_reclaims_an_unrecorded_launch(
    driver: MacosProcessDriver, probe: ProcessGroupProbe, tmp_path: Path
) -> None:
    argv = family(tmp_path, child=STUBBORN, parent=SLEEP)
    process = driver.launch("job", LaunchSpec(argv=argv))
    wait_for((tmp_path / "up").exists)
    restarted = MacosProcessDriver(tmp_path / "launches", probe=probe)
    assert restarted.exit_status(process) is None
    assert not restarted.reclaim_scope("job"), "killed, but not yet verified"
    wait_for(lambda: restarted.reclaim_scope("job"))
    assert restarted.is_drained(process)
    assert records(tmp_path) == []


def test_unreadable_launch_record_blocks_reclaim(
    driver: MacosProcessDriver, tmp_path: Path
) -> None:
    (tmp_path / "launches").mkdir()
    (tmp_path / "launches/job.json").write_text("{")
    with pytest.raises(DriverError):
        driver.reclaim_scope("job")
    with pytest.raises(LaunchRejected):
        driver.launch("job", LaunchSpec(argv=python(SLEEP)))
    assert driver.reclaim_scope("never-launched")


def test_only_this_instance_of_the_group_is_signalled(
    driver: MacosProcessDriver, tmp_path: Path
) -> None:
    process = driver.launch("job", LaunchSpec(argv=python(SLEEP)))
    other_boot = process.model_copy(update={"boot_id": "6f1c2c1e-0000-4000-8000-0000000000ff"})
    earlier = process.start_time_ticks - 100
    recycled = process.model_copy(
        update={
            "start_time_ticks": earlier,
            "cgroup_path": f"/ballast-pgrp/{process.pid}-{earlier}",
        }
    )
    for stale in (other_boot, recycled):
        driver.kill(stale)
        assert driver.is_drained(stale)
        assert not driver.is_alive(stale)
    foreign = process.model_copy(update={"cgroup_path": "/ballast/job"})
    own = ProcessIdentity(
        boot_id=process.boot_id,
        pid=os.getpgrp(),
        start_time_ticks=1,
        cgroup_path=f"/ballast-pgrp/{os.getpgrp()}-1",
    )
    for refused in (foreign, own):
        with pytest.raises(DriverError):
            driver.kill(refused)
    assert driver.is_alive(process)


def test_driver_needs_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(PlatformUnsupportedError):
        MacosProcessDriver(tmp_path)


def make_config(tmp_path: Path, **daemon: Any) -> DaemonConfig:
    hog = f"import time; b = bytearray(b'x' * {128 * MIB}); time.sleep(120)"
    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {"driver": "process", "sweep_interval_s": 0.2, **daemon},
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": "32GiB",
                        "floor_bytes": "1GiB",
                    }
                ],
                "domains": [
                    {"id": "host", "kind": "host", "pool": "unified"},
                    {"id": "gpu0", "kind": "device", "pool": "unified"},
                ],
            },
            "workloads": [
                {
                    "name": "hog",
                    "charges": {"gpu0": "1GiB"},
                    "stop_grace_s": 2.0,
                    "launch": {"argv": list(python(hog))},
                },
                {
                    "name": "box",
                    "driver": "docker",
                    "charges": {"host": "1GiB"},
                    "launch": {"argv": ["image"]},
                },
            ],
        }
    )


class Mac:
    """The real app on macOS wiring; keeps every driver, so its children can be reaped."""

    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self.natives: list[MacosProcessDriver] = []

    def components(self, config: DaemonConfig, _driver: DriverKind) -> Components:
        mac = calm_mac()
        made = macos_components(config, mac.groups(), mac.pressure())
        assert isinstance(made.driver, DispatchDriver)
        assert isinstance(made.driver.process, MacosProcessDriver)
        self.natives.append(made.driver.process)
        return made

    async def serve(self, scenario: Callable[[AsgiClient], Awaitable[None]]) -> None:
        settings = ServerSettings(config=self.config, driver="process")
        async with running(create_app(settings, components_factory=self.components)) as client:
            await scenario(client)

    def close(self) -> None:
        for native in self.natives:
            for child in native._children.values():
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=10)


@pytest.fixture
def mac(tmp_path: Path) -> Iterator[Mac]:
    made = Mac(make_config(tmp_path))
    yield made
    made.close()


async def pool(c: AsgiClient) -> dict[str, Any]:
    (found,) = (await c.request("GET", "/status")).data["pools"]
    assert isinstance(found, dict)
    return found


async def until(check: Callable[[], Awaitable[bool]], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


def test_daemon_launches_measures_adopts_and_releases(mac: Mac, tmp_path: Path) -> None:
    lease: dict[str, Any] = {}

    async def first(c: AsgiClient) -> None:
        idle = await pool(c)
        assert idle["observed_available_bytes"] == AVAILABLE_PAGES * PAGE
        got = await c.request("POST", "/leases", {"workload": "hog", "owner": "me"})
        assert got.status in (200, 201), got.data
        lease.update(got.data["lease"])

        async def measured() -> bool:
            return bool((await pool(c))["debt_bytes"] <= GIB - 128 * MIB)

        await until(measured)

    async def second(c: AsgiClient) -> None:
        (row,) = (await c.request("GET", "/workloads")).data
        assert row["state"] == "running"
        path = f"/leases/{lease['lease_id']}"
        gone = await c.request("DELETE", path, {"owner": "me"})
        assert gone.status == 200, gone.data
        assert (await pool(c))["debt_bytes"] == 0

    asyncio.run(mac.serve(first))
    (process,) = mac.natives[0]._children
    assert ProcessGroupProbe.group_exists(process.pid), "workloads outlive the daemon"
    asyncio.run(mac.serve(second))
    assert FakeMac().groups().is_drained(process.cgroup_path)
    assert list((tmp_path / "state/launches").iterdir()) == []


def test_background_child_is_credited_after_leader_exit(mac: Mac, tmp_path: Path) -> None:
    _, child = leaderless_group(tmp_path, new_session=False)

    async def scenario(c: AsgiClient) -> None:
        made = await c.request("POST", "/reservations", {"bytes": GIB, "owner": "me", "pid": child})
        assert made.status in (200, 201), made.data

        async def measured() -> bool:
            return bool((await pool(c))["reservation_debt_bytes"] < GIB)

        await until(measured)

    try:
        asyncio.run(mac.serve(scenario))
    finally:
        os.kill(child, signal.SIGKILL)


def test_reservation_for_a_process_owes_only_what_it_does_not_use(mac: Mac) -> None:
    code = f"b = bytearray(b'x' * {128 * MIB}); print(flush=True); input()"
    with spawn(
        python(code), stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True
    ) as job:
        assert job.stdout is not None
        job.stdout.readline()

        async def scenario(c: AsgiClient) -> None:
            body = {"bytes": GIB, "owner": "me", "pid": job.pid}
            made = await c.request("POST", "/reservations", body)
            assert made.status in (200, 201), made.data

            async def credited() -> bool:
                return bool((await pool(c))["reservation_debt_bytes"] <= GIB - 128 * MIB)

            await until(credited)
            refused = await c.request(
                "POST", "/reservations", {"bytes": GIB, "owner": "me", "cgroup": "/user/job"}
            )
            assert refused.status >= 400
            assert "no cgroups" in json.dumps(refused.data)

        asyncio.run(mac.serve(scenario))
        job.communicate(b"\n", timeout=10)


def test_restarted_daemon_holds_the_charge_of_an_unproven_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its leader exited while no daemon ran, so nothing proves whose group it is now."""
    monkeypatch.setattr(
        "ballastd.api.runtime.OrchestratorConfig",
        partial(OrchestratorConfig, kill_timeout_s=0.3, poll_interval_s=0.05),
    )
    config = make_config(tmp_path, reap_interval_s=0.2)
    argv = family(tmp_path, child=SLEEP, parent=SLEEP)
    family_spec = config.workloads[0].model_copy(
        update={"launch": LaunchSpec(argv=argv), "stop_grace_s": 0.1}
    )
    mac = Mac(config.model_copy(update={"workloads": (family_spec,)}))

    async def first(c: AsgiClient) -> None:
        got = await c.request("POST", "/leases", {"workload": "hog", "owner": "me"})
        assert got.status in (200, 201), got.data

    async def second(c: AsgiClient) -> None:
        (row,) = (await c.request("GET", "/workloads")).data
        assert row["state"] == "stopping"
        assert (await pool(c))["debt_bytes"] == GIB
        assert FakeMac().groups().process(kid) is not None, "never signalled"
        os.kill(kid, signal.SIGKILL)

        async def released() -> bool:
            return bool((await pool(c))["debt_bytes"] == 0)

        await until(released)

    try:
        asyncio.run(mac.serve(first))
        wait_for((tmp_path / "up").exists)
        kid = int((tmp_path / "up").read_text())
        (leader,) = mac.natives[0]._children.values()
        leader.kill()
        leader.wait(timeout=10)
        asyncio.run(mac.serve(second))
    finally:
        mac.close()


def test_reservations_for_forks_are_not_credited_twice(mac: Mac) -> None:
    code = FORK_SHARING_PAGES + (
        "if not kid: print(os.getpid(), flush=True)\nsys.stdin.read()\nif kid: os.waitpid(kid, 0)\n"
    )
    with spawn(
        python(code), stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True
    ) as job:
        assert job.stdout is not None
        kid = int(job.stdout.readline())
        found = [FakeMac().groups().process(pid) for pid in (job.pid, kid)]
        assert all(row is not None and row.rss_bytes >= 128 * MIB for row in found)

        async def scenario(c: AsgiClient) -> None:
            for pid in (job.pid, kid):
                body = {"bytes": GIB, "owner": "me", "pid": pid}
                assert (await c.request("POST", "/reservations", body)).status in (200, 201)

            planned = await c.request("POST", "/plan", {"workload": "hog"})
            assert planned.status == 200, "planning sweeps, now that both exist"
            credit = 2 * GIB - (await pool(c))["reservation_debt_bytes"]
            assert 128 * MIB <= credit < 192 * MIB

        asyncio.run(mac.serve(scenario))
        job.communicate(timeout=10)


SLEEP_READY = f"import time; {READY}time.sleep(120)"
STUBBORN_READY = (
    f"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); {READY}time.sleep(120)"
)


def escaping(directory: Path, *, child: str) -> tuple[str, ...]:
    """A leader whose child starts a session of its own; it ends once ``go`` exists."""
    code = (
        "import pathlib, subprocess, sys, time\n"
        f"kid = subprocess.Popen([sys.executable, '-c', {child!r}],"
        " stdout=subprocess.PIPE, start_new_session=True)\n"
        "kid.stdout.readline()\n"
        "pathlib.Path(sys.argv[1] + '.part').write_text(str(kid.pid))\n"
        "pathlib.Path(sys.argv[1] + '.part').rename(sys.argv[1])\n"
        "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.02)\n"
    )
    return python(code, str(directory / "up"), str(directory / "go"))


@pytest.fixture
def escapee(tmp_path: Path) -> Iterator[Callable[[], int]]:
    """The PID of the child that left its group; it is ended after the test."""
    up = tmp_path / "up"

    def pid() -> int:
        wait_for(up.exists)
        return int(up.read_text())

    yield pid
    if up.exists():
        with suppress(ProcessLookupError):
            os.kill(int(up.read_text()), signal.SIGKILL)


def gone(pid: int) -> bool:
    return FakeMac().groups().process(pid) is None


@pytest.mark.parametrize("child", [SLEEP_READY, STUBBORN_READY], ids=["sleeps", "ignores-term"])
def test_a_child_with_a_session_of_its_own_is_held_and_stopped(
    driver: MacosProcessDriver,
    probe: ProcessGroupProbe,
    tmp_path: Path,
    escapee: Callable[[], int],
    child: str,
) -> None:
    process = driver.launch("job", LaunchSpec(argv=escaping(tmp_path, child=child)))
    kid = escapee()
    assert os.getpgid(kid) != process.pid
    assert not driver.is_drained(process)
    assert probe.group_of_pid(kid) == process.cgroup_path
    (tmp_path / "go").touch()
    wait_for(lambda: not driver.is_alive(process))
    assert not driver.is_drained(process), "the child still holds memory"
    assert probe.scope_state(process.cgroup_path) is ScopeState.POPULATED
    assert [m.pid for m in probe.survivors(process.cgroup_path)] == [kid]
    with pytest.raises(DriverError):
        driver.finalize(process)
    assert not gone(kid)
    driver.stop(process, grace=0.2)
    assert gone(kid)
    assert records(tmp_path) == []


def test_a_restarted_daemon_still_knows_the_child_that_left(
    driver: MacosProcessDriver, tmp_path: Path, escapee: Callable[[], int]
) -> None:
    process = driver.launch("job", LaunchSpec(argv=escaping(tmp_path, child=STUBBORN_READY)))
    kid = escapee()
    assert not driver.is_drained(process)
    (tmp_path / "go").touch()
    wait_for(lambda: not driver.is_alive(process))
    driver._children[process].wait(timeout=10)
    restarted = MacosProcessDriver(tmp_path / "launches", probe=FakeMac().groups())
    assert not restarted.is_drained(process)
    assert not restarted.reclaim_scope("job"), "killed, but not yet verified"
    wait_for(lambda: restarted.reclaim_scope("job"))
    assert gone(kid)
    assert records(tmp_path) == []


def test_daemon_does_not_credit_memory_while_a_child_that_left_lives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, escapee: Callable[[], int]
) -> None:
    monkeypatch.setattr(
        "ballastd.api.runtime.OrchestratorConfig",
        partial(OrchestratorConfig, kill_timeout_s=0.3, poll_interval_s=0.05),
    )
    monkeypatch.setattr(MacosProcessDriver, "kill", lambda *_: None)
    config = make_config(tmp_path, reap_interval_s=0.2)
    spec = config.workloads[0].model_copy(
        update={
            "launch": LaunchSpec(argv=escaping(tmp_path, child=STUBBORN_READY)),
            "stop_grace_s": 0.1,
        }
    )
    mac = Mac(config.model_copy(update={"workloads": (spec,)}))

    async def scenario(c: AsgiClient) -> None:
        got = await c.request("POST", "/leases", {"workload": "hog", "owner": "me"})
        assert got.status in (200, 201), got.data
        kid = escapee()
        await c.request("DELETE", f"/leases/{got.data['lease']['lease_id']}", {"owner": "me"})
        assert not gone(kid)
        assert (await pool(c))["debt_bytes"] > GIB - 128 * MIB
        (row,) = (await c.request("GET", "/workloads")).data
        assert row["state"] == "stopping"
        os.kill(kid, signal.SIGKILL)

        async def released() -> bool:
            return bool((await pool(c))["debt_bytes"] == 0)

        await until(released)

    try:
        asyncio.run(mac.serve(scenario))
    finally:
        mac.close()


def test_docker_workload_is_refused_on_macos(mac: Mac) -> None:
    async def scenario(c: AsgiClient) -> None:
        got = await c.request("POST", "/leases", {"workload": "box", "owner": "me"})
        assert got.status >= 400
        assert "Linux" in json.dumps(got.data)
        assert (await pool(c))["debt_bytes"] == 0

    asyncio.run(mac.serve(scenario))


def test_vram_pool_is_refused_on_macos(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    topology = type(config.topology).split(
        ram_bytes=8 * GIB, ram_floor_bytes=GIB, vram={"gpu0": ("nvidia:0", 8 * GIB, GIB)}
    )
    with pytest.raises(ConfigError, match="VRAM"):
        macos_components(config.model_copy(update={"topology": topology}), FakeMac().groups())


def test_build_components_selects_the_macos_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[DaemonConfig] = []
    marker = macos_components(make_config(tmp_path), FakeMac().groups())

    def record(config: DaemonConfig) -> Components:
        made.append(config)
        return marker

    monkeypatch.setattr("ballastd.api.runtime.macos_components", record)
    monkeypatch.setattr(hostos, "is_macos", lambda: True)
    config = make_config(tmp_path, cgroup_parent="auto")
    assert resolve_config_cgroups(config, "process") is config
    assert build_components(config, "process") is marker
    assert made == [config]
    assert build_components(config, "fake") is not marker
