"""What the guard says and is told over HTTP, on the command line and over MCP."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints
from pydantic.types import Strict

from ballastd.guard.model import DecisionKind, Relief, TreeKind
from ballastd.ownership import ProgramName
from ballastd.strict import ByteCount, PositiveByteCount, StrictModel

__all__ = [
    "GuardLogResponse",
    "GuardSettingView",
    "GuardSettingsResponse",
    "GuardStatus",
    "HeldView",
    "LogEntry",
    "ReadingView",
    "SignalView",
    "TicketAnswer",
    "TicketId",
    "TicketRenewal",
    "TicketRequest",
    "TicketView",
    "TreeView",
]

LevelName = Literal["unknown", "normal", "warning", "critical"]
TicketId = Annotated[str, StringConstraints(strict=True, pattern=r"^grd-[a-f0-9]{16}$")]
_Pid = Annotated[int, Strict(), Field(ge=2, le=2**32 - 1)]
_Start = Annotated[int, Strict(), Field(ge=0, le=2**63 - 1)]
_Workers = Annotated[int, Strict(), Field(ge=1, le=4096)]


class TicketRequest(StrictModel):
    """Body of ``POST /guard/tickets``: may this command start? Asked again while waiting."""

    waiter: Annotated[str, StringConstraints(strict=True, pattern=r"^[a-f0-9]{16,64}$")]
    """Random, made by the wrapper: keeps its place in the queue between two questions."""
    program: ProgramName | None = None
    """The name of the program, never its path or arguments."""
    kind: TreeKind = TreeKind.OTHER
    workers: _Workers | None = None
    """What the command asks for; ``None`` for a command without workers."""
    memory_bytes: PositiveByteCount | None = None
    """What it is expected to need, if the caller knows; else workers times ``worker_bytes``."""
    waiting: Annotated[bool, Strict()] = True
    """It asks again if it has to wait, so it takes a place in the queue."""


class TicketView(StrictModel):
    ticket_id: TicketId
    program: ProgramName | None
    kind: TreeKind
    workers: int | None
    """What it was granted."""
    memory_bytes: ByteCount
    """What was set aside for it."""
    used_bytes: ByteCount | None
    """What its processes hold now; ``None`` until they were seen."""
    pid: int | None
    age_s: float
    paused: bool


class TicketAnswer(StrictModel):
    admitted: bool
    ticket: TicketView | None = None
    reason: str | None = None
    """Why it has to wait."""
    position: int | None = None
    """1 for the next one."""
    ttl_s: float
    """A ticket that is not renewed for this long ends."""


class TicketRenewal(StrictModel):
    """Body of ``POST /guard/tickets/{id}/renew``. ``pid`` and ``pid_start`` name the command
    once, as soon as it runs."""

    pid: _Pid | None = None
    pid_start: _Start | None = None


class SignalView(StrictModel):
    metric: str
    value: float
    threshold: float
    level: LevelName


class ReadingView(StrictModel):
    age_s: float
    total_bytes: ByteCount
    available_bytes: ByteCount
    swap_used_bytes: ByteCount | None
    swap_disk_free_bytes: ByteCount | None
    compressor_percent: float | None
    commit_limit_bytes: ByteCount | None
    commit_available_bytes: ByteCount | None
    commit_of_process: bool
    psi_some_percent: float | None
    psi_full_percent: float | None
    kernel_level: str | None
    problems: tuple[str, ...]


class TreeView(StrictModel):
    pid: int
    name: str
    kind: TreeKind
    processes: int
    memory_bytes: ByteCount
    guarded: bool
    lowered: bool
    paused: bool
    protected: str | None
    """Why nothing is ever done to it."""


class HeldView(StrictModel):
    """A tree that the guard paused or lowered."""

    pid: int
    name: str
    effect: Literal["paused", "lowered"]
    for_s: float
    reason: str


class GuardStatus(StrictModel):
    """``GET /guard``."""

    enabled: bool
    supported: bool
    """Whether this daemon can see and change the processes of its host."""
    pause_problem: str | None
    level: LevelName
    level_for_s: float
    signals: tuple[SignalView, ...]
    reading: ReadingView | None
    trees: tuple[TreeView, ...]
    tickets: tuple[TicketView, ...]
    waiting: int
    held: tuple[HeldView, ...]
    relief: Relief | None
    """What it asks of declared workloads now."""
    problems: tuple[str, ...]


class LogEntry(StrictModel):
    """One line of the guard's log. What does not apply is left out."""

    at: float
    """Unix time in seconds."""
    kind: Literal["start", "stop", "sample", "level", "decision", "ticket", "relief", "problem"]
    level: LevelName | None = None
    available_bytes: ByteCount | None = None
    total_bytes: ByteCount | None = None
    swap_used_bytes: ByteCount | None = None
    swap_disk_free_bytes: ByteCount | None = None
    compressor_percent: float | None = None
    commit_available_bytes: ByteCount | None = None
    psi_some_percent: float | None = None
    psi_full_percent: float | None = None
    trees: tuple[TreeView, ...] | None = None
    """The largest ones."""
    event: (
        DecisionKind
        | Literal["ticket_granted", "ticket_waiting", "ticket_refused", "ticket_ended"]
        | None
    ) = None
    pid: int | None = None
    program: str | None = None
    tree_kind: TreeKind | None = None
    ticket_id: str | None = None
    workers: int | None = None
    ok: bool | None = None
    reason: str | None = None


class GuardLogResponse(StrictModel):
    entries: tuple[LogEntry, ...]
    """The oldest first."""


class GuardSettingView(StrictModel):
    """One setting of ``[guard]``, with all that a form needs."""

    name: str
    group: str
    label: str
    help: str
    unit: Literal["percent", "seconds", "count", "bytes", "switch", "choice", "names"]
    value: bool | int | float | str | tuple[str, ...]
    source: Literal["saved", "config", "default"]
    fallback: bool | int | float | str | tuple[str, ...]
    """The value after a reset: that of the configuration file, or the default."""
    default: bool | int | float | str | tuple[str, ...]
    minimum: int | float | None
    maximum: int | float | None
    choices: tuple[str, ...]


class GuardSettingsResponse(StrictModel):
    settings: tuple[GuardSettingView, ...]
    problem: str | None = None
    """Why saved changes were left out at the start."""
