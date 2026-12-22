"""``ballast lease acquire|renew|release|list`` and readiness, end to end.

The end-to-end tests spawn a REAL ``ballast serve --demo`` daemon (see
``tests/test_e2e_daemon.py``) whose workloads are small loopback HTTP servers
answering 503 until a flag file exists, so readiness gating, standing leases,
CLI exit codes, ``--json`` and the daemon's audit log (its stderr, i.e.
journald under systemd) are all checked against real processes.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click
import pytest
from click.core import ParameterSource
from click.testing import CliRunner

from ballastd.api.schemas import AcquireRequest, ProfileView
from ballastd.cli import _fit_acquire_timeout, default_cli_owner, main
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.mcp.backends import RemoteBackend
from tests.test_e2e_daemon import (
    BALLAST,
    GIB,
    Daemon,
    ballast,
    free_port,
    marked_pids,
    pid_alive,
    wait_for,
)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not Path("/proc/self/stat").exists(),
    reason="end-to-end suite needs Linux /proc",
)

_SERVER = (
    "import http.server, os, sys\n"
    "port, flag = int(sys.argv[1]), sys.argv[2]\n"
    "class H(http.server.BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        self.send_response(200 if os.path.exists(flag) else 503)\n"
    "        self.send_header('Content-Length', '0')\n"
    "        self.end_headers()\n"
    "    def log_message(self, *a):\n"
    "        pass\n"
    "http.server.HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
)


def _web(name: str, port: int, flag: Path, marker: str, *, startup_timeout_s: float) -> str:
    argv = [sys.executable, "-c", _SERVER, str(port), str(flag), marker, f"{marker}-{name}"]
    return (
        f'[[workloads]]\nname = "{name}"\ncharges = {{ host = "8GiB" }}\n'
        f"stop_grace_s = 5.0\nstartup_timeout_s = {startup_timeout_s}\n"
        f"[workloads.launch]\nargv = {json.dumps(argv)}\n"
        f'[workloads.readiness]\nkind = "http"\nurl = "http://127.0.0.1:{port}/v1/models"\n'
        "interval_s = 0.1\ntimeout_s = 0.5\n"
    )


def write_config(directory: Path, marker: str) -> Path:
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)", marker]
    text = (
        'state_dir = "state"\n'
        "[daemon]\n"
        'driver = "demo"\n'
        "sweep_interval_s = 0.2\n"
        "reap_interval_s = 0.5\n"
        "admission_timeout_s = 15.0\n"
        "[topology]\n"
        '[[topology.pools]]\nid = "unified"\nkind = "unified"\n'
        'capacity_bytes = "64GiB"\nfloor_bytes = "4GiB"\n'
        '[[topology.domains]]\nid = "host"\nkind = "host"\npool = "unified"\n'
        '[[workloads]]\nname = "alpha"\ncharges = { host = "20GiB" }\n'
        "stop_grace_s = 5.0\nstartup_timeout_s = 10.0\nttl_s = 3600\n"
        f"[workloads.launch]\nargv = {json.dumps(sleeper)}\n"
        + _web("slowweb", free_port(), directory / "ready", marker, startup_timeout_s=60)
        + _web("deadweb", free_port(), directory / "never", marker, startup_timeout_s=2)
    )
    path = directory / "ballastd.toml"
    path.write_text(text)
    return path


@pytest.fixture
def marker() -> Iterator[str]:
    import os  # noqa: PLC0415
    import signal  # noqa: PLC0415
    import uuid  # noqa: PLC0415
    from contextlib import suppress  # noqa: PLC0415

    tag = f"ballast-e2e-{uuid.uuid4().hex}"
    yield tag
    for pid in marked_pids(tag):
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
def daemon(tmp_path: Path, marker: str) -> Iterator[Daemon]:
    d = Daemon(tmp_path, write_config(tmp_path, marker))
    d.start()
    yield d
    d.stop()


def cli(daemon: Daemon, *args: str) -> subprocess.CompletedProcess[str]:
    return ballast(*args, "--url", daemon.url)


def as_json(result: subprocess.CompletedProcess[str]) -> Any:
    return json.loads(result.stdout)


def workload_state(daemon: Daemon, spec: str) -> dict[str, Any] | None:
    status = daemon.client().call("GET", "/status")
    found = [w for w in status["workloads"] if w["spec_name"] == spec]
    return found[0] if found else None


# -- unit: owner and client timeout ----------------------------------------------------------


def test_default_owner_is_a_valid_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USER", "Ada Lovelace")
    monkeypatch.setenv("LOGNAME", "Ada Lovelace")
    assert default_cli_owner() == "cli-ada-lovelace"
    monkeypatch.setattr("getpass.getuser", lambda: "../")
    assert default_cli_owner() == "cli"


class _StubClient:
    def __init__(self, profiles: object) -> None:
        self.timeout = 600.0
        self.profiles = profiles

    def call(self, method: str, path: str, body: object = None) -> object:
        assert (method, path) == ("GET", "/profiles")
        if isinstance(self.profiles, Exception):
            raise self.profiles
        return self.profiles


@pytest.mark.parametrize(
    ("source", "profiles", "expected"),
    [
        (ParameterSource.DEFAULT, [{"name": "vllm", "acquire_timeout_s": 900.0}], 900.0),
        (ParameterSource.DEFAULT, [{"name": "vllm", "acquire_timeout_s": 60.0}], 600.0),
        (ParameterSource.DEFAULT, [{"name": "other", "acquire_timeout_s": 900.0}], 600.0),
        (ParameterSource.DEFAULT, [{"name": "vllm"}], 600.0),  # older daemon
        (ParameterSource.DEFAULT, DaemonUnreachable("down"), 600.0),
        (ParameterSource.COMMANDLINE, [{"name": "vllm", "acquire_timeout_s": 900.0}], 600.0),
    ],
)
def test_acquire_timeout_follows_profile_unless_explicit(
    source: ParameterSource, profiles: object, expected: float
) -> None:
    client = _StubClient(profiles)
    ctx = click.Context(main)
    ctx.set_parameter_source("timeout", source)
    with ctx:
        _fit_acquire_timeout(client, "vllm")  # type: ignore[arg-type]
    assert client.timeout == expected


@pytest.mark.parametrize("ttl", ["0", "-5", "forever", "nan", "inf"])
def test_invalid_ttl_is_rejected_before_any_request(ttl: str) -> None:
    result = CliRunner().invoke(
        main, ["lease", "acquire", "alpha", "--ttl", ttl, "--url", "http://127.0.0.1:9"]
    )
    assert result.exit_code == 2
    assert "--ttl" in result.output


def test_lease_group_help_documents_standing_leases() -> None:
    result = CliRunner().invoke(main, ["lease", "acquire", "--help"])
    assert result.exit_code == 0
    assert "--ttl never --idle-ttl never" in " ".join(result.output.split())
    assert "SECONDS|never" in result.output


def test_unreachable_daemon_exits_3() -> None:
    url = f"http://127.0.0.1:{free_port()}"
    for args in (
        ["lease", "list", "--json"],
        ["lease", "acquire", "alpha", "--json"],
        ["lease", "renew", "lease-x", "--json"],
        ["lease", "release", "lease-x", "--json"],
    ):
        result = CliRunner().invoke(main, [*args, "--url", url])
        assert result.exit_code == 3, (args, result.output)
        assert json.loads(result.output.splitlines()[0])["error"]["code"] == "daemon_unreachable"


# -- end to end ---------------------------------------------------------------------------------


@linux_only
def test_standing_lease_waits_for_readiness(daemon: Daemon, marker: str) -> None:
    acquiring = subprocess.Popen(  # noqa: S603 - our own CLI
        [*BALLAST, "lease", "acquire", "slowweb", "--url", daemon.url, "--json",
         "--ttl", "never", "--idle-ttl", "never"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )  # fmt: skip
    try:
        # Launched, but the endpoint answers 503: STARTING, with the probe result visible.
        wait_for(
            lambda: "HTTP 503" in str((workload_state(daemon, "slowweb") or {}).get("readiness")),
            20,
            "slowweb probing",
        )
        state = workload_state(daemon, "slowweb")
        assert state is not None
        assert state["state"] == "starting"
        status = daemon.client().call("GET", "/status")
        assert status["starting"]["unified"] == [state["workload_id"]]
        assert status["pools"][0]["debt_bytes"] == 8 * GIB  # full charge while starting
        human = cli(daemon, "status")
        assert "starting" in human.stdout
        assert "readiness: readiness probe http://127.0.0.1:" in human.stdout
        assert acquiring.poll() is None  # the CLI is still waiting

        (daemon.directory / "ready").touch()
        out, err = acquiring.communicate(timeout=30)
    finally:
        if acquiring.poll() is None:
            acquiring.kill()
    assert acquiring.returncode == 0, err
    acquired = json.loads(out)
    lease = acquired["lease"]
    assert lease["state"] == "running"
    assert lease["ttl_s"] is None
    assert lease["idle_ttl_s"] is None
    assert lease["expires_in_s"] is None
    assert lease["owner"] == default_cli_owner()
    running = workload_state(daemon, "slowweb")
    assert running is not None
    assert running["state"] == "running"
    assert running["readiness"] is None
    _list_renew_release(daemon, marker, acquired)


def _list_renew_release(daemon: Daemon, marker: str, acquired: dict[str, Any]) -> None:
    lid = acquired["lease"]["lease_id"]
    listed = cli(daemon, "lease", "list", "--json")
    assert listed.returncode == 0, listed.stderr
    assert [x["lease_id"] for x in as_json(listed)] == [lid]
    human = cli(daemon, "lease", "list")
    assert lid in human.stdout
    assert "expires_in=never" in human.stdout

    renewed = cli(daemon, "lease", "renew", lid, "--json")
    assert renewed.returncode == 0, renewed.stderr
    assert as_json(renewed)["expires_in_s"] is None

    wrong = cli(daemon, "lease", "release", lid, "--owner", "someone-else", "--json")
    assert wrong.returncode == 4
    assert as_json(wrong)["error"]["code"] == "lease_owner_mismatch"

    released = cli(daemon, "lease", "release", lid, "--json")
    assert released.returncode == 0, released.stderr
    assert as_json(released)["state"] == "stopped"
    wait_for(
        lambda: not [p for p in marked_pids(f"{marker}-slowweb") if pid_alive(p)], 10, "stopped"
    )

    log = daemon.log()
    wid = acquired["workload_id"]
    owner = default_cli_owner()
    for line in (
        f"event=lease.acquire lease_id={lid} workload_id={wid} spec=slowweb owner={owner} "
        "mode=new ttl_s=- idle_ttl_s=-",
        f"event=workload.starting workload_id={wid} spec=slowweb",
        f"event=workload.ready workload_id={wid} spec=slowweb",
        f"event=lease.renew lease_id={lid}",
        f"event=lease.release lease_id={lid} workload_id={wid} owner={owner} state=running",
        f"event=workload.stopped workload_id={wid}",
    ):
        assert line in log, line
    assert "readiness=http://127.0.0.1:" in log
    assert "release=verified" in log
    ready_line = next(x for x in log.splitlines() if "event=workload.ready" in x)
    elapsed = float(ready_line.split("elapsed_s=")[1].split()[0])
    assert elapsed > 0


@linux_only
def test_finite_ttl_profile_default_and_errors(daemon: Daemon) -> None:
    finite = cli(daemon, "lease", "acquire", "alpha", "--owner", "tester", "--ttl", "30", "--json")
    assert finite.returncode == 0, finite.stderr
    lease = as_json(finite)["lease"]
    assert lease["ttl_s"] == 30
    assert 0 < lease["expires_in_s"] <= 30
    assert lease["owner"] == "tester"

    default = cli(daemon, "lease", "acquire", "alpha", "--owner", "tester")
    assert default.returncode == 0, default.stderr
    assert "state=running owner=tester expires_in=" in default.stdout
    assert "expires_in=never" not in default.stdout  # the profile's ttl_s = 3600 applies

    never = cli(daemon, "lease", "acquire", "alpha", "--ttl", "never", "--json")
    assert never.returncode == 0, never.stderr
    assert as_json(never)["lease"]["expires_in_s"] is None  # overrides the profile default

    unknown = cli(daemon, "lease", "acquire", "nosuch", "--json")
    assert unknown.returncode == 4
    assert as_json(unknown)["error"]["code"] == "unknown_spec"
    missing = cli(daemon, "lease", "renew", "lease-missing", "--json")
    assert missing.returncode == 4
    gone = cli(daemon, "lease", "release", "lease-missing")
    assert gone.returncode == 4
    assert gone.stderr.startswith("unknown_lease")

    bad = daemon.client().request(
        "POST", "/leases", {"workload": "alpha", "owner": "x", "ttl_s": "forever"}
    )
    assert bad.status == 422
    profiles = {p["name"]: p for p in daemon.client().call("GET", "/profiles")}
    assert profiles["slowweb"]["readiness"]["url"].endswith("/v1/models")
    assert profiles["slowweb"]["acquire_timeout_s"] > 60  # covers startup_timeout_s
    assert profiles["alpha"]["readiness"] is None


@linux_only
def test_never_ready_workload_fails_and_releases(daemon: Daemon, marker: str) -> None:
    failed = cli(daemon, "lease", "acquire", "deadweb", "--json")
    assert failed.returncode == 6, failed.stderr  # 502 start_failed
    error = as_json(failed)["error"]
    assert error["code"] == "start_failed"
    assert "not ready within 2s" in error["message"]
    assert "HTTP 503" in error["message"]
    wait_for(
        lambda: not [p for p in marked_pids(f"{marker}-deadweb") if pid_alive(p)], 10, "stopped"
    )
    status = daemon.client().call("GET", "/status")
    assert status["pools"][0]["debt_bytes"] == 0
    assert status["workloads"] == [] == status["leases"]
    log = daemon.log()
    assert "event=workload.start_failed" in log
    assert 'reason="not ready within 2s (readiness probe http://127.0.0.1:' in log
    failed_line = next(x for x in log.splitlines() if "event=workload.failed" in x)
    assert "launched=true release=verified" in failed_line


# -- review regressions: timeouts and the --json envelope ------------------------------------


@pytest.mark.parametrize("flag", ["--ttl", "--idle-ttl"])
@pytest.mark.parametrize("value", ["0", "abc"])
def test_invalid_timer_keeps_the_json_error_envelope(flag: str, value: str) -> None:
    result = CliRunner().invoke(
        main, ["lease", "acquire", "alpha", flag, value, "--json", "--url", "http://127.0.0.1:9"]
    )
    assert result.exit_code == 2
    error = json.loads(result.stdout.splitlines()[0])["error"]  # was: empty stdout
    assert error["code"] == "invalid_argument"
    assert flag in error["message"]


def test_client_timeout_can_be_set_per_call() -> None:
    import threading  # noqa: PLC0415
    import time  # noqa: PLC0415
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: PLC0415

    class Slow(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(0.5)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = BallastClient(f"http://127.0.0.1:{server.server_address[1]}", timeout=0.2)
        with pytest.raises(DaemonUnreachable):
            client.call("GET", "/slow")
        assert client.call("GET", "/slow", timeout=5.0) == {}
        assert client.timeout == 0.2  # never mutated: safe across concurrent MCP calls
        with pytest.raises(ValueError, match="timeout"):
            client.call("GET", "/slow", timeout=0)
    finally:
        server.shutdown()
        server.server_close()


class _RecordingClient:
    def __init__(self, profiles: object, timeout: float = 600.0) -> None:
        self.timeout = timeout
        self.profiles = profiles
        self.posts: list[tuple[object, float | None]] = []

    def call(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> object:
        if (method, path) == ("GET", "/profiles"):
            if isinstance(self.profiles, Exception):
                raise self.profiles
            return self.profiles
        assert (method, path) == ("POST", "/leases")
        self.posts.append((body, timeout))
        return {"workload_id": "vllm-1"}


@pytest.mark.parametrize(
    ("profiles", "client_timeout", "expected"),
    [
        ([{"name": "vllm", "acquire_timeout_s": 970.0}], 600.0, 970.0),
        ([{"name": "vllm", "acquire_timeout_s": 60.0}], 600.0, 600.0),  # never shorter
        ([{"name": "vllm"}], 600.0, None),  # older daemon: the client's own timeout
        (DaemonUnreachable("down"), 600.0, None),
    ],
)
def test_mcp_proxy_acquire_waits_for_the_profile_budget(
    profiles: object, client_timeout: float, expected: float | None
) -> None:
    import asyncio  # noqa: PLC0415

    client = _RecordingClient(profiles, client_timeout)
    backend = RemoteBackend(client)  # type: ignore[arg-type]
    request = AcquireRequest(workload="vllm", owner="agent", ttl_s="never")
    assert asyncio.run(backend.acquire_lease(request)) == {"workload_id": "vllm-1"}
    # was: POST /leases always with the proxy's 600 s default
    assert client.posts == [({"workload": "vllm", "owner": "agent", "ttl_s": "never"}, expected)]
    assert client.timeout == client_timeout


@pytest.mark.parametrize("victims", [[], ["small-1"]])
def test_mcp_proxy_forwards_approved_victims(victims: list[str]) -> None:
    import asyncio  # noqa: PLC0415

    client = _RecordingClient([], 600.0)
    backend = RemoteBackend(client)  # type: ignore[arg-type]
    request = AcquireRequest.model_validate(
        {"workload": "vllm", "owner": "agent", "approved_victims": victims}
    )
    asyncio.run(backend.acquire_lease(request))
    ((body, _),) = client.posts
    assert json.loads(json.dumps(body))["approved_victims"] == victims


def test_profile_view_accepts_budgets_beyond_the_input_cap() -> None:
    view = ProfileView.model_validate(
        {
            "name": "long",
            "charges": {"host": 1},
            "argv": ["x"],
            "startup_timeout_s": 315_360_000.0,
            "stop_grace_s": 30.0,
            "ttl_s": None,
            "idle_ttl_s": None,
            "priority": 0,
            "evictable": True,
            "acquire_timeout_s": 315_360_034.3,  # was: ValidationError -> GET /profiles 500
        }
    )
    assert view.acquire_timeout_s == 315_360_034.3


@linux_only
def test_sigterm_while_probing_is_prompt_and_restart_resumes(daemon: Daemon, marker: str) -> None:
    import time  # noqa: PLC0415

    api = daemon.client()
    acquiring = subprocess.Popen(  # noqa: S603 - our own CLI
        [*BALLAST, "lease", "acquire", "slowweb", "--url", daemon.url, "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for(
            lambda: "HTTP 503" in str((workload_state(daemon, "slowweb") or {}).get("readiness")),
            20,
            "slowweb probing",
        )
        pids = [p for p in marked_pids(f"{marker}-slowweb") if pid_alive(p)]
        assert pids
        began = time.monotonic()
        daemon.stop()  # SIGTERM; was: blocked until startup_timeout_s (60 s here)
        assert time.monotonic() - began < 10
        assert daemon.proc is not None
        # graceful: uvicorn re-raises the captured SIGTERM after shutdown (a kill is -9)
        assert daemon.proc.returncode == -signal.SIGTERM
        assert all(pid_alive(p) for p in pids)  # shutdown never kills a starting workload
        acquiring.communicate(timeout=10)
    finally:
        if acquiring.poll() is None:
            acquiring.kill()

    daemon.start()
    api = daemon.client()  # a restart binds a fresh port
    status = api.call("GET", "/status")
    (action,) = [a for a in status["recovery"] if a["previous"] == "starting"]
    assert action["outcome"] == "readiness_resumed"
    assert action["state"] == "starting"
    (daemon.directory / "ready").touch()
    wait_for(
        lambda: (workload_state(daemon, "slowweb") or {}).get("state") == "running",
        20,
        "slowweb running after resume",
    )
    assert all(pid_alive(p) for p in pids)  # the same process, adopted
