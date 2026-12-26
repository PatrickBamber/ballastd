"""The replay of a recorded machine in the shadow of Auto Optimise, on made-up records."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import check_benchmarks
from benchmark import report, shadow_replay

GIB = 1 << 30
START = 1_700_000_000
STEP = 5
CAPACITY = 100 * GIB


def record(second: int, last_used: int) -> dict[str, Any]:
    """4 GiB of room, below the 10 % of Balanced; one model that is idle after 15 minutes."""
    idle = second - last_used
    return {
        "at": START + second,
        "age_s": 0.1,
        "failed": False,
        "busy": False,
        "pools": {
            "unified": {
                "capacity": CAPACITY,
                "room": 4 * GIB,
                "available": 11 * GIB,
                "floor": 5 * GIB,
            }
        },
        "domains": {"gpu0": "unified"},
        "workloads": [
            {
                "id": "model-1",
                "name": "model",
                "state": "running",
                "use": "idle" if idle >= 900 else "in_use",
                "last_used_s": idle,
                "reclaimable": idle >= 900,
                "usage": {"gpu0": 40 * GIB},
                "start_s": 90.0,
            }
        ],
    }


def recorded(run: Path, seconds: int, *, used_at: tuple[int, ...] = ()) -> Path:
    """The model is used at 0 and at ``used_at``."""
    lines = []
    last = 0
    for second in range(0, seconds + 1, STEP):
        if second in used_at:
            last = second
        lines.append(json.dumps(record(second, last)))
    (run / "raw").mkdir(parents=True)
    (run / "raw" / "observed.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return run / "raw"


def test_a_stop_is_listed_with_its_figures_and_when_it_was_needed_again(tmp_path: Path) -> None:
    found = shadow_replay.summarise(recorded(tmp_path, 6000, used_at=(1500,)))
    first = found["arms"]["balanced"]["stops_made"][0]
    assert first["time"] == "2023-11-14T22:28:20+00:00"
    assert first["workload"] == "model"
    assert (first["room_gib"], first["available_gib"], first["wanted_gib"]) == (4.0, 11.0, 10.0)
    assert (first["frees_gib"], first["idle_min"]) == (40.0, 15.0)
    assert first["used_again_min"] == 10.0
    assert first["used_again_within_5_min"] is False
    assert first["used_again_within_15_min"] is True
    assert first["used_again_within_60_min"] is True
    assert first["judged_60_min"] is True
    assert "idle for 900 s" in first["reason"]
    assert found["use"]["model"]["changes"] == 3
    assert found["use"]["model"]["usage_max_gib"] == 40.0
    assert found["pools"]["unified"]["held_back_max_gib"] == 2.0
    assert found["below_limit"]["unified, below 10 %"] == {"total_s": 6000, "longest_s": 6000}
    assert found["below_limit"]["unified, below 3 %"] == {"total_s": 0, "longest_s": 0}


def test_an_arm_that_protects_longer_than_the_record_stops_nothing(tmp_path: Path) -> None:
    arms = shadow_replay.summarise(recorded(tmp_path, 3000))["arms"]
    assert arms["balanced"]["stops"] == 1
    assert arms["balanced, protect 1 h"]["stops_made"] == []
    assert arms["aggressive, protect 4 h"]["stops_made"] == []


def test_a_stop_near_the_end_is_not_judged(tmp_path: Path) -> None:
    arm = shadow_replay.summarise(recorded(tmp_path, 1500))["arms"]["balanced"]
    stop = arm["stops_made"][0]
    assert stop["watched_after_min"] == 10.0
    assert stop["used_again_min"] is None
    assert stop["used_again_within_5_min"] is False
    assert stop["used_again_within_15_min"] is None
    assert stop["used_again_within_60_min"] is None
    assert stop["judged_60_min"] is False
    assert arm["not_judged_in_60_min"] == 1


def test_records_after_the_hours_are_left_out(tmp_path: Path) -> None:
    raw = recorded(tmp_path, 7200, used_at=(3900,))
    whole = shadow_replay.summarise(raw)
    cut = shadow_replay.summarise(raw, 1.0)
    assert (whole["samples"], cut["samples"]) == (1441, 721)
    assert cut["record"]["end"] == "2023-11-14T23:13:20+00:00"
    assert whole["arms"]["balanced"]["stops_made"][0]["used_again_within_60_min"] is True
    assert cut["arms"]["balanced"]["stops_made"][0]["used_again_within_60_min"] is None


def test_the_page_holds_tables_only_and_none_too_long(tmp_path: Path) -> None:
    raw = recorded(tmp_path, 1500)
    found = shadow_replay.summarise(raw)
    found["arms"]["balanced"]["stops_made"] *= 45
    (raw / "shadow.json").write_text(json.dumps(found), encoding="utf-8")
    _, text = report.results(tmp_path)
    assert "5 more stops are not shown." in text
    assert "not judged" in text
    assert "{" not in text
    assert list(check_benchmarks.raw_text(text, "page")) == []
    assert list(check_benchmarks.privacy(text, "page")) == []
