"""The slots of wrappers without a daemon and their records, and admission by the daemon's
rules. The host is made up, and every command is a small Python program of these tests."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ballastd.guard import slots, wrapper
from tests.test_guard_cli import home, invoke
from tests.test_guard_wrapper import CANARY, alone, command

__all__ = ["alone", "home"]

GIB = 2**30

DRIVER = """
import pathlib, sys
from ballastd.guard import cli, platforms, slots, wrapper
from ballastd.guard.synthetic import SyntheticGuardHost

directory = pathlib.Path(sys.argv.pop(1))
host = SyntheticGuardHost().host
platforms.host_for_this_system = lambda: host
slots._windows_problem = lambda _: False
slots.default_directory = lambda: directory
wrapper.ASK_EVERY_S = 0.05
cli.main()
"""

TIMED = (
    "import sys, time; began = time.time(); time.sleep(0.3); "
    "open(sys.argv[1], 'w').write(f'{began} {time.time()}')"
)
UNTIL = (
    "import pathlib, sys, time\n"
    "end = time.monotonic() + 60\n"
    "while not pathlib.Path(sys.argv[1]).exists() and time.monotonic() < end:\n"
    "    time.sleep(0.05)\n"
)


def wrapped(home: Path, url: str, *args: str) -> subprocess.Popen[str]:
    argv = [sys.executable, "-c", DRIVER, str(home / "slots"), "--url", url, *args]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def until(found: Callable[[], bool], seconds: float = 30) -> None:
    end = time.monotonic() + seconds
    while not found():
        assert time.monotonic() < end
        time.sleep(0.05)


def freed(directory: Path) -> bool:
    held = slots.acquire(1, directory)
    if held is not None:
        held.close()
    return held is not None


def configure(home: Path, text: str) -> None:
    (home / "home" / "ballastd" / "ballastd.toml").write_text(f"[guard]\n{text}", encoding="utf-8")


def record(pid: int, **changes: object) -> slots.Launch:
    found = slots.identity(pid)
    assert found is not None
    values: dict[str, object] = {
        "ticket_id": "grd-" + "2" * 16,
        "pid": pid,
        "pid_start": found[0],
        "boot_id": found[1],
        "memory_bytes": GIB,
        "running": True,
    }
    return slots.Launch.model_validate(values | changes)


def test_eight_wrappers_at_once_share_two_slots(alone: str, home: Path) -> None:
    configure(home, "max_guarded = 2\n")
    outs = [home / f"run-{number}" for number in range(8)]
    started = [wrapped(home, alone, "--", sys.executable, "-c", TIMED, str(out)) for out in outs]
    for each in started:
        _, err = each.communicate(timeout=60)
        assert each.returncode == 0, err
    spans = [tuple(map(float, out.read_text().split())) for out in outs]
    most = max(sum(a <= begin < b for a, b in spans) for begin, _ in spans)
    assert 1 <= most <= 2
    assert slots.registered(home / "slots") == ()


def test_a_killed_wrapper_frees_its_slot(alone: str, home: Path) -> None:
    stop = home / "stop"
    running = wrapped(home, alone, "--", sys.executable, "-c", UNTIL, str(stop), CANARY)
    try:
        until(lambda: any(each.running for each in slots.registered(home / "slots")))
        (found,) = slots.registered(home / "slots")
        assert found.pid not in (running.pid, os.getpid())
        assert CANARY not in (home / "slots" / "slot-0.json").read_text()
        assert slots.acquire(1, home / "slots") is None
        running.kill()
        running.wait(timeout=30)
        # In a virtual environment on Windows this was only the launcher of Python. The real one
        # holds the slot and ends a moment later, well before the command does by itself.
        until(lambda: slots.registered(home / "slots") == (), 10)
        until(lambda: freed(home / "slots"), 10)
    finally:
        stop.touch()
        running.communicate(timeout=60)


def test_only_records_of_held_slots_and_live_processes_count(alone: str, home: Path) -> None:
    directory = home / "slots"
    held = slots.acquire(1, directory)
    assert held is not None
    good = record(os.getpid())
    held.register(good)
    assert slots.registered(directory) == (good,)
    for wrong in (
        "garbage",
        "{}",
        '{"pid": 1}',
        "[" * 3000,
        good.model_dump_json() + " " * 5000,
        record(os.getpid(), pid_start=good.pid_start + 1).model_dump_json(),
        record(os.getpid(), boot_id="another-boot").model_dump_json(),
        good.model_dump_json().replace('"running"', '"argv":["x"],"running"'),
    ):
        held.record.write_text(wrong, encoding="utf-8")
        assert slots.registered(directory) == ()
    held.close()
    (directory / "slot-0.json").write_text(good.model_dump_json(), encoding="utf-8")
    assert slots.registered(directory) == ()
    assert slots.registered(home / "nowhere") == ()


def test_a_command_is_queued_until_a_slot_is_free(
    alone: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = slots.acquire(1)
    assert held is not None
    waits = wrapper._Session._wait

    def free_it(session: wrapper._Session, reason: str) -> None:
        held.close()
        waits(session, reason)

    monkeypatch.setattr(wrapper._Session, "_wait", free_it)
    result = invoke("--url", alone, "--wait", "30", *command(tmp_path / "env.json"))
    assert result.exit_code == 0, result.output
    assert "waiting: 1 guarded launches are running" in result.stderr


@pytest.mark.parametrize(
    "case",
    [
        ("max_guarded = 4\n", {"memory_bytes": 2**50}, "there is not enough memory"),
        ("max_guarded = 4\nmax_workers_total = 2\n", {"workers": 2}, "all workers are in use"),
        ("max_guarded = 1\n", {}, "1 guarded launches are running"),
    ],
)
def test_alone_it_admits_like_the_daemon(
    alone: str, home: Path, tmp_path: Path, case: tuple[str, dict[str, object], str]
) -> None:
    settings, changes, reason = case
    configure(home, settings)
    held = slots.acquire(1)
    assert held is not None
    held.register(record(os.getpid(), **changes))
    out = tmp_path / "env.json"
    result = invoke("--url", alone, "--wait", "0", "--workers", "1", *command(out))
    held.close()
    assert result.exit_code == 4, result.output
    assert reason in result.stderr
    assert not out.exists()


def test_the_hard_limit_is_tried_before_it_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ballastd.hostos.is_linux", lambda: True)
    calls: list[list[str]] = []

    def runner(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    prefix = wrapper.scoped(5000, runner)
    assert prefix is not None
    assert prefix[:3] == ("systemd-run", "--user", "--scope")
    assert prefix[-5:] == ("-p", "MemoryMax=5000", "-p", "MemorySwapMax=0", "--")
    assert calls[-1][-6:] == ["-p", "MemoryMax=5000", "-p", "MemorySwapMax=0", "--", "true"]

    def refused(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, int("MemorySwapMax=0" in argv))

    assert wrapper.scoped(5000, refused) is None


@pytest.mark.parametrize("possible", [True, False])
def test_a_guarded_launch_gets_the_hard_limit(
    alone: str,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    possible: bool,
) -> None:
    configure(home, "scope_limit_percent = 150\n")
    asked: list[int] = []
    through = "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"

    def scoped(limit: int, _: object) -> tuple[str, ...] | None:
        asked.append(limit)
        return (sys.executable, "-c", through) if possible else None

    monkeypatch.setattr(wrapper, "scoped", scoped)
    monkeypatch.setattr(
        wrapper, "_limit", lambda memory, percent: int(memory * percent / 100) or None
    )
    out = tmp_path / "env.json"
    result = invoke("--url", alone, "--memory", "64MiB", *command(out, 6))
    assert result.exit_code == 6, result.output
    assert out.exists()
    assert asked == [96 * 2**20]
    assert ("without a memory limit" in result.stderr) is not possible
    assert CANARY not in result.output


@pytest.mark.parametrize(
    ("dacl", "writable"),
    [
        ("", True),
        ("D:", True),
        ("D:PAI", True),
        ("D:NO_ACCESS_CONTROL", True),
        ("D:(A;OICI;FA;;;ME)(A;OICIIO;GA;;;WD)", True),
        ("D:(A;CIIO;GA;;;BU)", True),
        ("D:(A;OIIO;0x1301bf;;;AU)", True),
        ("D:(A;IO;GA;;;WD)", False),
        ("D:(A;OICIIO;FR;;;WD)", False),
        (
            "D:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;ME)"
            "(A;OICIIOID;GA;;;CO)(A;OICIIOID;GA;;;OW)",
            False,
        ),
    ],
)
def test_an_access_list_fails_closed(dacl: str, writable: bool) -> None:
    sddl = f"O:MEG:ME{dacl}".replace("ME)", "S-1-5-21-9)").replace("O:ME", "O:S-1-5-21-9")
    assert slots.writable_by_others(sddl, "S-1-5-21-9") is writable
