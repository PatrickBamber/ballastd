"""``--mem`` with ballastd up: the problem that the platform reports still holds a job back."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from ballastd_coord import cli, host, platforms, runner
from ballastd_coord.config import Config
from ballastd_coord.platforms import FallbackNice, Memory, WindowsPriority, macos
from ballastd_coord.platforms.base import linux_memory
from ballastd_coord.registry import Registry

GIB = 2**30
PAGES = (
    "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
    "Pages free:                               1000.\n"
    "Pages purgeable:                           200.\n"
    "File-backed pages:                        2000.\n"
)
RESERVE = (
    "import subprocess, sys\n"
    "sys.exit(subprocess.run(sys.argv[sys.argv.index('--') + 1:]).returncode)\n"
)


def mac(level: int) -> Memory:
    return macos.parse_memory(PAGES, f"{64 * GIB}\n50\n{level}\n")


class Platform(FallbackNice):
    def __init__(self, *readings: Memory) -> None:
        self.readings = list(readings)
        self.asked = 0

    def memory(self) -> Memory:
        self.asked += 1
        return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]


class Ballast:
    def __init__(self, script: Path) -> None:
        self.script = script

    def status(self) -> dict[str, object]:
        pool = {"pool": "main", "kind": "unified", "headroom_bytes": 8 * GIB, "floor_bytes": 0}
        return {"pools": [pool]}

    def reserve(self, amount: int, label: str, command: Sequence[str]) -> list[str]:
        del amount, label
        return [sys.executable, str(self.script), "--", *command]


Run = Callable[..., tuple[int, bool]]


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Run:
    script = tmp_path / "reserve.py"
    script.write_text(RESERVE)
    ran = tmp_path / "ran"
    monkeypatch.setattr(host, "Ballast", lambda: Ballast(script))
    monkeypatch.delenv("BCOORD_JOB", raising=False)

    def start(platform: Platform, memory_bytes: int = GIB, wait_s: float = 0) -> tuple[int, bool]:
        monkeypatch.setattr(platforms, "detect", lambda: platform)
        command = (sys.executable, "-c", f"open({str(ran)!r}, 'w').close()")
        request = runner.Request("batch", command, memory_bytes, longest_wait_s=wait_s)
        code = runner.execute(request, Config(enabled=True), Registry(tmp_path / "state"))
        return code, ran.exists()

    return start


@pytest.mark.parametrize(("level", "word"), [(2, "warning"), (4, "critical")])
def test_a_job_waits_under_memory_pressure_though_ballastd_has_room(
    run: Run, capsys: pytest.CaptureFixture[str], level: int, word: str
) -> None:
    assert run(Platform(mac(level))) == (runner.GAVE_UP, False)
    assert f"memory pressure ({word})" in capsys.readouterr().err


def test_a_job_starts_once_the_pressure_is_gone(run: Run) -> None:
    platform = Platform(mac(2), mac(4), mac(1))
    assert run(platform, wait_s=30) == (0, True)
    assert platform.asked == 3


def test_a_job_starts_without_pressure(run: Run) -> None:
    assert run(Platform(mac(1))) == (0, True)


def test_a_job_without_mem_does_not_ask_for_the_memory(run: Run) -> None:
    platform = Platform(mac(4))
    assert run(platform, memory_bytes=0) == (0, True)
    assert platform.asked == 0


def test_the_room_is_still_what_ballastd_says(run: Run) -> None:
    assert run(Platform(Memory(available=0))) == (0, True)


@pytest.mark.parametrize("wait_s", [0, 30])
def test_an_unreadable_pressure_is_said_once_and_does_not_block(
    run: Run, capsys: pytest.CaptureFixture[str], wait_s: float
) -> None:
    unread = macos.parse_memory(PAGES, "")
    platform = Platform(Memory(problem="wait", notice=unread.notice), unread) if wait_s else None
    assert run(platform or Platform(unread), wait_s=wait_s) == (0, True)
    assert capsys.readouterr().err.count("cannot be read") == 1


def test_status_says_that_the_pressure_cannot_be_read(
    run: Run, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(platforms, "detect", lambda: Platform(macos.parse_memory(PAGES, "")))
    monkeypatch.setattr(cli, "state_directory", lambda: tmp_path / "state")
    monkeypatch.setattr(cli, "load", lambda: Config(enabled=True))
    assert cli.main(["status"]) == 0
    assert "cannot be read" in capsys.readouterr().out


def test_linux_and_windows_report_no_problem() -> None:
    assert linux_memory().problem is None
    if sys.platform == "win32":
        assert WindowsPriority().memory().problem is None
