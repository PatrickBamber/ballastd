"""Workload readiness probes: strict config, probe runner, STARTING -> RUNNING gating.

A workload with ``[workloads.readiness]`` must stay ``starting`` (startup slot
held) until its probe passes, fail cleanly with verified release
at ``startup_timeout_s`` otherwise, and resume probing after a daemon crash.
Probes target real loopback servers started by the tests.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ballastd.audit import AUDIT_LOGGER
from ballastd.config import DaemonConfig
from ballastd.errors import LeaseExpired
from ballastd.lease import Lease
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    Orchestrator,
    ProbeSweepSource,
    RecoveryOutcome,
    ShuttingDown,
    StartFailed,
    recover,
)
from ballastd.readiness import HttpReadinessProbe, TcpReadinessProbe, run_probe
from ballastd.store import DB_FILENAME, StateStore
from ballastd.store.migrations import open_store
from ballastd.workload import WorkloadSpec
from tests.test_orchestrator import assert_consistent, run
from tests.test_orchestrator_harness import (
    FAST,
    GIB,
    UMA,
    ManualClock,
    SimHost,
    make_orchestrator,
    spec,
)
from tests.test_orchestrator_recovery import _record, _starting

S = WorkloadState
POOL = "unified"


REFUSED = "TimeoutError" if sys.platform == "win32" else "ConnectionRefused"
"""Windows tries a closed port again for two seconds before it says that it is."""


class _Handler(BaseHTTPRequestHandler):
    server: _StatusServer

    def do_GET(self) -> None:
        self.server.paths.append(self.path)
        self.send_response(self.server.status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_: Any) -> None:
        pass


class _StatusServer(ThreadingHTTPServer):
    """Loopback HTTP server answering every GET with a settable status."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.status = 503
        self.paths: list[str] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1/models"


@pytest.fixture
def web() -> Iterator[_StatusServer]:
    server = _StatusServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    s = StateStore.create(tmp_path / DB_FILENAME)
    yield s
    s.close()


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def probed(name: str, probe: dict[str, Any], *, startup_timeout_s: float = 5.0) -> WorkloadSpec:
    return spec(
        name,
        {"host": 8 * GIB},
        startup_timeout_s=startup_timeout_s,
        readiness={"interval_s": 0.05, "timeout_s": 0.2, **probe},
    )


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def debt(orch: Orchestrator) -> int:
    return orch.ledger.headroom()[POOL].debt


# -- config validation ------------------------------------------------------------------


def _workload(readiness: object, **extra: object) -> dict[str, Any]:
    return {
        "name": "vllm",
        "launch": {"argv": ["/usr/bin/true"]},
        "charges": {"host": "8GiB"},
        "readiness": readiness,
        **extra,
    }


@pytest.mark.parametrize(
    ("readiness", "fragment"),
    [
        ({"kind": "http", "url": "https://127.0.0.1:8000/v1/models"}, "http://"),
        ({"kind": "http", "url": "http://203.0.113.5:8000/"}, "loopback"),
        ({"kind": "http", "url": "http://example.com/"}, "loopback"),
        ({"kind": "http", "url": "http://user" + ":pw@127.0.0.1:8000/"}, "credentials"),
        ({"kind": "http", "url": "http://127.0.0.1:8000/#x"}, "fragment"),
        ({"kind": "http", "url": "http://127.0.0.1:8000/a b"}, "control"),
        ({"kind": "http", "url": "http://127.0.0.1:8000/\x00"}, "control"),
        ({"kind": "http", "url": "http://127.0.0.1:8000/\n"}, "control"),
        ({"kind": "http", "url": "http://127.0.0.1:99999/"}, "port"),
        ({"kind": "http", "url": "file:///etc/passwd"}, "http://"),
        ({"kind": "http", "url": ""}, "non-empty"),
        (
            {"kind": "http", "url": "http://127.0.0.1/", "status_min": 300, "status_max": 200},
            "exceed",
        ),
        ({"kind": "http", "url": "http://127.0.0.1/", "status_max": 600}, "less than or equal"),
        ({"kind": "http", "url": "http://127.0.0.1/", "interval_s": 0}, "greater than or equal"),
        ({"kind": "http", "url": "http://127.0.0.1/", "timeout_s": -1}, "greater than or equal"),
        ({"kind": "http", "url": "http://127.0.0.1/", "timeout_s": "2"}, "valid number"),
        ({"kind": "http", "url": "http://127.0.0.1/", "interval_s": 301}, "less than or equal"),
        ({"kind": "http", "url": "http://127.0.0.1/", "command": "curl x"}, "Extra inputs"),
        ({"kind": "tcp", "host": "198.51.100.2", "port": 80}, "loopback"),
        ({"kind": "tcp", "port": 0}, "greater than or equal"),
        ({"kind": "http", "url": "http://127.0.0.1:0/health"}, "must be 1-65535"),
        ({"kind": "http", "url": "http://127.0.0.1/caf\u00e9"}, "ASCII"),
        ({"kind": "tcp", "port": 8000.0}, "valid integer"),
        ({"kind": "tcp"}, "port"),
        ({"kind": "exec", "argv": ["curl"]}, "tag"),
        ({"url": "http://127.0.0.1/"}, "discriminator"),
        ("http://127.0.0.1:8000/", "valid dictionary"),
    ],
)
def test_invalid_readiness_configs_are_rejected(readiness: object, fragment: str) -> None:
    with pytest.raises(ValidationError) as info:
        WorkloadSpec.model_validate(_workload(readiness))
    assert fragment in str(info.value)


def test_probe_timing_must_fit_startup_timeout() -> None:
    probe = {"kind": "tcp", "port": 8000, "interval_s": 5.0}
    with pytest.raises(ValidationError, match="shorter than startup_timeout_s"):
        WorkloadSpec.model_validate(_workload(probe, startup_timeout_s=5.0))
    assert WorkloadSpec.model_validate(_workload(probe, startup_timeout_s=5.1)).readiness


def test_valid_probes_load_from_toml_config(tmp_path: Path) -> None:
    from ballastd.config import load_config  # noqa: PLC0415

    path = tmp_path / "ballastd.toml"
    path.write_text(
        'state_dir = "state"\n[topology]\n'
        '[[topology.pools]]\nid = "unified"\nkind = "unified"\n'
        'capacity_bytes = "64GiB"\nfloor_bytes = "4GiB"\n'
        '[[topology.domains]]\nid = "host"\nkind = "host"\npool = "unified"\n'
        '[[workloads]]\nname = "vllm"\ncharges = { host = "8GiB" }\nstartup_timeout_s = 600\n'
        '[workloads.launch]\nargv = ["vllm/vllm-openai:latest"]\n'
        '[workloads.readiness]\nkind = "http"\nurl = "http://127.0.0.1:8000/v1/models"\n'
        '[[workloads]]\nname = "llama"\ncharges = { host = "8GiB" }\n'
        '[workloads.launch]\nargv = ["/usr/bin/llama-server"]\n'
        '[workloads.readiness]\nkind = "tcp"\nhost = "::1"\nport = 8081\n'
        '[[workloads]]\nname = "plain"\ncharges = { host = "1GiB" }\n'
        '[workloads.launch]\nargv = ["/usr/bin/true"]\n'
    )
    config = load_config(path)
    vllm, llama, plain = config.workloads
    assert isinstance(vllm.readiness, HttpReadinessProbe)
    assert (vllm.readiness.status_min, vllm.readiness.status_max) == (200, 299)
    assert (vllm.readiness.interval_s, vllm.readiness.timeout_s) == (2.0, 2.0)
    assert isinstance(llama.readiness, TcpReadinessProbe)
    assert llama.readiness.target == "tcp://[::1]:8081"
    assert plain.readiness is None  # backward compatible: no probe
    assert DaemonConfig.model_validate(config.model_dump()) == config  # round-trips


# -- probe runner ---------------------------------------------------------------------------


def test_http_probe_status_range_and_unreachable(web: _StatusServer) -> None:
    probe = HttpReadinessProbe.model_validate({"kind": "http", "url": web.url + "?q=1"})
    assert run_probe(probe, 1.0).detail == "HTTP 503"
    assert not run_probe(probe, 1.0).ready
    web.status = 200
    assert run_probe(probe, 1.0).ready
    assert web.paths[-1] == "/v1/models?q=1"
    web.status = 302  # redirects are never followed: not ready
    assert not run_probe(probe, 1.0).ready
    custom = probe.model_copy(update={"status_min": 300, "status_max": 399})
    assert run_probe(HttpReadinessProbe.model_validate(custom.model_dump()), 1.0).ready
    gone = HttpReadinessProbe.model_validate(
        {"kind": "http", "url": f"http://127.0.0.1:{closed_port()}/"}
    )
    outcome = run_probe(gone, 1.0)
    assert not outcome.ready
    assert REFUSED in outcome.detail


def test_tcp_probe(web: _StatusServer) -> None:
    up = TcpReadinessProbe.model_validate({"kind": "tcp", "port": web.server_address[1]})
    assert run_probe(up, 1.0).ready
    down = TcpReadinessProbe.model_validate({"kind": "tcp", "port": closed_port()})
    assert not run_probe(down, 1.0).ready


# -- STARTING -> RUNNING gating -------------------------------------------------------------


def test_stays_starting_until_probe_passes(store: StateStore, web: _StatusServer) -> None:
    host = SimHost(UMA)
    orch = make_orchestrator(
        host, store, [probed("vllm", {"kind": "http", "url": web.url})], clock=ManualClock()
    )

    async def scenario() -> None:
        task = asyncio.create_task(orch.acquire("vllm", "agent", workload_id="vllm"))
        await until(lambda: orch.status().readiness.get("vllm", "").endswith("HTTP 503"))
        for _ in range(5):  # several failed probes later, still STARTING with full charge
            await asyncio.sleep(0.06)
            assert not task.done()
            assert orch.ledger.entry("vllm").state is S.STARTING
            assert orch.status().starting[POOL] == ("vllm",)
            assert debt(orch) == 8 * GIB
            lease = store.get_lease_by_workload("vllm")
            assert lease is not None
            assert lease.process is not None  # launched and bound, just not ready
        assert "vllm" not in orch.status().inflight  # launched: stoppable while it probes
        assert not orch.is_busy("vllm")
        web.status = 200
        result = await asyncio.wait_for(task, 5)
        assert result.workload_id == "vllm"
        assert orch.ledger.entry("vllm").state is S.RUNNING
        assert orch.status().readiness == {}
        assert orch.status().starting[POOL] == ()
        assert web.paths
        assert all(p == "/v1/models" for p in web.paths)
        assert_consistent(orch)

    run(scenario())


def test_unreachable_probe_fails_at_startup_timeout_and_releases(store: StateStore) -> None:
    host = SimHost(UMA)
    url = f"http://127.0.0.1:{closed_port()}/health"
    orch = make_orchestrator(
        host,
        store,
        [probed("vllm", {"kind": "http", "url": url}, startup_timeout_s=0.6)],
        clock=ManualClock(),
    )

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        began = loop.time()
        with pytest.raises(StartFailed) as info:
            await orch.acquire("vllm", "agent", workload_id="vllm")
        assert loop.time() - began >= 0.6
        message = str(info.value)
        assert "not ready within 0.6s" in message
        assert f"readiness probe {url}" in message
        assert REFUSED in message
        record = store.get_workload("vllm")
        assert record is not None
        assert record.state is S.FAILED
        assert store.get_lease_by_workload("vllm") is None
        assert not host.is_alive(host.process_of("vllm"))  # the process was stopped
        assert debt(orch) == 0  # charge released after verified release
        assert orch.status().starting[POOL] == ()
        assert orch.status().readiness == {}
        assert_consistent(orch)

    run(scenario())


def test_probe_stuck_on_503_reports_last_status(store: StateStore, web: _StatusServer) -> None:
    host = SimHost(UMA)
    specs = [probed("vllm", {"kind": "http", "url": web.url}, startup_timeout_s=0.4)]
    orch = make_orchestrator(host, store, specs, clock=ManualClock())

    async def scenario() -> None:
        with pytest.raises(StartFailed, match="HTTP 503"):
            await orch.acquire("vllm", "agent", workload_id="vllm")
        assert debt(orch) == 0
        assert_consistent(orch)

    run(scenario())


def test_process_exit_while_probing_fails_fast(store: StateStore, web: _StatusServer) -> None:
    host = SimHost(UMA)
    orch = make_orchestrator(
        host, store, [probed("vllm", {"kind": "http", "url": web.url}, startup_timeout_s=30)]
    )

    async def scenario() -> None:
        task = asyncio.create_task(orch.acquire("vllm", "agent", workload_id="vllm"))
        await until(lambda: "vllm" in orch.status().readiness)
        host.crash_process(host.process_of("vllm"))
        with pytest.raises(StartFailed, match="process exited before becoming ready"):
            await asyncio.wait_for(task, 5)
        record = store.get_workload("vllm")
        assert record is not None
        assert record.state is S.FAILED
        assert debt(orch) == 0
        assert_consistent(orch)

    run(scenario())


def test_tcp_probe_gates_running(store: StateStore) -> None:
    host = SimHost(UMA)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = int(listener.getsockname()[1])
    orch = make_orchestrator(host, store, [probed("llama", {"kind": "tcp", "port": port})])

    async def scenario() -> None:
        task = asyncio.create_task(orch.acquire("llama", "agent", workload_id="llama"))
        await until(lambda: "llama" in orch.status().readiness)
        assert orch.ledger.entry("llama").state is S.STARTING
        listener.listen()
        await asyncio.wait_for(task, 5)
        assert orch.ledger.entry("llama").state is S.RUNNING

    try:
        run(scenario())
    finally:
        listener.close()


def test_only_successful_probed_starts_are_timed(store: StateStore) -> None:
    host = SimHost(UMA)
    clock = ManualClock()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    tcp = {"kind": "tcp", "port": int(listener.getsockname()[1])}
    closed = {"kind": "tcp", "port": closed_port()}
    specs = [
        probed("llama", tcp, startup_timeout_s=1000),
        probed("broken", closed, startup_timeout_s=0.5),
        spec("plain", {"host": GIB}),
    ]
    orch = make_orchestrator(host, store, specs, clock=clock)

    async def scenario() -> None:
        await orch.acquire("plain", "agent")
        task = asyncio.create_task(orch.acquire("broken", "agent", workload_id="broken"))
        await until(lambda: "broken" in orch.status().readiness)
        clock.advance(1)
        with pytest.raises(StartFailed):
            await task
        task = asyncio.create_task(orch.acquire("llama", "agent", workload_id="llama"))
        await until(lambda: "llama" in orch.status().readiness)
        clock.advance(90)
        listener.listen()
        await asyncio.wait_for(task, 5)

    try:
        run(scenario())
    finally:
        listener.close()
    (taken,) = store.start_times("llama")
    assert 90 <= taken / 1e9 < 91
    assert store.start_times("broken") == ()
    assert store.start_times("plain") == ()


def test_workloads_without_probe_are_running_at_once(store: StateStore) -> None:
    host = SimHost(UMA)
    orch = make_orchestrator(host, store, [spec("plain", {"host": GIB})])

    async def scenario() -> None:
        result = await orch.acquire("plain", "agent", workload_id="plain")
        assert result.lease.process is not None
        assert orch.ledger.entry("plain").state is S.RUNNING
        assert orch.status().readiness == {}

    run(scenario())


# -- crash recovery ---------------------------------------------------------------------------


def test_recovery_resumes_probing_a_surviving_starting_workload(
    tmp_path: Path, web: _StatusServer
) -> None:
    host = SimHost(UMA)
    path = tmp_path / DB_FILENAME
    specs = [probed("vllm", {"kind": "http", "url": web.url}, startup_timeout_s=30)]
    first = StateStore.create(path)
    process = host.launch("vllm", specs[0].launch)
    host.usage["vllm"] = {"host": 2 * GIB}
    _starting(first, "vllm", process)  # crashed after launch+bind, before readiness
    first.close()

    async def scenario() -> None:
        store, migration = open_store(path)
        orch, report = await recover(
            store=store,
            topology=host.topology,
            driver=host,
            sweeper=ProbeSweepSource(host.topology, host.probe, host.probe, host.probe),
            cgroups=host.probe,
            specs=specs,
            boot_id=host.boot_id,
            config=FAST,
            clock=ManualClock(10),
            expected_cgroup=lambda wid: f"/ballast.slice/{wid}.scope",
            migration=migration,
        )
        # Serving is not blocked on the slow start: recovery returns with it STARTING.
        assert report.outcome("vllm") is RecoveryOutcome.RESUMED
        assert orch.ledger.entry("vllm").state is S.STARTING
        assert not orch.is_busy("vllm")  # stoppable, but held: STARTING, nothing measured
        assert debt(orch) == 2 * GIB
        await until(lambda: orch.status().readiness.get("vllm", "").endswith("HTTP 503"))
        await asyncio.sleep(0.2)  # longer than FAST.recovery_ready_timeout_s
        assert orch.ledger.entry("vllm").state is S.STARTING
        assert host.is_alive(process)
        web.status = 200
        await until(lambda: orch.ledger.entry("vllm").state is S.RUNNING)
        await orch.drain()
        assert not orch.is_busy("vllm")
        assert_consistent(orch)
        assert store.start_times("vllm") == ()  # how long it took since the restart is no time
        store.close()

    run(scenario())


# -- review regressions: probing must never block stop/release/drain/shutdown ----------------


def _probing_orchestrator(
    store: StateStore, *, clock: ManualClock | None = None, **spec_extra: Any
) -> tuple[SimHost, Orchestrator]:
    """A workload whose probe never passes (closed port) and a long startup budget."""
    host = SimHost(UMA)
    url = f"http://127.0.0.1:{closed_port()}/health"
    workload = probed("vllm", {"kind": "http", "url": url}, startup_timeout_s=30)
    if spec_extra:
        workload = WorkloadSpec.model_validate({**workload.model_dump(), **spec_extra})
    return host, make_orchestrator(host, store, [workload], clock=clock or ManualClock())


async def _start_probing(orch: Orchestrator) -> asyncio.Task[Any]:
    task = asyncio.create_task(orch.acquire("vllm", "agent", workload_id="vllm"))
    await until(lambda: "vllm" in orch.status().readiness)
    assert orch.ledger.entry("vllm").state is S.STARTING
    return task


def _assert_released(orch: Orchestrator, host: SimHost, final: WorkloadState) -> None:
    record = orch.store.get_workload("vllm")
    assert record is not None
    assert record.state is final
    assert orch.store.get_lease_by_workload("vllm") is None
    assert not host.is_alive(host.process_of("vllm"))
    assert debt(orch) == 0
    assert orch.status().starting[POOL] == ()
    assert_consistent(orch)


@pytest.mark.parametrize("how", ["operator_stop", "owner_release", "drain"])
def test_probing_workload_can_be_stopped_released_and_drained(store: StateStore, how: str) -> None:
    host, orch = _probing_orchestrator(store)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        task = await _start_probing(orch)
        began = loop.time()
        if how == "operator_stop":
            stop = orch.begin_reap("vllm", S.STOPPED, reason="operator_stop")
            assert stop is not None  # was None (WorkloadBusy, HTTP 409) while probing
            assert await stop
        elif how == "owner_release":
            lease = orch.store.get_lease_by_workload("vllm")
            assert lease is not None
            record = await orch.release(lease.lease_id, "agent")  # was WorkloadBusy
            assert record.state is S.STOPPED
        else:
            report = await orch.drain_all()
            assert report.ok, report.errors  # was workload_busy "still starting"
            assert report.stopped_workloads == ("vllm",)
        with pytest.raises(StartFailed, match="stopped before it became ready"):
            await asyncio.wait_for(task, 5)
        assert loop.time() - began < 1.0  # not the 30 s startup budget
        _assert_released(orch, host, S.STOPPED)

    run(scenario())


def test_shutdown_while_probing_leaves_it_starting_and_next_start_resumes(
    tmp_path: Path, web: _StatusServer
) -> None:
    host = SimHost(UMA)
    path = tmp_path / DB_FILENAME
    specs = [probed("vllm", {"kind": "http", "url": web.url}, startup_timeout_s=30)]

    async def first_daemon() -> None:
        store = StateStore.create(path)
        orch = make_orchestrator(host, store, specs, clock=ManualClock())
        task = asyncio.create_task(orch.acquire("vllm", "agent", workload_id="vllm"))
        await until(lambda: "vllm" in orch.status().readiness)
        orch.begin_shutdown()
        began = time.monotonic()
        await asyncio.wait_for(orch.drain(), 2)  # was: blocked for the full startup budget
        assert time.monotonic() - began < 1.0
        with pytest.raises(ShuttingDown):
            await task
        assert orch.ledger.entry("vllm").state is S.STARTING  # never killed by a shutdown
        assert host.is_alive(host.process_of("vllm"))
        store.close()

    run(first_daemon())
    web.status = 200

    async def second_daemon() -> None:
        orch, report = await _recover(host, path, specs, ManualClock(10))
        assert report.outcome("vllm") is RecoveryOutcome.RESUMED
        await until(lambda: orch.ledger.entry("vllm").state is S.RUNNING)
        assert_consistent(orch)
        await orch.drain()
        orch.store.close()

    run(second_daemon())


def test_shutdown_never_kills_a_resumed_workload(tmp_path: Path) -> None:
    host = SimHost(UMA)
    path = tmp_path / DB_FILENAME
    url = f"http://127.0.0.1:{closed_port()}/health"
    specs = [probed("vllm", {"kind": "http", "url": url}, startup_timeout_s=30)]
    first = StateStore.create(path)
    process = host.launch("vllm", specs[0].launch)
    _starting(first, "vllm", process)
    first.close()

    async def scenario() -> None:
        orch, report = await _recover(host, path, specs, ManualClock(10))
        assert report.outcome("vllm") is RecoveryOutcome.RESUMED
        await until(lambda: "vllm" in orch.status().readiness)
        orch.begin_shutdown()
        await asyncio.wait_for(orch.drain(), 2)
        assert orch.ledger.entry("vllm").state is S.STARTING
        assert host.is_alive(process)
        orch.store.close()

    run(scenario())


async def _recover(
    host: SimHost, path: Path, specs: list[WorkloadSpec], clock: ManualClock
) -> tuple[Orchestrator, Any]:
    store, migration = open_store(path)
    return await recover(
        store=store,
        topology=host.topology,
        driver=host,
        sweeper=ProbeSweepSource(host.topology, host.probe, host.probe, host.probe),
        cgroups=host.probe,
        specs=specs,
        boot_id=host.boot_id,
        config=FAST,
        clock=clock,
        expected_cgroup=lambda wid: f"/ballast.slice/{wid}.scope",
        migration=migration,
    )


def test_lease_expiry_while_probing_stops_it_at_once(
    store: StateStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    clock = ManualClock()
    host, orch = _probing_orchestrator(store, clock=clock)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(orch.acquire("vllm", "agent", workload_id="vllm", ttl_s=10.0))
        await until(lambda: "vllm" in orch.status().readiness)
        began = loop.time()
        clock.advance(11)  # the lease's TTL passes while the probe still fails
        with pytest.raises(LeaseExpired):  # was StartFailed/FAILED after startup_timeout_s
            await asyncio.wait_for(task, 5)
        assert loop.time() - began < 1.0
        _assert_released(orch, host, S.STOPPED)

    run(scenario())
    expired = [r.audit for r in caplog.records if r.audit["event"] == "lease.expire"]  # type: ignore[attr-defined]
    assert [e["reason"] for e in expired] == ["expired_while_starting"]


def test_recovery_stops_a_starting_workload_whose_lease_expired(tmp_path: Path) -> None:
    host = SimHost(UMA)
    path = tmp_path / DB_FILENAME
    url = f"http://127.0.0.1:{closed_port()}/health"
    specs = [probed("vllm", {"kind": "http", "url": url}, startup_timeout_s=30)]
    first = StateStore.create(path)
    process = host.launch("vllm", specs[0].launch)
    first.insert_workload(_record("vllm"))
    first.reserve_workload(
        "vllm",
        Lease(
            lease_id="lease-vllm",
            workload_id="vllm",
            owner="agent",
            created_at_ns=1,
            armed_at_ns=1,
            ttl_s=60.0,
        ),
        now_ns=2,
    )
    first.transition_workload("vllm", S.STARTING, now_ns=3)
    first.bind_lease("lease-vllm", owner="agent", process=process)
    first.close()

    async def scenario() -> None:
        # The daemon comes back 1000 s later: the 60 s lease is long gone.
        orch, report = await _recover(host, path, specs, ManualClock(10**12))
        assert report.outcome("vllm") is RecoveryOutcome.STOPPED  # was readiness_resumed
        assert orch.status().readiness == {}
        _assert_released(orch, host, S.STOPPED)
        orch.store.close()

    run(scenario())


# -- review regressions: the HTTP probe reads only the status line, within timeout_s ----------


def _raw_server(script: Callable[[socket.socket], None]) -> tuple[int, threading.Thread]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = int(listener.getsockname()[1])

    def serve() -> None:
        conn, _ = listener.accept()
        with conn, listener:
            conn.recv(4096)
            script(conn)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, thread


def _http_probe(port: int, timeout_s: float = 1.0) -> HttpReadinessProbe:
    return HttpReadinessProbe.model_validate(
        {"kind": "http", "url": f"http://127.0.0.1:{port}/v1/models", "timeout_s": timeout_s}
    )


def test_streaming_200_is_ready_without_reading_the_body() -> None:
    def stream(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n")
        time.sleep(2)  # the stream stays open

    port, thread = _raw_server(stream)
    began = time.monotonic()
    outcome = run_probe(_http_probe(port), 1.0)
    assert outcome.ready, outcome.detail  # was: TimeoutError reading the body
    assert outcome.detail == "HTTP 200"
    assert time.monotonic() - began < 0.5
    thread.join(3)


def test_trickling_peer_cannot_outlast_timeout_s() -> None:
    def trickle(conn: socket.socket) -> None:
        for byte in b"HTTP/1.1 200 OK\r\n\r\n":
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                return
            time.sleep(0.05)

    port, thread = _raw_server(trickle)
    began = time.monotonic()
    outcome = run_probe(_http_probe(port, 0.2), 0.2)
    assert not outcome.ready
    assert "timed out" in outcome.detail
    assert time.monotonic() - began < 0.5  # one overall deadline, not per recv
    thread.join(3)


@pytest.mark.parametrize(
    ("reply", "fragment"),
    [
        (b"garbage\r\n", "malformed HTTP status line"),
        (b"", "closed before the status line"),
        (b"HTTP/1.1 503 Service Unavailable\r\n", "HTTP 503"),
    ],
)
def test_bad_or_failing_status_lines_are_not_ready(reply: bytes, fragment: str) -> None:
    port, thread = _raw_server(lambda conn: conn.sendall(reply))
    outcome = run_probe(_http_probe(port), 1.0)
    assert not outcome.ready
    assert fragment in outcome.detail
    thread.join(3)
