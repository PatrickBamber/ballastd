"""The settings of Auto Optimise: when it acts, how often, and how long a plan is valid.

Each value comes from the first of these that names it: a change that a person made while the
daemon ran (kept in ``<state_dir>/auto-optimise.json``), ``[auto_optimise]`` in the configuration
file, the default. For ``idle_after_s``, ``recent_uses`` and ``recent_within_s`` a value that
``[policies.X]`` sets comes before all of these, and ``[daemon].idle_after_s`` may stand in for
the one of ``[auto_optimise]``.
Whether Auto Optimise is on is not a setting: that is off after each start.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, ClassVar, Final, Generic, Literal, TypeVar

from pydantic import ConfigDict, Field, ValidationError, ValidationInfo, field_validator
from pydantic.types import Strict

from ballastd.errors import SettingsNotSaved
from ballastd.strict import StrictModel
from ballastd.usage import USES_KEPT

__all__ = [
    "SETTINGS",
    "ActiveMode",
    "AutoSettings",
    "AutoSettingsChange",
    "Book",
    "Setting",
    "SettingsBook",
    "Source",
    "Value",
]

FILE_NAME: Final = "auto-optimise.json"

ActiveMode = Literal["balanced", "aggressive"]
Source = Literal["saved", "config", "default"]
Unit = Literal["percent", "seconds", "count", "switch", "bytes"]
Value = int | float


def _shown(value: Value) -> str:
    """An integer in full, as one from a file can be too large for a float."""
    return f"{value:g}" if isinstance(value, float) else str(value)


@dataclass(frozen=True, slots=True)
class Setting:
    """What a value may be, and how to say it to a person."""

    name: str
    label: str
    help: str
    unit: Unit
    default: Value
    low: Value
    high: Value

    def check(self, value: object) -> Value:
        """The value, or a :class:`ValueError` that says what is allowed."""
        if self.unit == "switch":
            if not isinstance(value, bool):
                raise ValueError("has to be true or false")
            return value
        whole = self.unit in ("count", "bytes")
        unit = {"percent": " percent", "seconds": " seconds", "bytes": " bytes"}.get(self.unit, "")
        kind = "whole number" if whole else "number"
        allowed = f"has to be a {kind} from {_shown(self.low)} to {_shown(self.high)}{unit}"
        if isinstance(value, bool) or not isinstance(value, int if whole else int | float):
            raise ValueError(allowed)
        if not self.low <= value <= self.high:
            raise ValueError(f"{allowed}, not {_shown(value)}")
        return value


SETTINGS: Final = {
    each.name: each
    for each in (
        Setting(
            "balanced_room_percent",
            "Balanced: act below",
            "Room for new work, as a share of the memory. Below it, Balanced may stop idle work.",
            "percent",
            10.0,
            0.5,
            50.0,
        ),
        Setting(
            "balanced_pressure_s",
            "Balanced: wait first",
            "The room has to stay that low for this long, without a break.",
            "seconds",
            45.0,
            5.0,
            3600.0,
        ),
        Setting(
            "aggressive_room_percent",
            "Aggressive: act below",
            "The same share for Aggressive.",
            "percent",
            20.0,
            0.5,
            50.0,
        ),
        Setting(
            "aggressive_pressure_s",
            "Aggressive: wait first",
            "The same time for Aggressive.",
            "seconds",
            15.0,
            5.0,
            3600.0,
        ),
        Setting(
            "cooldown_s",
            "Pause between stops",
            "After it stopped something, it stops nothing more for this long.",
            "seconds",
            120.0,
            10.0,
            86400.0,
        ),
        Setting(
            "stops_per_pass",
            "Stops in a row",
            "How many workloads it may stop before that pause. It stops the next one only after "
            "the memory of the last one is free and the room is still too low.",
            "count",
            1,
            1,
            10,
        ),
        Setting(
            "protect_recent_s",
            "Protect after use",
            "It never stops a workload that was used within this time. 0 leaves it to idle_after_s "
            "and to what was used several times lately.",
            "seconds",
            0.0,
            0.0,
            86400.0,
        ),
        Setting(
            "plan_lifetime_s",
            "A plan stays valid",
            "How long you can confirm what the Optimise button proposes.",
            "seconds",
            300.0,
            30.0,
            3600.0,
        ),
        Setting(
            "answer_timeout_s",
            "Wait for a server",
            "How long a model server may take to say whether it is in use. If it takes longer, its "
            "use is not known, and it is not stopped.",
            "seconds",
            1.5,
            0.2,
            10.0,
        ),
        Setting(
            "shadow",
            "Shadow mode",
            "Writes down what Auto Optimise would stop, and whether that was needed again soon. It "
            "never stops anything itself, and also runs while Auto Optimise is off.",
            "switch",
            False,
            False,
            True,
        ),
        Setting(
            "shadow_room_percent",
            "Careful acts below",
            "Shadow mode compares your settings with a careful one. It acts below this room.",
            "percent",
            3.0,
            0.5,
            50.0,
        ),
        Setting(
            "shadow_pressure_s",
            "Careful waits",
            "How long the room has to stay that low for the careful one.",
            "seconds",
            15.0,
            5.0,
            3600.0,
        ),
        Setting(
            "shadow_cooldown_s",
            "Careful pauses",
            "The pause of the careful one after a stop.",
            "seconds",
            30.0,
            10.0,
            86400.0,
        ),
        Setting(
            "shadow_protect_recent_s",
            "Careful protects after use",
            "The careful one never stops what was used within this time.",
            "seconds",
            0.0,
            0.0,
            86400.0,
        ),
        Setting(
            "idle_after_s",
            "Idle after",
            "A workload whose server reports no use for this long is idle. The policy of one "
            "workload can say otherwise.",
            "seconds",
            900.0,
            1.0,
            604800.0,
        ),
        Setting(
            "recent_uses",
            "Used several times",
            "Used this often lately, a workload is not stopped although it is idle. 0 stops it as "
            "soon as it is idle.",
            "count",
            3,
            0,
            USES_KEPT,
        ),
        Setting(
            "recent_within_s",
            "Lately means within",
            "The time in which those uses are counted.",
            "seconds",
            3600.0,
            60.0,
            604800.0,
        ),
        Setting(
            "read_every_s",
            "Ask servers every",
            "The longest time between two readings of each model server. It reads more often if "
            "workloads count as idle sooner than four times this.",
            "seconds",
            15.0,
            1.0,
            30.0,
        ),
    )
}


def _range(name: str) -> object:
    return Field(ge=SETTINGS[name].low, le=SETTINGS[name].high, description=SETTINGS[name].help)


class AutoSettings(StrictModel):
    """``[auto_optimise]``. All values, checked."""

    model_config = ConfigDict(revalidate_instances="never")
    """A copy may hold an ``idle_after_s`` of ``[daemon]`` outside the range (``/status``)."""

    balanced_room_percent: Annotated[float, Strict()] = 10.0
    balanced_pressure_s: Annotated[float, Strict()] = 45.0
    aggressive_room_percent: Annotated[float, Strict()] = 20.0
    aggressive_pressure_s: Annotated[float, Strict()] = 15.0
    cooldown_s: Annotated[float, Strict()] = 120.0
    stops_per_pass: Annotated[int, Strict()] = 1
    protect_recent_s: Annotated[float, Strict()] = 0.0
    plan_lifetime_s: Annotated[float, Strict()] = 300.0
    answer_timeout_s: Annotated[float, Strict()] = 1.5
    shadow: Annotated[bool, Strict()] = False
    shadow_room_percent: Annotated[float, Strict()] = 3.0
    shadow_pressure_s: Annotated[float, Strict()] = 15.0
    shadow_cooldown_s: Annotated[float, Strict()] = 30.0
    shadow_protect_recent_s: Annotated[float, Strict()] = 0.0
    idle_after_s: Annotated[float, Strict()] = 900.0
    recent_uses: Annotated[int, Strict()] = 3
    recent_within_s: Annotated[float, Strict()] = 3600.0
    read_every_s: Annotated[float, Strict()] = 15.0

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return SETTINGS[str(info.field_name)].check(value)

    def room(self, mode: ActiveMode, capacity: int) -> int:
        """Below this many bytes of room, ``mode`` acts."""
        return capacity * round(self.percent(mode) * 1000) // 100_000

    def percent(self, mode: ActiveMode) -> float:
        return self.balanced_room_percent if mode == "balanced" else self.aggressive_room_percent

    def pressure_s(self, mode: ActiveMode) -> float:
        return self.balanced_pressure_s if mode == "balanced" else self.aggressive_pressure_s


class AutoSettingsChange(StrictModel):
    """Body of ``POST /optimise/settings``. What is left out stays as it is; ``null`` goes back
    to the configuration file or the default."""

    balanced_room_percent: Annotated[float, _range("balanced_room_percent")] | None = None
    balanced_pressure_s: Annotated[float, _range("balanced_pressure_s")] | None = None
    aggressive_room_percent: Annotated[float, _range("aggressive_room_percent")] | None = None
    aggressive_pressure_s: Annotated[float, _range("aggressive_pressure_s")] | None = None
    cooldown_s: Annotated[float, _range("cooldown_s")] | None = None
    stops_per_pass: Annotated[int, _range("stops_per_pass")] | None = None
    protect_recent_s: Annotated[float, _range("protect_recent_s")] | None = None
    plan_lifetime_s: Annotated[float, _range("plan_lifetime_s")] | None = None
    answer_timeout_s: Annotated[float, _range("answer_timeout_s")] | None = None
    shadow: Annotated[bool, Field(description=SETTINGS["shadow"].help)] | None = None
    shadow_room_percent: Annotated[float, _range("shadow_room_percent")] | None = None
    shadow_pressure_s: Annotated[float, _range("shadow_pressure_s")] | None = None
    shadow_cooldown_s: Annotated[float, _range("shadow_cooldown_s")] | None = None
    shadow_protect_recent_s: Annotated[float, _range("shadow_protect_recent_s")] | None = None
    idle_after_s: Annotated[float, _range("idle_after_s")] | None = None
    recent_uses: Annotated[int, _range("recent_uses")] | None = None
    recent_within_s: Annotated[float, _range("recent_within_s")] | None = None
    read_every_s: Annotated[float, _range("read_every_s")] | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return None if value is None else SETTINGS[str(info.field_name)].check(value)


def _read(path: Path, change_model: type[StrictModel]) -> tuple[dict[str, Value], str | None]:
    """The saved changes and, if they cannot be used, why. Then none of them counts."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return {}, f"the saved settings cannot be read ({type(exc).__name__})"
    try:
        change = change_model.model_validate(found)
    except ValidationError as exc:
        places = ", ".join(".".join(map(str, e["loc"])) or "the file" for e in exc.errors())
        return {}, f"the saved settings are not valid ({places})"
    return change.model_dump(exclude_unset=True, exclude_none=True), None


_Configured = TypeVar("_Configured", bound=StrictModel)
_Change = TypeVar("_Change", bound=StrictModel)


class Book(Generic[_Configured, _Change]):
    """The settings in force, where each comes from, and the file with the changes."""

    file_name: ClassVar[str]
    change_model: ClassVar[type[StrictModel]]
    temporary_prefix: ClassVar[str]

    def __init__(self, configured: _Configured, state_dir: Path) -> None:
        self.configured = configured
        self._path = state_dir / self.file_name
        self._saved, self.problem = _read(self._path, self.change_model)
        self.current = self._merge(self._saved)

    def _merge(self, saved: Mapping[str, Value]) -> _Configured:
        return type(self.configured).model_validate({**self.configured.model_dump(), **saved})

    def source(self, name: str) -> Source:
        if name in self._saved:
            return "saved"
        return "config" if name in self.configured.model_fields_set else "default"

    def change(self, change: _Change) -> _Configured:
        """Save first, then use: what is in force is also what the next start finds."""
        asked = change.model_dump(exclude_unset=True)
        saved = {k: v for k, v in {**self._saved, **asked}.items() if v is not None}
        merged = self._merge(saved)
        if saved != self._saved or self.problem is not None:
            self._write(saved)
        self._saved, self.current, self.problem = saved, merged, None
        return merged

    def _write(self, saved: Mapping[str, Value]) -> None:
        temporary: str | None = None
        try:
            if not saved:
                self._path.unlink(missing_ok=True)
                return
            descriptor, temporary = tempfile.mkstemp(
                dir=self._path.parent, prefix=self.temporary_prefix
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(saved, file, indent=2, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            Path(temporary).replace(self._path)
        except OSError as exc:
            if temporary is not None:
                with suppress(OSError):
                    Path(temporary).unlink(missing_ok=True)
            raise SettingsNotSaved(
                f"the settings could not be saved, so nothing changed ({type(exc).__name__})"
            ) from exc


class SettingsBook(Book[AutoSettings, AutoSettingsChange]):
    """The book of Auto Optimise."""

    file_name = FILE_NAME
    change_model = AutoSettingsChange
    temporary_prefix = ".auto-"

    def _merge(self, saved: Mapping[str, Value]) -> AutoSettings:
        """``saved`` is checked already. What the file has stays, also an ``idle_after_s`` of
        ``[daemon]`` that is outside the range of the setting."""
        return self.configured.model_copy(update=dict(saved))
