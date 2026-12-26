"""``[advanced]``: whether admissions respect the commit limit of the system, and how much of
it they leave free.

The commit limit (RAM plus page files) exists on Windows only; elsewhere these settings have
nothing to act on. Each value comes from the first of these that names it: a change that a
person made while the daemon ran (kept in ``<state_dir>/advanced.json``), ``[advanced]`` in
the configuration file, the default.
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
    )
}


class AdvancedSettings(StrictModel):
    """``[advanced]``. All values, checked."""

    commit_guard: Annotated[bool, Strict()] = True
    commit_floor_bytes: Annotated[int, Strict()] = 2**30

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> object:
        return SETTINGS[str(info.field_name)].check(value)

    def commit(self, *, host_limited: bool) -> CommitGuard:
        """``host_limited``: the platform has a commit limit, which the settings do not know."""
        return CommitGuard(self.commit_guard, self.commit_floor_bytes, host_limited)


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

    @field_validator("*", mode="before")
    @classmethod
    def _allowed(cls, value: object, info: ValidationInfo) -> Value | None:
        return None if value is None else SETTINGS[str(info.field_name)].check(value)


class AdvancedBook(Book[AdvancedSettings, AdvancedSettingsChange]):
    """The book of ``[advanced]``."""

    file_name = FILE_NAME
    change_model = AdvancedSettingsChange
    temporary_prefix = ".advanced-"
