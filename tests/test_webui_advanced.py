"""The form for ``[advanced]`` (``web/advanced.js``): it shows every row the daemon sends."""

from __future__ import annotations

import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from ballastd.advancedsettings import SETTINGS, AdvancedSettings

NODE = shutil.which("node")
GIB = 2**30

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the GUI script")


def setting(name: str, unit: str, value: Any, low: Any, high: Any, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "label": name,
        "help": "Help.",
        "unit": unit,
        "value": value,
        "source": "default",
        "fallback": value,
        "default": value,
        "minimum": low,
        "maximum": high,
        **extra,
    }


SWITCH = setting("commit_guard", "switch", True, False, True)
SIZE = setting("commit_floor_bytes", "bytes", GIB, 0, 2**40)
SHARE = setting("macos_segments_percent", "percent", 80.0, 0.0, 100.0)
COUNT = setting("telemetry_files", "count", 4, 1, 64)
OTHER = setting("something_new_s", "seconds", 2.5, 0.5, 60.0)
ROWS = [SWITCH, SIZE, SHARE, COUNT, OTHER]


def evaluate(tmp_path: Path, expression: str, given: Any) -> Any:
    """The value of ``expression`` over the exports of ``advanced.js`` and ``given``."""
    assert NODE is not None
    for name in ("advanced.js", "tuning.js", "dom.js"):
        text = files("ballastd").joinpath("web", name).read_text("utf-8")
        (tmp_path / name).write_text(text, "utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', "utf-8")
    script = tmp_path / "run.js"
    script.write_text(
        'import * as form from "./advanced.js";\n'
        f"const given = {json.dumps(given)};\n"
        f"console.log(JSON.stringify({expression}));\n",
        "utf-8",
    )
    done = subprocess.run(
        [NODE, str(script)], capture_output=True, encoding="utf-8", timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_each_value_is_judged_by_the_range_of_its_row(tmp_path: Path) -> None:
    cases = [
        (SIZE, "2.5", None),
        (SIZE, "1025", "Use a number from 0 to 1024 GiB."),
        (SIZE, "-1", "Use a number from 0 to 1024 GiB."),
        (SIZE, "", "Use a number from 0 to 1024 GiB."),
        (SHARE, "80.5", None),
        (SHARE, "NaN", "Use a number from 0 to 100 percent."),
        (COUNT, "2.5", "Use a whole number from 1 to 64."),
        (COUNT, "8", None),
        (OTHER, "0.4", "Use a number from 0.5 to 60 seconds."),
        (SWITCH, False, None),
        (SWITCH, "on", "Turn it on or off."),
    ]
    found = evaluate(tmp_path, "given.map(([row, text]) => form.wrongWith(row, text))", cases)
    assert found == [expected for _, _, expected in cases]


def test_only_real_changes_are_sent_and_sizes_are_bytes(tmp_path: Path) -> None:
    draft = {"commit_guard": False, "commit_floor_bytes": "2.5", "macos_segments_percent": "80"}
    found = evaluate(tmp_path, "form.changesOf(given.rows, given.draft)", locals_of(draft))
    assert found == {
        "changes": {"commit_guard": False, "commit_floor_bytes": 5 * GIB // 2},
        "wrong": False,
    }
    draft["telemetry_files"] = "0"
    assert evaluate(tmp_path, "form.changesOf(given.rows, given.draft)", locals_of(draft))["wrong"]


def locals_of(draft: dict[str, Any]) -> dict[str, Any]:
    return {"rows": ROWS, "draft": draft}


def test_no_row_is_lost_when_its_name_is_not_known(tmp_path: Path) -> None:
    found = evaluate(
        tmp_path, "form.grouped(given).map((g) => [g.title, g.rows.map((r) => r.name)])", ROWS
    )
    assert found == [
        ["Commit limit (Windows)", ["commit_guard", "commit_floor_bytes"]],
        ["macOS memory", ["macos_segments_percent"]],
        ["Crash log", ["telemetry_files"]],
        ["Other", ["something_new_s"]],
    ]


def test_values_are_said_with_their_unit(tmp_path: Path) -> None:
    found = evaluate(tmp_path, "given.map((row) => form.said(row, row.value))", ROWS)
    assert found == ["On", "1 GiB", "80%", "4", "2.5 s"]
    assert evaluate(tmp_path, "given.map(form.sizeText)", [0, 2**20, 3 * 2**40]) == [
        "0",
        "1 MiB",
        "3 TiB",
    ]


def test_every_real_setting_has_its_group_and_its_default_is_accepted(tmp_path: Path) -> None:
    rows = [
        setting(
            row.name,
            row.unit,
            getattr(AdvancedSettings(), row.name),
            row.low,
            row.high,
        )
        for row in SETTINGS.values()
    ]
    groups, wrong = evaluate(
        tmp_path,
        "[form.grouped(given).map((g) => g.title),"
        " given.map((row) => form.wrongWith(row, form.typed(row, row.value)))]",
        [row for row in rows if row["unit"] != "switch"],
    )
    assert "Other" not in groups
    assert not any(wrong)


def test_a_size_that_is_shown_is_the_same_size_when_it_is_typed(tmp_path: Path) -> None:
    sizes = [2**16, 4 * 2**20, 100 * 2**20, GIB, 3]
    rows = [setting("telemetry_file_bytes", "bytes", size, 0, 2**40) for size in sizes]
    again = "given.map((row) => form.valueOf(row, form.typed(row, row.value)))"
    assert evaluate(tmp_path, again, rows) == sizes
    assert evaluate(tmp_path, "given.map(form.sizeText)", [2**16]) == ["64 KiB"]


def test_the_unit_of_a_size_follows_its_default_and_not_its_value(tmp_path: Path) -> None:
    low, high = 2**16, 2**28
    row = {**setting("telemetry_file_bytes", "bytes", 2**27, low, high), "default": 4 * 2**20}
    said = "[form.typed(given, given.value), form.valueOf(given, '4'), form.wrongWith(given, '0')]"
    assert evaluate(tmp_path, said, row) == [
        "128",
        4 * 2**20,
        "Use a number from 0.0625 to 256 MiB.",
    ]


def test_a_reset_of_one_setting_keeps_the_other_edits(tmp_path: Path) -> None:
    draft = {"macos_swapfiles": "9", "macos_vm_free_bytes": "2"}
    kept = evaluate(tmp_path, 'form.draftWithout(given, ["macos_vm_free_bytes"])', draft)
    assert kept == {"macos_swapfiles": "9"}
