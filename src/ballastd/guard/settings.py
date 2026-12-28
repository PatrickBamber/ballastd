"""``[guard]``: when the guard acts, on what, and how far it goes.

Each value comes from the first of these that names it: a change that a person made while the
daemon ran (kept in ``<state_dir>/guard.json``), ``[guard]`` in the configuration file, the
default. :data:`SETTINGS` is the only place with names, ranges, defaults and texts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self, cast

from pydantic import (
    BeforeValidator,
    Field,
    StringConstraints,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic.types import Strict

from ballastd.autosettings import Book
from ballastd.errors import BallastError
from ballastd.guard.model import Effect, TreeKind
from ballastd.strict import StrictModel

__all__ = [
    "SETTINGS",
    "ConflictingSettings",
    "DeclaredAction",
    "GuardBook",
    "GuardSetting",
    "GuardSettings",
    "GuardSettingsChange",
    "GuardUnit",
    "SettingValue",
]

FILE_NAME: Final = "guard.json"

GuardUnit = Literal["percent", "seconds", "count", "bytes", "switch", "choice", "names"]
SettingValue = bool | int | float | str | tuple[str, ...]
DeclaredAction = Literal["observe", "idle"]

_NAME: Final = re.compile(r"[a-z0-9][a-z0-9._+-]{0,63}\*?")
_MOST_NAMES: Final = 48


class ConflictingSettings(BallastError):
    """Each value is allowed, but not together."""

    code = "conflicting_settings"


@dataclass(frozen=True, slots=True)
class GuardSetting:
    """What a value may be, and how to say it to a person."""

    name: str
    group: str
    label: str
    help: str
    unit: GuardUnit
    default: SettingValue
    low: int | float = 0
    high: int | float = 0
    choices: tuple[str, ...] = ()

    def check(self, value: object) -> SettingValue:
        """The value, or a :class:`ValueError` that says what is allowed."""
        match self.unit:
            case "switch":
                if not isinstance(value, bool):
                    raise ValueError("has to be true or false")
                return value
            case "choice":
                if not isinstance(value, str) or value not in self.choices:
                    raise ValueError(f"has to be one of {', '.join(self.choices)}")
                return str(value)
            case "names":
                return self._names(value)
        whole = self.unit in ("count", "bytes")
        allowed = f"has to be a {'whole ' if whole else ''}number from {self.low} to {self.high}"
        if isinstance(value, bool) or not isinstance(value, int if whole else int | float):
            raise ValueError(allowed)
        number = cast(int | float, value)
        if not self.low <= number <= self.high:
            raise ValueError(allowed)
        return number

    def _names(self, value: object) -> tuple[str, ...]:
        if not isinstance(value, list | tuple) or len(value) > _MOST_NAMES:
            raise ValueError(f"has to be a list of at most {_MOST_NAMES} names")
        if self.choices:
            if any(each not in self.choices for each in value):
                raise ValueError(f"has to be a list of {', '.join(self.choices)}")
        elif any(not isinstance(each, str) or not _NAME.fullmatch(each) for each in value):
            raise ValueError(
                "has to be a list of program names in small letters, without a path; "
                "a * is allowed at the end"
            )
        return tuple(dict.fromkeys(value))

    @property
    def annotation(self) -> Any:
        """The type of a change, with all that a JSON schema can say of it."""
        kind: Any
        one_of: Any = Literal
        match self.unit:
            case "switch":
                kind = Annotated[bool, Strict()]
            case "choice":
                kind = one_of[self.choices]
            case "names" if self.choices:
                kind = tuple[one_of[self.choices], ...]
            case "names":
                name = Annotated[str, StringConstraints(pattern=f"^{_NAME.pattern}$")]
                kind = Annotated[tuple[name, ...], Field(max_length=_MOST_NAMES)]
            case "count" | "bytes":
                kind = Annotated[int, Field(ge=self.low, le=self.high)]
            case _:
                kind = Annotated[float, Field(ge=self.low, le=self.high)]
        return Annotated[
            kind | None,
            Field(description=self.help),
            BeforeValidator(lambda value: None if value is None else self.check(value)),
        ]


_EFFECTS: Final = tuple(each.value for each in Effect)
_KINDS: Final = tuple(each.value for each in TreeKind if each is not TreeKind.OTHER)
_GIB: Final = 2**30
_MIB: Final = 2**20

SETTINGS: Final[Mapping[str, GuardSetting]] = {
    each.name: each
    for each in (
        GuardSetting(
            "enabled",
            "actions",
            "Watch heavy processes",
            "Look for heavy work that nobody declared, and decide about guarded launches. When "
            "off, nothing is watched, lowered or paused.",
            "switch",
            True,
        ),
        GuardSetting(
            "unmanaged_action",
            "actions",
            "Work nobody declared: go as far as",
            "What may be done to heavy work that was started without ballastd, from the warning "
            "level on. Pausing and stopping are your choice. Stopping needs the critical level.",
            "choice",
            Effect.DEPRIORITISE.value,
            choices=_EFFECTS,
        ),
        GuardSetting(
            "guarded_action",
            "actions",
            "Guarded launches: go as far as",
            "The same for commands started with ballast guard.",
            "choice",
            Effect.PAUSE.value,
            choices=_EFFECTS,
        ),
        GuardSetting(
            "declared_action",
            "actions",
            "Declared workloads at the critical level",
            "observe leaves them alone; idle stops those that are proven idle and not pinned, as "
            "ballast optimise would.",
            "choice",
            "observe",
            choices=("observe", "idle"),
        ),
        GuardSetting(
            "act_on",
            "actions",
            "Kinds of undeclared work to act on",
            "The others are only shown. Node is left out because coding agents run on it.",
            "names",
            (TreeKind.TEST_RUNNER.value, TreeKind.COMPILER.value),
            choices=_KINDS,
        ),
        GuardSetting(
            "renice",
            "actions",
            "Also raise the niceness",
            "Lowers the CPU priority further. On Linux and macOS an ordinary user cannot undo it.",
            "switch",
            False,
        ),
        GuardSetting(
            "admission",
            "launches",
            "Hold back guarded launches",
            "ballast guard waits while memory is short or too much is running.",
            "switch",
            True,
        ),
        GuardSetting(
            "max_guarded",
            "launches",
            "Guarded launches at once",
            "How many commands started with ballast guard may run at the same time.",
            "count",
            2,
            1,
            64,
        ),
        GuardSetting(
            "max_workers",
            "launches",
            "Workers of one launch",
            "The most test workers or compiler jobs that one guarded launch gets.",
            "count",
            4,
            1,
            256,
        ),
        GuardSetting(
            "max_workers_total",
            "launches",
            "Workers of all launches",
            "The most workers that all guarded launches get together.",
            "count",
            8,
            1,
            1024,
        ),
        GuardSetting(
            "worker_bytes",
            "launches",
            "Memory of one worker",
            "What one worker is expected to need until it is measured.",
            "bytes",
            256 * _MIB,
            16 * _MIB,
            256 * _GIB,
        ),
        GuardSetting(
            "memory_budget_percent",
            "launches",
            "Memory for guarded launches",
            "The share of RAM that guarded launches may take together.",
            "percent",
            50.0,
            1.0,
            100.0,
        ),
        GuardSetting(
            "ticket_ttl_s",
            "launches",
            "Forget a silent launch after",
            "A guarded launch that sends no sign of life for this long gives its place back.",
            "seconds",
            30.0,
            5.0,
            3600.0,
        ),
        GuardSetting(
            "warning_available_percent",
            "thresholds",
            "RAM: warning below",
            "Available RAM as a share of all RAM.",
            "percent",
            15.0,
            0.0,
            90.0,
        ),
        GuardSetting(
            "critical_available_percent",
            "thresholds",
            "RAM: critical below",
            "The same for the critical level.",
            "percent",
            7.0,
            0.0,
            90.0,
        ),
        GuardSetting(
            "warning_swap_percent",
            "thresholds",
            "Swap: warning above",
            "Used swap as a share of RAM. It counts only while available RAM is below twice the "
            "warning share, as old swap alone harms nobody.",
            "percent",
            25.0,
            0.0,
            1000.0,
        ),
        GuardSetting(
            "critical_swap_percent",
            "thresholds",
            "Swap: critical above",
            "The same for the critical level.",
            "percent",
            60.0,
            0.0,
            1000.0,
        ),
        GuardSetting(
            "warning_compressor_percent",
            "thresholds",
            "Compressor: warning above",
            "How full the memory compressor of macOS is. At 100% the system can hang.",
            "percent",
            50.0,
            1.0,
            100.0,
        ),
        GuardSetting(
            "critical_compressor_percent",
            "thresholds",
            "Compressor: critical above",
            "The same for the critical level.",
            "percent",
            75.0,
            1.0,
            100.0,
        ),
        GuardSetting(
            "warning_commit_percent",
            "thresholds",
            "Commit: warning below",
            "What is left of the commit limit of Windows (RAM plus page files), as a share.",
            "percent",
            10.0,
            0.0,
            90.0,
        ),
        GuardSetting(
            "critical_commit_percent",
            "thresholds",
            "Commit: critical below",
            "The same for the critical level.",
            "percent",
            5.0,
            0.0,
            90.0,
        ),
        GuardSetting(
            "warning_psi_percent",
            "thresholds",
            "Stalls: warning above",
            "Share of the last 10 s in which some work of a Linux host waited for memory.",
            "percent",
            10.0,
            0.1,
            100.0,
        ),
        GuardSetting(
            "critical_psi_percent",
            "thresholds",
            "Stalls: critical above",
            "Share of the last 10 s in which all work waited for memory.",
            "percent",
            10.0,
            0.1,
            100.0,
        ),
        GuardSetting(
            "warning_swap_disk_bytes",
            "thresholds",
            "Disk for swap: warning below",
            "Free space where macOS puts its swap files. It counts under the same condition as "
            "swap.",
            "bytes",
            10 * _GIB,
            0,
            2**50,
        ),
        GuardSetting(
            "critical_swap_disk_bytes",
            "thresholds",
            "Disk for swap: critical below",
            "The same for the critical level.",
            "bytes",
            4 * _GIB,
            0,
            2**50,
        ),
        GuardSetting(
            "kernel_level",
            "thresholds",
            "Heed the pressure level of macOS",
            "The kernel's own warning and critical levels count too.",
            "switch",
            True,
        ),
        GuardSetting(
            "clear_margin_percent",
            "pace",
            "Margin to calm down",
            "A level ends only when every figure is better than its threshold by this share.",
            "percent",
            20.0,
            0.0,
            100.0,
        ),
        GuardSetting(
            "clear_s",
            "pace",
            "Stay calm first",
            "A level ends only after that lasted this long without a break.",
            "seconds",
            10.0,
            0.0,
            3600.0,
        ),
        GuardSetting(
            "interval_s",
            "pace",
            "Look every",
            "Time between two looks at the host.",
            "seconds",
            2.0,
            0.2,
            60.0,
        ),
        GuardSetting(
            "action_gap_s",
            "pace",
            "Time between two steps",
            "It pauses, resumes or stops one tree, then waits this long to see what that does.",
            "seconds",
            4.0,
            0.0,
            600.0,
        ),
        GuardSetting(
            "max_pause_s",
            "pace",
            "Longest pause",
            "After this a paused tree runs again, and another one takes its turn.",
            "seconds",
            120.0,
            1.0,
            86400.0,
        ),
        GuardSetting(
            "stop_after_s",
            "pace",
            "Stop only after",
            "The critical level has to last this long before anything is stopped.",
            "seconds",
            20.0,
            0.0,
            3600.0,
        ),
        GuardSetting(
            "min_tree_bytes",
            "matching",
            "Ignore trees below",
            "Smaller process trees are left alone.",
            "bytes",
            256 * _MIB,
            0,
            2**50,
        ),
        GuardSetting(
            "test_runner_names",
            "matching",
            "Test runners",
            "Programs, or modules after python -m, that run tests.",
            "names",
            ("pytest", "py.test", "tox", "nox", "jest", "vitest"),
        ),
        GuardSetting(
            "model_server_names",
            "matching",
            "Model servers",
            "Programs that serve models.",
            "names",
            (
                "ollama",
                "llama-server",
                "ollama_llama_server",
                "llama-cli",
                "vllm",
                "mlx_lm*",
                "lmstudio",
                "koboldcpp*",
                "text-generation-launcher",
            ),
        ),
        GuardSetting(
            "vm_names",
            "matching",
            "Virtual machines",
            "Programs that run a virtual machine.",
            "names",
            (
                "limactl",
                "colima",
                "qemu-system-*",
                "vfkit",
                "krunkit",
                "com.apple.virtualization.virtualmachine",
                "com.docker.backend",
                "com.docker.virtualization",
                "vmmem",
                "vmmemwsl",
                "vmwp",
            ),
        ),
        GuardSetting(
            "node_names",
            "matching",
            "JavaScript runtimes",
            "Programs that run JavaScript.",
            "names",
            ("node", "bun", "deno"),
        ),
        GuardSetting(
            "compiler_names",
            "matching",
            "Compilers and builds",
            "Programs that compile, or start compilers.",
            "names",
            (
                "cargo",
                "rustc",
                "clang*",
                "gcc*",
                "g++*",
                "cc1*",
                "ninja",
                "make",
                "gmake",
                "cl",
                "msbuild",
                "swift-build",
                "xcodebuild",
            ),
        ),
        GuardSetting(
            "protected_names",
            "matching",
            "Never touch",
            "Programs whose trees are only ever shown. System programs, other users' processes "
            "and ballastd itself are never touched, whatever is set here.",
            "names",
            (),
        ),
        GuardSetting(
            "scope_limit_percent",
            "launches",
            "Hard limit of guarded launches",
            "Linux with systemd only: the most memory a guarded launch may take, as a share of "
            "what was set aside for it. The kernel ends processes of one that needs more. "
            "0 sets no limit.",
            "percent",
            0.0,
            0.0,
            1000.0,
        ),
        GuardSetting(
            "log_max_bytes",
            "log",
            "Size of the log",
            "The most disk space of the log that explains what happened.",
            "bytes",
            16 * _MIB,
            _MIB,
            _GIB,
        ),
        GuardSetting(
            "log_every_s",
            "log",
            "Log a calm host every",
            "Under pressure each look is logged.",
            "seconds",
            30.0,
            1.0,
            3600.0,
        ),
    )
}


def _default(name: str) -> Any:
    return SETTINGS[name].default


class GuardSettings(StrictModel):
    """``[guard]``. All values, checked."""

    enabled: bool = _default("enabled")
    unmanaged_action: Effect = Effect(_default("unmanaged_action"))
    guarded_action: Effect = Effect(_default("guarded_action"))
    declared_action: DeclaredAction = _default("declared_action")
    act_on: tuple[TreeKind, ...] = tuple(TreeKind(each) for each in _default("act_on"))
    renice: bool = _default("renice")
    admission: bool = _default("admission")
    max_guarded: int = _default("max_guarded")
    max_workers: int = _default("max_workers")
    max_workers_total: int = _default("max_workers_total")
    worker_bytes: int = _default("worker_bytes")
    memory_budget_percent: float = _default("memory_budget_percent")
    ticket_ttl_s: float = _default("ticket_ttl_s")
    warning_available_percent: float = _default("warning_available_percent")
    critical_available_percent: float = _default("critical_available_percent")
    warning_swap_percent: float = _default("warning_swap_percent")
    critical_swap_percent: float = _default("critical_swap_percent")
    warning_compressor_percent: float = _default("warning_compressor_percent")
    critical_compressor_percent: float = _default("critical_compressor_percent")
    warning_commit_percent: float = _default("warning_commit_percent")
    critical_commit_percent: float = _default("critical_commit_percent")
    warning_psi_percent: float = _default("warning_psi_percent")
    critical_psi_percent: float = _default("critical_psi_percent")
    warning_swap_disk_bytes: int = _default("warning_swap_disk_bytes")
    critical_swap_disk_bytes: int = _default("critical_swap_disk_bytes")
    kernel_level: bool = _default("kernel_level")
    clear_margin_percent: float = _default("clear_margin_percent")
    clear_s: float = _default("clear_s")
    interval_s: float = _default("interval_s")
    action_gap_s: float = _default("action_gap_s")
    max_pause_s: float = _default("max_pause_s")
    stop_after_s: float = _default("stop_after_s")
    min_tree_bytes: int = _default("min_tree_bytes")
    test_runner_names: tuple[str, ...] = _default("test_runner_names")
    model_server_names: tuple[str, ...] = _default("model_server_names")
    vm_names: tuple[str, ...] = _default("vm_names")
    node_names: tuple[str, ...] = _default("node_names")
    compiler_names: tuple[str, ...] = _default("compiler_names")
    protected_names: tuple[str, ...] = _default("protected_names")
    scope_limit_percent: float = _default("scope_limit_percent")
    log_max_bytes: int = _default("log_max_bytes")
    log_every_s: float = _default("log_every_s")

    @model_validator(mode="before")
    @classmethod
    def _allowed(cls, found: object) -> object:
        if not isinstance(found, Mapping):
            return found
        checked = dict(found)
        for name, value in found.items():
            if name in SETTINGS:
                try:
                    checked[name] = SETTINGS[name].check(value)
                except ValueError as exc:
                    raise ValueError(f"{name}: {exc}") from None
        return checked

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        for metric in ("available_percent", "commit_percent", "swap_disk_bytes"):
            if getattr(self, f"critical_{metric}") > getattr(self, f"warning_{metric}"):
                raise ValueError(f"critical_{metric} may not be above warning_{metric}")
        for metric in ("swap_percent", "compressor_percent"):
            if getattr(self, f"critical_{metric}") < getattr(self, f"warning_{metric}"):
                raise ValueError(f"critical_{metric} may not be below warning_{metric}")
        if 0 < self.scope_limit_percent < 100:
            raise ValueError("scope_limit_percent has to be 0 or at least 100")
        return self

    def names(self, kind: TreeKind) -> tuple[str, ...]:
        """The programs that make a tree of this kind."""
        if kind is TreeKind.OTHER:
            return ()
        return cast(tuple[str, ...], getattr(self, f"{kind.value}_names"))


GuardSettingsChange: Final[type[StrictModel]] = create_model(
    "GuardSettingsChange",
    __base__=StrictModel,
    __doc__="Body of ``POST /settings/guard``. What is left out stays as it is; ``null`` goes "
    "back to the configuration file or the default.",
    **cast(Any, {name: (each.annotation, None) for name, each in SETTINGS.items()}),
)


class GuardBook(Book[GuardSettings, StrictModel]):
    """The book of ``[guard]``."""

    file_name = FILE_NAME
    change_model = GuardSettingsChange
    temporary_prefix = ".guard-"

    def __init__(self, configured: GuardSettings, state_dir: Path) -> None:
        try:
            super().__init__(configured, state_dir)
        except ValidationError:
            self._saved, self.current = {}, configured
            self.problem = "the saved settings do not fit together"

    def change(self, change: StrictModel) -> GuardSettings:
        try:
            return super().change(change)
        except ValidationError as exc:
            told = exc.errors()[0]["msg"].removeprefix("Value error, ")
            raise ConflictingSettings(told) from None
