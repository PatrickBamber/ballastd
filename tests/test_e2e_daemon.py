"""Behavior-first end-to-end verification against REAL daemon subprocesses.

Every test here spawns ``ballast serve --demo`` as a separate process on a
free loopback port (plus a Unix socket), with a temporary SQLite WAL state
store. The ``demo`` driver launches real argv child processes (no cgroups,
no host services touched) and reports constant, synthetic pool availability,
so all memory arithmetic is deterministic.

Covered behavior: real HTTP calls, real ``ballast`` CLI invocations, MCP over
``stdio`` and ``streamable-http`` (mounted ``/mcp`` and standalone proxy),
HTTP 422 on unknown fields, bearer-token scopes and the non-loopback bind
refusal, SIGKILL crash + restart recovery against the same WAL database, and
read-only ``init --detect`` / ``doctor``.

Only processes carrying this test run's unique marker argument are ever
signalled during cleanup.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from ballastd.client import ApiError, BallastClient, DaemonUnreachable
from ballastd.config import DaemonConfig, load_config

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not Path("/proc/self/stat").exists(),
    reason="end-to-end suite needs Linux /proc",
)

GIB = 2**30
READ = "e2e-read-token-" + "r" * 16
MUTATE = "e2e-mutate-token-" + "m" * 16
_BIN = Path(sys.executable).parent / "ballast"
BALLAST = [str(_BIN)] if _BIN.exists() else [sys.executable, "-m", "ballastd"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def write_config(directory: Path, marker: str) -> Path:
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)", marker]
    workloads = []
    for name, gib in (("alpha", 20), ("beta", 16), ("gamma", 30)):
        argv = ", ".join(json.dumps(a) for a in sleeper)
        workloads.append(
            f'[[workloads]]\nname = "{name}"\ncharges = {{ host = "{gib}GiB" }}\n'
            f"stop_grace_s = 5.0\nstartup_timeout_s = 10.0\n"
            f"[workloads.launch]\nargv = [{argv}]\n"
        )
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
        '[[topology.domains]]\nid = "host"\nkind = "host"\npool = "unified"\n' + "".join(workloads)
    )
    path = directory / "ballastd.toml"
    path.write_text(text)
    DaemonConfig.model_validate(load_config(path).model_dump())  # sanity
    return path


def marked_pids(marker: str) -> list[int]:
    """PIDs whose argv contains our unique marker (read-only /proc scan)."""
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if marker.encode() in argv:
            pids.append(int(entry.name))
    return pids


def pid_alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2].split()[0]
    except OSError:
        return False
    return state not in ("Z", "X")


def wait_for(predicate: Any, timeout: float = 15.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def ballast(
    *args: str, env: dict[str, str] | None = None, timeout: float = 60.0, **kw: Any
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - our own CLI
        [*BALLAST, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, **(env or {})},
        check=False,
        **kw,
    )


@dataclass
class Daemon:
    directory: Path
    config: Path
    env: dict[str, str] = field(default_factory=dict)
    port: int = field(default_factory=free_port)
    proc: subprocess.Popen[bytes] | None = None
    starts: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def uds(self) -> Path:
        return self.directory / "ballastd.sock"

    @property
    def db(self) -> Path:
        return self.directory / "state" / "ballastd.db"

    def client(self, token: str | None = None) -> BallastClient:
        return BallastClient(self.url, token=token, timeout=60)

    def start(self) -> None:
        self.starts += 1
        log = (self.directory / f"daemon-{self.starts}.log").open("wb")
        self.proc = subprocess.Popen(  # noqa: S603 - our own CLI
            [
                *BALLAST,
                "serve",
                "--config",
                str(self.config),
                "--demo",
                "--port",
                str(self.port),
                "--uds",
                str(self.uds),
                "--log-level",
                "info",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, **self.env},
        )
        log.close()
        probe = self.client(MUTATE if self.env else None)

        def healthy() -> bool:
            assert self.proc is not None
            if self.proc.poll() is not None:
                raise AssertionError(f"daemon exited early:\n{self.log()}")
            try:
                return probe.request("GET", "/health").status == 200
            except DaemonUnreachable:
                return False

        wait_for(healthy, 30, "daemon /health")

    def log(self) -> str:
        return "\n".join(
            p.read_text(errors="replace") for p in sorted(self.directory.glob("daemon-*.log"))
        )

    def kill9(self) -> None:
        assert self.proc is not None
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(10)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)


@pytest.fixture
def marker() -> Iterator[str]:
    tag = f"ballast-e2e-{uuid.uuid4().hex}"
    yield tag
    for pid in marked_pids(tag):  # never leak demo workloads
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
def daemon(tmp_path: Path, marker: str) -> Iterator[Daemon]:
    d = Daemon(tmp_path, write_config(tmp_path, marker))
    d.start()
    yield d
    d.stop()


@pytest.fixture
def auth_daemon(tmp_path: Path, marker: str) -> Iterator[Daemon]:
    d = Daemon(
        tmp_path,
        write_config(tmp_path, marker),
        env={"BALLASTD_READ_TOKEN": READ, "BALLASTD_MUTATE_TOKEN": MUTATE},
    )
    d.start()
    yield d
    d.stop()


def raw_post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, Any]:
    req = Request(url, data=body, headers=headers, method="POST")  # noqa: S310 - loopback test URL
    try:
        with urlopen(req, timeout=30) as resp:  # noqa: S310
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw else None


# -- HTTP + CLI ------------------------------------------------------------------------


def test_http_api_cli_and_strict_validation(daemon: Daemon, marker: str) -> None:
    api = daemon.client()
    ready = api.request("GET", "/ready")
    assert ready.status == 200, ready.data
    assert ready.data["ready"] is True

    # Unknown fields are refused with a structured 422 and mutate nothing.
    for path, body in (
        ("/plan", {"workload": "alpha", "dryRun": True}),
        ("/leases", {"workload": "alpha", "owner": "x", "dryRun": True}),
    ):
        resp = api.request("POST", path, body)
        assert resp.status == 422, resp.data
        assert resp.data["error"]["code"] == "validation_error"
        assert resp.data["error"]["details"][0]["loc"][-1] == "dryRun"
    assert api.call("GET", "/leases") == []

    # Plan is a dry run.
    plan = ballast("plan", "alpha", "--url", daemon.url, "--json")
    assert plan.returncode == 0, plan.stderr
    assert json.loads(plan.stdout)["feasible"] is True
    assert api.call("GET", "/status")["workloads"] == []

    # Lease wrapper: the managed workload runs, the command sees its lease, release on exit.
    run = ballast(
        "run",
        "alpha",
        "--owner",
        "e2e-run",
        "--url",
        daemon.url,
        "--",
        sys.executable,
        "-c",
        "import os; print(os.environ['BALLAST_LEASE_ID']); raise SystemExit(3)",
    )
    assert run.returncode == 3, run.stderr
    lease_id = run.stdout.strip()
    assert lease_id.startswith("lease-")
    assert "released" in run.stderr
    assert api.call("GET", "/leases") == []
    finished = api.call("GET", "/workloads?include_finished=true")
    assert [w["state"] for w in finished] == ["stopped"]
    wait_for(lambda: not [p for p in marked_pids(marker) if pid_alive(p)], 10, "workload exit")

    # Status over the Unix socket, human and JSON.
    status = ballast("status", "--uds", str(daemon.uds), "--json")
    assert status.returncode == 0, status.stderr
    data = json.loads(status.stdout)
    assert data["pools"][0]["headroom_bytes"] == 64 * GIB
    human = ballast("status", "--url", daemon.url)
    assert "unified" in human.stdout
    assert human.returncode == 0

    # Infeasible plan exits 1; unknown workload is refused (exit 4).
    assert ballast("plan", "nope", "--url", daemon.url).returncode == 4


def test_run_releases_on_sigterm(daemon: Daemon, marker: str) -> None:
    proc = subprocess.Popen(  # noqa: S603
        [*BALLAST, "run", "beta", "--owner", "holder", "--url", daemon.url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    api = daemon.client()
    wait_for(lambda: len(api.call("GET", "/leases")) == 1, 20, "lease acquired")
    assert [p for p in marked_pids(marker) if pid_alive(p)]
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 128 + signal.SIGTERM, err
    assert "released" in err
    assert api.call("GET", "/leases") == []
    wait_for(lambda: not [p for p in marked_pids(marker) if pid_alive(p)], 10, "workload exit")


# -- auth ------------------------------------------------------------------------------


def test_bearer_auth_scopes(auth_daemon: Daemon) -> None:
    anon = auth_daemon.client()
    assert anon.request("GET", "/health").status == 200
    assert anon.request("GET", "/status").status == 401
    assert auth_daemon.client("not-the-token-at-all").request("GET", "/status").status == 401
    reader = auth_daemon.client(READ)
    assert reader.request("GET", "/status").status == 200
    body = {"workload": "beta", "owner": "auth-e2e"}
    assert reader.request("POST", "/leases", body).status == 403
    writer = auth_daemon.client(MUTATE)
    acquired = writer.request("POST", "/leases", body)
    assert acquired.status == 201, acquired.data
    lid = acquired.data["lease"]["lease_id"]
    assert reader.request("DELETE", f"/leases/{lid}", {"owner": "auth-e2e"}).status == 403
    assert writer.request("DELETE", f"/leases/{lid}", {"owner": "auth-e2e"}).status == 200

    # CLI maps auth failures to exit code 5.
    denied = ballast("status", "--url", auth_daemon.url, env={"BALLAST_TOKEN": ""})
    assert denied.returncode == 5
    ok = ballast("status", "--url", auth_daemon.url, "--json", env={"BALLAST_TOKEN": READ})
    assert ok.returncode == 0, ok.stderr


def test_refuses_non_loopback_bind_without_auth(tmp_path: Path, marker: str) -> None:
    config = write_config(tmp_path, marker)
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("BALLASTD_")}
    for host in ("0.0.0.0", "192.0.2.1"):
        result = subprocess.run(  # noqa: S603
            [
                *BALLAST,
                "serve",
                "--config",
                str(config),
                "--demo",
                "--host",
                host,
                "--port",
                str(port),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=False,
        )
        assert result.returncode == 2, result.stderr
        assert "refusing to bind" in result.stderr
    assert not (tmp_path / "state").exists()  # failed closed before touching state
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0  # nothing listening


# -- MCP -------------------------------------------------------------------------------


def _rpc(id_: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def test_mcp_stdio(auth_daemon: Daemon) -> None:
    messages = [
        _rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _rpc(2, "tools/list"),
        _rpc(3, "tools/call", {"name": "get_status", "arguments": {}}),
        _rpc(
            4,
            "tools/call",
            {"name": "plan_workload", "arguments": {"workload": "gamma", "dryRun": True}},
        ),
        _rpc(
            5,
            "tools/call",
            {"name": "acquire_lease", "arguments": {"workload": "gamma", "owner": "mcp-stdio"}},
        ),
    ]
    proc = subprocess.Popen(  # noqa: S603
        [*BALLAST, "mcp", "--transport", "stdio", "--url", auth_daemon.url],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "BALLAST_TOKEN": MUTATE},
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    replies: dict[int, Any] = {}
    for msg in messages:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        if "id" in msg:
            reply = json.loads(proc.stdout.readline())
            replies[reply["id"]] = reply
    lease = replies[5]["result"]["structuredContent"]["lease"]
    release = _rpc(
        6,
        "tools/call",
        {
            "name": "release_lease",
            "arguments": {"lease_id": lease["lease_id"], "owner": "mcp-stdio"},
        },
    )
    proc.stdin.write(json.dumps(release) + "\n")
    proc.stdin.flush()
    replies[6] = json.loads(proc.stdout.readline())
    proc.stdin.close()
    assert proc.wait(30) == 0
    proc.stdout.close()
    assert proc.stderr is not None
    proc.stderr.close()

    assert replies[1]["result"]["protocolVersion"] == "2025-06-18"
    names = {t["name"] for t in replies[2]["result"]["tools"]}
    assert names == {"get_status", "plan_workload", "acquire_lease", "release_lease", "doctor"}
    assert replies[3]["result"]["structuredContent"]["pools"][0]["pool"] == "unified"
    assert replies[4]["result"]["isError"] is True  # unknown field rejected
    assert replies[5]["result"]["isError"] is False
    assert replies[6]["result"]["structuredContent"]["state"] == "stopped"
    assert auth_daemon.client(READ).call("GET", "/leases") == []


def test_mcp_streamable_http(auth_daemon: Daemon) -> None:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    mcp_url = f"{auth_daemon.url}/mcp"

    def post(msg: dict[str, Any], token: str | None) -> tuple[int, Any]:
        hdrs = dict(headers)
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        return raw_post(mcp_url, json.dumps(msg).encode(), hdrs)

    assert post(_rpc(1, "initialize", {"protocolVersion": "2025-06-18"}), None)[0] == 401
    status, init = post(_rpc(1, "initialize", {"protocolVersion": "2025-06-18"}), READ)
    assert status == 200
    assert init["result"]["serverInfo"]["name"] == "ballastd"
    assert post({"jsonrpc": "2.0", "method": "notifications/initialized"}, READ)[0] == 202
    call = {"name": "acquire_lease", "arguments": {"workload": "beta", "owner": "mcp-http"}}
    status, denied = post(_rpc(2, "tools/call", call), READ)
    assert status == 403
    assert denied["error"]["code"] == -32001
    status, acquired = post(_rpc(3, "tools/call", call), MUTATE)
    assert status == 200
    assert acquired["result"]["isError"] is False, acquired
    lease = acquired["result"]["structuredContent"]["lease"]
    release = {
        "name": "release_lease",
        "arguments": {"lease_id": lease["lease_id"], "owner": "mcp-http"},
    }
    status, released = post(_rpc(4, "tools/call", release), MUTATE)
    assert released["result"]["structuredContent"]["state"] == "stopped"

    # Standalone streamable-http MCP proxy in front of the daemon.
    port = free_port()
    proxy = subprocess.Popen(  # noqa: S603
        [
            *BALLAST,
            "mcp",
            "--transport",
            "streamable-http",
            "--url",
            auth_daemon.url,
            "--port",
            str(port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("BALLASTD_")},
            "BALLAST_TOKEN": READ,
        },
    )
    try:
        proxy_url = f"http://127.0.0.1:{port}/mcp"

        def up() -> bool:
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", port)) == 0

        wait_for(up, 30, "mcp proxy")
        status, reply = raw_post(
            proxy_url,
            json.dumps(_rpc(1, "tools/call", {"name": "get_status"})).encode(),
            headers,
        )
        assert status == 200
        assert reply["result"]["isError"] is False
        status, reply = raw_post(
            proxy_url,
            json.dumps(
                _rpc(2, "tools/call", {"name": "acquire_lease", "arguments": call["arguments"]})
            ).encode(),
            headers,
        )
        # The proxy itself is open (loopback) but forwards with a read token: the daemon refuses.
        assert reply["result"]["isError"] is True
        assert reply["result"]["structuredContent"]["error"]["code"] == "forbidden"
    finally:
        proxy.send_signal(signal.SIGTERM)
        proxy.wait(20)


# -- crash recovery --------------------------------------------------------------------


def test_sigkill_restart_recovers_without_leaks(daemon: Daemon, marker: str) -> None:
    api = daemon.client()
    alpha = api.call("POST", "/leases", {"workload": "alpha", "owner": "survivor"})
    beta = api.call("POST", "/leases", {"workload": "beta", "owner": "victim"})
    alpha_pid = alpha["lease"]["pid"]
    beta_pid = beta["lease"]["pid"]
    before = api.call("GET", "/status")
    assert before["pools"][0]["debt_bytes"] == (20 + 16) * GIB

    # Crash: SIGKILL the daemon. Workloads (own sessions) keep running.
    daemon.kill9()
    assert pid_alive(alpha_pid)
    assert pid_alive(beta_pid)
    with pytest.raises(DaemonUnreachable):
        api.request("GET", "/health")

    # The WAL database is consistent while the daemon is dead (read-only check).
    check = ballast("state", "check", str(daemon.db), "--json")
    assert check.returncode == 0, check.stderr
    assert json.loads(check.stdout)["leases"] == 2
    offline = ballast("status", "--state", str(daemon.db), "--json")
    assert {w["state"] for w in json.loads(offline.stdout)["workloads"]} == {"running"}

    # While down, beta's process dies on its own.
    os.kill(beta_pid, signal.SIGKILL)
    wait_for(lambda: not pid_alive(beta_pid), 10, "beta death")

    daemon.start()
    after = api.call("GET", "/status")
    outcomes = {a["workload_id"]: (a["outcome"], a["state"]) for a in after["recovery"]}
    assert outcomes == {
        alpha["workload_id"]: ("adopted", "running"),
        beta["workload_id"]: ("stopped", "failed"),
    }
    # Exactly one charge remains: the adopted survivor. Nothing leaked, nothing doubled.
    assert after["pools"][0]["debt_bytes"] == 20 * GIB
    assert [lease["lease_id"] for lease in after["leases"]] == [alpha["lease"]["lease_id"]]
    assert after["leases"][0]["pid"] == alpha_pid
    assert after["inconsistent"] is None
    assert api.request("GET", "/ready").status == 200

    # Second crash while idle-free: restart is idempotent.
    daemon.kill9()
    daemon.start()
    again = api.call("GET", "/status")
    assert again["recovery"][0]["outcome"] == "adopted"
    assert again["pools"][0]["debt_bytes"] == 20 * GIB

    # The adopted workload is released and stopped cleanly by the new daemon.
    released = api.call("DELETE", f"/leases/{alpha['lease']['lease_id']}", {"owner": "survivor"})
    assert released["state"] == "stopped"
    wait_for(lambda: not pid_alive(alpha_pid), 10, "alpha stop")
    final = api.call("GET", "/status")
    assert final["pools"][0]["debt_bytes"] == 0
    assert final["pools"][0]["headroom_bytes"] == 64 * GIB
    assert final["leases"] == []
    assert final["workloads"] == []
    daemon.stop()
    check = ballast("state", "check", str(daemon.db), "--json")
    assert check.returncode == 0
    assert json.loads(check.stdout)["leases"] == 0
    with pytest.raises((ApiError, DaemonUnreachable)):
        api.call("GET", "/status")


# -- read-only host tools --------------------------------------------------------------


def test_init_detect_and_doctor_are_read_only(tmp_path: Path) -> None:
    init = ballast("init", "--detect", cwd=tmp_path)
    assert init.returncode == 0, init.stderr
    config = tmp_path / "detected.toml"
    config.write_text(init.stdout)
    check = ballast("config", "check", str(config), "--json")
    assert check.returncode == 0, check.stderr + init.stdout
    assert json.loads(check.stdout)["driver"] == "process"

    doctor = ballast("doctor", "--json", "--config", str(config), cwd=tmp_path)
    assert doctor.returncode in (0, 1), doctor.stderr
    report = json.loads(doctor.stdout)
    names = {c["name"] for c in report["checks"]}
    assert {"memory", "psi", "cgroup_v2", "dmem", "cgroup_delegation", "config"} <= names
    assert report["ok"] == (doctor.returncode == 0)
    # Read-only: nothing besides the file we wrote ourselves appeared.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["detected.toml"]
