"""Daemon configuration (TOML), validated strictly: unknown keys are errors."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, model_validator
from pydantic.types import Strict

from ballastd.strict import NonEmptyStr, StrictModel, require_sequence
from ballastd.topology import Topology
from ballastd.workload import WorkloadSpec

__all__ = ["DEFAULT_PORT", "ApiConfig", "DaemonConfig", "load_config"]

DEFAULT_PORT = 7433


class ApiConfig(StrictModel):
    host: NonEmptyStr = "127.0.0.1"
    """Bind address. Loopback by default; any other address is an explicit operator choice."""
    port: Annotated[int, Strict(), Field(ge=1, le=65535)] = DEFAULT_PORT


class DaemonConfig(StrictModel):
    state_dir: NonEmptyStr
    """Directory holding ``ballastd.db``. Relative paths resolve against the config file."""
    api: ApiConfig = Field(default_factory=ApiConfig)
    topology: Topology
    workloads: Annotated[tuple[WorkloadSpec, ...], BeforeValidator(require_sequence)] = ()

    @model_validator(mode="after")
    def _workloads_fit_topology(self) -> Self:
        names = [w.name for w in self.workloads]
        if len(set(names)) != len(names):
            raise ValueError("workload names must be unique")
        known = set(self.topology.domain_ids)
        for w in self.workloads:
            unknown = sorted(set(w.charges) - known)
            if unknown:
                raise ValueError(f"workload {w.name!r} charges unknown domains {unknown}")
        return self


def load_config(path: Path) -> DaemonConfig:
    """Parse and strictly validate a TOML config file.

    Raises :class:`tomllib.TOMLDecodeError` or :class:`pydantic.ValidationError`.
    """
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return DaemonConfig.model_validate(data)
