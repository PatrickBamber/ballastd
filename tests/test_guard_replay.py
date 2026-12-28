"""What the replay of the made-up Mac incident shows, and that the reference names all."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ballastd.guard.settings import SETTINGS, GuardSetting, SettingValue

ROOT = Path(__file__).resolve().parents[1]
REPLAY = ROOT / "scripts" / "guard_replay.py"
RUNS = ["run1", "run2", "run3", "run4", "run5"]


@pytest.fixture(scope="module")
def replay() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("guard_replay", REPLAY)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[spec.name]


@pytest.fixture(scope="module")
def results(replay: ModuleType) -> dict[str, dict[str, Any]]:
    timeline = replay.load()
    return {name: replay.scenario(name, timeline) for name in replay.SCENARIOS}


def first(result: dict[str, Any], action: str) -> float:
    return float(next(at for at, done, _ in result["decisions"] if done == action))


def outcomes(result: dict[str, Any]) -> list[str]:
    return [run["outcome"] for run in result["runs"]]


def test_the_timeline_is_the_incident(replay: ModuleType) -> None:
    timeline = replay.load()
    peak = {
        name: sum(
            replay.held(each, 1000) for owner, each in replay.everything(timeline) if owner == name
        )
        / replay.GIB
        for name in ("llama-server", "qemu-system-aarch64", "node", *RUNS)
    }
    assert peak["llama-server"] == pytest.approx(5.9, abs=0.1)
    assert peak["qemu-system-aarch64"] == pytest.approx(4.05, abs=0.1)
    assert peak["node"] == pytest.approx(3.1, abs=0.1)
    assert sum(peak[run] for run in RUNS) == pytest.approx(5.1, abs=0.1)
    assert [len(run["workers"]) for run in timeline["runs"]] == [8] * 5


def test_without_the_guard_the_mac_panics_and_nothing_is_done() -> None:
    code = (
        "import runpy, sys\n"
        "sys.modules['ballastd.guard'] = None\n"
        "sys.argv = ['guard_replay', '--baseline', '--json']\n"
        f"runpy.run_path({str(REPLAY)!r}, run_name='__main__')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result["panic"]
    assert result["panic_at_s"] == 67.5
    assert result["peak_compressor_percent"] == 100
    assert result["lowest_available_mib"] == 14
    assert all(
        sample["workloads"] == 0 and sample["reservations"] == 0 and sample["actions"] == []
        for sample in result["samples"]
    )


def test_every_run_is_a_test_runner_with_its_workers(
    results: dict[str, dict[str, Any]],
) -> None:
    for name, result in results.items():
        trees = {tree["name"]: tree for tree in result["trees"]}
        assert [trees[run]["kind"] for run in RUNS] == ["test_runner"] * 5
        assert [trees[run]["guarded"] for run in RUNS] == [name == "wrapped"] * 5
        fewest = 5 if name == "wrapped" else 9
        assert all(trees[run]["processes"] >= fewest for run in RUNS)


def test_the_machine_and_the_model_server_are_seen_and_left_alone(
    results: dict[str, dict[str, Any]],
) -> None:
    for result in results.values():
        kinds = {tree["name"]: tree["kind"] for tree in result["trees"]}
        assert kinds["limactl"] == "vm"
        assert kinds["ollama"] == "model_server"
        assert kinds["node"] == "node"
        assert result["touched_others"] == []
        assert result["paused_at_end"] == result["paused_after_close"] == []


def test_the_defaults_only_lower_and_do_not_prevent_the_panic(
    replay: ModuleType, results: dict[str, dict[str, Any]]
) -> None:
    result = results["defaults"]
    assert {done for _, done, _ in result["decisions"]} == {"lower"}
    assert result["first_action_s"] == 30
    assert result["first_level_s"] == {"warning": 14, "critical": 48}
    assert result["panic"]
    assert result["panic_at_s"] == 67.5
    assert "THE DEFAULTS DO NOT PREVENT THIS PANIC" in replay.show(result)


def test_pausing_acts_before_the_critical_level_and_prevents_the_panic(
    results: dict[str, dict[str, Any]],
) -> None:
    result = results["pause"]
    assert first(result, "pause") == 34
    assert result["first_level_s"] == {"warning": 14, "critical": 58}
    assert not result["panic"]
    assert result["peak_compressor_percent"] == 83.0
    assert result["peak_footprint_mib"] == 19938
    assert result["lowest_available_mib"] == 707
    assert outcomes(result) == ["finished"] * 5
    assert result["orphaned_worker"] == ["lower", "pause", "resume", "restore"]


def test_stopping_ends_all_but_the_oldest_run(results: dict[str, dict[str, Any]]) -> None:
    result = results["stop"]
    assert first(result, "pause") == 34
    assert first(result, "terminate") == 78
    assert not result["panic"]
    assert result["peak_compressor_percent"] == 72.8
    assert outcomes(result) == ["finished", "stopped", "stopped", "stopped", "stopped"]
    assert "terminate" in result["orphaned_worker"]


def test_wrapped_runs_wait_for_room_get_fewer_workers_and_all_finish(
    results: dict[str, dict[str, Any]],
) -> None:
    result = results["wrapped"]
    assert not result["panic"]
    assert result["decisions"] == []
    assert outcomes(result) == ["finished"] * 5
    assert [run["workers"] for run in result["runs"]] == [4] * 5
    assert [run["started_s"] for run in result["runs"]] == [327, 327, 507, 507, 687]
    assert result["end_s"] == 867.0
    assert result["peak_compressor_percent"] == 46.7


def test_wrapped_runs_do_not_start_while_the_model_stays(replay: ModuleType) -> None:
    timeline = replay.load()
    timeline["model_unload_s"] = timeline["end_s"] + 1
    result = replay.scenario("wrapped", timeline, model_stays=True)
    assert outcomes(result) == ["waiting"] * 5
    assert not result["panic"]
    assert result["decisions"] == []


def test_the_outcomes_do_not_depend_on_the_model_being_unloaded(
    replay: ModuleType, results: dict[str, dict[str, Any]]
) -> None:
    timeline = replay.load()
    timeline["model_unload_s"] = timeline["end_s"] + 1
    for name in ("defaults", "pause", "stop"):
        result = replay.scenario(name, timeline, model_stays=True)
        assert result["panic"] == results[name]["panic"]
        assert result["peak_compressor_percent"] == results[name]["peak_compressor_percent"]
        assert outcomes(result) == outcomes(results[name])


def test_two_replays_are_equal(replay: ModuleType, results: dict[str, dict[str, Any]]) -> None:
    for name in ("pause", "wrapped"):
        assert replay.scenario(name, replay.load()) == results[name]


def shown(setting: GuardSetting, value: SettingValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, tuple):
        return ", ".join(value) or "(none)"
    if setting.unit == "bytes":
        for name, size in (("GiB", 2**30), ("MiB", 2**20)):
            if value and int(value) % size == 0:
                return f"{int(value) // size} {name}"
    return f"{value:g}" if isinstance(value, float) else str(value)


def test_the_reference_names_every_setting_and_its_default() -> None:
    text = (ROOT / "docs" / "reference" / "guard.md").read_text(encoding="utf-8")
    rows = {
        cells[1].strip().strip("`"): cells[2].strip()
        for cells in (line.split("|") for line in text.splitlines() if line.startswith("| `"))
    }
    for setting in SETTINGS.values():
        assert rows.get(setting.name) == shown(setting, setting.default), setting.name


def test_both_pages_are_in_the_index() -> None:
    index = (ROOT / "docs" / "INDEX.md").read_text(encoding="utf-8")
    assert "(how-to/guard-heavy-work.md)" in index
    assert "(reference/guard.md)" in index
