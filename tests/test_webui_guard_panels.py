"""The live cards and the flight recorder (``web/live.js``, ``web/recorder.js``)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.hostviews import FlightRecorderResponse, HostLiveResponse

NODE = shutil.which("node")
GIB = 2**30
NOW = 1_800_000_000

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the GUI script")

DOCUMENT = """
class Made {
  constructor(tag) { this.tag = tag; this.props = {}; this.kids = []; }
  setAttribute(name, value) { this.props[name] = String(value); }
  append(...items) {
    this.kids.push(...items.map((item) => (item instanceof Made ? item : String(item))));
  }
}
globalThis.document = {
  createElement: (tag) => new Made(tag),
  createElementNS: (_, tag) => new Made(tag),
};
const flat = (node) => [node].flat(Infinity).filter(Boolean);
export const text = (node) =>
  flat(node).map((each) => (typeof each === "string" ? each : text(each.kids))).join(" ")
    .replace(/\\s+/g, " ").trim();
export const all = (node, keep) =>
  flat(node).flatMap((each) =>
    typeof each === "string" ? [] : [...(keep(each) ? [each] : []), ...all(each.kids, keep)]);
"""


def evaluate(tmp_path: Path, expression: str, given: Any = None) -> Any:
    """The value of ``expression`` over the exports of both modules and ``given``."""
    assert NODE is not None
    for name in ("live.js", "recorder.js", "charts.js", "dom.js"):
        source = files("ballastd").joinpath("web", name).read_text("utf-8")
        (tmp_path / name).write_text(source, "utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', "utf-8")
    (tmp_path / "document.js").write_text(DOCUMENT, "utf-8")
    script = tmp_path / "run.js"
    script.write_text(
        'import { all, text } from "./document.js";\n'
        'import * as live from "./live.js";\n'
        'import * as rec from "./recorder.js";\n'
        f"const given = {json.dumps(given)};\n"
        f"console.log(JSON.stringify({expression}));\n",
        "utf-8",
    )
    done = subprocess.run(
        [NODE, str(script)],
        capture_output=True,
        encoding="utf-8",
        timeout=300,
        check=False,
        env={**os.environ, "TZ": "UTC"},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def answer(**figures: Any) -> dict[str, Any]:
    found = {"at": NOW, "platform": "linux", "missing": {}, **figures}
    return HostLiveResponse.model_validate(found).model_dump(mode="json")


PROGRAMS = [
    {"name": "node", "kind": "node", "processes": 3, "rss_bytes": GIB},
    {"name": "<img src=x>", "kind": "model_server", "processes": 1, "rss_bytes": 8 * GIB},
]
MEMORY = {"total_bytes": 64 * GIB, "available_bytes": 2 * GIB, "used_bytes": 62 * GIB}
MAC = answer(
    platform="darwin",
    memory=MEMORY,
    compressor={"segments_used": 2_700_000, "segments_limit": 3_000_000, "percent": 90.0},
    swap={"total_bytes": 4 * GIB, "used_bytes": 3 * GIB, "out_bytes_per_s": 2.0 * 2**20},
    swapfiles=12,
    disk={"total_bytes": 100 * GIB, "free_bytes": 9 * GIB},
    pressure={"level": "critical", "basis": "system"},
    programs=PROGRAMS,
    programs_at=NOW - 45,
    missing={"psi": "platform", "commit": "platform"},
)
LINUX = answer(
    memory=MEMORY,
    psi={"some_avg10": 0.2, "full_avg10": 0.0},
    swap={"total_bytes": 8 * GIB, "used_bytes": GIB},
    pressure={"level": "normal", "basis": "stall"},
    programs=[],
    missing={
        "compressor": "platform",
        "commit": "platform",
        "swapfiles": "not_measured",
        "disk": "not_measured",
    },
)
WINDOWS = answer(
    platform="win32",
    memory=MEMORY,
    commit={"limit_bytes": 48 * GIB, "available_bytes": 7 * GIB, "used_bytes": 41 * GIB},
    swapfiles=1,
    pressure={"level": "warning", "basis": "room"},
    missing={
        "compressor": "platform",
        "psi": "platform",
        "swap": "not_measured",
        "disk": "failed",
        "programs": "failed",
    },
)
FIGURES = (
    "memory",
    "compressor",
    "psi",
    "commit",
    "swap",
    "swapfiles",
    "disk",
    "pressure",
    "programs",
)


def shown(tmp_path: Path, found: dict[str, Any]) -> str:
    result = evaluate(tmp_path, "text(live.liveView(given))", found)
    assert isinstance(result, str)
    return result


def test_a_mac_under_pressure_says_what_is_wrong(tmp_path: Path) -> None:
    said = shown(tmp_path, MAC)
    for part in (
        "Critical",
        "The system says so",
        "62.00 GiB used of 64.00 GiB",
        "90% of the limit",
        "Almost full.",
        "Filling up.",
        "2,700,000 of 3,000,000 segments",
        "Writing out: 2.0 MiB each second",
        "12 swap files",
        "9.00 GiB free of 100.00 GiB",
        "Read 45 s ago.",
        "Not measured on this system: Memory stalls (PSI), commit charge.",
    ):
        assert part in said
    assert said.index("<img src=x>") < said.index("Node")
    assert "compressor itself" not in said
    tags = evaluate(tmp_path, "all(live.liveView(given), (e) => e.tag === 'img').length", MAC)
    assert tags == 0


def test_linux_and_windows_show_their_own_figures(tmp_path: Path) -> None:
    linux = shown(tmp_path, LINUX)
    assert "Normal From memory stalls (PSI)" in linux
    assert "under 1% of the time" in linux
    assert "Swap files: not measured yet" in linux
    assert "No heavy program is running." in linux
    assert "Not measured on this system: Memory compressor, commit charge." in linux
    assert "Writing out" not in linux
    windows = shown(tmp_path, WINDOWS)
    assert "Warning From the room that is left" in windows
    assert "41.00 GiB used of 48.00 GiB" in windows
    assert "1 swap file Swap use: not measured yet" in windows
    assert "Disk room for swap Could not be read" in windows
    assert "The list of programs: could not be read." in windows


def test_made_up_memory_gives_one_note_and_no_card(tmp_path: Path) -> None:
    found = answer(missing=dict.fromkeys(FIGURES, "made_up"))
    assert shown(tmp_path, found) == (
        "This daemon runs with made-up memory, so there is nothing real to show."
    )


def test_what_is_unknown_is_never_a_zero(tmp_path: Path) -> None:
    nothing = answer(platform="other", missing=dict.fromkeys(FIGURES, "not_measured"))
    said = shown(tmp_path, nothing)
    assert "Not measured yet" in said
    assert not any(character.isdigit() for character in said.replace("(PSI)", ""))
    partly = shown(tmp_path, answer(compressor={"bytes": GIB}, missing={}))
    assert "Compressor segments Not measured yet" in partly
    assert "0%" not in partly


def test_history_is_kept_only_for_what_was_measured(tmp_path: Path) -> None:
    found = evaluate(
        tmp_path,
        "(() => { const seen = []; live.recordLive(given, (name, value) => "
        "{ if (value != null) seen.push(name); }); return seen; })()",
        LINUX,
    )
    assert found == ["live:ram", "live:psi", "live:swap"]


def run(number: int, end: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": number,
        "started_at": NOW - 600,
        "last_at": NOW - 300,
        "end": end,
        "platform": "darwin",
        "samples": 3,
        "alarms": 1,
        "worst": "critical",
        **extra,
    }


def flight(**parts: Any) -> dict[str, Any]:
    found = {"state": "ok", "now": NOW, **parts}
    return FlightRecorderResponse.model_validate(found).model_dump(mode="json")


SAMPLES = [
    {"at": NOW - 320, "memory_available_bytes": 4 * GIB, "pressure": "warning"},
    {"at": NOW - 310, "memory_available_bytes": 2 * GIB, "pressure": "critical"},
    {"at": NOW - 300, "memory_available_bytes": GIB, "pressure": "critical"},
]
EVENTS = [
    {"at": NOW - 320, "code": "admission", "title": "Lease given", "tone": "good"},
    {
        "at": NOW - 310,
        "code": "pressure.critical",
        "title": "Pressure became critical",
        "tone": "critical",
    },
    {
        "at": NOW - 310,
        "code": "guard.refuse",
        "title": "New work refused",
        "tone": "warning",
        "decision": "refuse",
        "reasons": ["swap_growth"],
        "figures": {"memory_available_bytes": 2 * GIB},
    },
]


def stopped(end: str) -> dict[str, Any]:
    return flight(
        runs=[run(7, end)],
        run=7,
        samples=SAMPLES,
        events=EVENTS,
        programs=[{"at": NOW - 305, "programs": PROGRAMS}],
        unreadable_lines=1,
    )


def recorded(tmp_path: Path, found: dict[str, Any] | None) -> str:
    result = evaluate(
        tmp_path,
        "text(rec.recorderView({ answer: given, chosen: null, filter: 'all', cursor: null }))",
        found,
    )
    assert isinstance(result, str)
    return result


def test_an_unclean_end_says_only_what_is_known(tmp_path: Path) -> None:
    said = recorded(tmp_path, stopped("computer"))
    for part in (
        "No clean end was recorded. The computer restarted later.",
        "Lowest available memory 1.00 GiB",
        "Worst pressure Critical",
        "Biggest programs at",
        "1 damaged line was left out, which is normal after a sudden stop.",
        "Not recorded in this run: Compressor segments, Swap files, Free disk.",
        "swap growth",
        "Memory available: 2.00 GiB",
        "At the end",
    ):
        assert part in said
    assert "panic" not in said.lower()
    daemon = recorded(tmp_path, stopped("daemon"))
    assert "The daemon started again later. The computer kept running." in daemon
    clean = recorded(tmp_path, stopped("clean"))
    assert "No clean end" not in clean


def test_every_end_has_its_words(tmp_path: Path) -> None:
    ends = ["clean", "computer", "daemon", "running", "unknown"]
    runs = [run(number, end) for number, end in enumerate(ends)]
    said = recorded(tmp_path, flight(runs=runs, run=0))
    for words in (
        "Clean end",
        "Computer restarted",
        "Daemon restarted",
        "Running",
        "End not known",
    ):
        assert words in said
    assert "This run has no sample yet." in said


def test_empty_failed_and_waiting_are_said_in_words(tmp_path: Path) -> None:
    assert "No flight-recorder data yet" in recorded(tmp_path, flight(state="empty"))
    assert "2 damaged lines" in recorded(tmp_path, flight(state="empty", unreadable_lines=2))
    assert "The recorder log could not be read." in recorded(tmp_path, flight(state="failed"))
    assert "Loading" in recorded(tmp_path, None)


def test_the_filters(tmp_path: Path) -> None:
    found = evaluate(
        tmp_path,
        "['all', 'alarms', 'decisions'].map((f) => rec.filtered(given, f).map((e) => e.code))",
        EVENTS,
    )
    assert found == [
        ["admission", "pressure.critical", "guard.refuse"],
        ["pressure.critical", "guard.refuse"],
        ["admission", "guard.refuse"],
    ]


def test_a_gap_breaks_the_line_and_the_band(tmp_path: Path) -> None:
    times = [0, 10, 20, 35, 45, 200, 210, 500]
    samples = [{"at": at, "pressure": "critical"} for at in times]
    found = evaluate(
        tmp_path,
        "[rec.unbroken(given.map(({ at }) => ({ at }))).map((r) => r.map((p) => p.at)),"
        " rec.phases(given)]",
        samples,
    )
    assert found[0] == [[0, 10, 20, 35, 45], [200, 210], [500]]
    assert [(phase["from"], phase["to"]) for phase in found[1]] == [(0, 45), (200, 210), (500, 500)]


def test_the_chart_leaves_out_lanes_without_data(tmp_path: Path) -> None:
    said = evaluate(tmp_path, "text(rec.chartView(given, 600))", stopped("computer"))
    assert "Available memory" in said
    assert "Computer restarted" in said
    assert "Swap files" not in said
    marks = evaluate(
        tmp_path,
        "all(rec.chartView(given, 600), (e) => e.props.class === 'rec-mark')"
        ".map((e) => e.props.d.replace(/[-0-9. ]/g, ''))",
        stopped("computer"),
    )
    assert len({marks[0], marks[1], marks[2]}) == 3


def test_a_late_answer_for_another_run_is_dropped(tmp_path: Path) -> None:
    both = [run(7, "computer"), run(8, "clean")]
    seven = flight(runs=both, run=7)
    eight = flight(runs=both, run=8)
    gone = flight(runs=[run(7, "computer")], run=7)
    found = evaluate(
        tmp_path,
        """(() => {
          const kept = rec.recorderState();
          const out = [];
          const first = kept.ask();
          out.push(kept.take(first.token, given.seven));
          const slow = kept.ask();
          kept.choose(8);
          const picked = kept.ask();
          out.push(picked.query.run, kept.take(slow.token, given.seven));
          out.push(kept.take(picked.token, given.eight), kept.state.answer.run);
          out.push(kept.take(kept.ask().token, given.seven), kept.state.answer.run);
          kept.state.filter = "alarms";
          kept.state.cursor = 5;
          out.push(kept.take(kept.ask().token, given.eight), kept.state.cursor, kept.state.filter);
          out.push(kept.take(kept.ask().token, null));
          out.push(kept.take(kept.ask().token, given.gone), kept.state.chosen);
          const last = kept.ask();
          kept.forget();
          out.push(kept.take(last.token, given.seven), kept.state.answer);
          return out;
        })()""",
        {"seven": seven, "eight": eight, "gone": gone},
    )
    assert found == [
        True,
        8,
        False,
        True,
        8,
        False,
        8,
        True,
        5,
        "alarms",
        False,
        True,
        None,
        False,
        None,
    ]


def test_a_run_that_is_gone_from_the_log_is_let_go(tmp_path: Path) -> None:
    found = evaluate(
        tmp_path,
        """(() => {
          const kept = rec.recorderState();
          const out = [kept.lost(kept.ask().token, "unknown_run")];
          kept.choose(7);
          const late = kept.ask().token;
          const { token } = kept.ask();
          out.push(kept.lost(late, "unknown_run"), kept.lost(token, "unauthorized"));
          out.push(kept.lost(token, "unknown_run"), kept.ask().query.run === undefined);
          return out;
        })()""",
        {},
    )
    assert found == [False, False, False, True, True]


def test_times_values_and_thinning(tmp_path: Path) -> None:
    found = evaluate(
        tmp_path,
        "[rec.clock(given, given), rec.clock(given - 86400, given),"
        " rec.figureText('swapout_bytes_per_s', 2048), rec.figureText('percent', 4),"
        " rec.figureText('waited_s', 90), rec.figureText('count', 1200),"
        " rec.thinned([...Array(200).keys()], 60).length,"
        " rec.nearest([0, 10, 20], 14), rec.nearest([0, 10, 20], 16)]",
        NOW,
    )
    assert found == [
        "08:00:00",
        "14 Jan 08:00:00",
        "Swapout: 2 KiB each second",
        "Value: 4%",
        "Waited: 1 min 30 s",
        "Count: 1,200",
        60,
        1,
        2,
    ]


def test_full_bars_say_so_and_large_amounts_are_in_tib(tmp_path: Path) -> None:
    found = evaluate(
        tmp_path,
        "[[84, 85, 95].map((share) => live.fullness(share)?.word ?? null),"
        " [999, 1000, 1907].map((n) => live.size(n * 2 ** 30)), live.sizeAvailable(null)]",
    )
    assert found == [
        [None, "Filling up", "Almost full"],
        ["999.00 GiB", "0.98 TiB", "1.86 TiB"],
        "unknown",
    ]
