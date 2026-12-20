"""Workload specifications: how to launch a workload and what memory it charges."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated

from pydantic import BeforeValidator, Field, StrictStr, field_validator

from ballastd.strict import (
    ByteCount,
    FrozenMap,
    Identifier,
    NonEmptyFrozenMap,
    NonEmptyStr,
    PositiveSeconds,
    StrictModel,
    require_sequence,
)

__all__ = ["LaunchSpec", "WorkloadSpec"]

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _argv(value: object) -> object:
    if isinstance(value, str):
        raise ValueError(
            "argv must be a list of arguments; shell command strings are not supported"
        )
    return require_sequence(value)


class LaunchSpec(StrictModel):
    """argv-only process launch. There is deliberately no shell mode."""

    argv: Annotated[Annotated[tuple[NonEmptyStr, ...], Field(min_length=1)], BeforeValidator(_argv)]
    env: FrozenMap[NonEmptyStr, StrictStr] = Field(default_factory=dict)
    """Extra environment variables layered over the daemon's minimal base environment."""
    cwd: NonEmptyStr | None = None

    @field_validator("argv")
    @classmethod
    def _no_nul(cls, argv: tuple[str, ...]) -> tuple[str, ...]:
        if any("\x00" in a for a in argv):
            raise ValueError("argv entries must not contain NUL bytes")
        return argv

    @field_validator("env")
    @classmethod
    def _valid_env(cls, env: Mapping[str, str]) -> Mapping[str, str]:
        for key, val in env.items():
            if not _ENV_NAME_RE.fullmatch(key):
                raise ValueError(f"invalid environment variable name {key!r}")
            if "\x00" in val:
                raise ValueError(f"environment value for {key!r} contains a NUL byte")
        return env

    @field_validator("cwd")
    @classmethod
    def _absolute_cwd(cls, cwd: str | None) -> str | None:
        if cwd is None:
            return None
        if not cwd.startswith("/"):
            raise ValueError("cwd must be an absolute path")
        if any(ord(c) < 0x20 or c == "\x7f" for c in cwd):
            raise ValueError("cwd must not contain NUL or control characters")
        return cwd


class WorkloadSpec(StrictModel):
    """A declarative workload profile from configuration."""

    name: Identifier
    launch: LaunchSpec
    charges: NonEmptyFrozenMap[Identifier, ByteCount]
    """Declared peak memory per memory domain, in bytes (or IEC strings such as ``"16GiB"``)."""
    startup_timeout_s: PositiveSeconds = 300.0
    stop_grace_s: PositiveSeconds = 30.0
    ttl_s: PositiveSeconds | None = None
    idle_ttl_s: PositiveSeconds | None = None
