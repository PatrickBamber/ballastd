"""Cross-platform Windows and Linux end-to-end and adversarial tests for ``bcoord``."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

import pytest

ON_WINDOWS: bool = sys.platform == "win32"
ON_LINUX: bool = sys.platform.startswith("linux")
BCOORD_CMD = [sys.executable, "-m", "ballastd_coord"]
BALLAST_CMD = [sys.executable, "-m", "ballastd"]
NO_DAEMON = "http://127.0.0.1:1"
BALLASTD_REQUIRED = os.environ.get("BCOORD_E2E_NEEDS_BALLASTD") == "1"

_TREE_SCRIPT = """
import json, os, subprocess, sys, time
from pathlib import Path

mode = sys.argv[1]
out_path = Path(sys.argv[2])


def publish(path, text):
    draft = path.with_name(path.name + ".draft")
    draft.write_text(text, encoding="utf-8")
    os.replace(draft, path)


if mode == "grandchild":
    time.sleep(600)
elif mode == "child":
    gc = subprocess.Popen(
        [sys.executable, "-c", sys.argv[3], "grandchild", str(out_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    publish(out_path.parent / "gc.pid", str(gc.pid))
    time.sleep(600)
else:
    script = sys.argv[3]
    child = subprocess.Popen(
        [sys.executable, "-c", script, "child", str(out_path), script],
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


def _linux_pid_alive(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return False
    _, _, tail = raw.rpartition(") ")
    fields = tail.split()
    return bool(fields) and fields[0] not in ("Z", "X", "x")


def _linux_pid_dead(pid: int) -> bool:
    return not _linux_pid_alive(pid)


class IsolatedHome:
    """Isolated HOME / XDG config and state directory for ``bcoord`` tests.

    ``BALLAST_URL`` names a loopback port that refuses connections unless a test names its own
    daemon, so ``bcoord`` never asks a ballastd that already runs on this computer.
    """

    def __init__(self, root: Path, extra_env: dict[str, str] | None = None) -> None:
        self.root = root
        self.config_dir = root / "config"
        self.state_dir = root / "state"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BALLAST")}
        self.env.pop("BCOORD_JOB", None)
        bin_dir = str(Path(sys.executable).parent)
        current_path = self.env.get("PATH", "")
        self.env.update(
            {
                "HOME": str(root),
                "USERPROFILE": str(root),
                "XDG_CONFIG_HOME": str(self.config_dir),
                "XDG_STATE_HOME": str(self.state_dir),
                "PATH": f"{bin_dir}{os.pathsep}{current_path}",
                "BALLAST_URL": NO_DAEMON,
            }
        )
        if extra_env:
            self.env.update(extra_env)

    def run(
        self,
        *args: str,
        timeout: float = 120.0,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.env if extra_env is None else {**self.env, **extra_env}
        return subprocess.run(
            [*BCOORD_CMD, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def status_json(self) -> dict[str, Any]:
        done = self.run("status", "--json")
        assert done.returncode == 0, done.stderr
        data: dict[str, Any] = json.loads(done.stdout)
        return data


def _start_fake_ballastd(root: Path) -> tuple[subprocess.Popen[bytes], str]:
    cfg = root / "ballastd.toml"
    cfg.write_text(
        'state_dir = "daemon_state"\n'
        "[daemon]\n"
        'driver = "fake"\n'
        "sweep_interval_s = 0.2\n"
        "reap_interval_s = 0.5\n"
        "psi_guard = false\n"
        "[topology]\n"
        "[[topology.pools]]\n"
        'id = "ram"\n'
        'kind = "unified"\n'
        'capacity_bytes = "32GiB"\n'
        'floor_bytes = "2GiB"\n'
        "[[topology.domains]]\n"
        'id = "host"\n'
        'kind = "host"\n'
        'pool = "ram"\n',
        encoding="utf-8",
    )
    log_path = root / "ballastd.log"
    log_file = log_path.open("wb")
    env = {
        "PYTHONUNBUFFERED": "1",
        **{k: v for k, v in os.environ.items() if not k.startswith("BALLAST")},
    }
    proc = subprocess.Popen(
        [
            *BALLAST_CMD,
            "serve",
            "--config",
            str(cfg),
            "--fake",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
        ],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env=env,
    )
    log_file.close()
    port_holder: list[int] = []

    def ready() -> bool:
        if proc.poll() is not None:
            raise AssertionError(log_path.read_text(encoding="utf-8", errors="replace"))
        if not log_path.exists():
            return False
        text = log_path.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"listening on http://127[.]0[.]0[.]1:(\d+)", text)
        if not match:
            return False
        port = int(match.group(1))
        try:
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as resp:
                if resp.status != 200:
                    return False
        except (OSError, URLError):
            return False
        port_holder.append(port)
        return True

    _wait_for(ready, timeout=90.0, what="fake ballastd for bcoord")
    return proc, f"http://127.0.0.1:{port_holder[0]}"


def test_bcoord_ballastd_integration_reservation_lifecycle(tmp_path: Path) -> None:
    """Verify bcoord reserves and releases memory through a live ballastd daemon.

    Skipped only where ballastd is not installed. CI sets ``BCOORD_E2E_NEEDS_BALLASTD=1`` in a job
    that installs it, and a missing ballastd is then a failure.
    """
    if importlib.util.find_spec("ballastd") is None:
        assert not BALLASTD_REQUIRED, "ballastd has to be installed for this run"
        pytest.skip("ballastd is not installed")
    search = IsolatedHome(tmp_path / "home").env["PATH"]
    assert shutil.which("ballast", path=search) is not None, "ballastd has no ballast command"
    proc, url = _start_fake_ballastd(tmp_path)
    try:
        home = IsolatedHome(tmp_path / "home", extra_env={"BALLAST_URL": url})
        assert home.run("enable").returncode == 0
        status = home.run("status")
        assert status.returncode == 0, status.stderr
        assert "checked by ballastd" in status.stdout

        check_code = (
            "import json, sys, urllib.request; "
            f"raw = urllib.request.urlopen({url + '/reservations'!r}, timeout=15).read(); "
            "items = json.loads(raw); "
            "print(len(items), items[0]['label'] if items else ''); "
            "raise SystemExit(4)"
        )
        done = home.run(
            "run",
            "--class",
            "latency",
            "--mem",
            "1G",
            "--label",
            "coord-e2e",
            "--",
            sys.executable,
            "-c",
            check_code,
            timeout=180.0,
        )
        assert done.returncode == 4, done.stderr
        assert done.stdout.strip() == "1 coord-e2e"

        after = subprocess.run(
            [*BALLAST_CMD, "reservations", "--url", url, "--json"],
            capture_output=True,
            text=True,
            timeout=60.0,
            check=True,
        )
        assert json.loads(after.stdout) == []

        refused = home.run(
            "run",
            "--mem",
            "900T",
            "--max-wait",
            "1",
            "--",
            sys.executable,
            "-c",
            "print('never')",
        )
        assert refused.returncode == 75
        assert "ballastd has room for" in refused.stderr
    finally:
        proc.terminate()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=15.0)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10.0)


def test_bcoord_isolated_home_reaches_no_running_daemon(tmp_path: Path) -> None:
    """Without a daemon of its own, a test home names an address where nothing listens."""
    home = IsolatedHome(tmp_path)
    assert home.env["BALLAST_URL"] == NO_DAEMON
    assert [key for key in home.env if key.startswith("BALLAST")] == ["BALLAST_URL"]
    assert home.run("enable").returncode == 0
    status = home.run("status")
    assert status.returncode == 0, status.stderr
    assert "checked by ballastd" not in status.stdout


def test_bcoord_linux_submit_cancel_process_tree_teardown(tmp_path: Path) -> None:
    """On Linux, cancelling a submitted bcoord job tears down root, child, and grandchild."""
    if not ON_LINUX:
        pytest.skip("bcoord submit/cancel is POSIX-only")
    if shutil.which("ps") is None:
        pytest.skip("ps is required for bcoord submit")

    home = IsolatedHome(tmp_path)
    assert home.run("enable").returncode == 0
    pids_file = tmp_path / "bcoord_tree.json"
    submitted = home.run(
        "submit",
        "--key",
        f"tree-{uuid.uuid4().hex[:8]}",
        "--",
        sys.executable,
        "-c",
        _TREE_SCRIPT,
        "root",
        str(pids_file),
        _TREE_SCRIPT,
    )
    assert submitted.returncode == 0, submitted.stderr
    job_id = submitted.stdout.strip()
    pids: dict[str, int] = {}
    try:
        _wait_for(pids_file.exists, timeout=30.0, what="bcoord submitted process tree PIDs")
        pids = json.loads(pids_file.read_text(encoding="utf-8"))
        assert len({pids["root"], pids["child"], pids["grandchild"]}) == 3
        for role, pid in pids.items():
            assert _linux_pid_alive(pid), f"{role} ({pid}) should be running"

        cancelled = home.run("cancel", job_id)
        assert cancelled.returncode == 0, cancelled.stderr
        waited = home.run("wait", job_id, "--timeout", "30")
        assert waited.returncode == 143, waited.stderr

        for role, pid in pids.items():
            _wait_for(
                partial(_linux_pid_dead, pid),
                timeout=15.0,
                what=f"bcoord cancel teardown of {role} ({pid})",
            )
    finally:
        for pid in pids.values():
            if _linux_pid_alive(pid):
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, 9)


def test_bcoord_concurrent_runs_and_status(tmp_path: Path) -> None:
    """Concurrent bcoord runs and status checks must not corrupt state or leak jobs."""
    home = IsolatedHome(tmp_path)
    assert home.run("enable").returncode == 0
    errors: list[str] = []

    def run_worker(idx: int) -> None:
        done = home.run(
            "run",
            "--class",
            "latency",
            "--label",
            f"conc-{idx}",
            "--",
            sys.executable,
            "-c",
            f"import time; time.sleep(0.1); print({idx})",
        )
        if done.returncode != 0 or done.stdout.strip() != str(idx):
            errors.append(
                f"worker {idx}: rc={done.returncode} out={done.stdout!r} err={done.stderr!r}"
            )

    def status_worker(idx: int) -> None:
        for _ in range(3):
            done = home.run("status", "--json")
            if done.returncode != 0:
                errors.append(f"status {idx}: rc={done.returncode} err={done.stderr!r}")
                continue
            data = json.loads(done.stdout)
            if "jobs" not in data:
                errors.append(f"status {idx}: missing jobs key")

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            *[pool.submit(run_worker, i) for i in range(4)],
            *[pool.submit(status_worker, i) for i in range(2)],
        ]
        for fut in futures:
            fut.result()

    assert errors == [], errors
    assert home.status_json()["jobs"] == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("weights.batch", "0"),
        ("weights.batch", "-5"),
        ("weights.batch", "notanumber"),
        ("unknown.setting", "10"),
        ("limits.allowed", "maybe"),
    ],
)
def test_bcoord_config_validation_rejects_invalid_values(
    tmp_path: Path, key: str, value: str
) -> None:
    """Invalid, unknown, and boundary bcoord config settings are rejected with exit 2."""
    home = IsolatedHome(tmp_path)
    assert home.run("enable").returncode == 0
    bad = home.run("config", "set", key, value)
    assert bad.returncode == 2, f"expected rc=2 for {key}={value}, got {bad.returncode}"
    assert home.status_json()["enabled"] is True


def test_bcoord_adversarial_corrupt_state_and_bad_inputs(tmp_path: Path) -> None:
    """Corrupt job records, nonexistent commands, disallowed --cpus, and huge labels fail safely."""
    home = IsolatedHome(tmp_path)
    assert home.run("enable").returncode == 0

    jobs_dir = home.state_dir / "bcoord" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (jobs_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (jobs_dir / "stale.json").write_text(
        json.dumps({"id": "stale", "kind": "batch", "name": "ghost", "pid": 999999999}),
        encoding="utf-8",
    )
    status = home.status_json()
    assert status["jobs"] == []

    missing = home.run("run", "--", "definitely_not_a_real_command_ballastd_xyz")
    assert missing.returncode == 127

    bad_cpus = home.run("run", "--cpus", "1", "--", sys.executable, "-c", "pass")
    assert bad_cpus.returncode == 2

    long_label = "L" * 500
    done = home.run(
        "run",
        "--class",
        "latency",
        "--label",
        long_label,
        "--",
        sys.executable,
        "-c",
        "print('ok')",
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"
