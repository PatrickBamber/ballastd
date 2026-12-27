from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ballastd import flightlog
from ballastd.flightlog import (
    Decision,
    Event,
    Program,
    Programs,
    Run,
    Sample,
    Start,
    boot_hash,
    cap_events,
    compressor_percent,
    kind_of,
    latest,
    program_name,
    program_views,
    read_log,
    run_end,
    run_events,
    split_runs,
    spread,
    thin,
)
from tests.flight_fixture import (
    GIB,
    TICKS,
    guard_line,
    line,
    panic_log,
    write_log,
)

NOBODY: frozenset[str] = frozenset()
HOMES = "/".join(("", "home"))
NOW = 1_800_000_000.0


def read(directory: Path, **kwargs: Any) -> flightlog.LogRead:
    return read_log(directory, private=NOBODY, **kwargs)


def samples(*figures: dict[str, Any], step: float = 5.0) -> Run:
    records = tuple(Sample(100 + i * step, "a", "darwin", **each) for i, each in enumerate(figures))
    return Run(1, records)


def codes(events: list[Event]) -> list[str]:
    return [event.code for event in events]


def test_the_made_up_log_tells_its_story(tmp_path: Path) -> None:
    panic_log(tmp_path / "telemetry", now=NOW)
    log = read_log(tmp_path / "telemetry", guard=tmp_path, private=NOBODY)
    assert (log.unreadable_lines, log.missing, log.failed) == (1, False, False)
    [run] = split_runs(log.records)
    assert len(run.samples) == TICKS
    assert run.worst == "critical"
    assert run_end(run, None, now=NOW, boot=boot_hash("new-boot")) == "computer"
    events = run_events(run, "computer")
    seen = codes(events)
    for code in (
        "run.started",
        "guard.refuse",
        "throttled",
        "pause",
        "eviction",
        "pressure.warning",
        "pressure.critical",
        "compressor.high",
        "compressor.full",
        "swapfiles.grew",
        "disk.low",
        "deprioritise",
        "resume",
        "ticket_refused",
        "run.ended",
    ):
        assert code in seen
    assert seen.count("guard.refuse") == 1
    assert events[-1].title == "No clean end was recorded. The computer restarted later"
    assert [event.at for event in events] == sorted(event.at for event in events)
    moment = run.programs[-1]
    pytest_runs = next(program for program in moment.programs if program.name == "pytest")
    assert (pytest_runs.processes, pytest_runs.kind) == (40, "test_runner")
    assert pytest_runs.rss_bytes == 5 * int(1.02 * GIB)
    assert [p.rss_bytes for p in moment.programs] == sorted(
        (p.rss_bytes for p in moment.programs), reverse=True
    )
    ticket = next(event for event in events if event.code == "ticket_refused")
    assert (ticket.figures, ticket.reasons) == ({"workers": 8}, ("Reason not shown",))
    eviction = next(event for event in events if event.code == "eviction")
    assert eviction.reasons == ("Reason not shown",)
    assert eviction.figures == {"freed_bytes": 6 * GIB}
    refusal = next(event for event in events if event.code == "guard.refuse")
    assert refusal.reasons == ("compressor segments",)


def test_missing_and_unreadable_directories(tmp_path: Path) -> None:
    assert read(tmp_path / "none").missing
    plain = tmp_path / "plain"
    plain.write_text("x")
    log = read(plain)
    assert log.records == ()
    assert log.failed != log.missing


def test_rotated_files_are_read_oldest_first_and_others_are_left(tmp_path: Path) -> None:
    write_log(tmp_path, [line("sample", 30)])
    write_log(tmp_path, [line("sample", 20)], "host.1.jsonl")
    write_log(tmp_path, [line("sample", 10)], "host.10.jsonl")
    write_log(tmp_path, [line("sample", 1)], "host.jsonl.bak")
    write_log(tmp_path, [line("sample", 2)], "other.jsonl")
    (tmp_path / "host.2.jsonl").mkdir()
    assert [record.at for record in read(tmp_path).records] == [10, 20, 30]


def test_the_budget_keeps_the_newest_whole_lines(tmp_path: Path) -> None:
    write_log(tmp_path, [line("sample", at) for at in range(10)], "host.1.jsonl")
    write_log(tmp_path, [line("sample", at) for at in range(10, 20)])
    size = len(line("sample", 10)) + 1
    log = read(tmp_path, max_bytes=12 * size + 5)
    assert [record.at for record in log.records] == list(range(8, 20))
    assert log.unreadable_lines == 1
    exact = read(tmp_path, max_bytes=3 * size)
    assert [record.at for record in exact.records] == [17, 18, 19]
    assert exact.unreadable_lines == 0


def test_a_symlink_is_not_followed(tmp_path: Path) -> None:
    target = write_log(tmp_path / "elsewhere", [line("sample", 1)])
    logs = tmp_path / "logs"
    logs.mkdir()
    try:
        (logs / "host.jsonl").symlink_to(target)
    except OSError:
        pytest.skip("no symlinks here")
    assert read(logs).records == ()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no fifos here")
def test_a_fifo_is_not_opened(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "host.jsonl")
    assert read(tmp_path).records == ()


def test_clock_steps_do_not_mix_runs(tmp_path: Path) -> None:
    write_log(
        tmp_path,
        [
            line("start", 500, "one"),
            line("sample", 505, "one"),
            line("start", 100, "two"),
            line("sample", 110, "two"),
            line("sample", 105, "two"),
        ],
    )
    first, second = split_runs(read(tmp_path).records)
    assert [r.at for r in first.records] == [500, 505]
    assert [r.at for r in second.records] == [100, 105, 110]


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[1, 2]",
        "[" * 30_000,
        '{"v": 1',
        line("sample", 1).replace('"v": 1', '"v": 2'),
        line("sample", 1).replace('"v": 1', '"v": true'),
        line("unheard", 1),
        line("sample", -1),
        line("sample", float("nan")),
        line("sample", 1e300),
        line("sample", 1, mem_total_bytes=1).replace('"mem_total_bytes": 1', '"x": NaN'),
        line("sample", 1).replace(boot_hash("old-boot"), "../etc"),
        line("sample", 1, note="x" * 70_000),
        line("decision", 1),
        line("decision", 1, event="No Such"),
        line("decision", 1, event="has-hyphen"),
        line("programs", 1, processes="none"),
    ],
)
def test_a_bad_line_is_counted_and_the_rest_is_read(tmp_path: Path, bad: str) -> None:
    write_log(tmp_path, [bad, line("sample", 2)])
    log = read(tmp_path)
    assert [record.at for record in log.records] == [2]
    assert log.unreadable_lines == 1


def test_bytes_that_are_not_utf8_lose_their_line_only(tmp_path: Path) -> None:
    (tmp_path / "host.jsonl").write_bytes(b"\xff\xfe\n" + line("sample", 2).encode() + b"\n")
    log = read(tmp_path)
    assert (len(log.records), log.unreadable_lines) == (1, 1)


def test_a_bad_figure_loses_only_itself(tmp_path: Path) -> None:
    write_log(
        tmp_path,
        [
            line(
                "sample",
                1,
                mem_total_bytes=16,
                mem_available_bytes=-1,
                swap_used_bytes=2**70,
                swapfiles=True,
                pressure="dire",
                refusing="yes",
                psi_some_avg10=101,
            ),
            line("sample", 2, swapout_bytes_per_s=None),
        ],
    )
    log = read(tmp_path)
    first = log.records[0]
    assert isinstance(first, Sample)
    assert first == Sample(1, boot_hash("old-boot"), "darwin", mem_total_bytes=16)
    assert log.unreadable_lines == 1


def test_figures_of_a_decision_are_an_allowlist_of_numbers(tmp_path: Path) -> None:
    many: dict[str, Any] = {f"n{i:02}": i for i in range(20)}
    refused: dict[str, Any] = {"pid": 5, "api_key": 5, "flag": True, "text": "x", "Bad-Name": 1}
    write_log(tmp_path, [line("decision", 1, event="pause", **refused, **many)])
    [record] = read(tmp_path).records
    assert isinstance(record, Decision)
    assert dict(record.figures) == {f"n{i:02}": i for i in range(12)}


def test_programs_are_merged_capped_and_sorted(tmp_path: Path) -> None:
    processes: list[Any] = [{"name": f"p{i:02}", "count": 1, "rss_bytes": i} for i in range(20)]
    processes += [{"name": "p00", "count": 2, "rss_bytes": 100}, {"name": "x"}, 7]
    processes.append({"name": "thing", "count": 1, "rss_bytes": 99, "kind": "vm"})
    write_log(tmp_path, [line("programs", 1, processes=processes)])
    log = read(tmp_path)
    [moment] = log.records
    assert isinstance(moment, Programs)
    assert len(moment.programs) == 12
    assert [(p.name, p.processes, p.rss_bytes) for p in moment.programs[:2]] == [
        ("p00", 3, 100),
        ("thing", 1, 99),
    ]
    assert moment.programs[1].kind == "vm"
    assert log.unreadable_lines == 1


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("llama-server", "llama-server"),
        ("/srv/tools/bin/llama-server --model /data/m.gguf", "llama-server"),
        ("llama-server --api-key=abc123", "llama-server"),
        ("C:\\Program Files (x86)\\Thing\\app.exe /quiet", "hidden"),
        ("/usr/bin/node projects/some-client", "hidden"),
        ("/opt/tools/bin/node projects/x", "hidden"),
        ("/opt/tools/bin/node projects/client-jest", "hidden"),
        ("/opt/bin/llama-server", "llama-server"),
        ("/srv/tools/thing", "thing"),
        ("/Applications/LM Studio.app/Contents/MacOS/LM Studio", "LM Studio"),
        ("Virtual Machine Service", "Virtual Machine Service"),
        ("Code Helper (Renderer)", "Code Helper (Renderer)"),
        ("python train secretproject", "python"),
        ("/usr/bin/python3 /srv/work/train.py", "hidden"),
        ("python work/train.py", "hidden"),
        ("node server.js", "node"),
        ("/data/Client - docs/tool", "hidden"),
        ("x" * 23, "x" * 23),
        ("com.apple.Virtualization.VirtualMachine", "com.apple.Virtualization.VirtualMachine"),
        ("", "hidden"),
        (None, "hidden"),
        ("192.0.2.7", "hidden"),
        ("2001:db8::1", "hidden"),
        ("someone@example.org", "hidden"),
        ("KEY=value", "hidden"),
        ("Q7w8e9r0t1y2u3i4o5p6a7s8d9", "hidden"),
        ("550e8400-e29b-41d4-a716-446655440000", "hidden"),
        ("Zelda", "hidden"),
        ("zeldas-helper", "hidden"),
        ("/srv/zelda/bin/tool", "tool"),
        (f"{HOMES}/somebody", "hidden"),
        (f"{HOMES}/somebody/bin/tool", "tool"),
        ("\\".join(("C:", "Users", "somebody", "")), "hidden"),
        ("sk-proj-Ab12-Cd34-Ef56", "hidden"),
        ("Q7w8-e9r0-t1y2-u3i4-o5p6-a7s8", "hidden"),
        ("some-laptop.local", "hidden"),
        (".".join(("box", "example", "ts", "net")), "hidden"),
        ("limactl", "limactl"),
        ("disk-helper", "disk-helper"),
    ],
)
def test_only_a_plain_program_name_passes(raw: object, name: str) -> None:
    assert program_name(raw, frozenset({"zelda", "node"})) == name


def test_a_program_name_is_short() -> None:
    assert len(program_name("ab " * 100, NOBODY)) <= 64


def test_the_current_user_is_hidden_without_being_told() -> None:
    words = flightlog._private_words()
    for word in words:
        if len(word) >= 3 and word not in flightlog._PROGRAM_WORDS:
            assert program_name(word) == "hidden"


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("pytest", "test_runner"),
        ("py.test", "test_runner"),
        ("llama-server", "model_server"),
        ("LM Studio", "model_server"),
        ("mlx_lm", "model_server"),
        ("limactl", "vm"),
        ("qemu-system-aarch64", "vm"),
        ("vmmemWSL", "vm"),
        ("docker.exe", "vm"),
        ("node", "node"),
        ("nodename", "other"),
        ("clang++", "compiler"),
        ("g++", "compiler"),
        ("gcc-13", "compiler"),
        ("cl.exe", "compiler"),
        ("ld", "compiler"),
        ("make", "compiler"),
        ("link helper", "other"),
        ("Finder", "other"),
    ],
)
def test_kinds(name: str, kind: str) -> None:
    assert kind_of(name) == kind


def test_run_ends(tmp_path: Path) -> None:
    write_log(
        tmp_path,
        [
            line("start", 10, "a"),
            line("stop", 11, "a"),
            line("sample", 12, "a"),
            line("start", 20, "a"),
            line("sample", 30, "b"),
            line("sample", 40, "c"),
        ],
    )
    runs = split_runs(read(tmp_path).records)
    now = boot_hash("c")
    following = [*runs[1:], None]
    ends = [run_end(r, n, now=50, boot=now) for r, n in zip(runs, following, strict=True)]
    assert ends == ["clean", "daemon", "computer", "computer", "running"]
    last = runs[-1]
    assert run_end(last, None, now=160, boot=now) == "running"
    assert run_end(last, None, now=161, boot=now) == "unknown"
    assert run_end(last, None, now=50, boot=None) == "unknown"
    assert run_end(last, None, now=50, boot=boot_hash("d")) == "computer"
    assert (
        run_events(runs[1], "daemon")[-1].title
        == "No clean end was recorded. The daemon started again later"
    )
    assert "run.ended" not in codes(run_events(runs[0], "clean"))
    assert "run.stopped" in codes(run_events(runs[0], "clean"))


def test_only_the_newest_runs_are_kept() -> None:
    records = [Start(1, "a", "darwin") for _ in range(20_000)]
    runs = split_runs(records)
    assert len(runs) == len({run.id for run in runs}) == flightlog.MAX_RUNS


def test_a_guard_entry_joins_the_latest_run_that_began_before_it(tmp_path: Path) -> None:
    times = (100, 300, 200, 400)
    host = [line("start", at, f"boot-{at}") for at in times]
    write_log(tmp_path / "telemetry", host)
    state = guarded(tmp_path, guard_line("decision", 250.0, event="pause"))
    held = [
        run.started_at
        for run in split_runs(state.records)
        if any(isinstance(record, Decision) for record in run.records)
    ]
    assert held == [200]


def test_the_name_of_this_computer_is_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    flightlog._private_words.cache_clear()
    monkeypatch.setattr("socket.gethostname", lambda: "quietbox.example")
    try:
        assert program_name("quietbox-agent") == "hidden"
    finally:
        flightlog._private_words.cache_clear()


def test_run_ids_are_unique() -> None:
    records = (Sample(1, "a", "darwin"), Sample(1, "b", "darwin"))
    assert [run.id for run in split_runs(records)] == [1000, 1001]


def test_pressure_is_marked_when_it_rises_and_when_it_is_normal_again() -> None:
    levels = ["normal", "warning", "critical", "warning", None, "normal"]
    events = run_events(samples(*({"pressure": level} for level in levels)), "clean")
    assert codes(events) == ["pressure.warning", "pressure.critical", "pressure.normal"]
    assert events[-1].tone == "good"


def test_the_compressor_is_marked_again_only_after_it_fell_far_enough() -> None:
    percents = [50, 81, 79, 81, 74, 81, 96, 91, 96]
    run = samples(
        *({"compressor_segments_used": p, "compressor_segments_limit": 100} for p in percents)
    )
    assert codes(run_events(run, "clean")) == [
        "compressor.high",
        "compressor.high",
        "compressor.full",
    ]


def test_swap_files_are_marked_when_they_appear_and_each_time_they_doubled() -> None:
    counts = [0, 0, 1, 2, 3, 4, 7, 8, 5, 12, 0, 1]
    events = run_events(samples(*({"swapfiles": n} for n in counts)), "clean")
    assert [(e.figures["before"], e.figures["after"]) for e in events] == [
        (0, 1),
        (1, 2),
        (2, 4),
        (4, 8),
        (0, 1),
    ]


def test_swap_files_that_were_there_at_the_start_are_marked_once_doubled() -> None:
    events = run_events(samples(*({"swapfiles": n} for n in (3, 4, 5, 6))), "clean")
    assert [(e.figures["before"], e.figures["after"]) for e in events] == [(3, 6)]


@pytest.mark.parametrize(
    "times",
    [
        [("start", 100), ("sample", 105), ("stop", 104.9)],
        [("start", 500), ("sample", 505), ("sample", 100), ("stop", 105)],
    ],
)
def test_a_clock_set_back_within_a_run_invents_no_crash(
    tmp_path: Path, times: list[tuple[str, float]]
) -> None:
    write_log(tmp_path, [line(kind, at) for kind, at in times])
    [run] = split_runs(read(tmp_path).records)
    assert run_end(run, None, now=NOW, boot=boot_hash("new-boot")) == "clean"
    assert run.last_at == pytest.approx(max(at for _, at in times), abs=0.01)
    assert run.started_at == pytest.approx(min(at for _, at in times), abs=0.01)


def test_nothing_older_than_a_cut_file_is_read(tmp_path: Path) -> None:
    write_log(tmp_path, [line("stop", 1)], "host.1.jsonl")
    write_log(tmp_path, [line("sample", at, note="x" * 500) for at in range(10, 14)])
    size = len(line("sample", 10, note="x" * 500)) + 1
    log = read(tmp_path, max_bytes=2 * size + 300)
    assert [record.at for record in log.records] == [12, 13]
    assert log.unreadable_lines == 1


def test_the_disk_is_low_below_the_smaller_threshold() -> None:
    def disk(free: int, total: int) -> dict[str, int]:
        return {"disk_free_bytes": free * GIB, "disk_total_bytes": total * GIB}

    large = samples(*(disk(free, 460) for free in (30, 24, 26, 24, 40, 20)))
    assert codes(run_events(large, "clean")) == ["disk.low", "disk.low"]
    assert codes(run_events(samples(disk(11, 100)), "clean")) == []
    assert codes(run_events(samples(disk(9, 100)), "clean")) == ["disk.low"]


def test_refusing_without_a_record_is_marked() -> None:
    run = samples({"refusing": False}, {"refusing": True}, {"refusing": False})
    assert codes(run_events(run, "clean")) == ["guard.refuse", "guard.clear"]


@pytest.mark.parametrize(
    ("event", "tone"),
    [
        ("admission_denied", "critical"),
        ("ticket_refused", "critical"),
        ("stop", "critical"),
        ("deprioritise", "warning"),
        ("ticket_waiting", "warning"),
        ("resume", "good"),
        ("lease.acquire", "info"),
        ("workload.failed", "critical"),
        ("workload.start_failed", "critical"),
        ("something.failed", "critical"),
        ("something_new", "info"),
    ],
)
def test_tones(event: str, tone: str) -> None:
    [found] = run_events(Run(1, (Decision(1, "a", "darwin", event),)), "clean")
    assert (found.code, found.tone) == (event, tone)
    assert found.title[0].isupper()


@pytest.mark.parametrize("limit", [10, 37, 300])
def test_peaks_survive_thinning(limit: int) -> None:
    every: list[Sample] = [
        Sample(
            i,
            "a",
            "darwin",
            mem_available_bytes=1000,
            compressor_segments_used=10,
            compressor_segments_limit=100,
            swapfiles=1,
            pressure="normal",
        )
        for i in range(1000)
    ]
    peaks: dict[int, dict[str, Any]] = {
        111: {"mem_available_bytes": 1},
        333: {"compressor_segments_used": 99},
        555: {"swapfiles": 40},
        777: {"pressure": "critical"},
    }
    for at, change in peaks.items():
        every[at] = Sample(**{**{f: getattr(every[at], f) for f in Sample.__slots__}, **change})
    kept = thin(every, limit)
    assert len(kept) <= limit
    times = [sample.at for sample in kept]
    assert times == sorted(set(times))
    assert {0, 999, *peaks} <= set(times)


def test_few_samples_are_all_kept() -> None:
    every = list(samples({}, {}).samples)
    assert thin(every, 10) == every


def test_events_are_capped_without_losing_the_alarms_first() -> None:
    events = [Event(i, "x", "X", "info" if i % 2 else "warning") for i in range(700)]
    kept, dropped = cap_events(events)
    assert (len(kept), dropped) == (500, 200)
    assert sum(event.tone == "warning" for event in kept) == 350
    assert kept[-1].at == 699
    kept, dropped = cap_events([Event(i, "x", "X", "warning") for i in range(600)])
    assert (kept[0].at, dropped) == (100, 100)


def test_spread_keeps_the_ends() -> None:
    chosen = spread(1000, 60)
    assert (len(chosen), chosen[0], chosen[-1]) == (60, 0, 999)
    assert spread(3, 60) == [0, 1, 2]
    assert spread(9, 0) == []


_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=20),
    lambda inner: (
        st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=10), inner, max_size=4)
    ),
    max_leaves=10,
)
_KEYS = st.sampled_from(
    [
        "v",
        "kind",
        "at",
        "boot",
        "platform",
        "event",
        "signals",
        "reason",
        "decision",
        "processes",
        "name",
        "count",
        "rss_bytes",
        "mem_total_bytes",
        "pressure",
        "refusing",
        "swapfiles",
        "signals_refusing",
    ]
)
_RECORDS = st.fixed_dictionaries(
    {
        "v": st.just(1),
        "kind": st.sampled_from(["start", "sample", "programs", "decision", "stop"]),
        "at": st.floats(0, 1e10),
        "boot": st.just("ab"),
        "platform": st.just("linux"),
    }
).flatmap(
    lambda base: st.dictionaries(_KEYS | st.text(max_size=10), _VALUES, max_size=6).map(
        lambda extra: {**extra, **base} if len(extra) % 2 else {**base, **extra}
    )
)
_LINES = st.binary(max_size=80) | _RECORDS.map(lambda record: json.dumps(record).encode())


@settings(max_examples=150, deadline=None)
@given(st.lists(_LINES, max_size=8))
def test_random_lines_never_raise(lines: list[bytes]) -> None:
    with tempfile.TemporaryDirectory() as name:
        directory = Path(name)
        (directory / "host.jsonl").write_bytes(b"\n".join(lines))
        for run in split_runs(read(directory).records):
            run_events(run, "computer")
            assert run.worst in (None, "normal", "warning", "critical")
            thin(run.samples, 10)


def newest(directory: Path, boot: str = "old-boot") -> tuple[float | None, float | None]:
    sample, programs = latest(directory, boot_hash(boot), private=NOBODY)
    return (
        None if sample is None else sample.at,
        None if programs is None else programs.at,
    )


def test_latest_takes_the_newest_of_this_boot(tmp_path: Path) -> None:
    write_log(
        tmp_path,
        [
            line("sample", 1),
            line("programs", 2, processes=[]),
            line("sample", 3),
            line("sample", 4, "other"),
            "torn {",
        ],
    )
    assert newest(tmp_path) == (3, 2)
    assert newest(tmp_path, "third") == (None, None)
    assert latest(tmp_path, None) == (None, None)


def test_latest_looks_at_the_older_file_only_without_a_sample(tmp_path: Path) -> None:
    older = [line("sample", 1), line("programs", 2, processes=[])]
    write_log(tmp_path, older, "host.1.jsonl")
    write_log(tmp_path, [line("programs", 3, processes=[])])
    assert newest(tmp_path) == (1, 3)
    write_log(tmp_path, [line("sample", 4)])
    assert newest(tmp_path) == (4, None)


def test_latest_reads_only_the_end_of_a_file(tmp_path: Path) -> None:
    filler = [line("stop", 2, note="x" * 1000)] * 300
    write_log(tmp_path, [line("programs", 1, processes=[]), *filler, line("sample", 3)])
    assert newest(tmp_path) == (3, None)


def test_latest_of_no_log_is_nothing_and_other_errors_are_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert newest(tmp_path / "none") == (None, None)
    (tmp_path / "host.jsonl").mkdir()
    assert newest(tmp_path) == (None, None)

    def refuse(_: Path) -> os.stat_result:
        raise PermissionError

    monkeypatch.setattr(Path, "lstat", refuse)
    with pytest.raises(PermissionError):
        newest(tmp_path)


def test_program_views_merge_sort_and_cap() -> None:
    programs = [Program(f"p{i:02}", "other", 1, i) for i in range(20)]
    views = program_views([*programs, Program("p00", "other", 2, 100)])
    assert len(views) == 12
    assert (views[0].name, views[0].processes, views[0].rss_bytes) == ("p00", 3, 100)
    assert views[1].name == "p19"


def test_the_writers_time_platform_and_missing_boot(tmp_path: Path) -> None:
    text = (
        '{"v":1,"kind":"sample","at":"2026-01-02T03:04:05.678Z","boot":null,'
        '"platform":"windows","swapfiles":1}'
    )
    write_log(
        tmp_path,
        [
            text,
            text.replace("03:04:05.678Z", "03:04:05+02:00"),
            line("sample", 1e9, None).replace('"macos"', "null"),
        ],
    )
    log = read(tmp_path)
    assert log.unreadable_lines == 1
    assert [(r.at, r.platform, r.boot) for r in log.records] == [
        (1e9, "other", None),
        (1767323045.678, "win32", None),
    ]


def test_without_a_boot_the_end_is_unknown(tmp_path: Path) -> None:
    write_log(
        tmp_path,
        [line("start", 10, None), line("sample", 11, "a"), line("start", 20, None)],
    )
    first, second = split_runs(read(tmp_path).records)
    now = boot_hash("a")
    assert run_end(first, second, now=30, boot=now) == "unknown"
    assert run_end(second, None, now=30, boot=now) == "unknown"


def test_lost_records_are_told_and_are_no_damage(tmp_path: Path) -> None:
    write_log(tmp_path, [line("dropped", 1, count=7)])
    log = read(tmp_path)
    assert log.unreadable_lines == 0
    [event] = run_events(split_runs(log.records)[0], "clean")
    assert (event.code, event.title, event.tone) == (
        "recorder.dropped",
        "Some records were lost",
        "info",
    )


def guarded(state: Path, *lines: str) -> flightlog.LogRead:
    write_log(state, list(lines), "guard-log.jsonl")
    return read_log(state / "telemetry", guard=state, private=NOBODY)


def test_guard_entries_join_the_run_of_their_time(tmp_path: Path) -> None:
    write_log(
        tmp_path / "telemetry",
        [line("start", 10), line("stop", 20), line("start", 30), line("sample", 40)],
    )
    write_log(tmp_path, [guard_line("level", 12, level="critical")], "guard-log.jsonl.1")
    tree = {"name": "vitest", "kind": "node", "processes": 3, "memory_bytes": 9, "pid": 7}
    log = guarded(
        tmp_path,
        guard_line("start", 13),
        guard_line("decision", 5, event="pause"),
        guard_line("decision", 25, event="stop"),
        guard_line("sample", 35, total_bytes=1, trees=[tree]),
        guard_line("decision", 90, event="restore", ok=True),
        guard_line("relief", 91),
        guard_line("decision", 92, event="explode"),
        guard_line("unheard", 93),
    )
    assert log.unreadable_lines == 2
    first, second = split_runs(log.records)
    assert codes(run_events(first, "clean")) == ["run.started", "level.critical", "run.stopped"]
    assert [r.at for r in second.records] == [30, 35, 40, 90]
    [moment] = second.programs
    assert moment.programs == (Program("vitest", "node", 3, 9),)
    assert [sample.at for sample in second.samples] == [40]


def test_the_guard_log_alone_makes_runs(tmp_path: Path) -> None:
    log = guarded(
        tmp_path,
        guard_line("start", 10),
        guard_line("sample", 11, total_bytes=100, level="warning", compressor_percent=96),
        guard_line("stop", 12),
        guard_line("decision", 13, event="pause"),
        guard_line("start", 20),
        guard_line("sample", 21, level="unknown"),
    )
    first, second = split_runs(log.records)
    assert [r.at for r in first.records] == [10, 11, 12]
    assert compressor_percent(first.samples[0]) == 96
    assert first.worst == "warning"
    assert second.worst is None
    assert run_end(second, None, now=22, boot=boot_hash("a")) == "unknown"
    assert log.missing


def test_latest_takes_trees_of_the_guard_unless_the_host_has_fresher(tmp_path: Path) -> None:
    def tree(name: str) -> dict[str, Any]:
        return {"name": name, "kind": "other", "processes": 1, "memory_bytes": 1}

    def names() -> list[str]:
        _, programs = latest(
            tmp_path / "telemetry", boot_hash("old-boot"), guard=tmp_path, private=NOBODY
        )
        assert programs is not None
        return [program.name for program in programs.programs]

    write_log(tmp_path, [guard_line("sample", 5, trees=[tree("old")])], "guard-log.jsonl.1")
    write_log(tmp_path, [guard_line("sample", 6)], "guard-log.jsonl")
    assert names() == ["old"]
    host = line("programs", 8, processes=[{"name": "host", "count": 1, "rss_bytes": 1}])
    write_log(tmp_path / "telemetry", [host])
    assert names() == ["host"]
    write_log(tmp_path, [guard_line("sample", 9, trees=[tree("new")])], "guard-log.jsonl")
    assert names() == ["new"]


@pytest.mark.parametrize(
    ("event", "given", "shown"),
    [
        ("deprioritise", None, "lower priority"),
        ("pause", None, "paused"),
        ("stop", None, "stopped"),
        ("resume", None, "resumed"),
        ("restore", None, "restored"),
        ("eviction", None, "evicted"),
        ("throttled", None, "slowed"),
        ("ticket_refused", None, "refused"),
        ("ticket_granted", None, "admitted"),
        ("guard.refuse", "refuse", "refused"),
        ("pause", "throttle", "slowed"),
        ("pause", "something else", "something else"),
        ("level.critical", None, None),
        ("lease.acquire", None, None),
    ],
)
def test_the_decision_says_what_was_done(event: str, given: str | None, shown: str | None) -> None:
    record = Decision(1, "a", "darwin", event, decision=given)
    [found] = run_events(Run(1, (record,)), "clean")
    assert found.decision == shown
