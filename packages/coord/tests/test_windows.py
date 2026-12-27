"""Windows. The first part fakes what only Windows has and runs everywhere; the second part runs
the real command and only on Windows."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ballastd_coord import cli, filelock, host, runner, settings
from ballastd_coord.config import Config, config_path
from ballastd_coord.platforms import Memory, detect, named, windows
from ballastd_coord.registry import Job, Registry
from ballastd_coord.runner import ram_pool

GIB = 2**30
WINDOWS = sys.platform == "win32"


class FakeMsvcrt:
    """Locks of a byte of a file, gone once the descriptor that took one is closed."""

    LK_NBLCK = 2

    def __init__(self) -> None:
        self.held: dict[tuple[int, int], int] = {}
        self.offsets: list[int] = []
        self.failure = errno.EACCES

    def locking(self, descriptor: int, mode: int, length: int) -> None:
        assert (mode, length) == (self.LK_NBLCK, 1)
        offset = os.lseek(descriptor, 0, os.SEEK_CUR)
        self.offsets.append(offset)
        key = (os.fstat(descriptor).st_ino, offset)
        holder = self.held.get(key)
        if holder is not None and self._open(holder, key[0]):
            raise OSError(self.failure, "locked")
        self.held[key] = descriptor

    @staticmethod
    def _open(descriptor: int, inode: int) -> bool:
        try:
            return os.fstat(descriptor).st_ino == inode
        except OSError:
            return False


@pytest.fixture
def msvcrt(monkeypatch: pytest.MonkeyPatch) -> FakeMsvcrt:
    fake = FakeMsvcrt()
    close = os.close

    def let_go(descriptor: int) -> None:
        for key in [key for key, holder in fake.held.items() if holder == descriptor]:
            del fake.held[key]
        close(descriptor)

    monkeypatch.setattr(os, "close", let_go)
    monkeypatch.setattr(filelock, "on_windows", lambda: True)
    monkeypatch.setattr(filelock, "try_exclusive", lambda d: filelock.msvcrt_try(fake, d))
    monkeypatch.setattr(filelock, "exclusive", lambda d: filelock.msvcrt_exclusive(fake, d))
    return fake


def opened(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)


def test_the_lock_of_windows_is_one_byte_far_behind_the_content(tmp_path: Path) -> None:
    fake = FakeMsvcrt()
    first, second = opened(tmp_path / "f"), opened(tmp_path / "f")
    assert filelock.msvcrt_try(fake, first)
    assert not filelock.msvcrt_try(fake, second)
    assert set(fake.offsets) == {2**30}
    fake.failure = errno.EDEADLK
    assert not filelock.msvcrt_try(fake, second)
    fake.failure = errno.EBADF
    with pytest.raises(OSError, match="locked"):
        filelock.msvcrt_try(fake, second)
    os.close(first)
    os.close(second)


def test_the_blocking_lock_of_windows_waits_until_it_is_free(tmp_path: Path) -> None:
    fake = FakeMsvcrt()
    first, second = opened(tmp_path / "f"), opened(tmp_path / "f")
    assert filelock.msvcrt_try(fake, first)
    release = threading.Timer(0.2, os.close, (first,))
    began = time.monotonic()
    release.start()
    filelock.msvcrt_exclusive(fake, second)
    assert time.monotonic() - began >= 0.15
    release.join()
    os.close(second)


def test_a_job_file_is_closed_before_it_is_removed_and_never_shrinks(
    msvcrt: FakeMsvcrt, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = Registry(tmp_path / "state")
    with registry.locked():
        entry = registry.add(Job(id="", kind="batch", name="one", why="x" * 200))
    path = tmp_path / "state" / "jobs" / f"{entry.job.id}.json"
    size = path.stat().st_size
    with registry.locked():
        entry.update(why="")
        assert path.stat().st_size == size
        assert [job.why for job in registry.jobs()] == [""]
    real = Path.unlink
    removed: list[str] = []

    def unlink(self: Path, missing_ok: bool = False) -> None:
        inode = self.stat().st_ino
        assert inode not in {held for held, _ in msvcrt.held}
        removed.append(self.name)
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    entry.close()
    assert removed == [path.name]
    stale = tmp_path / "state" / "jobs" / "dead.json"
    stale.write_text("{}")
    with registry.locked():
        assert registry.jobs() == []
    assert removed == [path.name, "dead.json"]


def test_a_file_that_cannot_be_removed_does_not_break_the_list(
    msvcrt: FakeMsvcrt, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = Registry(tmp_path / "state")
    with registry.locked():
        entry = registry.add(Job(id="", kind="batch", name="one"))

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    entry.close()
    with registry.locked():
        assert registry.jobs() == []


def test_the_configuration_is_locked_by_a_file_in_the_state_directory(
    msvcrt: FakeMsvcrt, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    with settings.locked(config_path()):
        pass
    assert list(tmp_path.iterdir()) == []
    with settings.locked(config_path(), create=True):
        lock = tmp_path / "state" / "bcoord" / "config.lock"
        assert not filelock.try_exclusive(opened(lock))
        assert config_path().parent.is_dir()
    assert filelock.try_exclusive(opened(lock))


def test_a_directory_of_the_environment_has_to_be_absolute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert config_path() == tmp_path / "bcoord" / "config.toml"
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert config_path() == Path.home() / ".config" / "bcoord" / "config.toml"


def test_on_windows_a_command_is_a_child_whose_exit_code_comes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(filelock, "on_windows", lambda: True)
    before = signal.getsignal(signal.SIGINT)
    assert runner.become([sys.executable, "-c", "raise SystemExit(7)"]) == 7
    assert signal.getsignal(signal.SIGINT) == before


def test_on_windows_no_signal_is_passed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filelock, "on_windows", lambda: True)
    stands_for_break = getattr(signal, "SIGBREAK", getattr(signal, "SIGUSR1", None))
    monkeypatch.setattr(signal, "SIGBREAK", stands_for_break, raising=False)
    signals = runner._Signals()
    try:
        assert signal.getsignal(signal.SIGINT) == signals._handle
        assert stands_for_break is not None
        assert signal.getsignal(stands_for_break) == signals._handle
        with pytest.raises(KeyboardInterrupt):
            signals._handle(signal.SIGINT, None)

        class Running:
            def send_signal(self, number: int) -> None:
                raise AssertionError("sent")

        signals.process = Running()  # type: ignore[assignment]
        signals._handle(signal.SIGINT, None)
        signals._handle(stands_for_break, None)
    finally:
        signals.restore()


@pytest.mark.parametrize(
    ("code", "given"), [(0, 0), (75, 75), (0xC000013A, 0xC000013A - 2**32), (2**32 - 1, -1)]
)
def test_an_exit_code_of_windows_survives_sys_exit(code: int, given: int) -> None:
    assert cli.exit_status(code) == given


class FakeKernel32:
    def __init__(self, physical: int = 0, commit: int = 0, works: bool = True) -> None:
        self.physical, self.commit, self.works = physical, commit, works
        self.classes: list[tuple[int, int]] = []

    def GetCurrentProcess(self) -> int:  # noqa: N802
        return -1

    def SetPriorityClass(self, process: int, number: int) -> int:  # noqa: N802
        self.classes.append((process, number))
        return 1

    def GlobalMemoryStatusEx(self, pointer: Any) -> int:  # noqa: N802
        status = pointer._obj
        assert status.dwLength == ctypes.sizeof(status) == 64
        status.ullAvailPhys, status.ullAvailPageFile = self.physical, self.commit
        return int(self.works)


def test_the_priority_of_windows() -> None:
    fake = FakeKernel32()
    backend = windows.WindowsPriority(lambda: fake)
    config = Config(enabled=True)
    assert backend.gives("batch", config) == "below normal priority"
    assert backend.gives("latency", config) == "normal priority"
    for kind in ("latency", "benchmark"):
        assert backend.become(backend.treatment(kind, config), ["x"]) == ["x"]
    assert fake.classes == []
    assert backend.become(backend.treatment("batch", config), ["x"]) == ["x"]
    assert fake.classes == [(-1, 0x4000)]
    assert backend.limits == ""
    assert backend.limiter(1.0) is None
    assert backend.prefix(100, None) == []
    assert backend.adopt(100, None)
    assert not backend.adopt(100, 1.0)
    with pytest.raises(OSError, match="--cpus is not possible on Windows"):
        backend.prefix(100, 1.0)


def test_the_memory_of_windows_is_bounded_by_the_commit_limit() -> None:
    def memory(fake: FakeKernel32) -> Memory:
        return windows.WindowsPriority(lambda: fake).memory()

    assert memory(FakeKernel32(8 * GIB, 3 * GIB)) == Memory(3 * GIB)
    assert memory(FakeKernel32(2 * GIB, 30 * GIB)) == Memory(2 * GIB)
    assert memory(FakeKernel32(works=False)) == Memory()


def test_windows_has_its_platform() -> None:
    assert detect("win32").name == "windows-priority"
    assert isinstance(named("windows-priority"), windows.WindowsPriority)


def test_on_windows_ps_is_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_: object) -> None:
        raise AssertionError("started")

    monkeypatch.setattr(filelock, "on_windows", lambda: True)
    monkeypatch.setattr(host, "output", never)
    assert host.used_below(4) == 0


@pytest.mark.parametrize(
    ("commit", "room"),
    [
        (None, 9),
        ({"enforced": True, "admissible_bytes": 4}, 4),
        ({"enforced": True, "admissible_bytes": 40}, 9),
        ({"enforced": True, "admissible_bytes": -3}, -3),
        ({"enforced": True, "admissible_bytes": None}, 9),
        ({"enforced": False, "admissible_bytes": 4}, 9),
    ],
)
def test_the_commit_limit_of_ballastd_bounds_the_room(commit: object, room: int) -> None:
    pool = {"pool": "ram", "kind": "ram", "headroom_bytes": 9, "floor_bytes": 0}
    assert ram_pool({"pools": [pool], "commit": commit}) == ("ram", room)


@pytest.mark.parametrize(
    "arguments",
    [
        ["submit", "--", "python"],
        ["jobs"],
        ["status", "0" * 32],
        ["wait", "0" * 32],
        ["output", "0" * 32],
        ["cancel", "0" * 32],
    ],
)
def test_on_windows_submitted_jobs_are_refused_and_say_why(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(filelock, "on_windows", lambda: True)
    assert cli.main(arguments) == 2
    assert "not possible on Windows yet" in capsys.readouterr().err


def test_every_module_imports_without_fcntl() -> None:
    source = Path(filelock.__file__).parent
    names = [
        ".".join(("ballastd_coord", *path.relative_to(source).with_suffix("").parts))
        for path in source.rglob("*.py")
        if path.stem not in ("__main__", "__init__")
    ]
    code = (
        "import sys, types, importlib, argparse, ctypes, dataclasses, json, pathlib, shutil\n"
        "import signal, ssl, subprocess, tempfile, tomllib, uuid, importlib.resources\n"
        "sys.modules['fcntl'] = None\n"
        "sys.modules.setdefault('msvcrt', types.ModuleType('msvcrt'))\n"
        "sys.platform = 'win32'\n"
        f"for name in {names!r}:\n"
        "    importlib.import_module(name)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    assert (done.returncode, done.stderr) == (0, "")


real = pytest.mark.skipif(not WINDOWS, reason="the real command on Windows")


class Home:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = os.environ | {
            "USERPROFILE": str(root),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "BALLAST_URL": "http://127.0.0.1:1",
        }
        self.env.pop("BCOORD_JOB", None)

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "ballastd_coord", *arguments],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def jobs(self) -> list[str]:
        return [job["name"] for job in json.loads(self.run("status", "--json").stdout)["jobs"]]


def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.1)


@real
def test_on_windows_from_enable_to_disable(tmp_path: Path) -> None:
    home = Home(tmp_path)
    assert home.run("run", "--", sys.executable, "-c", "raise SystemExit(7)").returncode == 7
    assert home.run("enable").returncode == 0
    assert home.run("config", "set", "weights.batch", "50").returncode == 0
    assert home.run("config", "get", "weights.batch").stdout == "50\n"
    status = json.loads(home.run("status", "--json").stdout)
    assert (status["platform"], status["jobs"]) == ("windows-priority", [])
    code = "import ctypes, sys; k = ctypes.WinDLL('kernel32');"
    code += "k.GetCurrentProcess.restype = ctypes.c_void_p;"
    code += "k.GetPriorityClass.argtypes = [ctypes.c_void_p];"
    code += "print(k.GetPriorityClass(k.GetCurrentProcess())); sys.exit(7)"
    done = home.run("run", "--", sys.executable, "-c", code)
    assert (done.returncode, done.stdout.strip()) == (7, str(0x4000))
    assert home.run("disable").returncode == 0
    assert "off" in home.run("status").stdout


@real
def test_on_windows_a_killed_job_leaves_the_list(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.run("enable")
    stop = tmp_path / "stop"
    code = f"import os, time\nwhile not os.path.exists({str(stop)!r}): time.sleep(0.1)"
    command = [sys.executable, "-m", "ballastd_coord", "run", "--label", "long", "--"]
    process = subprocess.Popen([*command, sys.executable, "-c", code], env=home.env)
    try:
        until(lambda: home.jobs() == ["long"])
        process.kill()
        process.wait(30)
        until(lambda: home.jobs() == [])
    finally:
        stop.touch()
        process.kill()
