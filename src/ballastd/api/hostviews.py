"""What ``GET /host/live`` and ``GET /flight-recorder`` answer.

Both are for people only: no figure of them enters a decision. A figure that was not measured
is ``None``, never 0, and ``missing`` says why. Of a program only a plain name leaves the daemon,
never a path, an argument or a user.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from pydantic.types import Strict

from ballastd.probes.protocol import PressureLevel
from ballastd.strict import ByteCount, FrozenMap, StrictModel

__all__ = [
    "MAX_POINTS",
    "MAX_PROGRAMS",
    "CommitFigures",
    "CompressorFigures",
    "DiskFigures",
    "FlightEventView",
    "FlightProgramsView",
    "FlightRecorderQuery",
    "FlightRecorderResponse",
    "FlightRunView",
    "FlightSampleView",
    "HostFigure",
    "HostLiveResponse",
    "MemoryFigures",
    "MissingReason",
    "PressureFigures",
    "ProgramKind",
    "ProgramView",
    "PsiFigures",
    "RunEnd",
    "SwapFigures",
    "Tone",
]

MAX_POINTS = 1000
"""The most samples in one answer."""
MAX_PROGRAMS = 12
"""The most programs of one moment."""

_Text = Annotated[str, Strict(), Field(max_length=200)]
_Count = Annotated[int, Strict(), Field(ge=0)]
_Percent = Annotated[float, Strict(), Field(ge=0, le=100)]
_Rate = Annotated[float, Strict(), Field(ge=0)]
_Seconds = Annotated[float, Strict(), Field(ge=0)]
_At = Annotated[float, Strict(), Field(ge=0, le=2**40)]
"""Unix time in seconds."""

HostFigure = Literal[
    "memory", "compressor", "psi", "commit", "swap", "swapfiles", "disk", "pressure", "programs"
]
MissingReason = Literal["platform", "not_measured", "failed", "made_up"]
"""``platform``: this system has no such figure. ``not_measured``: it could have one, but nothing
of this daemon reads it now. ``failed``: the reading failed. ``made_up``: the daemon runs with a
driver that measures no real host."""

ProgramKind = Literal["test_runner", "model_server", "vm", "node", "compiler", "other"]
Tone = Literal["critical", "warning", "good", "info"]
RunEnd = Literal["clean", "computer", "daemon", "running", "unknown"]
"""How a run of the daemon ended. ``clean``: it said so. ``computer``: the next record is from
another boot, so the computer stopped or crashed first. ``daemon``: the next run is of the same
boot, so only the daemon ended without a word. ``running``: it still writes. ``unknown``: the
newest run has no end, and nothing proves why."""


class MemoryFigures(StrictModel):
    total_bytes: ByteCount
    available_bytes: ByteCount
    used_bytes: ByteCount


class CompressorFigures(StrictModel):
    segments_used: _Count | None = None
    segments_limit: _Count | None = None
    percent: _Percent | None = None
    bytes: ByteCount | None = None
    """Physical memory that the compressor itself occupies."""


class PsiFigures(StrictModel):
    some_avg10: _Percent
    full_avg10: _Percent


class CommitFigures(StrictModel):
    limit_bytes: ByteCount
    available_bytes: ByteCount
    used_bytes: ByteCount


class SwapFigures(StrictModel):
    total_bytes: ByteCount
    used_bytes: ByteCount
    out_bytes_per_s: _Rate | None = None


class DiskFigures(StrictModel):
    """The volume that swap files or the page file grow on."""

    total_bytes: ByteCount
    free_bytes: ByteCount


class PressureFigures(StrictModel):
    level: PressureLevel
    basis: Literal["system", "stall", "room"]
    """``system``: the kernel says so (macOS). ``stall``: from the PSI of Linux. ``room``: from
    how much memory (and commit limit) is left."""


class ProgramView(StrictModel):
    """One program with all its processes and what they started."""

    name: _Text
    kind: ProgramKind
    processes: _Count
    rss_bytes: ByteCount


class HostLiveResponse(StrictModel):
    at: _At
    platform: Literal["linux", "darwin", "win32", "other"]
    memory: MemoryFigures | None = None
    compressor: CompressorFigures | None = None
    psi: PsiFigures | None = None
    commit: CommitFigures | None = None
    swap: SwapFigures | None = None
    swapfiles: _Count | None = None
    disk: DiskFigures | None = None
    pressure: PressureFigures | None = None
    programs: tuple[ProgramView, ...] | None = None
    programs_at: _At | None = None
    """When the programs were read, if that was before ``at``."""
    missing: FrozenMap[HostFigure, MissingReason]
    """Every figure above that is ``None``, with the reason."""


class FlightRecorderQuery(StrictModel):
    """Query of ``GET /flight-recorder``. Anything else in the query is refused."""

    run: Annotated[int, Field(ge=0, le=2**53)] | None = None
    """``FlightRunView.id``. Omitted: the newest run that did not end cleanly, else the newest."""
    since: Annotated[float, Field(ge=0, le=2**40, allow_inf_nan=False)] | None = None
    until: Annotated[float, Field(ge=0, le=2**40, allow_inf_nan=False)] | None = None
    limit: Annotated[int, Field(ge=10, le=MAX_POINTS)] = 300


class FlightRunView(StrictModel):
    """One run of the daemon, from its start to its last record."""

    id: _Count
    """The time of its first record in whole milliseconds."""
    started_at: _At
    last_at: _At
    end: RunEnd
    platform: Literal["linux", "darwin", "win32", "other"]
    samples: _Count
    alarms: _Count
    """Events of the tones ``critical`` and ``warning``."""
    worst: PressureLevel | None = None


class FlightSampleView(StrictModel):
    at: _At
    memory_total_bytes: ByteCount | None = None
    memory_available_bytes: ByteCount | None = None
    compressor_percent: _Percent | None = None
    compressor_bytes: ByteCount | None = None
    swap_total_bytes: ByteCount | None = None
    swap_used_bytes: ByteCount | None = None
    swapfiles: _Count | None = None
    swapout_bytes_per_s: _Rate | None = None
    disk_free_bytes: ByteCount | None = None
    disk_total_bytes: ByteCount | None = None
    commit_limit_bytes: ByteCount | None = None
    commit_available_bytes: ByteCount | None = None
    psi_some_avg10: _Percent | None = None
    psi_full_avg10: _Percent | None = None
    pressure: PressureLevel | None = None
    refusing: Annotated[bool, Strict()] | None = None
    """Whether the guard refused new work."""


class FlightProgramsView(StrictModel):
    at: _At
    programs: tuple[ProgramView, ...]


class FlightEventView(StrictModel):
    at: _At
    code: Annotated[str, Strict(), Field(pattern=r"^[a-z][a-z0-9_.]{0,63}$")]
    """What the log calls it, or ``pressure.*``, ``compressor.*``, ``swapfiles.*``, ``disk.*`` and
    ``run.*`` for what the reader found in the samples."""
    title: _Text
    tone: Tone
    decision: _Text | None = None
    reasons: tuple[_Text, ...] = ()
    figures: FrozenMap[_Text, int | float] = Field(default_factory=dict)
    """Numbers of the record, by name."""


class FlightRecorderResponse(StrictModel):
    state: Literal["ok", "empty", "failed"]
    """``empty``: there is no log yet, or it holds no usable record."""
    now: _At
    runs: tuple[FlightRunView, ...] = ()
    """Newest first."""
    run: _Count | None = None
    """The run that the rest is about."""
    samples: tuple[FlightSampleView, ...] = ()
    """Oldest first; thinned out to ``limit``, but every peak stays."""
    programs: tuple[FlightProgramsView, ...] = ()
    events: tuple[FlightEventView, ...] = ()
    """Oldest first."""
    thinned: Annotated[bool, Strict()] = False
    events_dropped: _Count = 0
    unreadable_lines: _Count = 0
    before_s: _Seconds | None = None
    """From the last record to the first of the next run: how long nothing was recorded."""
