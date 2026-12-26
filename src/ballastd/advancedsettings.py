"""``[advanced]``: when admissions stop although the ledger has room, and the crash log.

``commit_*`` is about the commit limit (RAM plus page files), which exists on Windows only.
``macos_*`` and ``heavy_*`` are the limits of the guard on macOS. ``telemetry_*`` is the rolling
log on the disk. A limit of 0 turns its check off.

Each value comes from the first of these that names it: a change that a person made while the
daemon ran (kept in ``<state_dir>/advanced.json``), ``[advanced]`` in the configuration file,
the default.
"""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import Field, ValidationInfo, field_validator
from pydantic.types import Strict

from ballastd.autosettings import Book, Setting, Value
from ballastd.ledger import CommitGuard
from ballastd.strict import StrictModel

__all__ = [
    "FILE_NAME",
    "SETTINGS",
    "AdvancedBook",
    "AdvancedSettings",
    "AdvancedSettingsChange",
]

FILE_NAME: Final = "advanced.json"

SETTINGS: Final = {
    each.name: each
    for each in (
        Setting(
            "commit_guard",
            "Respect the commit limit",
            "Windows charges all memory, VRAM too, against RAM plus page files. When on, work "
            "starts only if that limit has room for it.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "commit_floor_bytes",
            "Commit to leave free",
            "How much of the commit limit admissions never use.",
            "bytes",
            2**30,
            0,
            2**40,
        ),
        Setting(
            "macos_guard",
            "macOS: guard against memory pressure",
            "When on, new work waits outside while macOS itself is short of memory."
            " Nothing that runs is stopped.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "macos_refuse_at_warning",
            "macOS: refuse at 'warning'",
            "Refuse new work while the kernel reports the memory pressure level 'warning'.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "macos_refuse_at_critical",
            "macOS: refuse at 'critical'",
            "Refuse new work while the kernel reports the memory pressure level 'critical'.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "macos_segments_percent",
            "macOS: compressor segments",
            "Refuse new work once this share of the memory compressor's segments is"
            " in use. At 100% macOS can stop with a kernel panic. 0 turns the check"
            " off.",
            "percent",
            60.0,
            0.0,
            100.0,
        ),
        Setting(
            "macos_swap_used_percent",
            "macOS: swap in use",
            "Refuse new work once swap holds this much, as a share of the physical "
            "memory. 0 turns the check off.",
            "percent",
            50.0,
            0.0,
            1000.0,
        ),
        Setting(
            "macos_swapfiles",
            "macOS: swap files",
            "Refuse new work once there are this many swap files. 0 turns the check off.",
            "count",
            8,
            0,
            100,
        ),
        Setting(
            "macos_swapout_bytes_per_s",
            "macOS: swap-out rate",
            "Refuse new work while macOS writes this much to swap each second. 0 "
            "turns the check off.",
            "bytes",
            100 * 2**20,
            0,
            2**40,
        ),
        Setting(
            "macos_vm_free_bytes",
            "macOS: disk space for swap",
            "Refuse new work while the volume with the swap files has less free "
            "space than this. 0 turns the check off.",
            "bytes",
            8 * 2**30,
            0,
            2**44,
        ),
        Setting(
            "heavy_watch",
            "Other programs: watch",
            "macOS: add up the memory of programs that ballastd did not start, by "
            "program name, and show the heavy ones. Refuses nothing by itself.",
            "switch",
            False,
            False,
            True,
        ),
        Setting(
            "heavy_enforce",
            "Other programs: enforce the caps",
            "Refuse new work while a cap below is reached. Needs 'watch'. The "
            "programs themselves are never touched.",
            "switch",
            False,
            False,
            True,
        ),
        Setting(
            "heavy_min_bytes",
            "Other programs: heavy from",
            "Programs of one name count as heavy from this much memory together.",
            "bytes",
            2**30,
            2**20,
            2**40,
        ),
        Setting(
            "heavy_budget_percent",
            "Other programs: memory cap",
            "The most that all heavy programs may hold together, as a share of the "
            "physical memory. 0 turns the cap off.",
            "percent",
            60.0,
            0.0,
            1000.0,
        ),
        Setting(
            "heavy_max_processes",
            "Other programs: process cap",
            "The most processes that heavy programs of one name may have, for "
            "example the workers of a test runner. 0 turns the cap off.",
            "count",
            32,
            0,
            10000,
        ),
        Setting(
            "telemetry_log",
            "Crash log",
            "Keep a small log of memory figures on the disk, to find out after a "
            "crash what happened. It holds no arguments, paths, users or addresses.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "telemetry_interval_s",
            "Crash log: every",
            "The time between two entries.",
            "seconds",
            10.0,
            1.0,
            3600.0,
        ),
        Setting(
            "telemetry_pressure_interval_s",
            "Crash log: under pressure every",
            "The time between two entries while the guard refuses new work.",
            "seconds",
            2.0,
            1.0,
            3600.0,
        ),
        Setting(
            "telemetry_file_bytes",
            "Crash log: size of a file",
            "A file that reaches this size is closed and a new one begins.",
            "bytes",
            4 * 2**20,
            2**16,
            2**28,
        ),
        Setting(
            "telemetry_files",
            "Crash log: files to keep",
            "How many files are kept. The oldest one is deleted.",
            "count",
            4,
            1,
            50,
        ),
        Setting(
            "telemetry_processes",
            "Crash log: programs",
            "How many of the largest programs each entry names. 0 names none.",
            "count",
            8,
            0,
            50,
        ),
    )
}


def _described(name: str) -> object:
    each = SETTINGS[name]
    if each.unit == "switch":
        return Field(description=each.help)
    return Field(ge=each.low, le=each.high, description=each.help)


class AdvancedSettings(StrictModel):
    """``[advanced]``. All values, checked."""

    commit_guard: Annotated[bool, Strict()] = True
    commit_floor_bytes: Annotated[int, Strict()] = 2**30
    macos_guard: Annotated[bool, Strict()] = True
    macos_refuse_at_warning: Annotated[bool, Strict()] = True
    macos_refuse_at_critical: Annotated[bool, Strict()] = True
    macos_segments_percent: Annotated[float, Strict()] = 60.0
    macos_swap_used_percent: Annotated[float, Strict()] = 50.0
    macos_swapfiles: Annotated[int, Strict()] = 8
    macos_swapout_bytes_per_s: Annotated[int, Strict()] = 100 * 2**20
    macos_vm_free_bytes: Annotated[int, Strict()] = 8 * 2**30
    heavy_watch: Annotated[bool, Strict()] = False
    heavy_enforce: Annotated[bool, Strict()] = False
    heavy_min_bytes: Annotated[int, Strict()] = 2**30
    heavy_budget_percent: Annotated[float, Strict()] = 60.0
    heavy_max_processes: Annotated[int, Strict()] = 32
    telemetry_log: Annotated[bool, Strict()] = True
    telemetry_interval_s: Annotated[float, Strict()] = 10.0
    telemetry_pressure_interval_s: Annotated[float, Strict()] = 2.0
    telemetry_file_bytes: Annotated[int, Strict()] = 4 * 2**20
    telemetry_files: Annotated[int, Strict()] = 4
    telemetry_processes: Annotated[int, Strict()] = 8

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return SETTINGS[str(info.field_name)].check(value)

    def commit(self) -> CommitGuard:
        return CommitGuard(self.commit_guard, self.commit_floor_bytes)


class AdvancedSettingsChange(StrictModel):
    """Body of ``POST /settings/advanced``. What is left out stays as it is; ``null`` goes back
    to the configuration file or the default."""

    commit_guard: Annotated[bool, _described("commit_guard"), Strict()] | None = None
    commit_floor_bytes: Annotated[int, _described("commit_floor_bytes")] | None = None
    macos_guard: Annotated[bool, _described("macos_guard"), Strict()] | None = None
    macos_refuse_at_warning: (
        Annotated[bool, _described("macos_refuse_at_warning"), Strict()] | None
    ) = None
    macos_refuse_at_critical: (
        Annotated[bool, _described("macos_refuse_at_critical"), Strict()] | None
    ) = None
    macos_segments_percent: Annotated[float, _described("macos_segments_percent")] | None = None
    macos_swap_used_percent: Annotated[float, _described("macos_swap_used_percent")] | None = None
    macos_swapfiles: Annotated[int, _described("macos_swapfiles")] | None = None
    macos_swapout_bytes_per_s: Annotated[int, _described("macos_swapout_bytes_per_s")] | None = None
    macos_vm_free_bytes: Annotated[int, _described("macos_vm_free_bytes")] | None = None
    heavy_watch: Annotated[bool, _described("heavy_watch"), Strict()] | None = None
    heavy_enforce: Annotated[bool, _described("heavy_enforce"), Strict()] | None = None
    heavy_min_bytes: Annotated[int, _described("heavy_min_bytes")] | None = None
    heavy_budget_percent: Annotated[float, _described("heavy_budget_percent")] | None = None
    heavy_max_processes: Annotated[int, _described("heavy_max_processes")] | None = None
    telemetry_log: Annotated[bool, _described("telemetry_log"), Strict()] | None = None
    telemetry_interval_s: Annotated[float, _described("telemetry_interval_s")] | None = None
    telemetry_pressure_interval_s: (
        Annotated[float, _described("telemetry_pressure_interval_s")] | None
    ) = None
    telemetry_file_bytes: Annotated[int, _described("telemetry_file_bytes")] | None = None
    telemetry_files: Annotated[int, _described("telemetry_files")] | None = None
    telemetry_processes: Annotated[int, _described("telemetry_processes")] | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> Value | None:
        return None if value is None else SETTINGS[str(info.field_name)].check(value)


class AdvancedBook(Book[AdvancedSettings, AdvancedSettingsChange]):
    """The book of ``[advanced]``."""

    file_name = FILE_NAME
    change_model = AdvancedSettingsChange
    temporary_prefix = ".advanced-"
