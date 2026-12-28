"""A process that escaped its Job Object for good keeps the charge held after a restart.

Windows is simulated by ``tests/windows_fakes.py``; the driver, the probe, the engine, the store
and the recovery are the real ones.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd.cli import main
from ballastd.drivers.windows_process import WindowsProcessDriver
from ballastd.errors import DriverError, StateStoreCorrupt, StateStoreError
from ballastd.lease import ProcessIdentity
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import Orchestrator, ProbeSweepSource, recover
from ballastd.orchestrator.errors import AdmissionTimeout
from ballastd.orchestrator.reaper import Reaper
from ballastd.probes.windows_jobs import WindowsJobProbe
from ballastd.probes.windows_memory import WindowsMemoryProbe
from ballastd.store import DB_FILENAME, StateStore
from ballastd.store.lock import StateDirLock
from ballastd.store.migrations import open_store
from ballastd.workload import LaunchSpec
from tests.test_orchestrator_harness import FAST, GIB, UMA, spec
from tests.test_windows_process import make_driver
from tests.windows_fakes import WIN_BOOT, FakeProcess, FakeWindows

S = WorkloadState
NEXT_BOOT = "22222222-2222-4222-8222-222222222222"
BRIEF = dataclasses.replace(FAST, admission_timeout_s=0.1)
SPECS = [
    spec("hog", {"host": 24 * GIB}, launch={"argv": ["server.exe"]}),
    spec("next", {"host": 20 * GIB}, launch={"argv": ["server.exe"]}),
]
Scenario = Callable[[Orchestrator], Awaitable[None]]


class Machine:
    """One simulated PC on which the daemon is started again and again."""

    def __init__(self, directory: Path) -> None:
        self.host = FakeWindows()
        self.db = directory / DB_FILENAME
        self.boot_id = WIN_BOOT
        self.booted_ns = 0
        self.driver_type: Callable[[WindowsProcessDriver], WindowsProcessDriver] = lambda d: d
        StateStore.create(self.db).close()

    def daemon(self, scenario: Scenario) -> None:
        """Run it from recovery to a crash, after which Windows closes its handles."""
        jobs = WindowsJobProbe(self.host.api, boot_id=self.boot_id)
        driver = self.driver_type(make_driver(self.host, jobs))

        async def serve(store: StateStore) -> None:
            orchestrator, _ = await recover(
                store=store,
                topology=UMA,
                driver=driver,
                sweeper=ProbeSweepSource(
                    UMA, WindowsMemoryProbe(self.host.api), jobs, commit_limited=True
                ),
                cgroups=jobs,
                specs=SPECS,
                boot_id=self.boot_id,
                config=BRIEF,
                clock=lambda: time.monotonic_ns() - self.booted_ns,
            )
            await scenario(orchestrator)

        try:
            with open_store(self.db)[0] as store:
                asyncio.run(serve(store))
        finally:
            self.host.close_all()
            self.host.own = FakeProcess(self.host.own.pid + 1, self.host.own.created + 1)

    def reboot(self) -> None:
        self.host.processes.clear()
        self.boot_id = NEXT_BOOT
        self.booted_ns = time.monotonic_ns()

    def escape(self) -> FakeProcess:
        """The main process starts one that Windows allows in no job of ours."""
        (leader,) = [p for p in self.host.processes.values() if p.exit_code is None]
        return self.host.fork(leader.pid, escapes=True, unassignable=True)

    def breached(self) -> FakeProcess:
        """A daemon that saw a process of ``hog`` escape, and crashed."""
        escaped: list[FakeProcess] = []

        async def scenario(orch: Orchestrator) -> None:
            await orch.acquire("hog", "me", workload_id="hog")
            escaped.append(self.escape())
            for _ in range(2):
                self.host.go_on(5_000)
                await orch.sweep()

        self.daemon(scenario)
        assert escaped[0].exit_code is None
        assert not self.host.workload_jobs()
        return escaped[0]

    def acknowledge(self, workload_id: str = "hog") -> Any:
        return CliRunner().invoke(
            main, ["state", "breaches", str(self.db), "--acknowledge", workload_id]
        )


@pytest.fixture
def pc(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


async def still_held(orch: Orchestrator) -> None:
    await Reaper(orch).reap_once()
    await orch.sweep()
    entry = orch.ledger.entry("hog")
    assert entry.state is S.STOPPING
    assert entry.debt("host") == 24 * GIB
    with pytest.raises(AdmissionTimeout, match="headroom 17179869184"):
        await orch.acquire("next", "you")
    with pytest.raises(AdmissionTimeout, match="headroom 17179869184"):
        await orch.reserve(20 * GIB, "you", ttl_s=60.0)


async def released(orch: Orchestrator) -> None:
    record = orch.store.get_workload("hog")
    assert record is not None
    assert record.state in (S.STOPPED, S.FAILED)
    assert orch.store.list_leases() == ()
    await orch.acquire("next", "you")


def test_a_restart_does_not_credit_a_breached_scope(pc: Machine) -> None:
    pc.breached()
    for _ in range(2):
        pc.daemon(still_held)


def test_that_the_escaped_process_ended_is_no_proof(pc: Machine) -> None:
    pc.host.exit(pc.breached().pid)
    pc.daemon(still_held)


def test_an_acknowledged_breach_is_released_by_the_next_start(pc: Machine) -> None:
    pc.host.exit(pc.breached().pid)
    pc.daemon(still_held)
    listed = CliRunner().invoke(main, ["state", "breaches", str(pc.db)])
    assert listed.output == "breached: hog (/ballast/hog)\n"
    done = pc.acknowledge()
    assert (done.exit_code, done.output) == (0, "acknowledged: hog (/ballast/hog)\n")
    pc.daemon(released)
    assert CliRunner().invoke(main, ["state", "breaches", str(pc.db)]).output == "no breaches\n"


def test_a_breach_is_acknowledged_only_while_no_daemon_runs(pc: Machine) -> None:
    pc.breached()
    with StateDirLock.acquire(pc.db.parent):
        refused = pc.acknowledge()
    assert refused.exit_code == 2
    assert "state_store_locked" in refused.output
    wrong = pc.acknowledge("next")
    assert wrong.exit_code == 2
    assert "no breach of next is recorded" in wrong.output
    pc.daemon(still_held)


def test_a_reboot_ends_what_escaped(pc: Machine) -> None:
    pc.breached()
    pc.reboot()
    pc.daemon(released)
    assert CliRunner().invoke(main, ["state", "breaches", str(pc.db)]).output == "no breaches\n"


def test_another_boot_id_alone_is_no_reboot(pc: Machine) -> None:
    """The registry or the wall clock changed; the clock since the start of Windows went on."""
    escaped = pc.breached()
    pc.boot_id = NEXT_BOOT
    for _ in range(2):
        pc.daemon(still_held)
    pc.boot_id = WIN_BOOT
    pc.daemon(still_held)
    pc.boot_id = NEXT_BOOT
    assert escaped.exit_code is None
    pc.host.exit(escaped.pid)
    assert pc.acknowledge().exit_code == 0
    pc.daemon(released)


def test_a_breach_found_by_a_stop_is_stored_at_once(pc: Machine) -> None:
    """The daemon dies in the stop, before another sweep."""
    asked = threading.Event()
    go = threading.Event()

    class Hangs(WindowsProcessDriver):
        def request_stop(self, process: ProcessIdentity) -> None:
            asked.set()
            assert go.wait(10)

    def hang(driver: WindowsProcessDriver) -> WindowsProcessDriver:
        driver.__class__ = Hangs
        return driver

    async def dies(orch: Orchestrator) -> None:
        await orch.acquire("hog", "me", workload_id="hog")
        pc.escape()
        pc.host.go_on(5_000)
        await orch.sweep()
        assert orch.store.list_breaches() == ()
        pc.host.go_on(5_000)
        orch.mark_stopping("hog", reason="test")
        stop = asyncio.ensure_future(orch.stop_workload("hog", S.STOPPED))
        while not asked.is_set():
            await asyncio.sleep(0.001)
        found = orch.store.list_breaches()
        stop.cancel()
        go.set()
        assert [b.workload_id for b in found] == ["hog"]

    pc.driver_type = hang
    pc.daemon(dies)
    pc.driver_type = lambda d: d
    pc.daemon(still_held)


def test_a_workload_without_an_escape_is_released_as_before(pc: Machine) -> None:
    async def scenario(orch: Orchestrator) -> None:
        await orch.acquire("hog", "me", workload_id="hog")
        await orch.sweep()

    pc.daemon(scenario)
    pc.daemon(released)


class LosesTheProcess(WindowsProcessDriver):
    """The launch fails after a process had escaped, so none is on record."""

    def launch(self, workload_id: str, spec: LaunchSpec) -> ProcessIdentity:
        process = super().launch(workload_id, spec)
        self.host.fork(process.pid, escapes=True, unassignable=True)  # type: ignore[attr-defined]
        self.is_drained(process)
        raise DriverError("lost it")


def test_a_breach_of_an_unrecorded_launch_is_held_too(pc: Machine) -> None:
    def lose(driver: WindowsProcessDriver) -> WindowsProcessDriver:
        driver.__class__ = LosesTheProcess
        driver.host = pc.host  # type: ignore[attr-defined]
        return driver

    async def fails(orch: Orchestrator) -> None:
        with pytest.raises(Exception, match="lost it"):
            await orch.acquire("hog", "me", workload_id="hog")

    async def held(orch: Orchestrator) -> None:
        await Reaper(orch).reap_once()
        entry = orch.ledger.entry("hog")
        assert entry.state is S.STARTING
        assert entry.debt("host") == 24 * GIB
        with pytest.raises(AdmissionTimeout, match="headroom 17179869184"):
            await orch.reserve(20 * GIB, "you", ttl_s=60.0)

    pc.driver_type = lose
    pc.daemon(fails)
    pc.driver_type = lambda d: d
    pc.daemon(held)
    pc.boot_id = NEXT_BOOT
    pc.daemon(held)
    assert pc.acknowledge().exit_code == 0
    pc.daemon(released)


def test_a_breach_that_could_not_be_stored_is_stored_by_a_later_sweep(
    pc: Machine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    keep = StateStore.record_breach

    async def scenario(orch: Orchestrator) -> None:
        await orch.acquire("hog", "me", workload_id="hog")
        pc.escape()
        with monkeypatch.context() as broken:

            def fail(*_: object) -> None:
                raise StateStoreError("disk full")

            broken.setattr(StateStore, "record_breach", fail)
            with caplog.at_level(logging.ERROR, "ballastd"):
                for _ in range(2):
                    pc.host.go_on(5_000)
                    await orch.sweep()
            assert "could not be stored: disk full" in caplog.text
            assert orch.store.list_breaches() == ()
        assert StateStore.record_breach is keep
        await orch.sweep()
        assert [b.workload_id for b in orch.store.list_breaches()] == ["hog"]

    pc.daemon(scenario)
    pc.daemon(still_held)


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE scope_breaches SET scope = '/ballast/other'",
        "UPDATE scope_breaches SET boot_id = 'junk'",
        "UPDATE workloads SET state = 'failed'; DELETE FROM leases",
    ],
)
def test_a_damaged_breach_is_never_ignored(pc: Machine, damage: str) -> None:
    pc.breached()
    with sqlite3.connect(pc.db) as conn:
        conn.executescript(damage)
    conn.close()
    with pytest.raises(StateStoreCorrupt):
        StateStore.open(pc.db)
