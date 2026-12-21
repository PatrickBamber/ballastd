"""Workload readiness probes: strict config, probe runner, STARTING -> RUNNING gating.

A workload with ``[workloads.readiness]`` must stay ``starting`` (full charge,
startup slot held) until its probe passes, fail cleanly with verified release
at ``startup_timeout_s`` otherwise, and resume probing after a daemon crash.
Probes target real loopback servers started by the tests.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ballastd.config import DaemonConfig
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    Orchestrator,
    ProbeSweepSource,
    RecoveryOutcome,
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
from tests.test_orchestrator_recovery import _starting

S = WorkloadState
POOL = "unified"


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
        ({"kind": "http", "url": "http://192.0.2.5:8000/"}, "loopback"),
        ({"kind": "http", "url": "http://example.com/"}, "loopback"),
        ({"kind": "http", "url": "http://" + "user:pw" + "@127.0.0.1:8000/"}, "credentials"),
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
        ({"kind": "tcp", "host": "192.0.2.2", "port": 80}, "loopback"),
        ({"kind": "tcp", "port": 0}, "greater than or equal"),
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
    assert "ConnectionRefused" in outcome.detail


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
        assert "vllm" in orch.status().inflight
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
        assert "ConnectionRefused" in message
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
        assert orch.is_busy("vllm")
        await until(lambda: orch.status().readiness.get("vllm", "").endswith("HTTP 503"))
        await asyncio.sleep(0.2)  # longer than FAST.recovery_ready_timeout_s
        assert orch.ledger.entry("vllm").state is S.STARTING
        assert host.is_alive(process)
        web.status = 200
        await until(lambda: orch.ledger.entry("vllm").state is S.RUNNING)
        await orch.drain()
        assert not orch.is_busy("vllm")
        assert_consistent(orch)
        store.close()

    run(scenario())
