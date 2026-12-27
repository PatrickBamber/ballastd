"""``[advanced]``: whether admissions respect the commit limit of the system, how much of it
they leave free, and in which order waiting work gets its turn.

The commit limit (RAM plus page files) exists on Windows only; elsewhere its two settings have
nothing to act on. The order of the queue (:mod:`ballastd.queuepolicy`) is the same everywhere.
Each value comes from the first of these that names it: a change that a person made while the
daemon ran (kept in ``<state_dir>/advanced.json``), ``[advanced]`` in the configuration file, the
default.
"""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import Field, ValidationInfo, field_validator
from pydantic.types import Strict

from ballastd.autosettings import Book, Setting, Value
from ballastd.ledger import CommitGuard
from ballastd.queuepolicy import DEFAULT_POLICY, POLICIES, Rules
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
            "queue_policy",
            "Order of waiting work",
            "Who goes first when several wait: "
            + "; ".join(f"{each.name}: {each.summary}" for each in POLICIES.values())
            + ".",
            "choice",
            DEFAULT_POLICY,
            choices=tuple(POLICIES),
        ),
        Setting(
            "queue_ageing_s",
            "Nobody waits for ever",
            "Under an order, whoever has waited this long goes ahead of all that waited less. "
            "0 turns it off.",
            "seconds",
            30.0,
            0.0,
            86400.0,
        ),
        Setting(
            "queue_backfill",
            "Let small work pass",
            "Under an order, work that fits now may pass work that is ahead of it and does not "
            "fit. Work that has waited for queue_ageing_s is never passed.",
            "switch",
            False,
            False,
            True,
        ),
    )
}


class AdvancedSettings(StrictModel):
    """``[advanced]``. All values, checked."""

    commit_guard: Annotated[bool, Strict()] = True
    commit_floor_bytes: Annotated[int, Strict()] = 2**30
    queue_policy: Annotated[str, Strict()] = DEFAULT_POLICY
    queue_ageing_s: Annotated[float, Strict()] = 30.0
    queue_backfill: Annotated[bool, Strict()] = False

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return SETTINGS[str(info.field_name)].check(value)

    def commit(self) -> CommitGuard:
        return CommitGuard(self.commit_guard, self.commit_floor_bytes)

    def queue(self) -> Rules:
        return Rules(self.queue_policy, self.queue_ageing_s, self.queue_backfill)


class AdvancedSettingsChange(StrictModel):
    """Body of ``POST /settings/advanced``. What is left out stays as it is; ``null`` goes back
    to the configuration file or the default."""

    commit_guard: (
        Annotated[bool, Field(description=SETTINGS["commit_guard"].help), Strict()] | None
    ) = None
    commit_floor_bytes: (
        Annotated[
            int,
            Field(
                ge=SETTINGS["commit_floor_bytes"].low,
                le=SETTINGS["commit_floor_bytes"].high,
                description=SETTINGS["commit_floor_bytes"].help,
            ),
        ]
        | None
    ) = None
    queue_policy: (
        Annotated[
            str,
            Field(
                description=SETTINGS["queue_policy"].help,
                json_schema_extra={"enum": [*SETTINGS["queue_policy"].choices]},
            ),
            Strict(),
        ]
        | None
    ) = None
    queue_ageing_s: (
        Annotated[
            float,
            Field(
                ge=SETTINGS["queue_ageing_s"].low,
                le=SETTINGS["queue_ageing_s"].high,
                description=SETTINGS["queue_ageing_s"].help,
            ),
        ]
        | None
    ) = None
    queue_backfill: (
        Annotated[bool, Field(description=SETTINGS["queue_backfill"].help), Strict()] | None
    ) = None

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> Value | None:
        return None if value is None else SETTINGS[str(info.field_name)].check(value)


class AdvancedBook(Book[AdvancedSettings, AdvancedSettingsChange]):
    """The book of ``[advanced]``."""

    file_name = FILE_NAME
    change_model = AdvancedSettingsChange
    temporary_prefix = ".advanced-"
