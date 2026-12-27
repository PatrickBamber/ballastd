"""The crash log: rotation, failures, and that nothing private reaches the disk."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ballastd import hostos, telemetry
from ballastd.advancedsettings import AdvancedSettings
from ballastd.audit import audit, listen
from ballastd.orchestrator.host_guard import HostVerdict, Signal
from ballastd.probes.programs import REDACTED
from ballastd.probes.protocol import HostPressure, ProgramUsage
from ballastd.telemetry import (
    Record,
    TelemetryLog,
    decision_record,
    programs_record,
    read_records,
    sample_record,
    start_record,
    stop_record,
)

CLEANED = "cleaned"
SECRETS = (
    "cli-someone",
    "my private label",
    "tok_" + "a1B2c3D4" * 4,
    "192.0.2.17",
    "/srv/models/private.gguf",
    "/usr/bin/python3 serve.py --api-key=hunter2hunter2hunter2",
)


@pytest.fixture(autouse=True)
def cleaner(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def safe_name(text: str) -> str:
        seen.append(text)
        return CLEANED

    monkeypatch.setattr(telemetry, "safe_name", safe_name)
    return seen


def limits(**changes: Any) -> AdvancedSettings:
    return AdvancedSettings().model_copy(update=changes)


def marked(number: int) -> Record:
    return decision_record("lease.renew", {"bytes": number})


def numbers(directory: Path) -> list[int]:
    entries: list[dict[str, Any]] = read_records(directory)
    return [e["bytes"] for e in entries if e["kind"] == "decision"]


def problem(log: TelemetryLog) -> str | None:
    return log.problem


def files(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


def everything(directory: Path) -> bytes:
    return b"".join(p.read_bytes() for p in directory.iterdir())


@pytest.fixture
def place(tmp_path: Path) -> Path:
    return tmp_path / "telemetry"


def test_note_does_no_io_and_flush_writes_in_order(place: Path) -> None:
    log = TelemetryLog(place, AdvancedSettings(), clock=lambda: 0.0)
    log.note(marked(1))
    log.note(stop_record())
    assert not place.exists()
    log.flush()
    first = read_records(place)[0]
    assert first.pop("platform") in {"macos", "linux", "windows"}
    assert first == {
        "v": 1,
        "kind": "decision",
        "at": "1970-01-01T00:00:00.000Z",
        "boot": None,
        "event": "lease.renew",
        "bytes": 1,
    }
    assert [e["kind"] for e in read_records(place)] == ["decision", "stop"]
    assert log.problem is None
    if os.name == "posix":
        assert stat.S_IMODE(place.stat().st_mode) == 0o700
        assert stat.S_IMODE((place / "host.jsonl").stat().st_mode) == 0o600


@pytest.mark.parametrize("one_batch", [True, False])
def test_rotation_keeps_the_size_and_the_total_number(place: Path, one_batch: bool) -> None:
    log = TelemetryLog(place, limits(telemetry_file_bytes=300, telemetry_files=3))
    for number in range(40):
        log.note(marked(number))
        if not one_batch:
            log.flush()
    log.flush()
    assert files(place) == {"host.jsonl", "host.1.jsonl", "host.2.jsonl"}
    assert all(p.stat().st_size <= 300 for p in place.iterdir())
    kept = numbers(place)
    assert kept == list(range(40 - len(kept), 40))
    assert read_records(place, 2) == read_records(place)[-2:]
    assert read_records(place, 0) == []


def test_one_file_is_started_anew(place: Path) -> None:
    log = TelemetryLog(place, limits(telemetry_file_bytes=300, telemetry_files=1))
    for number in range(10):
        log.note(marked(number))
        log.flush()
    assert files(place) == {"host.jsonl"}
    assert numbers(place)[-1] == 9


def test_a_line_longer_than_a_file_is_written_alone(place: Path) -> None:
    log = TelemetryLog(place, limits(telemetry_file_bytes=10, telemetry_files=2))
    log.note(marked(1))
    log.note(marked(2))
    log.flush()
    assert numbers(place) == [1, 2]


def test_fewer_files_delete_only_the_extra_ones(place: Path) -> None:
    log = TelemetryLog(place, limits(telemetry_file_bytes=100, telemetry_files=5))
    for number in range(12):
        log.note(marked(number))
    log.flush()
    others = ("host.01.jsonl", "host.4.jsonl.bak", "other.7.jsonl")
    for name in others:
        (place / name).write_bytes(b"x\n")
    log.configure(limits(telemetry_file_bytes=100, telemetry_files=2))
    assert files(place) == {"host.jsonl", "host.1.jsonl", *others}


def test_switched_off_writes_only_that_and_keeps_the_files(place: Path) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    log.note(marked(2))
    log.configure(limits(telemetry_log=False, telemetry_files=1))
    log.note(marked(3))
    log.flush()
    log.configure(limits(telemetry_log=False, telemetry_files=2))
    log.flush()
    assert [entry["kind"] for entry in read_records(place)] == ["decision", "off"]
    log.configure(AdvancedSettings())
    log.note(marked(4))
    log.close()
    log.note(marked(5))
    log.flush()
    kinds = ["decision", "off", "decision"]
    assert [entry["kind"] for entry in read_records(place)] == kinds


def test_switched_off_from_the_start_makes_no_directory(place: Path) -> None:
    log = TelemetryLog(place, limits(telemetry_log=False))
    log.note(marked(1))
    log.close()
    assert not place.exists()
    assert read_records(place) == []


def test_a_full_queue_drops_the_oldest_and_says_how_many(
    place: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "_QUEUE", 3)
    log = TelemetryLog(place, AdvancedSettings())
    for number in range(8):
        log.note(marked(number))
    log.flush()
    first = read_records(place)[0]
    assert (first["kind"], first["count"]) == ("dropped", 5)
    assert numbers(place) == [5, 6, 7]
    log.note(marked(8))
    log.flush()
    assert [e["kind"] for e in read_records(place)].count("dropped") == 1


def test_every_flush_is_synced(place: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[int] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        synced.append(os.fstat(fd).st_size)
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    assert (place / "host.jsonl").stat().st_size in synced


@pytest.mark.parametrize("number", [None, errno.ENOTSUP, errno.EIO])
def test_macos_also_flushes_the_cache_of_the_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int | None
) -> None:
    asked: list[int] = []

    def control(fd: int, command: int) -> None:
        asked.append(command)
        if number is not None:
            raise OSError(number, "no")

    fcntl = SimpleNamespace(fcntl=control, F_FULLFSYNC=51)
    monkeypatch.setattr(hostos, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(hostos, "importlib", SimpleNamespace(import_module=lambda _: fcntl))
    with (
        (tmp_path / "file").open("wb") as file,
        pytest.raises(OSError, match="no") if number == errno.EIO else nullcontext(),
    ):
        hostos.sync_to_disk(file.fileno())
    assert asked == [51]


def test_the_log_is_synced_past_the_cache_of_the_drive(
    place: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[int] = []
    monkeypatch.setattr(hostos, "sync_to_disk", synced.append)
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    assert len(synced) == 1


def test_note_does_not_wait_for_a_flush(place: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inside, go = threading.Event(), threading.Event()
    real = os.fsync

    def fsync(fd: int) -> None:
        inside.set()
        assert go.wait(10)
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    worker = threading.Thread(target=log.flush)
    worker.start()
    try:
        assert inside.wait(10)
        noted = threading.Thread(target=log.note, args=(marked(2),))
        noted.start()
        noted.join(10)
        assert not noted.is_alive()
    finally:
        go.set()
        worker.join(10)
    log.flush()
    assert numbers(place) == [1, 2]


@pytest.mark.parametrize("broken", ["fsync", "half a write"])
def test_a_failure_is_kept_and_the_next_flush_repeats_without_duplicates(
    place: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    real = os.write
    with monkeypatch.context() as patch:
        if broken == "fsync":

            def fsync(fd: int) -> None:
                raise OSError(errno.EIO, f"{place} broke")

            patch.setattr(os, "fsync", fsync)
        else:
            calls: list[int] = []

            def write(fd: int, data: Any) -> int:
                if calls:
                    raise OSError(errno.ENOSPC, f"{place} is full")
                calls.append(fd)
                return real(fd, bytes(data[:10]))

            patch.setattr(os, "write", write)
        log.note(marked(2))
        log.flush()
    name = "EIO" if broken == "fsync" else "ENOSPC"
    assert problem(log) == f"OSError {name}"
    log.note(marked(3))
    log.flush()
    assert log.problem is None
    assert numbers(place) == [1, 2, 3]


def test_a_failed_directory_sync_does_not_write_twice(
    place: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    with monkeypatch.context() as patch:

        def fail(_: Path) -> None:
            raise OSError(errno.EIO, "no")

        patch.setattr(hostos, "sync_directory", fail)
        log.note(marked(1))
        log.flush()
    assert problem(log) == "OSError EIO"
    log.note(marked(2))
    log.flush()
    assert numbers(place) == [1, 2]


def test_switching_off_during_a_flush_leaves_no_negative_count(
    place: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "_QUEUE", 1)
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.note(marked(2))
    real = os.fsync

    def fsync(fd: int) -> None:
        log.configure(limits(telemetry_log=False))
        real(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fsync)
        log.flush()
    log.configure(AdvancedSettings())
    log.flush()
    assert [e["kind"] for e in read_records(place)] == ["dropped", "decision", "off"]


def test_a_directory_that_is_not_private_is_not_pruned(
    place: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.mkdir(mode=0o700)
    (place / "host.3.jsonl").write_bytes(b"keep")
    monkeypatch.setattr(hostos, "owned_by_user", lambda *_, **__: False)
    log = TelemetryLog(place, AdvancedSettings())
    log.configure(limits(telemetry_files=1))
    assert problem(log) == "PermissionError EPERM"
    assert files(place) == {"host.3.jsonl"}


def test_a_directory_that_cannot_be_made_is_a_problem_and_memory_stays_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "_QUEUE", 2)
    (tmp_path / "file").write_bytes(b"")
    log = TelemetryLog(tmp_path / "file" / "telemetry", AdvancedSettings())
    for number in range(5):
        log.note(marked(number))
        log.flush()
    assert log.problem is not None
    assert str(tmp_path) not in log.problem
    assert len(log._queue) == 2
    assert log._dropped == 3


def test_a_file_that_was_deleted_or_cut_from_outside(place: Path) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    (place / "host.jsonl").unlink()
    log.note(marked(2))
    log.flush()
    assert numbers(place) == [2]
    (place / "host.jsonl").write_bytes(b"")
    log.note(marked(3))
    log.flush()
    assert numbers(place) == [3]


@pytest.mark.parametrize("tail", [b'{"kind":"deci', b"\x00" * 40, b"\xff\xfe"])
def test_a_torn_last_line_is_left_behind(place: Path, tail: bytes) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    with (place / "host.jsonl").open("ab") as file:
        file.write(tail)
    log.note(marked(2))
    log.flush()
    assert numbers(place) == [1, 2]


def test_the_reader_skips_broken_and_huge_lines(place: Path) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    with (place / "host.jsonl").open("ab") as file:
        file.write(b"[1]\nnot json\n" + b"[" * 50_000 + b"\n")
        file.write(b"x" * 200_000 + b'{"kind":"inside a huge line"}\n')
    log.note(marked(2))
    log.flush()
    assert [e["kind"] for e in read_records(place)] == ["decision", "decision"]


def test_a_hard_link_is_neither_written_nor_read(place: Path, tmp_path: Path) -> None:
    place.mkdir(mode=0o700)
    other = tmp_path / "other"
    other.write_bytes(b'{"kind":"not ours"}\n')
    other.chmod(0o600)
    os.link(other, place / "host.jsonl")
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    assert log.problem == "PermissionError EPERM"
    assert other.read_bytes() == b'{"kind":"not ours"}\n'
    assert read_records(place) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlinks and modes")
@pytest.mark.parametrize("what", ["file", "directory", "open file", "open directory", "fifo"])
def test_what_is_not_private_is_not_written(place: Path, tmp_path: Path, what: str) -> None:
    other = tmp_path / "other"
    if what == "directory":
        other.mkdir(mode=0o700)
        place.symlink_to(other)
    else:
        place.mkdir(mode=0o700)
        if what == "file":
            other.write_bytes(b"keep")
            (place / "host.jsonl").symlink_to(other)
        elif what == "open file":
            (place / "host.jsonl").write_bytes(b"")
            (place / "host.jsonl").chmod(0o644)
        elif what == "open directory":
            place.chmod(0o755)
        else:
            os.mkfifo(place / "host.jsonl")
    log = TelemetryLog(place, AdvancedSettings())
    log.note(marked(1))
    log.flush()
    assert log.problem is not None
    if what == "file":
        assert other.read_bytes() == b"keep"
    if what == "directory":
        assert not list(other.iterdir())


def verdict(text: str = "x") -> HostVerdict:
    pressure = HostPressure(
        level="warning",
        available_percent=12,
        mem_total=64 * 2**30,
        mem_available=8 * 2**30,
        compressor_bytes=2**30,
        segments_used=10,
        segments_limit=100,
        swap_total=2**31,
        swap_used=2**30,
        swapfiles=3,
        vm_free=2**34,
        vm_total=2**39,
        errors={"swap": text},
        unsupported=("segments",),
    )
    signals = (
        Signal("level", text, "level", "refusing", detail=text),
        Signal("swapouts", text, "bytes_per_s", "ok", 5.0, 10.0, text),
        Signal("disk", text, "bytes", "error", detail=text),
        Signal("processes", text, "percent", "refusing", detail=text),
        Signal("processes", text, "count", "refusing", detail=text),
    )
    programs = (ProgramUsage(name=text, rss_bytes=1, processes=1),)
    return HostVerdict(True, signals, pressure, programs)


def test_a_sample_holds_the_figures() -> None:
    fields = sample_record(verdict(), [("unified", 5, -3), ("my profile", 1, 1)]).fields
    assert fields == {
        "pressure": "warning",
        "available_percent": 12,
        "mem_total_bytes": 64 * 2**30,
        "mem_available_bytes": 8 * 2**30,
        "compressor_bytes": 2**30,
        "compressor_segments_used": 10,
        "compressor_segments_limit": 100,
        "swap_used_bytes": 2**30,
        "swap_total_bytes": 2**31,
        "swapfiles": 3,
        "disk_free_bytes": 2**34,
        "disk_total_bytes": 2**39,
        "swapout_bytes_per_s": 5.0,
        "refusing": True,
        "signals_refusing": ["disk", "level", "processes"],
        "signals_error": ["disk", "swap"],
        "signals_unsupported": ["segments"],
        "pools": [{"kind": "unified", "available_bytes": 5, "headroom_bytes": -3}],
    }
    unread = sample_record(HostVerdict(True, (), None), [])
    assert unread.kind == "sample"
    assert set(unread.fields) == {
        "refusing",
        "signals_refusing",
        "signals_error",
        "signals_unsupported",
        "pools",
    }


def test_programs_record_takes_the_largest_and_cleans_the_names(cleaner: list[str]) -> None:
    programs = [ProgramUsage(name=f"p{n}", rss_bytes=n, processes=1) for n in (1, 3, 2)]
    assert programs_record(programs, 2).fields["processes"] == [
        {"name": CLEANED, "count": 1, "rss_bytes": 3},
        {"name": CLEANED, "count": 1, "rss_bytes": 2},
    ]
    assert cleaner == ["p3", "p2"]
    assert programs_record(programs, 0).fields["processes"] == []


@pytest.mark.parametrize("secret", [*SECRETS[2:4], SECRETS[5]])
def test_the_real_cleaner_is_applied_to_names(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.undo()
    record = programs_record([ProgramUsage(name=secret, rss_bytes=1, processes=1)], 1)
    assert record.fields["processes"] == [{"name": REDACTED, "count": 1, "rss_bytes": 1}]


def test_every_pool_is_kept_even_of_the_same_kind() -> None:
    record = sample_record(verdict(), [("vram", 1, 2), ("vram", 3, None), ("gpu name", 5, 6)])
    assert record.fields["pools"] == [
        {"kind": "vram", "available_bytes": 1, "headroom_bytes": 2},
        {"kind": "vram", "available_bytes": 3, "headroom_bytes": None},
    ]


def test_a_refusal_keeps_the_names_of_its_signals() -> None:
    record = decision_record("guard.refuse", {"signals": "swap,level,my profile"})
    assert record.fields == {"event": "guard.refuse", "signals": ["level", "swap"]}


def test_every_line_has_a_digest_of_the_boot_and_never_the_boot_id(place: Path) -> None:
    log = TelemetryLog(place, AdvancedSettings(), boot_id=SECRETS[0])
    log.note(start_record("0.4.0"))
    log.note(stop_record())
    log.close()
    start, stop = read_records(place)
    assert start["boot"] == hashlib.sha256(SECRETS[0].encode()).hexdigest()[:16]
    assert stop["boot"] == start["boot"]
    assert SECRETS[0].encode() not in everything(place)


def test_decision_record_keeps_only_listed_figures_and_states() -> None:
    record = decision_record(
        "workload.stopped",
        {
            "bytes": 5,
            "elapsed_s": float("nan"),
            "launched": True,
            "previous": "running",
            "state": "secret",
            "release": "verified",
            "reason": "evicted",
            "pid": 4242,
            "workload_id": "w-1",
            "charge": "unified:1",
            "macos_swapfiles": 4,
        },
    )
    assert record.fields == {
        "event": "workload.stopped",
        "bytes": 5,
        "launched": True,
        "previous": "running",
        "release": "verified",
        "macos_swapfiles": 4,
    }
    with pytest.raises(ValueError, match="not an audit event"):
        decision_record(SECRETS[0], {})


def test_a_start_takes_only_a_version() -> None:
    assert start_record("0.4.0.dev3").fields == {"version": "0.4.0.dev3"}
    assert start_record("192.0.2.17").fields == {"version": None}


def test_nothing_private_reaches_the_disk(place: Path) -> None:
    log = TelemetryLog(place, AdvancedSettings())
    stop_listening = listen(lambda event, fields: log.note(decision_record(event, fields)))
    keys = [
        *("owner", "label", "reason", "path", "workload_id", "lease_id", "reservation_id"),
        *("spec", "pool", "identity", "thread_id", "victim", "requester", "signals"),
        *("bytes", "ttl_s", "state", "previous", "mode", "release", "attribution", "ok"),
    ]
    try:
        for secret in SECRETS:
            audit("guard.refuse", **dict.fromkeys(keys, secret))
            audit("reservation.create", **{secret: secret}, bytes=1)
            log.note(sample_record(verdict(secret), [(secret, 1, 1), ("ram", 1, 1)]))
            log.note(programs_record(verdict(secret).programs, 8))
            log.note(start_record(secret))
        log.note(stop_record())
    finally:
        stop_listening()
    log.close()
    assert log.problem is None
    written = everything(place)
    assert len(read_records(place)) == 5 * len(SECRETS) + 1
    for secret in SECRETS:
        assert secret.encode() not in written
        assert json.dumps(secret)[1:-1].encode() not in written


_printable = st.characters(exclude_categories=("Cc", "Cs"))
_texts = st.text(_printable, min_size=1, max_size=40).map(lambda s: f"Z9{s}Z9")
_values = st.one_of(_texts, st.integers(), st.floats(), st.booleans(), st.none())


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


_ALLOWED = frozenset(
    {
        *telemetry._NUMBERS,
        *telemetry._WORDS,
        *telemetry._SIGNALS,
        *telemetry._LEVELS,
        *telemetry._POOL_KINDS,
        *telemetry._EVENTS,
        *(word for words in telemetry._WORDS.values() for word in words),
        *sample_record(verdict(), []).fields,
        *("processes", "name", "count", "rss_bytes", "event", "signals", "version"),
        *("kind", "available_bytes", "headroom_bytes"),
        CLEANED,
    }
)


@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    text=_texts,
    event=st.sampled_from(sorted(telemetry._EVENTS)),
    fields=st.dictionaries(st.one_of(_texts, st.sampled_from(sorted(_ALLOWED))), _values),
)
def test_a_record_never_holds_text_outside_the_allowlist(
    text: str, event: str, fields: dict[str, object]
) -> None:
    records = (
        decision_record(event, fields),
        sample_record(verdict(text), [(text, 1, 1), ("vram", 2, 2)]),
        programs_record(verdict(text).programs, 3),
        start_record(text),
        stop_record(),
    )
    for record in records:
        assert set(_strings(dict(record.fields))) <= _ALLOWED


def test_switched_off_there_is_no_problem_any_more(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"")
    log = TelemetryLog(tmp_path / "file" / "telemetry", AdvancedSettings())
    log.note(marked(1))
    log.flush()
    assert problem(log) is not None
    log.configure(limits(telemetry_log=False))
    log.flush()
    assert problem(log) is None
