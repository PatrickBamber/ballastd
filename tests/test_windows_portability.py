"""Windows portability: nothing needs POSIX facilities it cannot do without.

The daemon's own Windows parts are covered by ``test_windows_process`` and
``test_windows_gpu``; here the CLI, the state store and the doctor are.

Two layers:

* A subprocess that *simulates Windows* before ``ballastd`` is imported:
  ``fcntl``/``pwd``/``grp``/``resource``/``termios`` cannot be imported,
  ``os.getuid``/``geteuid``/``fchmod`` (and friends), ``signal.SIGKILL`` and
  ``socket.AF_UNIX`` are gone, ``sys.platform == "win32"`` and a stub ``msvcrt``
  grants every lock. It drives the
  real CLI with click's runner and reports exit codes and output as JSON.
  Remote commands talk to a stub HTTP server on loopback; nothing touches
  host services (GPU telemetry is stubbed out).
* In-process unit tests with ``sys.platform`` monkeypatched to ``win32``.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd import cli, hostos
from ballastd import service as svc
from ballastd.api.server import _bind_option, _lock_socket_path
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.config import DaemonConfig, load_config, windows_problem
from ballastd.delegation import resolve_config_cgroups
from ballastd.doctor import CheckStatus, run_doctor
from ballastd.drivers.demo import DemoDriver
from ballastd.drivers.process import ProcessDriver
from ballastd.errors import (
    PlatformUnsupportedError,
    ProbeError,
    StateStoreCorrupt,
    StateStoreLocked,
    StateStoreUnavailable,
)
from ballastd.hostsetup import detected_config, render_config
from ballastd.probes import (
    AppleGpuProbe,
    GpuMemory,
    GpuVendor,
    HardwareDetector,
    host_memory,
    windows_jobs,
)
from ballastd.probes.host_memory import native_total_memory
from ballastd.service import ServiceError, resolve_platform, write_atomic
from ballastd.store import StateStore
from ballastd.store.lock import StateDirLock, check_state_dir
from ballastd.topology import PoolKind, Topology
from ballastd.workload import LaunchSpec
from tests.fake_mac import MAC_BOOT, FakeMac
from tests.windows_fakes import FakeMsvcrt

_GIB = 2**30

_HARNESS = r"""
import importlib
import importlib.abc
import json
import os
import signal
import socket
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

# Stdlib and third-party modules that pick a platform backend at import time are
# loaded first (on real Windows they load their Windows backends); everything from
# ballastd is imported only after the simulation is in place.
import asyncio
import click.testing
import ctypes
import fastapi
import getpass
import http.client
import plistlib
import pydantic
import shutil
import sqlite3
import subprocess
import tempfile
import uvicorn

assert (asyncio, ctypes, fastapi, getpass, plistlib, pydantic, shutil, sqlite3, subprocess)
assert (tempfile, uvicorn, http.client)

BLOCKED = {"fcntl", "pwd", "grp", "resource", "termios"}


class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


for name in [m for m in sys.modules if m.partition(".")[0] in BLOCKED]:
    del sys.modules[name]
sys.meta_path.insert(0, Blocker())
for attr in (
    "getuid", "geteuid", "getgid", "getegid", "fchmod", "killpg", "pidfd_open", "O_DIRECTORY"
):
    if hasattr(os, attr):
        delattr(os, attr)
sys.modules["msvcrt"] = types.SimpleNamespace(
    LK_NBLCK=2, LK_UNLCK=0, locking=lambda fd, mode, nbytes: None
)
del signal.SIGKILL
del socket.AF_UNIX
sys.platform = "win32"
sys.base_prefix = "C:\\Python312"
_which = shutil.which


def posix_which(*args, **kwargs):  # shutil.which needs _winapi on "win32": not here
    sys.platform = "linux"
    try:
        return _which(*args, **kwargs)
    finally:
        sys.platform = "win32"


shutil.which = posix_which

import ballastd.cli as cli  # noqa: E402
from ballastd.probes import host_memory, nvml, windows_gpu

assert "fcntl" not in sys.modules
host_memory._windows_total_memory = lambda: 32 * 2**30  # no kernel32 here
nvml.NvmlProbe.read_gpu_memory = lambda self: ()  # never run nvidia-smi in tests
windows_gpu.WindowsGpuProbe.inventory = lambda self: ((), ())
import ballastd.service

ballastd.service._windows_user = lambda: "S-1-5-21-1"  # no advapi32 here
ballastd.service.run_command = lambda argv: ballastd.service.CommandResult(1)  # no schtasks


class Stub(BaseHTTPRequestHandler):
    def _reply(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"stub": True, "path": self.path, "checks": {}, "feasible": True})
        body = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _reply

    def log_message(self, *args):
        pass


httpd = HTTPServer(("127.0.0.1", 0), Stub)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{httpd.server_address[1]}"

closed = socket.socket()
closed.bind(("127.0.0.1", 0))
dead_url = f"http://127.0.0.1:{closed.getsockname()[1]}"  # bound, never listening

workdir, config, state, valid = sys.argv[1:5]
commands = {
    "version": ["--version"],
    "help": ["--help"],
    "service_help": ["service", "print", "--help"],
    "mcp_config": ["mcp", "config", "--client", "claude-code", "--json"],
    "mcp_config_http": ["mcp", "config", "--transport", "streamable-http", "--url", url],
    "init_detect": ["init", "--detect", "--state-dir", "state"],
    "init_detect_file": ["init", "--detect", "-o", os.path.join(workdir, "out.toml")],
    "doctor": ["doctor", "--json"],
    "doctor_config": ["doctor", "--config", config, "--json"],
    "config_check": ["config", "check", config, "--json"],
    "service_print": ["service", "print", "--executable", sys.executable],
    "service_status": ["service", "status", "--json"],
    "service_install": [
        "service", "install", "--dry-run", "--json", "--executable", sys.executable
    ],
    "service_uninstall": ["service", "uninstall", "--json"],
    "remote_status": ["status", "--url", url, "--json"],
    "remote_plan": ["plan", "demo", "--url", url, "--json"],
    "remote_unreachable": ["status", "--url", dead_url, "--json", "--timeout", "5"],
    "uds_client": ["status", "--uds", os.path.join(workdir, "sock"), "--json"],
    "serve_demo": ["serve", "--config", config, "--demo", "--port", "0"],
    "serve_uds": ["serve", "--config", config, "--no-tcp", "--uds", os.path.join(workdir, "s")],
    "state_check": ["state", "check", valid, "--json"],
    "state_check_corrupt": ["state", "check", state, "--json"],
    "local_status": ["status", "--state", valid, "--json"],
    "calibrate": ["calibrate", "--json"],
}
runner = click.testing.CliRunner()
results = {}
for key, argv in commands.items():
    result = runner.invoke(cli.main, argv, catch_exceptions=True)
    exc = result.exception
    crashed = exc is not None and not isinstance(exc, SystemExit)
    results[key] = {
        "exit": result.exit_code,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "crash": repr(exc) if crashed else None,
    }
imports = {}
for module in (
    "ballastd.api.server",
    "ballastd.store",
    "ballastd.service",
    "ballastd.doctor",
    "ballastd.drivers.demo",
    "ballastd.drivers.process",
    "ballastd.drivers.windows_process",
    "ballastd.mcp.transports",
):
    try:
        importlib.import_module(module)
        imports[module] = None
    except Exception as exc:  # noqa: BLE001 - reported to the test
        imports[module] = repr(exc)
results["module_imports"] = imports
results["leaked_posix_modules"] = sorted(BLOCKED & set(sys.modules))
print("@@RESULTS@@" + json.dumps(results))
"""


@pytest.fixture(autouse=True)
def ordinary_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """The simulated host has a Python from python.org, whichever one runs the tests."""
    monkeypatch.setattr(sys, "base_prefix", "C:\\Python312")


@pytest.fixture(scope="module")
def simulated(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    workdir = tmp_path_factory.mktemp("win")
    config = workdir / "ballastd.toml"
    config.write_text(
        render_config(
            Topology.unified(capacity_bytes=16 * _GIB, floor_bytes=0),
            state_dir=str(workdir / "state"),
            driver="fake",
        ),
        encoding="utf-8",
    )
    state = workdir / "state.db"
    state.write_bytes(b"SQLite format 3\x00")
    valid = workdir / "valid.db"
    StateStore.create(valid).close()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BALLAST", "PYTEST"))}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["XDG_CONFIG_HOME"] = str(workdir / "xdg")  # never this host's ballastd config/tokens
    done = subprocess.run(  # noqa: S603 - our own interpreter and harness
        [sys.executable, "-c", _HARNESS, *map(str, (workdir, config, state, valid))],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=workdir,
        env=env,
    )
    assert done.returncode == 0, done.stderr
    marker = next(line for line in done.stdout.splitlines() if line.startswith("@@RESULTS@@"))
    results: dict[str, Any] = json.loads(marker.removeprefix("@@RESULTS@@"))
    return results


def _ok(simulated: dict[str, Any], key: str, code: int = 0) -> dict[str, Any]:
    result: dict[str, Any] = simulated[key]
    assert result["crash"] is None, (key, result)
    assert result["exit"] == code, (key, result)
    assert "fcntl" not in result["stderr"], (key, result)
    assert "Traceback" not in result["stderr"], (key, result)
    return result


def test_simulation_never_imports_posix_modules(simulated: dict[str, Any]) -> None:
    assert simulated["leaked_posix_modules"] == []


def test_daemon_modules_import_without_posix(simulated: dict[str, Any]) -> None:
    """Importing is safe everywhere; only *using* POSIX-only paths is refused."""
    assert simulated["module_imports"] == dict.fromkeys(simulated["module_imports"])
    assert "ballastd.store" in simulated["module_imports"]


@pytest.mark.parametrize("key", ["version", "help", "service_help", "mcp_config_http"])
def test_light_commands_work(simulated: dict[str, Any], key: str) -> None:
    _ok(simulated, key)


def test_version_and_help(simulated: dict[str, Any]) -> None:
    assert _ok(simulated, "version")["stdout"].startswith("ballast, version ")
    assert "serve" in _ok(simulated, "help")["stdout"]


def test_mcp_config_snippet(simulated: dict[str, Any]) -> None:
    snippet = json.loads(_ok(simulated, "mcp_config")["stdout"])
    assert "ballastd" in json.dumps(snippet)


def test_init_detect_reports_windows_host_honestly(simulated: dict[str, Any]) -> None:
    text = _ok(simulated, "init_detect")["stdout"]
    assert "Host: win32" in text
    assert "PSI=no, cgroup v2=no" in text
    assert str(16 * _GIB) not in text  # the host's own RAM (stubbed 32 GiB), not a default
    assert str(32 * _GIB) in text
    _ok(simulated, "init_detect_file")


def test_doctor_without_config_passes(simulated: dict[str, Any]) -> None:
    report = json.loads(_ok(simulated, "doctor")["stdout"])
    checks = {c["name"]: c for c in report["checks"]}
    assert report["ok"] is True
    assert report["hardware"]["platform"] == "win32"
    assert report["hardware"]["boot_id"] is None
    assert report["hardware"]["pools"][0]["capacity_bytes"] == 32 * _GIB
    assert checks["platform"]["status"] == "ok"
    assert "job objects" in checks["platform"]["detail"]
    for name in ("psi", "cgroup_v2", "dmem"):
        assert checks[name]["status"] == "warn"
        assert "Linux-only" in checks[name]["detail"]
    assert "cgroup_delegation" not in checks


def test_doctor_accepts_a_config_this_host_can_serve(simulated: dict[str, Any]) -> None:
    report = json.loads(_ok(simulated, "doctor_config")["stdout"])
    checks = {c["name"]: c for c in report["checks"]}
    assert report["ok"] is True
    assert checks["platform_config"]["status"] == "ok"
    assert checks["state_store"]["status"] == "ok"
    assert checks["config"]["status"] == "ok"
    _ok(simulated, "config_check")


def test_service_commands_work_with_the_task_scheduler(simulated: dict[str, Any]) -> None:
    printed = _ok(simulated, "service_print")["stdout"]
    assert "supervise" in printed
    assert "S-1-5-21-1" in printed
    status = json.loads(_ok(simulated, "service_status", 1)["stdout"])
    assert status["platform"] == "taskscheduler"
    assert status["state"]["running"] is False
    install = json.loads(_ok(simulated, "service_install")["stdout"])
    assert [command[:2] for command in install["commands"]] == [
        ["schtasks", "/End"],
        ["schtasks", "/Create"],
        ["schtasks", "/Run"],
    ]
    uninstall = json.loads(_ok(simulated, "service_uninstall")["stdout"])
    assert uninstall["commands"] == []


def test_remote_http_commands_work(simulated: dict[str, Any]) -> None:
    status = json.loads(_ok(simulated, "remote_status")["stdout"])
    assert status["path"] == "/status"
    assert status["ready"] is True
    plan = json.loads(_ok(simulated, "remote_plan")["stdout"])
    assert plan["path"] == "/plan"
    unreachable = _ok(simulated, "remote_unreachable", 3)
    assert json.loads(unreachable["stdout"])["error"]["code"] == "daemon_unreachable"


def test_unix_socket_client_refused_cleanly(simulated: dict[str, Any]) -> None:
    result = _ok(simulated, "uds_client", 2)
    assert "Unix domain sockets are not supported" in result["stderr"]


@pytest.mark.parametrize("key", ["serve_demo", "serve_uds", "calibrate"])
def test_linux_only_paths_refuse_with_platform_error(simulated: dict[str, Any], key: str) -> None:
    result = _ok(simulated, key, 2)
    assert "platform_unsupported: " in result["stderr"]
    assert "win32" in result["stderr"]


def test_local_state_store_is_readable(simulated: dict[str, Any]) -> None:
    assert json.loads(_ok(simulated, "state_check")["stdout"])["ok"] is True
    assert json.loads(_ok(simulated, "local_status")["stdout"])["leases"] == []
    corrupt = _ok(simulated, "state_check_corrupt", 2)
    assert "platform_unsupported" not in corrupt["stderr"]


# -- in-process: sys.platform == "win32" -----------------------------------------------


@pytest.fixture
def win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")


@pytest.mark.usefixtures("win32")
def test_require_posix_and_linux_raise_typed_error() -> None:
    with pytest.raises(PlatformUnsupportedError, match="not supported on win32") as info:
        hostos.require_posix("the thing")
    assert info.value.code == "platform_unsupported"
    with pytest.raises(PlatformUnsupportedError):
        hostos.require_linux("the thing")
    with pytest.raises(PlatformUnsupportedError):
        hostos.geteuid("the thing")
    with pytest.raises(PlatformUnsupportedError):
        hostos.getuid("the thing")


def test_missing_os_functions_raise_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    for attr in ("geteuid", "getuid"):
        monkeypatch.delattr(os, attr)
    with pytest.raises(PlatformUnsupportedError):
        hostos.geteuid("x")
    with pytest.raises(PlatformUnsupportedError):
        hostos.getuid("x")


def test_missing_fcntl_refuses_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    monkeypatch.setattr(hostos, "_HAVE_FLOCK", False)
    with pytest.raises(PlatformUnsupportedError):
        StateDirLock.acquire(tmp_path)
    assert not (tmp_path / "ballastd.lock").exists()


@pytest.mark.usefixtures("win32")
def test_state_store_and_lock_refuse_without_msvcrt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    with pytest.raises(PlatformUnsupportedError):
        check_state_dir(tmp_path)
    with pytest.raises(PlatformUnsupportedError):
        StateDirLock.acquire(tmp_path)
    with pytest.raises(PlatformUnsupportedError):
        StateStore.create(tmp_path / "state.db")
    with pytest.raises(PlatformUnsupportedError):
        StateStore.open(tmp_path / "state.db", read_only=True)


@pytest.mark.usefixtures("win32")
def test_unix_socket_lock_refuses_on_windows(tmp_path: Path) -> None:
    with pytest.raises(PlatformUnsupportedError):
        _lock_socket_path(tmp_path / "ballastd.sock")
    assert not (tmp_path / "ballastd.sock.lock").exists()


@pytest.mark.usefixtures("win32")
def test_local_drivers_refuse_on_windows() -> None:
    with pytest.raises(PlatformUnsupportedError, match="demo driver"):
        DemoDriver()
    with pytest.raises(PlatformUnsupportedError, match="process driver"):
        ProcessDriver()


@pytest.fixture
def windows_host(win32: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """``win32`` with byte-range locks, as far as the state store can tell."""
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt())


@pytest.mark.usefixtures("windows_host")
def test_state_directory_has_one_owner_on_windows(tmp_path: Path) -> None:
    lock = StateDirLock.acquire(tmp_path)
    with pytest.raises(StateStoreLocked, match="another ballastd"):
        StateDirLock.acquire(tmp_path)
    lock.release()
    lock.release()
    with StateDirLock.acquire(tmp_path) as again:
        assert again.held


def test_other_locking_errors_are_not_contention(
    windows_host: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def broken(fd: int, mode: int, nbytes: int) -> None:
        raise OSError(errno.EIO, "disk error")

    monkeypatch.setattr(sys.modules["msvcrt"], "locking", broken)
    with pytest.raises(StateStoreUnavailable, match="disk error"):
        StateDirLock.acquire(tmp_path)


@pytest.mark.usefixtures("windows_host")
def test_state_store_works_on_windows_without_posix_ownership(tmp_path: Path) -> None:
    tmp_path.chmod(0o777)
    path = tmp_path / "ballastd.db"
    with StateStore.create(path) as store:
        assert store.list_workloads() == ()
    path.chmod(0o666)
    with StateStore.open(path) as store:
        assert store.journal_mode == "wal"


@pytest.mark.usefixtures("windows_host")
def test_links_are_refused_on_windows(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    StateStore.create(real / "ballastd.db").close()
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(StateStoreUnavailable, match="symlink"):
        check_state_dir(tmp_path / "link")
    (tmp_path / "ballastd.db").symlink_to(real / "ballastd.db")
    with pytest.raises(StateStoreCorrupt, match="symlink"):
        StateStore.open(tmp_path / "ballastd.db")
    (tmp_path / "ballastd.lock").symlink_to(real / "elsewhere")
    with pytest.raises(StateStoreUnavailable, match="link"):
        StateDirLock.acquire(tmp_path)


def test_junctions_count_as_links() -> None:
    def st(attributes: int, tag: int) -> Any:
        return SimpleNamespace(
            st_mode=stat.S_IFDIR | 0o777, st_file_attributes=attributes, st_reparse_tag=tag
        )

    assert hostos.is_redirect(st(0x410, 0xA0000003))
    assert not hostos.is_redirect(st(0x410, 0x9000001A))
    assert not hostos.is_redirect(st(0x10, 0))


@pytest.mark.usefixtures("win32")
def test_working_directories_are_windows_paths() -> None:
    assert LaunchSpec(argv=("a.exe",), cwd="C:\\models").cwd == "C:\\models"
    for cwd in ("/models", "models", "C:models"):
        with pytest.raises(ValidationError, match="absolute"):
            LaunchSpec(argv=("a.exe",), cwd=cwd)


def test_windows_paths_stay_invalid_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ValidationError, match="absolute"):
        LaunchSpec(argv=("a",), cwd="C:\\models")


@pytest.mark.usefixtures("win32")
def test_automatic_cgroup_parent_is_a_plain_name(tmp_path: Path) -> None:
    config = load_config(_fake_config(tmp_path, "process"))
    daemon = {**config.daemon.model_dump(), "cgroup_parent": "auto"}
    auto = DaemonConfig.model_validate({**config.model_dump(), "daemon": daemon})
    assert resolve_config_cgroups(auto, "process").daemon.cgroup_parent == "/workloads"


@pytest.mark.usefixtures("win32")
def test_a_port_in_use_is_never_shared_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", -5, raising=False)
    assert _bind_option() == -5


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[api]\nuds = "s.sock"\n', "Unix sockets"),
        (
            '[[workloads]]\nname = "box"\ndriver = "docker"\ncharges = { host = 1 }\n'
            '[workloads.launch]\nargv = ["image"]\n',
            "box: driver = 'docker'",
        ),
    ],
)
def test_serve_refuses_what_windows_cannot_run(
    windows_host: None, tmp_path: Path, extra: str, message: str
) -> None:
    path = _fake_config(tmp_path, "process")
    text = path.read_text(encoding="utf-8")
    if "[api]" in extra:
        text = text.replace("[api]\n", extra)
    else:
        text += extra
    path.write_text(text, encoding="utf-8")
    result = CliRunner().invoke(cli.main, ["serve", "--config", str(path)])
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("platform_unsupported: ")
    assert message in result.stderr
    assert not (tmp_path / "state").exists()


def test_service_write_atomic_without_fchmod(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delattr(os, "fchmod")
    target = tmp_path / "unit"
    write_atomic(target, b"data", mode=0o600)
    assert target.read_bytes() == b"data"
    assert target.stat().st_mode & 0o777 == 0o600


def test_service_platform_message_names_supported_managers() -> None:
    with pytest.raises(ServiceError, match=r"macOS \(launchd\) and Windows \(Task Scheduler\)"):
        resolve_platform("auto", "freebsd14")


@pytest.mark.usefixtures("win32")
def test_service_status_without_uid_raises_typed_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delattr(os, "getuid")
    with pytest.raises(PlatformUnsupportedError):
        svc.status("systemd", "user", tmp_path / "unit", runner=lambda argv: svc.CommandResult(0))


class _Cards:
    def __init__(self, *cards: GpuMemory) -> None:
        self.cards = cards

    def read_gpu_memory(self) -> tuple[GpuMemory, ...]:
        return self.cards


def _native(*cards: GpuMemory) -> HardwareDetector:
    return HardwareDetector(
        Path("/nonexistent-proc"),
        Path("/nonexistent-sys"),
        nvidia=_Cards(*cards),
        system="win32",
        total_memory=lambda: 64 * _GIB,
    )


def test_windows_hardware_detection_uses_native_memory_and_nvidia(tmp_path: Path) -> None:
    report = _native().detect()
    assert report.system == "win32"
    assert report.boot_id is None
    assert (report.psi, report.cgroup_v2, report.dmem) == (False, False, False)
    assert report.topology.is_unified
    assert report.topology.pools[0].capacity_bytes == 64 * _GIB

    card = GpuMemory(
        vendor=GpuVendor.NVIDIA,
        index=0,
        name="Test GPU",
        vram_total=24 * _GIB,
        vram_used=_GIB,
    )
    split = _native(card).detect()
    kinds = {p.kind: p.capacity_bytes for p in split.topology.pools}
    assert kinds[PoolKind.RAM] == 64 * _GIB
    assert kinds[PoolKind.VRAM] == 24 * _GIB
    text = detected_config(split, state_dir="state", driver="fake")
    assert "Host: win32" in text
    (tmp_path / "detected.toml").write_text(text, encoding="utf-8")
    assert len(load_config(tmp_path / "detected.toml").topology.pools) == 2


def test_windows_doctor_report(tmp_path: Path) -> None:
    report = run_doctor(_native(), system="win32")
    statuses = {c.name: c.status for c in report.checks}
    assert report.ok
    assert statuses["platform"] is CheckStatus.OK
    assert statuses["memory"] is CheckStatus.OK
    assert report.hardware is not None
    assert report.hardware["platform"] == "win32"

    config = tmp_path / "ballastd.toml"
    config.write_text(
        render_config(
            Topology.unified(capacity_bytes=16 * _GIB, floor_bytes=0),
            state_dir=str(tmp_path / "state"),
            driver="fake",
        ),
        encoding="utf-8",
    )
    load_config(config)
    with_config = run_doctor(_native(), config_path=config, system="win32")
    statuses = {c.name: c.status for c in with_config.checks}
    assert with_config.ok
    assert statuses["platform_config"] is CheckStatus.OK
    assert statuses["state_store"] is CheckStatus.OK
    config.write_text(config.read_text().replace('"fake"', '"demo"'), encoding="utf-8")
    demo = run_doctor(_native(), config_path=config, system="win32")
    statuses = {c.name: c.status for c in demo.checks}
    assert statuses["platform_config"] is CheckStatus.FAIL


STORE_PREFIX = r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.11_3.11.9_x64"


@pytest.mark.parametrize(
    ("prefix", "packaged"),
    [
        (STORE_PREFIX, True),
        (r"D:\Local\Microsoft\windowsapps\PythonSoftwareFoundation", True),
        ("C:/Program Files/WindowsApps/Python", True),
        (r"C:\Python313", False),
        (r"C:\NotWindowsApps\python", False),
        (r"D:\Roaming\uv\python\cpython-3.12-windows-x86_64-none", False),
        ("/usr", False),
    ],
)
def test_packaged_python_is_recognised(
    monkeypatch: pytest.MonkeyPatch, prefix: str, packaged: bool
) -> None:
    assert hostos.is_packaged_windows_python(prefix) is packaged
    monkeypatch.setattr(sys, "base_prefix", prefix)
    assert hostos.is_packaged_windows_python() is packaged


@pytest.fixture
def store_python(
    windows_host: None, ordinary_python: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "base_prefix", STORE_PREFIX)


@pytest.mark.usefixtures("store_python")
def test_store_python_serves_only_the_fake_driver(tmp_path: Path) -> None:
    config = load_config(_fake_config(tmp_path, "process"))
    assert windows_problem(config, "process") == hostos.PACKAGED_PYTHON_PROBLEM
    assert windows_problem(config, "fake") is None
    path = _fake_config(tmp_path, "process")
    result = CliRunner().invoke(cli.main, ["serve", "--config", str(path)])
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("platform_unsupported: ")
    assert "python.org or uv" in result.stderr
    assert not (tmp_path / "state").exists()
    fake = CliRunner().invoke(cli.main, ["serve", "--config", str(path), "--fake", "--no-tcp"])
    assert "--no-tcp requires --uds" in fake.stderr


@pytest.mark.parametrize(
    ("driver", "status", "ok"),
    [
        (None, CheckStatus.FAIL, False),
        ("process", CheckStatus.FAIL, False),
        ("fake", CheckStatus.WARN, True),
    ],
)
def test_doctor_rejects_store_python_for_real_workloads(
    store_python: None, tmp_path: Path, driver: str | None, status: CheckStatus, ok: bool
) -> None:
    path = None if driver is None else _fake_config(tmp_path, driver)
    report = run_doctor(_native(), config_path=path, system="win32")
    checks = {c.name: c for c in report.checks}
    assert report.ok is ok
    assert checks["python"].status is status
    assert "error 5" in checks["python"].detail
    if driver is not None:
        expected = CheckStatus.OK if ok else CheckStatus.FAIL
        assert checks["platform_config"].status is expected


def test_doctor_does_not_mention_other_pythons() -> None:
    assert not hostos.is_packaged_windows_python()
    assert "python" not in {c.name for c in run_doctor(_native(), system="win32").checks}


@pytest.mark.usefixtures("win32")
def test_the_client_names_its_windows_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_jobs, "read_boot_id", lambda: "a-boot")
    assert cli._local_boot_id() == "a-boot"

    def unknown() -> str:
        raise ProbeError("no MachineGuid")

    monkeypatch.setattr(windows_jobs, "read_boot_id", unknown)
    assert cli._local_boot_id() is None


def test_the_client_names_its_macos_host(monkeypatch: pytest.MonkeyPatch) -> None:
    mac = FakeMac()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("ballastd.probes.MacosUnifiedMemoryProbe", mac.memory)
    assert cli._local_boot_id() == MAC_BOOT.lower()
    del mac.sysctl["kern.bootsessionuuid"]
    assert cli._local_boot_id() is None


def test_a_macos_client_sends_its_boot_id_with_a_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    def record(
        _self: object, method: str, _path: str, body: dict[str, Any] | None = None, **_: Any
    ) -> Any:
        if method == "GET":
            return {"settings": {}}
        assert body is not None
        sent.append(body)
        raise DaemonUnreachable("stop here")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("ballastd.probes.MacosUnifiedMemoryProbe", FakeMac().memory)
    monkeypatch.setattr(BallastClient, "call", record)
    argv = ["reserve", "1GiB", "--url", "http://192.0.2.1:7433", "--pid", "77"]
    CliRunner().invoke(cli.main, argv)
    assert (sent[0]["pid"], sent[0]["boot_id"]) == (77, MAC_BOOT.lower())


def test_doctor_on_macos_allows_every_driver_that_runs_there(tmp_path: Path) -> None:
    config = tmp_path / "ballastd.toml"
    for driver, ok in (("fake", True), ("process", True), ("demo", False)):
        config.write_text(
            render_config(
                Topology.unified(capacity_bytes=16 * _GIB, floor_bytes=0),
                state_dir=str(tmp_path / "state"),
                driver=driver,
            ),
            encoding="utf-8",
        )
        report = run_doctor(_native(), config_path=config, system="darwin")
        assert report.ok is ok, report.checks


def test_native_total_memory_on_this_host() -> None:
    assert native_total_memory() > 0


def test_service_write_atomic_without_o_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delattr(os, "O_DIRECTORY")
    target = tmp_path / "unit"
    write_atomic(target, b"data")
    assert target.read_bytes() == b"data"


# -- macOS physical memory ---------------------------------------------------------------


class _FakeLibc:
    def __init__(self, value: int, rc: int = 0) -> None:
        self.value = value
        self.rc = rc
        self.names: list[bytes] = []

        def sysctlbyname(name: bytes, out: Any, size: Any, new: Any, new_size: int) -> int:
            self.names.append(name)
            out._obj.value = self.value  # ctypes.byref keeps the target in ._obj
            size._obj.value = 8
            return self.rc

        self.sysctlbyname = sysctlbyname


def _no_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    raise AssertionError("sysctl must not run when sysctlbyname works")


def test_darwin_memory_via_sysctlbyname() -> None:
    libc = _FakeLibc(48 * _GIB)
    assert host_memory._darwin_total_memory(lambda: libc, _no_runner) == 48 * _GIB
    assert libc.names == [b"hw.memsize"]


def test_darwin_memory_falls_back_to_sysctl_tool() -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=f"{24 * _GIB}\n", stderr="")

    def no_libc() -> Any:
        raise OSError("no libc")

    assert host_memory._darwin_total_memory(no_libc, runner) == 24 * _GIB
    assert host_memory._darwin_total_memory(lambda: _FakeLibc(0, rc=-1), runner) == 24 * _GIB
    assert calls == [["/usr/sbin/sysctl", "-n", "hw.memsize"]] * 2

    def failing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unknown oid")

    with pytest.raises(ProbeError, match=r"hw\.memsize"):
        host_memory._darwin_total_memory(no_libc, failing)


def test_native_total_memory_dispatches_darwin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(host_memory, "_darwin_total_memory", lambda: 16 * _GIB)
    monkeypatch.setattr(host_memory, "_sysconf_total_memory", lambda: pytest.fail("sysconf"))
    assert native_total_memory() == 16 * _GIB


def test_sysconf_memory_rejects_non_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {"SC_PHYS_PAGES": -1, "SC_PAGE_SIZE": -1}
    monkeypatch.setattr(os, "sysconf", values.__getitem__)
    with pytest.raises(ProbeError):
        host_memory._sysconf_total_memory()
    values["SC_PAGE_SIZE"] = 4096
    with pytest.raises(ProbeError):
        host_memory._sysconf_total_memory()
    values.update(SC_PHYS_PAGES=10, SC_PAGE_SIZE=-1)
    with pytest.raises(ProbeError):
        host_memory._sysconf_total_memory()
    values["SC_PAGE_SIZE"] = 4096
    assert host_memory._sysconf_total_memory() == 40960


# -- ballast run: signal forwarding ------------------------------------------------------


class _Child:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def poll(self) -> int | None:
        return None

    def send_signal(self, signum: int) -> None:
        if sys.platform == "win32" and signum == signal.SIGINT:
            raise ValueError(f"Unsupported signal: {signum}")  # what Popen does there
        self.calls.append(signum)

    def terminate(self) -> None:
        self.calls.append("terminate")


def _session(child: _Child) -> Any:
    session = cli._LeaseSession(BallastClient(), "owner", {})
    session.child = child  # type: ignore[assignment]
    return session


def test_run_forwards_ctrl_c_as_terminate_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    child = _Child()
    session = _session(child)
    session._forward(signal.SIGINT, None)
    assert child.calls == ["terminate"]
    assert session.received == [signal.SIGINT]
    assert session.stop_holding.is_set()


def test_run_forwards_signal_as_is_on_posix() -> None:
    child = _Child()
    _session(child)._forward(signal.SIGINT, None)
    assert child.calls == [signal.SIGINT]


# -- ballast serve on macOS ---------------------------------------------------------------


def _fake_config(tmp_path: Path, driver: str) -> Path:
    config = tmp_path / f"{driver}.toml"
    config.write_text(
        render_config(
            Topology.unified(capacity_bytes=16 * _GIB, floor_bytes=0),
            state_dir=str(tmp_path / "state"),
            driver=driver,
        ),
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize(
    ("driver", "flags"),
    [("demo", []), ("fake", ["--demo"]), ("process", ["--demo"])],
)
def test_serve_on_macos_refuses_linux_only_drivers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, driver: str, flags: list[str]
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    config = _fake_config(tmp_path, driver)
    result = CliRunner().invoke(cli.main, ["serve", "--config", str(config), "--port", "0", *flags])
    assert result.exit_code == 2, result.output
    assert result.stderr.startswith("platform_unsupported: ")
    assert "needs Linux" in result.stderr
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("driver", ["fake", "process"])
def test_serve_on_macos_lets_supported_drivers_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, driver: str
) -> None:
    """``--no-tcp`` without ``--uds`` is the next check after the platform gate: reaching
    it shows the driver passed, without binding or starting anything."""
    monkeypatch.setattr(sys, "platform", "darwin")
    config = _fake_config(tmp_path, driver)
    result = CliRunner().invoke(cli.main, ["serve", "--config", str(config), "--no-tcp"])
    assert result.exit_code == 2, result.output
    assert "--no-tcp requires --uds" in result.stderr
    assert "platform_unsupported" not in result.stderr


# -- macOS: init --detect -> doctor ------------------------------------------------------


@pytest.fixture
def mac_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """A simulated macOS host: no procfs/sysfs, no NVML, 32 GiB of RAM."""
    from ballastd import probes  # noqa: PLC0415

    real = probes.HardwareDetector

    def detector(*args: Any, **kwargs: Any) -> HardwareDetector:
        return real(
            Path("/nonexistent-proc"),
            Path("/nonexistent-sys"),
            nvidia=_Cards(),
            apple=AppleGpuProbe(FakeMac()),
            total_memory=lambda: 32 * _GIB,
        )

    monkeypatch.setattr(probes, "HardwareDetector", detector)
    monkeypatch.setattr(sys, "platform", "darwin")


def test_macos_init_detect_emits_a_config_doctor_accepts(mac_host: None, tmp_path: Path) -> None:
    out = tmp_path / "ballastd.toml"
    init = CliRunner().invoke(
        cli.main, ["init", "--detect", "--state-dir", str(tmp_path / "state"), "-o", str(out)]
    )
    assert init.exit_code == 0, init.output
    text = out.read_text(encoding="utf-8")
    config = load_config(out)
    assert config.daemon.driver == "process"
    assert config.topology.is_unified
    assert config.topology.domain_ids == ("host", "gpu0")
    assert "Host: darwin" in text
    assert "own process group" in text
    assert "cgroup_parent" not in load_config(out).daemon.model_fields_set
    doctor = CliRunner().invoke(cli.main, ["doctor", "--config", str(out), "--json"])
    assert doctor.exit_code == 0, doctor.output
    checks = {c["name"]: c for c in json.loads(doctor.stdout)["checks"]}
    assert checks["platform_config"]["status"] == "ok"
    assert checks["platform"]["status"] == "ok"
    assert all(c["status"] != "fail" for c in checks.values())


def test_macos_init_detect_explicit_fake_driver(mac_host: None, tmp_path: Path) -> None:
    out = tmp_path / "fake.toml"
    init = CliRunner().invoke(cli.main, ["init", "--detect", "--driver", "fake", "-o", str(out)])
    assert init.exit_code == 0, init.output
    assert load_config(out).daemon.driver == "fake"
    assert "never launches" in out.read_text(encoding="utf-8")
    doctor = CliRunner().invoke(cli.main, ["doctor", "--config", str(out), "--json"])
    assert doctor.exit_code == 0, doctor.output


def test_macos_doctor_warns_about_docker_workloads(mac_host: None, tmp_path: Path) -> None:
    config = _fake_config(tmp_path, "process")
    config.write_text(
        config.read_text(encoding="utf-8")
        + '[[workloads]]\nname = "box"\ndriver = "docker"\ncharges = { host = "1GiB" }\n'
        + '[workloads.launch]\nargv = ["image"]\n',
        encoding="utf-8",
    )
    doctor = CliRunner().invoke(cli.main, ["doctor", "--config", str(config), "--json"])
    assert doctor.exit_code == 0, doctor.output
    checks = {c["name"]: c for c in json.loads(doctor.stdout)["checks"]}
    assert checks["docker_workloads"]["status"] == "warn"
    assert "box" in checks["docker_workloads"]["detail"]


def test_macos_init_example_defaults_to_process(mac_host: None) -> None:
    result = CliRunner().invoke(cli.main, ["init"])
    assert result.exit_code == 0, result.output
    assert 'driver = "process"' in result.output


def test_linux_init_still_defaults_to_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    result = CliRunner().invoke(cli.main, ["init"])
    assert 'driver = "process"' in result.output


def test_doctor_macos_platform_check_describes_what_works() -> None:
    report = run_doctor(_native(), system="darwin")
    (platform,) = (c for c in report.checks if c.name == "platform")
    assert platform.status is CheckStatus.OK
    assert "process groups" in platform.detail
    assert "'fake' driver never launches" in platform.detail
    assert "'demo' driver and docker workloads need Linux" in platform.detail
    windows = run_doctor(_native(), system="win32")
    (win,) = (c for c in windows.checks if c.name == "platform")
    assert win.status is CheckStatus.OK
    assert "'process' driver" in win.detail


@pytest.mark.usefixtures("win32")
def test_require_workload_host_refuses_windows() -> None:
    with pytest.raises(PlatformUnsupportedError):
        hostos.require_workload_host("the thing")


def test_require_workload_host_by_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    for system in ("linux", "darwin"):
        monkeypatch.setattr(sys, "platform", system)
        hostos.require_workload_host("the thing")
    monkeypatch.setattr(sys, "platform", "freebsd14")
    with pytest.raises(PlatformUnsupportedError, match="needs Linux"):
        hostos.require_workload_host("the thing")
