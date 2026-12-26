"""Takes the figures. It reads the host as a sweep does, and measures a private daemon.

It allocates nothing, sends nothing to the daemon in use, and starts no program but that private
daemon. Every value goes to ``raw.jsonl`` as soon as it is known, so an interrupted run keeps what
it had.
"""

from __future__ import annotations

import json
import random
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Final, get_args

from ballastd import __version__, hostos
from ballastd.advancedsettings import AdvancedSettings
from ballastd.bench.private import CHARGE_BYTES, WORKLOAD, private_daemon
from ballastd.bench.result import (
    RAW_NAME,
    RESULT_NAME,
    BenchResult,
    FigureName,
    PoolSpan,
    Span,
    digest,
    figure,
    machine_class,
    new_run_folder,
    output_folder,
)
from ballastd.bench.timing import Call, milliseconds, timed_requests
from ballastd.client import ApiError, BallastClient, DaemonUnreachable, quote_segment
from ballastd.config import DaemonConfig
from ballastd.errors import BallastError, BenchFailed, BenchOutputRefused
from ballastd.masking import homeless
from ballastd.probes import AllGpus, WindowsGpuProbe
from ballastd.probes.host_memory import native_memory_probe
from ballastd.strict import StrictModel
from ballastd.topology import PoolKind, Topology

__all__ = ["BenchJob", "Say", "run_bench"]

Say = Callable[[str], None]

_OWNER = "ballast-bench"
_LATE = "cut short by bench_time_limit_s"
_CALLS: Final[dict[tuple[str, str], FigureName]] = {
    ("GET", "/health"): "get_health",
    ("GET", "/ready"): "get_ready",
    ("GET", "/status"): "get_status",
    ("GET", "/profiles"): "get_profiles",
    ("POST", "/plan"): "post_plan",
}


class BenchJob(StrictModel):
    """What to measure, and how. ``topology``: the pools as configured, or as detected."""

    settings: AdvancedSettings
    topology: Topology


class _OutOfTime(Exception):
    pass


class _NotWritten(Exception):
    """The raw data cannot be kept, so there is no point in going on."""


@dataclass
class _Run:
    raw: IO[str]
    until: float
    say: Say
    values: dict[FigureName, list[float]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def over(self) -> bool:
        return time.perf_counter() >= self.until

    def left(self) -> float:
        if self.over():
            raise _OutOfTime
        return max(0.0, self.until - time.perf_counter())

    def pause(self, seconds: float) -> None:
        time.sleep(min(seconds, self.left()))

    def write(self, row: dict[str, object]) -> None:
        try:
            self.raw.write(json.dumps(row, sort_keys=True) + "\n")
            self.raw.flush()
        except OSError as exc:
            raise _NotWritten(type(exc).__name__) from exc

    def add(self, name: FigureName, ms: float, *, warmup: bool = False, **more: object) -> None:
        self.write({"figure": name, "ms": ms, "warmup": warmup, **more})
        if not warmup:
            self.values.setdefault(name, []).append(ms)


@dataclass
class _Availability:
    pools: dict[str, list[int]] = field(default_factory=dict)
    commit: list[tuple[int, int]] = field(default_factory=list)

    def spans(self, topology: Topology) -> tuple[PoolSpan, ...]:
        return tuple(
            PoolSpan(
                pool=pool.id,
                kind=pool.kind,
                capacity_bytes=pool.capacity_bytes,
                samples=len(seen),
                lowest_bytes=min(seen),
                highest_bytes=max(seen),
            )
            for pool in topology.pools
            if (seen := self.pools.get(pool.id))
        )

    def commit_span(self) -> Span | None:
        if not self.commit:
            return None
        free = [available for available, _ in self.commit]
        return Span(
            capacity_bytes=max(limit for _, limit in self.commit),
            samples=len(free),
            lowest_bytes=min(free),
            highest_bytes=max(free),
        )


def _probes(run: _Run, job: BenchJob, found: _Availability) -> None:
    """The sweep of a daemon with these pools and no workloads, and its two main parts."""
    from ballastd.api.runtime import build_components  # noqa: PLC0415

    settings = job.settings
    run.say("reading this machine's memory")
    memory = native_memory_probe()
    vram = any(pool.kind is PoolKind.VRAM for pool in job.topology.pools)
    with tempfile.TemporaryDirectory(prefix="ballast-bench-", ignore_cleanup_errors=True) as home:
        config = DaemonConfig(state_dir=home, topology=job.topology)
        sweeper = build_components(config, "process").sweeper
        gpus = (WindowsGpuProbe() if hostos.is_windows() else AllGpus()) if vram else None
        for number in range(settings.bench_samples + 1):
            warmup = number == 0
            run.left()
            begun = time.perf_counter()
            memory.read_meminfo()
            run.add("memory_read", milliseconds(begun), warmup=warmup)
            if gpus is not None:
                begun = time.perf_counter()
                gpus.read_gpu_memory()
                run.add("gpu_read", milliseconds(begun), warmup=warmup)
            begun = time.perf_counter()
            reading = sweeper.read({})
            ms = milliseconds(begun)
            commit = reading.commit
            run.add(
                "sweep",
                ms,
                warmup=warmup,
                available_bytes=dict(reading.available),
                commit_available_bytes=None if commit is None else commit.available,
                commit_limit_bytes=None if commit is None else commit.limit,
            )
            if not warmup:
                for pool, free in reading.available.items():
                    found.pools.setdefault(pool, []).append(free)
                if commit is not None:
                    found.commit.append((commit.available, commit.limit))
            if number < settings.bench_samples:
                run.pause(settings.bench_sample_pause_s)


def _requests(run: _Run, client: BallastClient, settings: AdvancedSettings) -> None:
    run.say("timing requests to a private daemon")
    calls: list[Call] = [
        (method, path, {"workload": WORKLOAD} if path == "/plan" else None)
        for method, path in _CALLS
    ]
    order = random.Random(20261226)  # noqa: S311
    for warmup, times in ((True, 1), (False, settings.bench_requests)):
        for answer in timed_requests(client, calls, times, order):
            run.add(_CALLS[answer.method, answer.path], answer.ms, warmup=warmup)
            run.left()


def _cycles(run: _Run, client: BallastClient, settings: AdvancedSettings, pool: str) -> None:
    run.say("timing admissions and reservations of a private daemon")

    def timed(name: FigureName, warmup: bool, method: str, path: str, body: object) -> object:
        run.left()
        begun = time.perf_counter()
        answer = client.call(method, path, body)
        run.add(name, milliseconds(begun), warmup=warmup)
        return answer

    owner = {"owner": _OWNER}
    hold = {**owner, "bytes": CHARGE_BYTES, "pool": pool, "evict": False}
    for number in range(settings.bench_cycles + 1):
        warmup = number == 0
        lease = _member(
            timed("admit", warmup, "POST", "/leases", {**owner, "workload": WORKLOAD}),
            "lease",
            "lease_id",
        )
        timed("release", warmup, "DELETE", f"/leases/{quote_segment(lease)}", owner)
        held = _member(
            timed("reserve", warmup, "POST", "/reservations", hold),
            "reservation",
            "reservation_id",
        )
        timed(
            "release_reservation", warmup, "DELETE", f"/reservations/{quote_segment(held)}", owner
        )


def _member(answer: object, inside: str, name: str) -> str:
    if isinstance(answer, dict):
        found = answer.get(inside, answer)
        if isinstance(found, dict) and isinstance(found.get(name), str):
            return str(found[name])
    raise BenchFailed(f"the private daemon's answer has no {name}")


def _daemon(run: _Run, job: BenchJob, folder: Path) -> None:
    settings = job.settings
    free = native_memory_probe().read_meminfo().mem_available
    if free < settings.bench_min_free_bytes:
        raise BenchFailed("less memory is free than bench_min_free_bytes asks for")
    run.say("starting a private daemon")
    config = DaemonConfig(state_dir=".", topology=job.topology)
    for number in range(settings.bench_starts):
        with private_daemon(config, folder / "daemon.log", timeout_s=run.left()) as started:
            client, seconds = started
            run.add("daemon_start", round(seconds * 1000, 3))
            if number == 0:
                _requests(run, client, settings)
                _cycles(run, client, settings, job.topology.domains[0].pool)


def _summary(
    run: _Run, found: _Availability, topology: Topology, *, run_id: str, begun: datetime, raw: Path
) -> BenchResult:
    return BenchResult(
        run_id=run_id,
        started_at=begun,
        duration_s=round((datetime.now(UTC) - begun).total_seconds(), 3),
        complete=not run.problems,
        problems=tuple(run.problems),
        version=__version__,
        machine=machine_class(),
        figures=tuple(
            figure(name, run.values[name]) for name in get_args(FigureName) if name in run.values
        ),
        pools=found.spans(topology),
        commit=found.commit_span(),
        raw_sha256=digest(raw),
    )


def _nothing(_: str) -> None:
    pass


def run_bench(job: BenchJob, say: Say = _nothing) -> tuple[BenchResult, Path]:
    """Measure, and keep the result in a new folder, which is returned too.

    A part that fails is named in ``problems`` and does not stop the other one.
    """
    settings = job.settings
    begun = datetime.now(UTC)
    run_id, folder = new_run_folder(output_folder(settings.bench_output_dir))
    raw, found = folder / RAW_NAME, _Availability()
    try:
        with raw.open("x", encoding="utf-8") as stream:
            run = _Run(stream, time.perf_counter() + settings.bench_time_limit_s, say)
            parts: list[tuple[str, bool, Callable[[], None]]] = [
                ("probes", settings.bench_probes, lambda: _probes(run, job, found)),
                ("daemon", settings.bench_daemon, lambda: _daemon(run, job, folder)),
            ]
            for name, wanted, measure in parts:
                if not wanted:
                    continue
                try:
                    measure()
                except _OutOfTime:
                    run.problems.append(f"{name}: {_LATE}")
                except (BallastError, ApiError, DaemonUnreachable, RuntimeError, OSError) as exc:
                    run.problems.append(f"{name}: {_LATE if run.over() else _reason(exc)}")
        result = _summary(run, found, job.topology, run_id=run_id, begun=begun, raw=raw)
        partial = folder / f"{RESULT_NAME}.partial"
        partial.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
        partial.replace(folder / RESULT_NAME)
    except (OSError, _NotWritten) as exc:
        raise BenchOutputRefused(
            f"the benchmark could not be written ({type(exc).__name__})"
        ) from exc
    return result, folder


def _reason(exc: Exception) -> str:
    if isinstance(exc, ApiError):
        return f"the private daemon answered {exc.code}"
    return homeless([str(exc)])[0] if isinstance(exc, BallastError) else type(exc).__name__
