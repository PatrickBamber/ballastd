"""Cross-platform Windows and Linux end-to-end and adversarial verification suite.

Exercises real ``ballast serve`` daemon subprocesses, real ``ballast`` CLI
invocations, HTTP API requests, and MCP ``streamable-http`` JSON-RPC calls on
both Windows and Linux without touching any host services or shared state.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from pydantic import ValidationError

import ballastd
from ballastd import hostos
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.config import load_config
from ballastd.drivers.demo import DemoDriver, demo_cgroup
from ballastd.errors import ConfigError
from ballastd.lease import ProcessIdentity
from ballastd.mcp.session import EOF_GRACE_S
from ballastd.probes.windows_jobs import WindowsJobProbe
from ballastd.strict import MAX_BYTES
from ballastd.win32 import Kernel32
from tests.ports import free_port

ON_WINDOWS: bool = sys.platform == "win32"
ON_LINUX: bool = sys.platform.startswith("linux")
GIB = 2**30
MIB = 2**20
STRESS_STEPS = 3
STRESS_API = 6
STRESS_MCP = 4
STRESS_CREATED = {"api reserve": 201, "lease": 201}
IDLE_CONNECTIONS = 700
RESET_ROUNDS = 3
RESETS_PER_ROUND = 200
READ_TOKEN = "cross-e2e-read-token-" + "r" * 16
MUTATE_TOKEN = "cross-e2e-mutate-token-" + "m" * 16
BALLAST_CMD = [sys.executable, "-m", "ballastd"]

_TREE_SCRIPT = """
import json, os, subprocess, sys, time
from pathlib import Path

mode = sys.argv[1]
out_path = Path(sys.argv[2])
marker = sys.argv[3]


def publish(path, text):
    draft = path.with_name(path.name + ".draft")
    draft.write_text(text, encoding="utf-8")
    os.replace(draft, path)


if mode == "grandchild":
    time.sleep(600)
elif mode == "child":
    gc = subprocess.Popen(
        [sys.executable, "-c", sys.argv[4], "grandchild", str(out_path), marker],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    publish(out_path.parent / "gc.pid", str(gc.pid))
    time.sleep(600)
else:
    script = sys.argv[4]
    child = subprocess.Popen(
        [sys.executable, "-c", script, "child", str(out_path), marker, script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    gc_file = out_path.parent / "gc.pid"
    deadline = time.monotonic() + 30.0
    while not gc_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    gc_pid = int(gc_file.read_text(encoding="ascii").strip())
    publish(
        out_path,
        json.dumps({"root": os.getpid(), "child": child.pid, "grandchild": gc_pid}),
    )
    time.sleep(600)
"""


def _wait_for(
    predicate: Callable[[], bool], timeout: float = 30.0, what: str = "condition"
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _pid_alive(pid: int) -> bool:
    """Check whether ``pid`` is currently running on Windows or Linux."""
    if ON_WINDOWS:
        api = Kernel32()
        return any(entry.pid == pid for entry in api.processes())
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return False
    _, _, tail = raw.rpartition(") ")
    fields = tail.split()
    return bool(fields) and fields[0] not in ("Z", "X", "x")


def _pid_dead(pid: int) -> bool:
    return not _pid_alive(pid)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("BALLAST")}
    if extra:
        base.update(extra)
    return base


def _ballast(
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*BALLAST_CMD, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_clean_env(env),
        check=False,
    )


def _raw_http(
    url: str,
    method: str = "POST",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> tuple[int, bytes]:
    req = Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except HTTPError as exc:
        with exc:
            return exc.code, exc.read()


def _write_daemon_config(
    directory: Path,
    *,
    driver: str,
    workloads: list[dict[str, Any]],
    capacity: str = "64GiB",
    floor: str = "4GiB",
    policies: dict[str, dict[str, Any]] | None = None,
    extra_top: str = "",
    daemon_extra: str = "",
) -> Path:
    lines = [
        'state_dir = "state"',
        extra_top,
        "[daemon]",
        f'driver = "{driver}"',
        "sweep_interval_s = 0.2",
        "reap_interval_s = 0.4",
        "admission_timeout_s = 60.0",
        "psi_guard = false",
        daemon_extra,
        "[topology]",
        "[[topology.pools]]",
        'id = "unified"',
        'kind = "unified"',
        f'capacity_bytes = "{capacity}"',
        f'floor_bytes = "{floor}"',
        "[[topology.domains]]",
        'id = "host"',
        'kind = "host"',
        'pool = "unified"',
    ]
    for pname, pol in (policies or {}).items():
        lines.append(f"[policies.{pname}]")
        for key, value in pol.items():
            lines.append(f"{key} = {json.dumps(value)}")
    for wl in workloads:
        lines.append("[[workloads]]")
        lines.append(f'name = "{wl["name"]}"')
        lines.append(f'charges = {{ host = "{wl["charge"]}" }}')
        lines.append("stop_grace_s = 2.0")
        lines.append("startup_timeout_s = 20.0")
        lines.append("[workloads.launch]")
        argv_toml = ", ".join(json.dumps(arg) for arg in wl["argv"])
        lines.append(f"argv = [{argv_toml}]")
    cfg_path = directory / "ballastd.toml"
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    load_config(cfg_path)
    return cfg_path


@dataclass
class CrossPlatformDaemon:
    """Manages a real ``ballast serve`` subprocess on an isolated loopback port."""

    directory: Path
    config: Path
    driver: str
    env: dict[str, str] = field(default_factory=dict)
    port: int = 0
    proc: subprocess.Popen[bytes] | None = None
    starts: int = 0
    listen: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def db(self) -> Path:
        return self.directory / "state" / "ballastd.db"

    def client(self, token: str | None = None) -> BallastClient:
        return BallastClient(self.url, token=token, timeout=60.0)

    def log(self) -> str:
        return "\n".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(self.directory.glob("daemon-*.log"))
        )

    def start(self) -> None:
        self.starts += 1
        log_path = self.directory / f"daemon-{self.starts}.log"
        log_file = log_path.open("wb")
        driver_flags = [f"--{self.driver}"] if self.driver in ("demo", "fake") else []
        self.proc = subprocess.Popen(
            [
                *BALLAST_CMD,
                "serve",
                "--config",
                str(self.config),
                *driver_flags,
                "--host",
                "127.0.0.1",
                "--port",
                str(self.listen),
                "--log-level",
                "info",
            ],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=_clean_env({"PYTHONUNBUFFERED": "1", **self.env}),
        )
        log_file.close()

        def ready() -> bool:
            assert self.proc is not None
            if self.proc.poll() is not None:
                raise AssertionError(f"daemon exited early:\n{self.log()}")
            if not log_path.exists():
                return False
            text = log_path.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"listening on http://127[.]0[.]0[.]1:(\d+)", text)
            if not match:
                return False
            self.port = int(match.group(1))
            try:
                resp = self.client().request("GET", "/health")
                return resp.status == 200
            except DaemonUnreachable:
                return False

        try:
            _wait_for(ready, timeout=90.0, what="daemon /health")
        except AssertionError as exc:
            raise AssertionError(f"{exc}\n--- daemon log ---\n{self.log()}") from None

    def crash(self) -> None:
        """Terminate the daemon ungracefully (SIGKILL on Linux, TerminateProcess on Windows)."""
        assert self.proc is not None
        self.proc.kill()
        self.proc.wait(timeout=30.0)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=20.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10.0)


@pytest.fixture
def fake_daemon(tmp_path: Path) -> Iterator[CrossPlatformDaemon]:
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    cfg = _write_daemon_config(
        tmp_path,
        driver="fake",
        workloads=[
            {"name": "alpha", "charge": "10GiB", "argv": sleeper},
            {"name": "beta", "charge": "12GiB", "argv": sleeper},
            {"name": "gamma", "charge": "20GiB", "argv": sleeper},
            {"name": "small", "charge": "1GiB", "argv": sleeper},
        ],
        policies={"beta": {"evictable": False}},
    )
    daemon = CrossPlatformDaemon(tmp_path, cfg, driver="fake")
    daemon.start()
    yield daemon
    daemon.stop()


@pytest.fixture
def auth_fake_daemon(tmp_path: Path) -> Iterator[CrossPlatformDaemon]:
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    cfg = _write_daemon_config(
        tmp_path,
        driver="fake",
        workloads=[{"name": "alpha", "charge": "8GiB", "argv": sleeper}],
    )
    daemon = CrossPlatformDaemon(
        tmp_path,
        cfg,
        driver="fake",
        env={"BALLASTD_READ_TOKEN": READ_TOKEN, "BALLASTD_MUTATE_TOKEN": MUTATE_TOKEN},
    )
    daemon.start()
    yield daemon
    daemon.stop()


def _native_real_driver() -> str:
    if ON_WINDOWS:
        return "process"
    if ON_LINUX:
        return "demo"
    pytest.skip("cross-platform native E2E requires Windows or Linux")


def _skip_if_packaged_windows_python() -> None:
    if ON_WINDOWS and hostos.is_packaged_windows_python():
        pytest.skip("Microsoft Store Python cannot run the Windows process driver")


def _tree_pids(daemon: CrossPlatformDaemon, pids_file: Path) -> dict[str, int]:
    """Wait for the PIDs of the process tree; a failure shows the log of daemon and workload."""
    try:
        _wait_for(pids_file.exists, timeout=30.0, what=f"process tree PIDs in {pids_file.name}")
    except AssertionError as exc:
        raise AssertionError(f"{exc}\n--- daemon log ---\n{daemon.log()}") from None
    pids: dict[str, int] = json.loads(pids_file.read_text(encoding="utf-8"))
    return pids


def _tree_workload_argv(pids_file: Path, marker: str) -> list[str]:
    return [sys.executable, "-c", _TREE_SCRIPT, "root", str(pids_file), marker, _TREE_SCRIPT]


def _kill_pid_fallback(pid: int) -> None:
    if ON_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, 9)


def test_workload_teardown_on_lease_release(tmp_path: Path) -> None:
    """Releasing a lease stops the workload: its whole tree on Windows, its root with ``demo``.

    The ``demo`` driver of the Linux run has no containment. It stops only the process it started
    and leaves the descendants running, which this test pins down. That the ``process`` driver
    ends the whole tree on Linux is shown by
    :func:`test_linux_cgroup_process_tree_teardown_if_writable`.
    """
    _skip_if_packaged_windows_python()
    driver = _native_real_driver()
    marker = f"ballast-tree-{uuid.uuid4().hex}"
    pids_file = tmp_path / "tree_pids.json"
    charge = "64MiB" if ON_WINDOWS else "10GiB"
    capacity = "4GiB" if ON_WINDOWS else "64GiB"
    floor = "0B" if ON_WINDOWS else "4GiB"
    cfg = _write_daemon_config(
        tmp_path,
        driver=driver,
        capacity=capacity,
        floor=floor,
        workloads=[
            {
                "name": "tree",
                "charge": charge,
                "argv": _tree_workload_argv(pids_file, marker),
            }
        ],
    )
    daemon = CrossPlatformDaemon(tmp_path, cfg, driver=driver)
    daemon.start()
    pids: dict[str, int] = {}
    try:
        api = daemon.client()
        acquired = api.call("POST", "/leases", {"workload": "tree", "owner": "tree-e2e"})
        lease_id = acquired["lease"]["lease_id"]
        pids = _tree_pids(daemon, pids_file)
        assert len({pids["root"], pids["child"], pids["grandchild"]}) == 3
        for role, pid in pids.items():
            assert _pid_alive(pid), f"{role} pid {pid} should be alive before release"

        api.call("DELETE", f"/leases/{lease_id}", {"owner": "tree-e2e", "wait": True})
        assert api.call("GET", "/leases") == []

        if ON_WINDOWS:
            for role, pid in pids.items():
                _wait_for(
                    partial(_pid_dead, pid),
                    timeout=20.0,
                    what=f"windows job teardown of {role} ({pid})",
                )
        else:
            _wait_for(
                lambda: not _pid_alive(pids["root"]),
                timeout=20.0,
                what=f"demo driver teardown of root ({pids['root']})",
            )
            for role in ("child", "grandchild"):
                assert _pid_alive(pids[role]), (
                    f"the demo driver has no containment, yet {role} ended"
                )

        status = api.call("GET", "/status")
        assert status["pools"][0]["debt_bytes"] == 0
    finally:
        daemon.stop()
        for pid in pids.values():
            if _pid_alive(pid):
                _kill_pid_fallback(pid)


def test_linux_cgroup_process_tree_teardown_if_writable(tmp_path: Path) -> None:
    """A real daemon with the ``process`` driver tears down a whole tree through its cgroup.

    Needs a writable cgroup v2 whose memory controller can be delegated, so an ordinary user or
    container skips it. ``scripts/run_e2e_suite.py --mode cgroup``, also a job of the CI, runs it
    in a container that has one, with ``BALLASTD_E2E_NEEDS_CGROUP=1``, which
    turns the skip into a failure.
    """
    required = os.environ.get("BALLASTD_E2E_NEEDS_CGROUP") == "1"
    if not ON_LINUX:
        pytest.skip("cgroup v2 teardown test is Linux-only")
    control = Path("/sys/fs/cgroup/cgroup.subtree_control")
    if not os.access(control, os.W_OK) or "memory" not in control.read_text().split():
        assert not required, "this run has to have a writable cgroup v2 with memory delegated"
        pytest.skip("cgroup v2 is not writable with memory delegated in this environment")

    pids_file = tmp_path / "cg_tree.json"
    parent = f"/ballast-e2e-{uuid.uuid4().hex[:8]}"
    cfg = _write_daemon_config(
        tmp_path,
        driver="process",
        capacity="2GiB",
        floor="0B",
        daemon_extra=f'cgroup_parent = "{parent}"',
        workloads=[
            {"name": "tree", "charge": "128MiB", "argv": _tree_workload_argv(pids_file, "cg")}
        ],
    )
    daemon = CrossPlatformDaemon(tmp_path, cfg, driver="process")
    pids: dict[str, int] = {}
    try:
        daemon.start()
        api = daemon.client()
        lease = api.call("POST", "/leases", {"workload": "tree", "owner": "cg"})["lease"]
        pids = _tree_pids(daemon, pids_file)
        assert len(set(pids.values())) == 3
        for role, pid in pids.items():
            assert _pid_alive(pid), f"{role} pid {pid} should be alive in cgroup"
            assert parent in Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii")

        api.call("DELETE", f"/leases/{lease['lease_id']}", {"owner": "cg", "wait": True})
        for role, pid in pids.items():
            assert _pid_dead(pid), f"{role} pid {pid} outlived the verified release"
        assert api.call("GET", "/status")["pools"][0]["debt_bytes"] == 0
    finally:
        daemon.stop()
        for pid in pids.values():
            if _pid_alive(pid):
                _kill_pid_fallback(pid)
        with suppress(OSError):
            Path(f"/sys/fs/cgroup{parent}").rmdir()


def _verify_recovery_state(
    daemon: CrossPlatformDaemon,
    pids: dict[str, int],
    lease_id: str,
    kept_id: str,
    res_bytes: int,
) -> None:
    api = daemon.client()
    status = api.call("GET", "/status")
    res_ids = [r["reservation_id"] for r in status["reservations"]]
    assert res_ids == [kept_id]
    assert status["pools"][0]["reserved_bytes"] == res_bytes

    renewed = api.call("POST", f"/reservations/{kept_id}/renew", {"owner": "res-keep"})
    assert renewed["reservation_id"] == kept_id
    api.call("DELETE", f"/reservations/{kept_id}", {"owner": "res-keep"})
    assert api.call("GET", "/status")["pools"][0]["reserved_bytes"] == 0

    if ON_WINDOWS:
        assert status["leases"] == []
        assert status["pools"][0]["debt_bytes"] == 0
    else:
        assert [item["lease_id"] for item in status["leases"]] == [lease_id]
        api.call("DELETE", f"/leases/{lease_id}", {"owner": "crash-owner", "wait": True})
        _wait_for(lambda: not _pid_alive(pids["root"]), timeout=20.0, what="adopted root exit")
        assert api.call("GET", "/status")["pools"][0]["debt_bytes"] == 0


def test_crash_and_restart_recovery_leases_reservations_and_state(tmp_path: Path) -> None:
    """Kill the daemon ungracefully, restart on the same WAL DB, and verify state recovery."""
    _skip_if_packaged_windows_python()
    driver = _native_real_driver()
    marker = f"ballast-crash-{uuid.uuid4().hex}"
    pids_file = tmp_path / "crash_tree.json"
    charge = "64MiB" if ON_WINDOWS else "10GiB"
    res_size = "128MiB" if ON_WINDOWS else "12GiB"
    res_bytes = 128 * MIB if ON_WINDOWS else 12 * GIB
    cfg = _write_daemon_config(
        tmp_path,
        driver=driver,
        capacity="4GiB" if ON_WINDOWS else "64GiB",
        floor="0B" if ON_WINDOWS else "4GiB",
        workloads=[
            {
                "name": "worker",
                "charge": charge,
                "argv": _tree_workload_argv(pids_file, marker),
            }
        ],
    )
    daemon = CrossPlatformDaemon(tmp_path, cfg, driver=driver)
    daemon.start()
    pids: dict[str, int] = {}
    try:
        api = daemon.client()
        lease_id = api.call("POST", "/leases", {"workload": "worker", "owner": "crash-owner"})[
            "lease"
        ]["lease_id"]
        pids = _tree_pids(daemon, pids_file)

        kept_id = api.call(
            "POST",
            "/reservations",
            {"owner": "res-keep", "size": res_size, "ttl_s": 600, "label": "survives"},
        )["reservation"]["reservation_id"]
        api.call(
            "POST",
            "/reservations",
            {"owner": "res-expire", "size": "16MiB", "ttl_s": 0.5, "label": "expires"},
        )

        daemon.crash()
        time.sleep(0.8)

        if ON_WINDOWS:
            for role, pid in pids.items():
                _wait_for(
                    partial(_pid_dead, pid),
                    timeout=20.0,
                    what=f"windows job teardown on daemon crash for {role} ({pid})",
                )
        else:
            assert _pid_alive(pids["root"]), "Linux workload should survive daemon SIGKILL"

        daemon.start()
        _verify_recovery_state(daemon, pids, lease_id, kept_id, res_bytes)

        daemon.stop()
        checked = _ballast("state", "check", str(daemon.db))
        assert checked.returncode == 0, checked.stderr
    finally:
        daemon.stop()
        for pid in pids.values():
            if _pid_alive(pid):
                _kill_pid_fallback(pid)


def test_config_schema_validation_valid_configs(tmp_path: Path) -> None:
    """Valid UMA, split VRAM+RAM, dependency, policy, and settings configs load and pass CLI."""
    valid_configs: dict[str, str] = {
        "minimal.toml": """
state_dir = "state"
[topology]
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = "32GiB"
floor_bytes = "2GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"
""",
        "split_vram_ram_full.toml": """
state_dir = "state"
[api]
host = "127.0.0.1"
port = 65535
[daemon]
driver = "fake"
sweep_interval_s = 0.5
reap_interval_s = 1.0
eviction_cooldown_s = 0.0
psi_guard = false
[auto_optimise]
balanced_room_percent = 15
[ownership]
required = false
[advanced]
commit_guard = true
commit_floor_bytes = 1073741824
[topology]
[[topology.pools]]
id = "ram"
kind = "ram"
capacity_bytes = "64GiB"
floor_bytes = "4GiB"
[[topology.pools]]
id = "vram0"
kind = "vram"
device = "gpu0"
capacity_bytes = "24GiB"
floor_bytes = "1GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "ram"
[[topology.domains]]
id = "gpu0"
kind = "device"
pool = "vram0"
[[workloads]]
name = "embed"
charges = { host = "2GiB", gpu0 = "4GiB" }
[workloads.launch]
argv = ["python", "-c", "pass"]
[[workloads]]
name = "chat"
charges = { host = "4GiB", gpu0 = "16GiB" }
depends_on = ["embed"]
[workloads.launch]
argv = ["python", "-c", "pass"]
[policies.embed]
priority = 1000
evictable = false
reclaim_idle = false
[policies.chat]
priority = -1000
evictable = true
""",
    }
    for filename, content in valid_configs.items():
        path = tmp_path / filename
        path.write_text(content.strip() + "\n", encoding="utf-8")
        parsed = load_config(path)
        assert parsed.topology.pools
        cli_res = _ballast("config", "check", str(path))
        assert cli_res.returncode == 0, f"{filename}: {cli_res.stderr}"


_BASE_VALID_TOML = """
state_dir = "state"
[topology]
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = "16GiB"
floor_bytes = "2GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"
"""


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("unknown_top_level", _BASE_VALID_TOML + "\nextra_unknown = 1\n"),
        ("unknown_api_key", _BASE_VALID_TOML + "\n[api]\nunknown_opt = true\n"),
        ("unknown_daemon_key", _BASE_VALID_TOML + "\n[daemon]\nmagic_mode = true\n"),
        ("unknown_policy_key", _BASE_VALID_TOML + "\n[policies.a]\nweight = 10\n"),
        ("port_zero", _BASE_VALID_TOML + "\n[api]\nport = 0\n"),
        ("port_too_high", _BASE_VALID_TOML + "\n[api]\nport = 65536\n"),
        ("port_string", _BASE_VALID_TOML + '\n[api]\nport = "7433"\n'),
        ("port_bool", _BASE_VALID_TOML + "\n[api]\nport = true\n"),
        ("sweep_zero", _BASE_VALID_TOML + "\n[daemon]\nsweep_interval_s = 0.0\n"),
        ("sweep_negative", _BASE_VALID_TOML + "\n[daemon]\nsweep_interval_s = -1.0\n"),
        ("priority_too_high", _BASE_VALID_TOML + "\n[policies.a]\npriority = 1001\n"),
        ("priority_too_low", _BASE_VALID_TOML + "\n[policies.a]\npriority = -1001\n"),
        (
            "bad_origin_wildcard",
            _BASE_VALID_TOML + '\n[api]\nallowed_origins = ["https://*.example.com"]\n',
        ),
        (
            "bad_origin_path",
            _BASE_VALID_TOML + '\n[api]\nallowed_origins = ["https://example.com/app"]\n',
        ),
        (
            "floor_equals_capacity",
            """
state_dir = "state"
[topology]
[[topology.pools]]
id = "u"
kind = "unified"
capacity_bytes = "8GiB"
floor_bytes = "8GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "u"
""",
        ),
        (
            "workload_exceeds_capacity_minus_floor",
            _BASE_VALID_TOML
            + """
[[workloads]]
name = "huge"
charges = { host = "15GiB" }
[workloads.launch]
argv = ["python"]
""",
        ),
        (
            "duplicate_workload_names",
            _BASE_VALID_TOML
            + """
[[workloads]]
name = "dup"
charges = { host = "1GiB" }
[workloads.launch]
argv = ["python"]
[[workloads]]
name = "dup"
charges = { host = "1GiB" }
[workloads.launch]
argv = ["python"]
""",
        ),
        (
            "dependency_cycle",
            _BASE_VALID_TOML
            + """
[[workloads]]
name = "a"
charges = { host = "1GiB" }
depends_on = ["b"]
[workloads.launch]
argv = ["python"]
[[workloads]]
name = "b"
charges = { host = "1GiB" }
depends_on = ["a"]
[workloads.launch]
argv = ["python"]
""",
        ),
        (
            "unknown_charge_domain",
            _BASE_VALID_TOML
            + """
[[workloads]]
name = "bad"
charges = { gpu99 = "1GiB" }
[workloads.launch]
argv = ["python"]
""",
        ),
        ("malformed_toml", "state_dir = [unclosed\n"),
        ("empty_file", ""),
    ],
)
def test_config_schema_validation_rejects_invalid_configs(
    tmp_path: Path, name: str, content: str
) -> None:
    """Invalid, unknown, mistyped, and boundary configs fail schema validation."""
    path = tmp_path / f"{name}.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises((ConfigError, ValidationError)):
        load_config(path)
    if name in ("unknown_top_level", "port_too_high", "dependency_cycle", "malformed_toml"):
        cli_res = _ballast("config", "check", str(path))
        assert cli_res.returncode != 0, f"expected CLI failure for {name}"


@dataclass
class StressLog:
    """How many operations of the stress test succeeded, by kind, and every other answer."""

    done: Counter[str] = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)

    def response(self, kind: str, status: int, data: Any) -> bool:
        """Count a response, and say whether it has the documented status of a success."""
        if status == STRESS_CREATED.get(kind, 200):
            self.done[kind] += 1
            return True
        self.errors.append(f"{kind}: {status} {data!r}")
        return False


def _stress_api_worker(url: str, idx: int, log: StressLog) -> None:
    client = BallastClient(url, timeout=60.0)
    owner = f"stress-api-{idx}"

    def ask(kind: str, method: str, path: str, body: object) -> Any:
        found = client.request(method, path, body)
        return found.data if log.response(kind, found.status, found.data) else None

    for step in range(STRESS_STEPS):
        assert "pools" in client.call("GET", "/status")
        client.call("POST", "/plan", {"workload": "alpha"})

        held = ask(
            "api reserve",
            "POST",
            "/reservations",
            {"owner": owner, "size": "1GiB", "ttl_s": 60, "label": f"r-{idx}-{step}"},
        )
        if held is not None:
            rid = held["reservation"]["reservation_id"]
            ask("api renew", "POST", f"/reservations/{rid}/renew", {"owner": owner})
            ask("api release", "DELETE", f"/reservations/{rid}", {"owner": owner})

        got = ask("lease", "POST", "/leases", {"workload": "small", "owner": owner})
        if got is not None:
            lid = got["lease"]["lease_id"]
            ask("lease renew", "POST", f"/leases/{lid}/renew", {"owner": owner})
            ask("lease release", "DELETE", f"/leases/{lid}", {"owner": owner, "wait": True})


def _mcp_call(url: str, tool: str, arguments: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Call a tool; the status is that of HTTP, or 409 if the tool reported an error."""
    payload = {
        "jsonrpc": "2.0",
        "id": tool,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "MCP-Protocol-Version": "2025-03-26",
    }
    code, raw = _raw_http(f"{url}/mcp", "POST", json.dumps(payload).encode("utf-8"), headers)
    body = json.loads(raw)
    result = body.get("result")
    if code != 200 or result is None:
        return max(code, 400), body
    content: dict[str, Any] = result.get("structuredContent") or {"result": result}
    return (409 if result.get("isError") else 200), content


def _stress_mcp_worker(url: str, idx: int, log: StressLog) -> None:
    owner = f"stress-mcp-{idx}"
    for _ in range(STRESS_STEPS):
        for tool, arguments in (
            ("get_status", {}),
            ("list_reservations", {}),
            ("plan_workload", {"workload": "alpha"}),
        ):
            log.response(f"mcp {tool}", *_mcp_call(url, tool, arguments))
        code, held = _mcp_call(
            url, "reserve_memory", {"owner": owner, "size": "512MiB", "ttl_s": 60}
        )
        if log.response("mcp reserve", code, held):
            rid = held["reservation"]["reservation_id"]
            arguments = {"reservation_id": rid, "owner": owner}
            log.response("mcp release", *_mcp_call(url, "release_reservation", arguments))


def _stress_cli_worker(url: str, idx: int, log: StressLog) -> None:
    for cmd in (
        ("status", "--url", url, "--json"),
        ("reservations", "--url", url, "--json"),
        ("plan", "alpha", "--url", url, "--json"),
    ):
        done = _ballast(*cmd, timeout=90.0)
        if done.returncode != 0:
            log.errors.append(f"cli[{idx}] {cmd} rc={done.returncode}: {done.stderr}")
        else:
            json.loads(done.stdout)
            log.done["cli"] += 1


@pytest.mark.parametrize("stop", ["eof", "terminate"] + (["tree"] if ON_WINDOWS else ["interrupt"]))
def test_stdio_disconnect(auth_fake_daemon: CrossPlatformDaemon, stop: str) -> None:
    client = auth_fake_daemon.client(MUTATE_TOKEN)
    args = {"owner": "same", "size": "1MiB", "ttl_s": 300}
    other = client.call("POST", "/reservations", args)["reservation"]["reservation_id"]
    with subprocess.Popen(
        [*BALLAST_CMD, "mcp", "--url", auth_fake_daemon.url],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=_clean_env({"BALLAST_TOKEN": MUTATE_TOKEN}),
    ) as proc:

        def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            assert proc.stdin
            assert proc.stdout
            msg = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            result: dict[str, Any] = json.loads(proc.stdout.readline())["result"]
            return result

        try:
            if stop == "eof":
                stale = call("reserve_memory", args)["structuredContent"]["reservation"]
                client.call("DELETE", f"/reservations/{stale['reservation_id']}", {"owner": "same"})
            made = call("reserve_memory", args)["structuredContent"]
            if stop == "eof":
                blocker = client.call("POST", "/reservations", {**args, "size": "40GiB"})
                block_id = blocker["reservation"]["reservation_id"]
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(
                        call, "reserve_memory", {**args, "size": "30GiB", "wait_s": 15}
                    )
                    _wait_for(
                        lambda: any(
                            q["waited_s"] > 1
                            for q in client.call("GET", "/status")
                            .get("queue", {})
                            .get("waiting", ())
                        ),
                        10,
                    )
                    client.call("DELETE", f"/reservations/{block_id}", {"owner": "same"})
                    extra = future.result()["structuredContent"]
                assert extra["waited"] is True
                assert extra["wait_ms"] > 0
                rid = extra["reservation"]["reservation_id"]
                release = {"owner": "same", "reservation_id": rid}
                reply = call("release_reservation", release)["structuredContent"]
                assert reply == {"reservation_id": rid, "released": True, "status": "released"}
                assert call("release_reservation", release)["isError"]
            assert len(client.call("GET", "/reservations")) == 2
            if stop == "eof":
                assert proc.stdin
                proc.stdin.close()
            elif stop == "tree":
                _kill_tree(proc)
            elif stop == "interrupt":
                proc.send_signal(signal.SIGINT)
            else:
                proc.terminate()
            proc.wait(timeout=6)
            _wait_for(
                lambda: (
                    [r["reservation_id"] for r in client.call("GET", "/reservations")] == [other]
                ),
                5,
                "session release",
            )
        finally:
            if proc.poll() is None:
                proc.kill()
    assert made["reservation"].get("attribution_problem") is None
    assert made["waited"] is False
    assert made["wait_ms"] == 0


@pytest.mark.parametrize(
    "stop", ["terminate", "eof", "complete", *(["tree"] if ON_WINDOWS else [])]
)
def test_stdio_during_eviction(tmp_path: Path, stop: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake workload ignores a graceful stop until the daemon escalates."""
    cfg = _write_daemon_config(
        tmp_path,
        driver="fake",
        workloads=[{"name": "large", "charge": "40GiB", "argv": [sys.executable, "-V"]}],
    )
    daemon = CrossPlatformDaemon(tmp_path, cfg, driver="fake")
    code = (
        "from ballastd.drivers.fake import FakeDriver;"
        "FakeDriver.request_stop = lambda self, process: None;"
        "from ballastd.cli import main; main()"
    )
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], "BALLAST_CMD", [sys.executable, "-c", code])
        daemon.start()
    try:
        client = daemon.client()
        client.call("POST", "/leases", {"workload": "large", "owner": "same"})
        other = client.call("POST", "/reservations", {"size": "1MiB", "owner": "same"})[
            "reservation"
        ]
        with subprocess.Popen(
            [*BALLAST_CMD, "mcp", "--url", daemon.url],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=_clean_env(),
        ) as proc:
            try:
                assert proc.stdin
                args: dict[str, Any] = {"owner": "same", "size": "30GiB"}
                if stop == "eof":
                    args["wait_s"] = 20
                msg = {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "id": 1,
                    "params": {"name": "reserve_memory", "arguments": args},
                }
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
                _wait_for(lambda: bool(client.call("GET", "/status")["stopping"]), 10)
                if stop == "terminate":
                    proc.terminate()
                elif stop == "tree":
                    _kill_tree(proc)
                else:
                    if stop == "complete":
                        assert proc.stdout
                        made = json.loads(proc.stdout.readline())["result"]["structuredContent"]
                        assert made["evicted"]
                        assert made["waited"] is True
                        assert made["wait_ms"] >= 1000
                    proc.stdin.close()
                proc.wait(timeout=6)
                _wait_for(lambda: not client.call("GET", "/status")["stopping"], 8)
                _wait_for(
                    lambda: (
                        [r["reservation_id"] for r in client.call("GET", "/reservations")]
                        == [other["reservation_id"]]
                    ),
                    5,
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        daemon.stop()


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """The launcher of a virtual environment may end by itself once its child is killed, and
    ``taskkill`` then reports that it found nothing to end. So the processes are checked."""
    before = [entry for entry in Kernel32().processes() if entry.parent == proc.pid]
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], check=False, timeout=5)
    _wait_for(lambda: all(_pid_dead(pid) for pid in (proc.pid, *(e.pid for e in before))), 5)


@contextmanager
def _stdio_proxy(
    url: str, *command: str, env: dict[str, str] | None = None
) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen(
        [*(command or BALLAST_CMD), "mcp", "--url", url],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=_clean_env(env),
    ) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()


def _send_tool(proc: subprocess.Popen[str], name: str, arguments: dict[str, Any]) -> None:
    assert proc.stdin
    params = {"name": name, "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


def _reserve_over_stdio(proc: subprocess.Popen[str]) -> str:
    _send_tool(proc, "reserve_memory", {"owner": "same", "size": "1MiB"})
    assert proc.stdout
    result = json.loads(proc.stdout.readline())["result"]
    assert not result["isError"], result
    return str(result["structuredContent"]["reservation"]["reservation_id"])


def _reserved(client: BallastClient) -> set[str]:
    return {r["reservation_id"] for r in client.call("GET", "/reservations")}


def test_stdio_proxy_that_dies_leaves_another_proxy_alone(
    fake_daemon: CrossPlatformDaemon,
) -> None:
    client = fake_daemon.client()
    with _stdio_proxy(fake_daemon.url) as first, _stdio_proxy(fake_daemon.url) as second:
        mine, other = _reserve_over_stdio(first), _reserve_over_stdio(second)
        assert _reserved(client) == {mine, other}
        first.kill()
        _wait_for(lambda: _reserved(client) == {other}, 5)
        assert second.stdin
        second.stdin.close()
        _wait_for(lambda: not _reserved(client), 5)


def test_stdio_proxy_tracks_again_after_a_restart_of_the_daemon(tmp_path: Path) -> None:
    cfg = _write_daemon_config(tmp_path, driver="fake", workloads=[])
    daemon = CrossPlatformDaemon(tmp_path, cfg, driver="fake", listen=free_port())
    daemon.start()
    try:
        with _stdio_proxy(daemon.url) as proxy:
            before = _reserve_over_stdio(proxy)
            daemon.crash()
            daemon.start()
            client = daemon.client()
            after = _reserve_over_stdio(proxy)
            assert _reserved(client) == {before, after}
            proxy.kill()
            _wait_for(lambda: _reserved(client) == {before}, 5)
    finally:
        daemon.stop()


def test_stdio_proxy_ends_after_eof_though_the_daemon_never_answers() -> None:
    """The proxy asks a server that accepts and then says nothing."""
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        with _stdio_proxy(url) as proxy:
            _send_tool(proxy, "get_status", {})
            conn, _ = silent.accept()
            with conn:
                assert proxy.stdin
                proxy.stdin.close()
                assert proxy.wait(timeout=EOF_GRACE_S + 10) == 1


def test_stdio_cleanup_of_a_user_installation(
    fake_daemon: CrossPlatformDaemon, tmp_path: Path
) -> None:
    """``ballastd`` is importable from the user's site directory only."""
    python = getattr(sys, "_base_executable", None) or sys.executable
    env = {"PYTHONUSERBASE": str(tmp_path / "user")}
    ask = [python, "-m", "site", "--user-site"]
    found = subprocess.run(
        ask, env=_clean_env(env), text=True, capture_output=True, timeout=30, check=False
    )
    site_dir = Path(found.stdout.strip())
    site_dir.mkdir(parents=True)
    installed = {str(Path(module.__file__ or "").parents[1]) for module in (ballastd, pytest)}
    (site_dir / "ballastd-test.pth").write_text("\n".join(sorted(installed)), encoding="utf-8")
    client = fake_daemon.client()
    with _stdio_proxy(fake_daemon.url, python, "-m", "ballastd", env=env) as proxy:
        made = _reserve_over_stdio(proxy)
        assert _reserved(client) == {made}
        proxy.kill()
        _wait_for(lambda: not _reserved(client), 5)


def test_concurrent_client_stress_api_cli_mcp(fake_daemon: CrossPlatformDaemon) -> None:
    """Stress a live daemon with concurrent API, CLI, and MCP streamable-http clients.

    All leases and reservations of one moment fit into the pool, so every operation has to
    succeed: a refusal is as much a failure as a 5xx.
    """
    url = fake_daemon.url
    log = StressLog()

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [
            *[pool.submit(_stress_api_worker, url, i, log) for i in range(STRESS_API)],
            *[pool.submit(_stress_mcp_worker, url, i, log) for i in range(STRESS_MCP)],
            *[pool.submit(_stress_cli_worker, url, i, log) for i in range(2)],
        ]
        for fut in futures:
            fut.result()

    assert log.errors == [], f"concurrent stress errors: {log.errors}"
    api_ops, mcp_ops = STRESS_API * STRESS_STEPS, STRESS_MCP * STRESS_STEPS
    assert log.done == {
        **dict.fromkeys(("api reserve", "api renew", "api release"), api_ops),
        **dict.fromkeys(("lease", "lease renew", "lease release"), api_ops),
        **dict.fromkeys(("mcp get_status", "mcp list_reservations"), mcp_ops),
        **dict.fromkeys(("mcp plan_workload", "mcp reserve", "mcp release"), mcp_ops),
        "cli": 6,
    }

    api = fake_daemon.client()
    _wait_for(lambda: api.call("GET", "/leases") == [], timeout=15.0, what="all leases released")
    _wait_for(
        lambda: api.call("GET", "/reservations") == [],
        timeout=15.0,
        what="all reservations released",
    )
    final = api.call("GET", "/status")
    assert final["pools"][0]["debt_bytes"] == 0
    assert final["pools"][0]["reserved_bytes"] == 0
    assert final["pools"][0]["headroom_bytes"] == 64 * GIB

    fake_daemon.stop()
    checked = _ballast("state", "check", str(fake_daemon.db))
    assert checked.returncode == 0, checked.stderr


def test_adversarial_malformed_requests_auth_csrf_and_mcp(
    auth_fake_daemon: CrossPlatformDaemon,
) -> None:
    """Verify malformed HTTP/MCP payloads, CSRF origins, and bad auth fail closed."""
    url = auth_fake_daemon.url
    auth_headers = {
        "Authorization": f"Bearer {MUTATE_TOKEN}",
        "Content-Type": "application/json",
    }

    for bad_body in (b"{not-json", b'{"workload":', b"[]", b'"scalar"', b"123", b"null", b""):
        code, raw = _raw_http(f"{url}/leases", "POST", bad_body, auth_headers)
        assert code == 422, f"body={bad_body!r} got {code} {raw!r}"
        assert "error" in json.loads(raw)

    code, _ = _raw_http(
        f"{url}/leases",
        "POST",
        b'{"workload": "alpha", "owner": "x", "unknown_field": 1}',
        auth_headers,
    )
    assert code == 422

    code, _ = _raw_http(f"{url}/no-such-route", "GET", None, auth_headers)
    assert code == 404

    code, _ = _raw_http(f"{url}/health", "DELETE", None, auth_headers)
    assert code == 405

    code, _ = _raw_http(
        f"{url}/leases",
        "POST",
        b'{"workload": "alpha", "owner": "x"}',
        {**auth_headers, "Origin": "https://evil.example"},
    )
    assert code == 403

    code, _ = _raw_http(
        f"{url}/leases",
        "POST",
        b'{"workload": "alpha", "owner": "x"}',
        {"Authorization": f"Bearer {READ_TOKEN}", "Content-Type": "application/json"},
    )
    assert code == 403

    code, _ = _raw_http(
        f"{url}/status",
        "GET",
        None,
        {"Authorization": "Bearer wrong-token-0000000000"},
    )
    assert code == 401

    mcp_headers = {
        **auth_headers,
        "Accept": "application/json",
        "MCP-Protocol-Version": "2025-03-26",
    }
    code, raw = _raw_http(f"{url}/mcp", "POST", b"{broken json", mcp_headers)
    assert code == 400
    assert json.loads(raw)["error"]["code"] == -32700

    code, raw = _raw_http(
        f"{url}/mcp",
        "POST",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "no/such/method"}).encode("utf-8"),
        mcp_headers,
    )
    assert code == 200
    assert json.loads(raw)["error"]["code"] == -32601

    code, raw = _raw_http(
        f"{url}/mcp",
        "POST",
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "plan_workload", "arguments": {"workload": "alpha", "bad": 1}},
            }
        ).encode("utf-8"),
        mcp_headers,
    )
    assert code == 200
    assert json.loads(raw)["result"]["isError"] is True


def _assert_serving(daemon: CrossPlatformDaemon) -> None:
    """The process lives, answers a new connection and never lost its listener."""

    def healthy() -> bool:
        try:
            return daemon.client().request("GET", "/health").status == 200
        except DaemonUnreachable:
            return False

    try:
        _wait_for(healthy, timeout=15.0, what="daemon /health")
    except AssertionError as exc:
        assert daemon.proc is not None
        raise AssertionError(f"{exc}; exit={daemon.proc.poll()}\n{daemon.log()[-3000:]}") from None
    assert daemon.proc is not None
    assert daemon.proc.poll() is None
    assert "Accept failed on a socket" not in daemon.log()


def test_adversarial_resets_before_accept_keep_the_listener(
    fake_daemon: CrossPlatformDaemon,
) -> None:
    """Clients that reset their connection before it is accepted must not end the service.

    On Windows a reset fails the pending ``AcceptEx`` with error 64. asyncio of Python 3.11 and
    3.12 then closes the listener for good, so the daemon ran on but nobody could reach it.
    """

    def reset(_: int) -> None:
        with suppress(OSError):
            sock = socket.create_connection(("127.0.0.1", fake_daemon.port), timeout=5.0)
            sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if ON_WINDOWS else "ii", 1, 0)
            )
            sock.close()

    for _ in range(RESET_ROUNDS):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(reset, range(RESETS_PER_ROUND)))
        _assert_serving(fake_daemon)
    assert "Traceback" not in fake_daemon.log()


@pytest.mark.skipif(not ON_WINDOWS, reason="select() takes 512 sockets on Windows only")
def test_windows_many_idle_connections_do_not_end_the_daemon(
    fake_daemon: CrossPlatformDaemon,
) -> None:
    """Connections that send nothing, more than ``select()`` can watch, leave the daemon serving."""
    held: list[socket.socket] = []
    try:
        for _ in range(IDLE_CONNECTIONS):
            try:
                held.append(socket.create_connection(("127.0.0.1", fake_daemon.port), timeout=10.0))
            except OSError as exc:
                raise AssertionError(
                    f"connection {len(held) + 1} failed: {exc!r}\n{fake_daemon.log()[-3000:]}"
                ) from None
        _assert_serving(fake_daemon)
        assert fake_daemon.client().call("GET", "/status")["pools"][0]["headroom_bytes"] == 64 * GIB
    finally:
        for sock in held:
            sock.close()
    _assert_serving(fake_daemon)


def test_adversarial_abrupt_client_disconnects(fake_daemon: CrossPlatformDaemon) -> None:
    """Abrupt TCP disconnects and RSTs mid-request must not crash or hang the daemon."""
    port = fake_daemon.port

    def abort_connection(payload: bytes, *, rst: bool) -> None:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            if rst:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.sendall(payload)

    partial_requests = [
        b'POST /leases HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 4096\r\n\r\n{"workload":',
        b"GET /sta",
        (
            b"POST /reservations HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n10\r\nabc"
        ),
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [
            pool.submit(
                abort_connection, partial_requests[i % len(partial_requests)], rst=i % 2 == 0
            )
            for i in range(12)
        ]
        for fut in futs:
            with suppress(OSError):
                fut.result()

    _assert_serving(fake_daemon)
    api = fake_daemon.client()
    acquired = api.call("POST", "/leases", {"workload": "alpha", "owner": "post-rst"})
    lid = acquired["lease"]["lease_id"]
    api.call("DELETE", f"/leases/{lid}", {"owner": "post-rst", "wait": True})
    assert api.call("GET", "/leases") == []


def test_adversarial_duplicate_daemon_start_fails_closed(
    fake_daemon: CrossPlatformDaemon,
) -> None:
    """A second daemon pointing to the same state directory must refuse to start."""
    second = _ballast(
        "serve",
        "--config",
        str(fake_daemon.config),
        "--fake",
        "--host",
        "127.0.0.1",
        "--port",
        str(free_port()),
        timeout=90.0,
    )
    assert second.returncode != 0
    assert "another ballastd already owns" in second.stderr
    assert fake_daemon.client().request("GET", "/health").status == 200
    assert fake_daemon.client().call("GET", "/status")["pools"][0]["headroom_bytes"] == 64 * GIB


def test_adversarial_stale_pid_reuse_never_signalled() -> None:
    """A stale ProcessIdentity with mismatched start ticks is never treated as alive or killed."""
    my_pid = os.getpid()
    if ON_WINDOWS:
        api = Kernel32()
        probe = WindowsJobProbe(api)
        actual_created = api.created_at(api.current_process())
        stale = ProcessIdentity(
            boot_id=probe.boot_id,
            pid=my_pid,
            start_time_ticks=actual_created + 1,
            cgroup_path="/ballast-job/stale-test",
        )
        assert probe.is_alive(stale) is False
    elif ON_LINUX:
        driver = DemoDriver()
        stat_raw = Path(f"/proc/{my_pid}/stat").read_text(encoding="ascii")
        actual_ticks = int(stat_raw.rpartition(") ")[2].split()[19])
        stale = ProcessIdentity(
            boot_id=driver.boot_id,
            pid=my_pid,
            start_time_ticks=actual_ticks + 1,
            cgroup_path=demo_cgroup("stale", my_pid, actual_ticks + 1),
        )
        assert driver.is_alive(stale) is False
        driver.request_stop(stale)
        driver.kill(stale)
    else:
        pytest.skip("stale PID reuse test targets Windows and Linux")


def test_adversarial_permission_and_bind_errors(tmp_path: Path) -> None:
    """Unwritable state path, non-loopback bind without auth, and insecure env file fail closed."""
    blocking_file = tmp_path / "state"
    blocking_file.write_text("not a directory", encoding="utf-8")
    cfg = _write_daemon_config(
        tmp_path,
        driver="fake",
        workloads=[{"name": "alpha", "charge": "1GiB", "argv": [sys.executable, "-c", "pass"]}],
    )
    bad_state = _ballast(
        "serve",
        "--config",
        str(cfg),
        "--fake",
        "--port",
        str(free_port()),
        timeout=90.0,
    )
    assert bad_state.returncode != 0
    assert "FileExistsError" in bad_state.stderr
    assert "Application startup failed" in bad_state.stderr

    good_dir = tmp_path / "good"
    good_dir.mkdir()
    good_cfg = _write_daemon_config(
        good_dir,
        driver="fake",
        workloads=[{"name": "alpha", "charge": "1GiB", "argv": [sys.executable, "-c", "pass"]}],
    )
    refused_bind = _ballast(
        "serve",
        "--config",
        str(good_cfg),
        "--fake",
        "--host",
        "0.0.0.0",
        "--port",
        str(free_port()),
        timeout=90.0,
    )
    assert refused_bind.returncode == 2
    assert "refusing to bind" in refused_bind.stderr

    if not ON_WINDOWS:
        env_file = good_dir / "ballastd.env"
        env_file.write_text(f"BALLASTD_MUTATE_TOKEN={MUTATE_TOKEN}\n", encoding="utf-8")
        env_file.chmod(0o644)
        bad_env = _ballast(
            "serve",
            "--config",
            str(good_cfg),
            "--fake",
            "--env-file",
            str(env_file),
            "--port",
            str(free_port()),
            timeout=90.0,
        )
        assert bad_env.returncode == 2
        assert "has mode 0644" in bad_env.stderr
        assert MUTATE_TOKEN not in (bad_env.stdout + bad_env.stderr)


def test_adversarial_very_large_inputs(fake_daemon: CrossPlatformDaemon) -> None:
    """Oversized bodies, huge identifiers, and out-of-range byte counts are rejected cleanly."""
    url = fake_daemon.url
    headers = {"Content-Type": "application/json"}

    huge_owner = "a" * 65536
    code, raw = _raw_http(
        f"{url}/leases",
        "POST",
        json.dumps({"workload": "alpha", "owner": huge_owner}).encode("utf-8"),
        headers,
    )
    assert code == 422, raw

    huge_label = "x" * 65536
    code, raw = _raw_http(
        f"{url}/reservations",
        "POST",
        json.dumps({"owner": "big", "size": "1GiB", "label": huge_label}).encode("utf-8"),
        headers,
    )
    assert code == 422, raw

    for bad_size in ("999999999999999999999999GiB", MAX_BYTES + 1, -1):
        code, raw = _raw_http(
            f"{url}/reservations",
            "POST",
            json.dumps({"owner": "big", "size": bad_size}).encode("utf-8"),
            headers,
        )
        assert code == 422, f"size={bad_size!r} got {code}"

    oversized_body = json.dumps(
        {"owner": "big", "size": "1GiB", "extra": "z" * (2 * 1024 * 1024)}
    ).encode("utf-8")
    code, _ = _raw_http(f"{url}/reservations", "POST", oversized_body, headers)
    assert 400 <= code < 500

    assert fake_daemon.client().request("GET", "/health").status == 200
    assert fake_daemon.client().call("GET", "/status")["pools"][0]["headroom_bytes"] == 64 * GIB
