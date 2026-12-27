"""What a benchmark found, and where it is kept: outside every checkout of ballastd.

Each run has a folder of its own, which is never written to again: ``raw.jsonl`` with every single
measurement, and ``result.json`` with the summary and the SHA-256 of the raw file. Neither names
the machine or its user.
"""

from __future__ import annotations

import hashlib
import math
import os
import platform
import re
import secrets
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError

from ballastd import hostos
from ballastd.errors import BenchOutputRefused, BenchResultMissing, BenchResultUnusable
from ballastd.strict import ByteCount, Identifier, PositiveByteCount, StrictModel
from ballastd.topology import PoolKind

__all__ = [
    "RESULT_NAME",
    "BenchResult",
    "Figure",
    "FigureName",
    "Machine",
    "PoolSpan",
    "RunId",
    "Span",
    "figure",
    "latest_run",
    "load_run",
    "machine_class",
    "new_run_folder",
    "output_folder",
    "percentile",
    "read_result",
    "user_output_folder",
]

RESULT_NAME: Final = "result.json"
RAW_NAME: Final = "raw.jsonl"
_MOST_RESULT_BYTES: Final = 1 << 20

RunId = Annotated[str, StringConstraints(pattern=r"^bench-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")]
_RUN_ID: Final = re.compile(r"bench-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")

FigureName = Literal[
    "memory_read",
    "gpu_read",
    "sweep",
    "daemon_start",
    "get_health",
    "get_ready",
    "get_status",
    "get_profiles",
    "post_plan",
    "admit",
    "release",
    "reserve",
    "release_reservation",
]
_Milliseconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def percentile(values: Iterable[float], percent: float) -> float:
    """Nearest rank: always one of the values, never interpolated."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("no values")
    return ordered[max(1, math.ceil(percent / 100 * len(ordered))) - 1]


class Figure(StrictModel):
    """How long one thing took, in milliseconds."""

    name: FigureName
    count: Annotated[int, Field(ge=1)]
    p50_ms: _Milliseconds
    p95_ms: _Milliseconds
    lowest_ms: _Milliseconds
    highest_ms: _Milliseconds


class Span(StrictModel):
    """The lowest and the highest amount available during the run."""

    capacity_bytes: PositiveByteCount
    samples: Annotated[int, Field(ge=1)]
    lowest_bytes: ByteCount
    highest_bytes: ByteCount

    @property
    def swing(self) -> int:
        return max(0, self.highest_bytes - self.lowest_bytes)


class PoolSpan(Span):
    pool: Identifier
    kind: Annotated[PoolKind, Field(strict=False)]


class Machine(StrictModel):
    """The class of a machine. Nothing in it names one."""

    system: Annotated[str, StringConstraints(max_length=32)]
    architecture: Annotated[str, StringConstraints(max_length=32)]
    cpus: Annotated[int, Field(ge=1)]
    memory_gib: Annotated[int, Field(ge=0)]


class BenchResult(StrictModel):
    schema_version: Literal[1] = 1
    run_id: RunId
    started_at: Annotated[AwareDatetime, Field(strict=False)]
    duration_s: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    complete: bool
    """``False`` if a part was left out or cut short. ``problems`` says which."""
    problems: Annotated[tuple[str, ...], Field(strict=False)] = ()
    version: str
    machine: Machine
    figures: Annotated[tuple[Figure, ...], Field(strict=False)] = ()
    pools: Annotated[tuple[PoolSpan, ...], Field(strict=False)] = ()
    commit: Span | None = None
    raw_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

    def figure(self, name: FigureName) -> Figure | None:
        return next((each for each in self.figures if each.name == name), None)


def figure(name: FigureName, values: Iterable[float]) -> Figure:
    found = sorted(values)
    return Figure(
        name=name,
        count=len(found),
        p50_ms=round(percentile(found, 50), 3),
        p95_ms=round(percentile(found, 95), 3),
        lowest_ms=round(found[0], 3),
        highest_ms=round(found[-1], 3),
    )


def machine_class() -> Machine:
    from ballastd.probes.host_memory import native_total_memory  # noqa: PLC0415

    return Machine(
        system=platform.system() or "unknown",
        architecture=platform.machine() or "unknown",
        cpus=os.cpu_count() or 1,
        memory_gib=round(native_total_memory() / 2**30),
    )


def user_output_folder(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Where programs of this user keep their data on this system."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else home
    if hostos.is_windows():
        name, fallback = "LOCALAPPDATA", home / "AppData" / "Local"
    elif hostos.is_macos():
        name, fallback = "", home / "Library" / "Application Support"
    else:
        name, fallback = "XDG_DATA_HOME", home / ".local" / "share"
    given = Path(environ.get(name, ""))
    return (given if given.is_absolute() else fallback) / "ballastd" / "bench"


def _checkout(folder: Path) -> Path | None:
    """The checkout of ballastd that ``folder`` is in. ``.git`` is a file in a worktree."""
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists() and (parent / "src/ballastd/__init__.py").exists():
            return parent
    return None


def output_folder(setting: str) -> Path:
    """The folder of all runs. Refused inside a checkout, also through a link."""
    try:
        folder = (Path(setting).expanduser() if setting else user_output_folder()).resolve()
        inside = _checkout(folder)
    except (OSError, RuntimeError) as exc:
        raise BenchOutputRefused(
            f"the output folder cannot be used ({type(exc).__name__})"
        ) from exc
    if inside is not None:
        raise BenchOutputRefused(
            "raw data belongs outside the repository of ballastd: choose another bench_output_dir"
        )
    return folder


def new_run_folder(folder: Path) -> tuple[str, Path]:
    run_id = f"bench-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
    run = folder / run_id
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        run.mkdir(mode=0o700)
    except OSError as exc:
        raise BenchOutputRefused(
            f"the output folder cannot be written to ({type(exc).__name__})"
        ) from exc
    return run_id, run


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_result(path: Path) -> BenchResult:
    """A ``result.json``, or the folder that holds one."""
    file = path / RESULT_NAME if path.is_dir() else path
    try:
        with file.open("rb") as stream:
            data = stream.read(_MOST_RESULT_BYTES + 1)
    except FileNotFoundError as exc:
        raise BenchResultMissing("there is no such benchmark result") from exc
    except OSError as exc:
        raise BenchResultUnusable(
            f"the benchmark result cannot be read ({type(exc).__name__})"
        ) from exc
    if len(data) > _MOST_RESULT_BYTES:
        raise BenchResultUnusable("the benchmark result is too large to be one")
    try:
        return BenchResult.model_validate_json(data)
    except ValidationError as exc:
        places = ", ".join(sorted({".".join(map(str, e["loc"])) or "file" for e in exc.errors()}))
        raise BenchResultUnusable(f"the benchmark result is not valid ({places})") from exc


def load_run(folder: Path, run_id: str) -> BenchResult:
    if _RUN_ID.fullmatch(run_id) is None:
        raise BenchResultMissing("there is no such benchmark result")
    result = read_result(folder / run_id)
    if result.run_id != run_id:
        raise BenchResultUnusable("the benchmark result belongs to another run")
    return result


def latest_run(folder: Path) -> BenchResult:
    """The newest run that was finished and can be read. One that was interrupted has raw data
    only."""
    try:
        names = sorted(
            (
                each.name
                for each in folder.iterdir()
                if _RUN_ID.fullmatch(each.name) and (each / RESULT_NAME).is_file()
            ),
            reverse=True,
        )
    except FileNotFoundError:
        names = []
    except OSError as exc:
        raise BenchResultUnusable(
            f"the output folder cannot be read ({type(exc).__name__})"
        ) from exc
    if not names:
        raise BenchResultMissing("there is no benchmark result yet: run `ballast bench` first")
    damaged: BenchResultUnusable | None = None
    for name in names:
        try:
            return load_run(folder, name)
        except BenchResultUnusable as exc:
            damaged = damaged or exc
    assert damaged is not None  # noqa: S101
    raise damaged
