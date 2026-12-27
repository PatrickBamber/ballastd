"""What the crash log writes is what the flight recorder reads."""

from __future__ import annotations

from pathlib import Path

from ballastd.advancedsettings import AdvancedSettings
from ballastd.flightlog import (
    Decision,
    boot_hash,
    latest,
    read_log,
    run_end,
    run_events,
    split_runs,
)
from ballastd.orchestrator.host_guard import HostVerdict, Signal
from ballastd.probes.protocol import HostPressure, ProgramUsage
from ballastd.telemetry import (
    Record,
    TelemetryLog,
    decision_record,
    programs_record,
    sample_record,
    start_record,
    stop_record,
)

GIB = 2**30
NOW = 1_800_000_000.0
NOBODY: frozenset[str] = frozenset()
PRESSURE = HostPressure(
    level="critical",
    available_percent=7,
    mem_total=16 * GIB,
    mem_available=GIB,
    compressor_bytes=5 * GIB,
    segments_used=90_000,
    segments_limit=100_000,
    swap_used=3 * GIB,
    swap_total=4 * GIB,
    swapfiles=4,
    vm_free=20 * GIB,
    vm_total=200 * GIB,
)
SIGNALS = (
    Signal("segments", "Compressor", "percent", "refusing", 90.0, 80.0),
    Signal("swapouts", "Swap writes", "bytes_per_s", "ok", 1000.0, 5000.0),
)


def write(directory: Path, boot: str, at: float, *records: Record) -> None:
    times = iter([at + second for second in range(len(records) + 1)])
    log = TelemetryLog(directory, AdvancedSettings(), clock=lambda: next(times), boot_id=boot)
    for record in records:
        log.note(record)
    log.flush()
    assert log.problem is None


def story() -> tuple[Record, ...]:
    return (
        start_record("0.7.0"),
        sample_record(HostVerdict(True, SIGNALS, PRESSURE), [("unified", 2 * GIB, GIB)]),
        programs_record([ProgramUsage(name="llama-server", processes=2, rss_bytes=6 * GIB)], 5),
        decision_record("guard.refuse", {"signals": "segments", "bytes": GIB}),
    )


def test_the_recorder_reads_what_the_crash_log_wrote(tmp_path: Path) -> None:
    directory = tmp_path / "telemetry"
    write(directory, "old", NOW, *story())
    write(directory, "new", NOW + 60, *story(), stop_record())
    log = read_log(directory, private=NOBODY)
    assert (log.unreadable_lines, log.missing, log.failed) == (0, False, False)

    crashed, clean = split_runs(log.records)
    assert run_end(crashed, clean, now=NOW + 90, boot=boot_hash("new")) == "computer"
    assert run_end(clean, None, now=NOW + 90, boot=boot_hash("new")) == "clean"

    [sample] = crashed.samples
    assert (sample.pressure, sample.refusing, sample.signals_refusing) == (
        "critical",
        True,
        ("compressor segments",),
    )
    assert (sample.mem_total_bytes, sample.mem_available_bytes) == (16 * GIB, GIB)
    assert (sample.compressor_bytes, sample.swapfiles) == (5 * GIB, 4)
    assert (sample.compressor_segments_used, sample.compressor_segments_limit) == (90_000, 100_000)
    assert (sample.swap_used_bytes, sample.swap_total_bytes) == (3 * GIB, 4 * GIB)
    assert sample.swapout_bytes_per_s == 1000
    assert (sample.disk_free_bytes, sample.disk_total_bytes) == (20 * GIB, 200 * GIB)

    [programs] = crashed.programs
    [program] = programs.programs
    assert (program.name, program.processes, program.rss_bytes) == ("llama-server", 2, 6 * GIB)

    [decision] = [each for each in crashed.records if isinstance(each, Decision)]
    assert decision.event == "guard.refuse"
    assert "compressor segments" in decision.reasons
    assert [event.code for event in run_events(crashed, "computer")] == [
        "run.started",
        "pressure.critical",
        "compressor.high",
        "guard.refuse",
        "run.ended",
    ]

    newest = latest(directory, boot_hash("new"), private=NOBODY)
    assert newest == (clean.samples[0], clean.programs[0])


def test_a_recorder_that_was_switched_off_is_no_crash(tmp_path: Path) -> None:
    directory = tmp_path / "telemetry"
    log = TelemetryLog(directory, AdvancedSettings(), clock=lambda: NOW, boot_id="old")
    for record in story():
        log.note(record)
    log.flush()
    log.configure(AdvancedSettings(telemetry_log=False))
    log.note(stop_record())
    log.close()
    write(directory, "new", NOW + 3 * 86_400, *story())

    quiet, now = split_runs(read_log(directory, private=NOBODY).records)
    assert run_end(quiet, now, now=NOW, boot=boot_hash("new")) == "unknown"
    assert "recorder.off" in [event.code for event in run_events(quiet, "unknown")]


def test_a_recorder_that_was_switched_on_again_tells_the_end(tmp_path: Path) -> None:
    directory = tmp_path / "telemetry"
    log = TelemetryLog(directory, AdvancedSettings(), clock=lambda: NOW, boot_id="old")
    log.note(start_record("0.7.0"))
    log.configure(AdvancedSettings(telemetry_log=False))
    log.flush()
    log.configure(AdvancedSettings())
    for record in story()[1:]:
        log.note(record)
    log.flush()
    write(directory, "new", NOW + 60, *story())

    crashed, now = split_runs(read_log(directory, private=NOBODY).records)
    assert run_end(crashed, now, now=NOW + 60, boot=boot_hash("new")) == "computer"
