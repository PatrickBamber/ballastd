"""The settings of jobs, the commands that ``ballast reserve SIZE -- COMMAND`` runs.

They give way to everything else in two ways. Their processor time has a low priority: nothing
is capped and nothing waits for it. And a job waits until its memory is free, instead of having
a workload stopped for it. ``[jobs]`` in the configuration file; changes are kept in
``<state_dir>/jobs.json``.
"""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import Field, ValidationInfo, field_validator
from pydantic.types import Strict

from ballastd.autosettings import Setting
from ballastd.strict import StrictModel

__all__ = ["FILE_NAME", "JOB_SETTINGS", "JobSettings", "JobSettingsChange"]

FILE_NAME: Final = "jobs.json"

JOB_SETTINGS: Final = {
    each.name: each
    for each in (
        Setting(
            "cpu_weight",
            "Share of the processor",
            "On Linux: the weight of a job when the processor is busy. Everything else has 100, "
            "so 100 turns this off. Alone, a job still gets the whole processor.",
            "count",
            35,
            1,
            100,
        ),
        Setting(
            "nice",
            "Nice value",
            "How far a job steps back behind other programs, on Linux and macOS. 0 turns this off, "
            "on a Mac with the milder level too.",
            "count",
            19,
            0,
            19,
        ),
        Setting(
            "macos_background",
            "Background on a Mac",
            "Runs a job on the efficiency cores and slows its disk access. It takes much longer "
            "then, also on an idle Mac. Off: a milder level that uses every core and goes after "
            "other work.",
            "switch",
            True,
            False,
            True,
        ),
        Setting(
            "memory_wait_s",
            "Wait for memory",
            "How long a job waits until its memory is free. 0: it gives up at once.",
            "seconds",
            600.0,
            0.0,
            86400.0,
        ),
        Setting(
            "may_stop_workloads",
            "A job may stop workloads",
            "Stops workloads of lower priority to make room for a job, instead of waiting.",
            "switch",
            False,
            False,
            True,
        ),
    )
}


def _range(name: str) -> object:
    each = JOB_SETTINGS[name]
    return Field(ge=each.low, le=each.high, description=each.help)


class JobSettings(StrictModel):
    """``[jobs]``. All values, checked."""

    cpu_weight: Annotated[int, Strict()] = 35
    nice: Annotated[int, Strict()] = 19
    macos_background: Annotated[bool, Strict()] = True
    memory_wait_s: Annotated[float, Strict()] = 600.0
    may_stop_workloads: Annotated[bool, Strict()] = False

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return JOB_SETTINGS[str(info.field_name)].check(value)


class JobSettingsChange(StrictModel):
    """Body of ``POST /jobs/settings``. What is left out stays as it is; ``null`` goes back to the
    configuration file or the default."""

    cpu_weight: Annotated[int, _range("cpu_weight")] | None = None
    nice: Annotated[int, _range("nice")] | None = None
    macos_background: (
        Annotated[bool, Field(description=JOB_SETTINGS["macos_background"].help)] | None
    ) = None
    memory_wait_s: Annotated[float, _range("memory_wait_s")] | None = None
    may_stop_workloads: (
        Annotated[bool, Field(description=JOB_SETTINGS["may_stop_workloads"].help)] | None
    ) = None

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return None if value is None else JOB_SETTINGS[str(info.field_name)].check(value)
