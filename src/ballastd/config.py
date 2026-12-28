"""Daemon configuration (TOML), validated strictly: unknown keys are errors."""

from __future__ import annotations

import tomllib
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, StrictBool, field_validator, model_validator
from pydantic.types import Strict

from ballastd import hostos
from ballastd.advancedsettings import AdvancedSettings
from ballastd.api.auth import Origin
from ballastd.autosettings import AutoSettings
from ballastd.errors import ConfigError
from ballastd.guard.settings import GuardSettings
from ballastd.idlepolicy import PolicyName
from ballastd.lease import CgroupPath
from ballastd.ownership import OwnershipSettings
from ballastd.strict import (
    FrozenMap,
    Identifier,
    PositiveSeconds,
    SafeText,
    StrictModel,
    require_sequence,
)
from ballastd.topology import Topology
from ballastd.usage import USES_KEPT
from ballastd.workload import WorkloadSpec

__all__ = [
    "DEFAULT_PORT",
    "ApiConfig",
    "DaemonConfig",
    "DaemonOptions",
    "DriverKind",
    "WorkloadPolicyConfig",
    "concrete_cgroup_parent",
    "load_config",
    "windows_problem",
]

DEFAULT_PORT = 7433


class ApiConfig(StrictModel):
    host: SafeText = "127.0.0.1"
    """Bind address. Loopback by default; any other address is an explicit operator choice."""
    port: Annotated[int, Strict(), Field(ge=1, le=65535)] = DEFAULT_PORT
    uds: SafeText | None = None
    """Optional Unix domain socket path, served in addition to TCP (mode 0600)."""
    allowed_origins: Annotated[tuple[SafeText, ...], BeforeValidator(require_sequence)] = ()
    """Further web origins (``https://ballast.example``) whose pages may change something,
    such as a reverse proxy that rewrites ``Host``. Needs bearer tokens, which every request
    still has to carry. The daemon's own address needs no entry."""

    links_dir: SafeText | None = None
    """Private directory for the keys and grants of linked machines. Default: ``links`` next to
    the configuration file, made when the first machine is linked."""
    links: Annotated[bool, Strict()] = True
    """``false``: this daemon neither shows other machines nor lets another one in."""

    @field_validator("allowed_origins")
    @classmethod
    def _exact_origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        for origin in origins:
            if Origin.parse(origin) is None:
                raise ValueError(
                    f"{origin!r} is not an origin: write http(s)://host[:port] without a path, "
                    "wildcard or trailing slash"
                )
        return origins

    @property
    def origins(self) -> frozenset[Origin]:
        return frozenset(o for o in map(Origin.parse, self.allowed_origins) if o is not None)

    @field_validator("host")
    @classmethod
    def _no_whitespace(cls, host: str) -> str:
        if host != host.strip() or " " in host:
            raise ValueError("host must not contain whitespace")
        return host


DriverKind = Literal["process", "demo", "fake"]
"""``process``: real argv processes in delegated cgroup v2 scopes, or in
process groups of their own on macOS and Job Objects on Windows (production).
``demo``: real argv child processes without cgroups and synthetic, constant pool
availability (development and end-to-end verification only).
``fake``: nothing is ever spawned (in-memory driver; tests and dry demos)."""


class DaemonOptions(StrictModel):
    display_name: Annotated[SafeText, Field(max_length=64)] | None = None
    """Machine label in the dashboard and tray. Defaults to the daemon's hostname."""
    driver: DriverKind = "process"
    cgroup_parent: Literal["auto"] | CgroupPath = "/ballast"
    """Delegated cgroup v2 subtree the ``process`` driver creates workload scopes in.

    ``"auto"``: ``<own delegated cgroup>/workloads``, resolved when the daemon
    starts (see :mod:`ballastd.delegation`); requires a ``Delegate=yes`` unit.
    Ignored on macOS, which has no cgroups."""
    sweep_interval_s: Annotated[PositiveSeconds, Field(le=3600)] = 2.0
    """Background probe sweep period (feeds ``/ready`` and headroom). Can be changed while the
    daemon runs: it is also the setting ``sweep_interval_s`` of ``[advanced]``."""
    reap_interval_s: PositiveSeconds = 5.0
    """Idle/TTL/orphan reaper period."""
    admission_timeout_s: PositiveSeconds = 120.0
    eviction_cooldown_s: Annotated[float, Strict(), Field(ge=0, le=86400, allow_inf_nan=False)] = (
        60.0
    )
    """For this long after its own eviction a workload starts only if it fits without evicting
    another. Doubles with each eviction in a row, up to 15 minutes. ``0.0`` turns it off."""
    idle_after_s: PositiveSeconds = 900.0
    """A workload whose server reports no use for this long is idle."""
    optimise_policy: PolicyName = "recent-use"
    """Which idle workloads ``ballast optimise`` offers. ``"off"``: none."""
    psi_guard: StrictBool = True
    """Block admissions while PSI/refault signals show thrashing (``process`` driver on
    Linux only: macOS and Windows have no PSI)."""


class WorkloadPolicyConfig(StrictModel):
    priority: Annotated[int, Strict(), Field(ge=-1000, le=1000)] = 0
    """Lower priorities are evicted first. A workload never evicts one of a strictly higher
    priority; a reservation counts as priority 0."""
    evictable: StrictBool = True
    reclaim_idle: StrictBool = True
    """``ballast optimise`` offers to stop it while it is idle, although somebody holds its
    lease. ``false`` pins it: optimise leaves it, but an admission may still evict it."""
    idle_after_s: PositiveSeconds | None = None
    """Overrides ``daemon.idle_after_s``."""
    recent_uses: Annotated[int, Strict(), Field(ge=0, le=USES_KEPT)] = 3
    """Used this often within ``recent_within_s``, it is recently active, and optimise does
    not offer it. ``0``: offer it as soon as it is idle."""
    recent_within_s: PositiveSeconds = 3600.0


class DaemonConfig(StrictModel):
    state_dir: SafeText
    """Directory holding ``ballastd.db``. :func:`load_config` resolves a relative
    path against the directory containing the config file."""
    api: ApiConfig = Field(default_factory=ApiConfig)
    daemon: DaemonOptions = Field(default_factory=DaemonOptions)
    auto_optimise: AutoSettings = Field(default_factory=AutoSettings)
    ownership: OwnershipSettings = Field(default_factory=OwnershipSettings)
    advanced: AdvancedSettings = Field(default_factory=AdvancedSettings)
    guard: GuardSettings = Field(default_factory=GuardSettings)
    topology: Topology
    workloads: Annotated[tuple[WorkloadSpec, ...], BeforeValidator(require_sequence)] = ()
    policies: FrozenMap[Identifier, WorkloadPolicyConfig] = Field(default_factory=dict)
    """Eviction policy per workload name."""

    @model_validator(mode="after")
    def _one_sweep_interval(self) -> Self:
        """The one that is given stands in both sections, so a copy of this model is valid too."""
        name = "sweep_interval_s"
        daemon, advanced = (name in part.model_fields_set for part in (self.daemon, self.advanced))
        old, new = self.daemon.sweep_interval_s, self.advanced.sweep_interval_s
        if daemon and advanced and old != new:
            raise ValueError(f"{name} differs in [daemon] and [advanced]: keep one of them")
        if daemon and not advanced:
            update = self.advanced.model_copy(update={name: old})
            object.__setattr__(self, "advanced", update)
        elif advanced and not daemon:
            object.__setattr__(self, "daemon", self.daemon.model_copy(update={name: new}))
        return self

    @model_validator(mode="after")
    def _workloads_fit_topology(self) -> Self:
        names = [w.name for w in self.workloads]
        if len(set(names)) != len(names):
            raise ValueError("workload names must be unique")
        groups = [w.placement_group for w in self.workloads if w.placement_group is not None]
        if len(groups) != len(set(groups)):
            raise ValueError("placement groups must be unique on each machine")
        known = set(self.topology.domain_ids)
        for w in self.workloads:
            if w.placement_targets is not None and w.placement_group is None:
                raise ValueError("placement_targets requires a placement_group")
            unknown = sorted(set(w.charges) - known)
            if unknown:
                raise ValueError(f"workload {w.name!r} charges unknown domains {unknown}")
            for pool_id, total in self.topology.aggregate_by_pool(w.charges).items():
                pool = self.topology.pool(pool_id)
                if total > pool.capacity_bytes - pool.floor_bytes:
                    raise ValueError(
                        f"workload {w.name!r} charges {total} bytes on pool {pool_id!r}, "
                        "more than capacity minus floor"
                    )
            if strangers := sorted(set(w.depends_on) - set(names)):
                raise ValueError(f"workload {w.name!r} depends on unknown workloads {strangers}")
        try:
            TopologicalSorter({w.name: w.depends_on for w in self.workloads}).prepare()
        except CycleError as exc:
            raise ValueError(
                f"depends_on goes round in a circle: {' -> '.join(exc.args[1])}"
            ) from None
        unknown_policies = sorted(set(self.policies) - set(names))
        if unknown_policies:
            raise ValueError(f"policies name unknown workloads {unknown_policies}")
        return self


def concrete_cgroup_parent(options: DaemonOptions) -> str:
    """The configured cgroup parent, which must already be resolved (not ``"auto"``)."""
    if options.cgroup_parent == "auto":
        raise ConfigError("cgroup_parent 'auto' must be resolved before the runtime starts")
    return options.cgroup_parent


def windows_problem(config: DaemonConfig, driver: DriverKind) -> str | None:
    """Why a daemon on Windows cannot serve this config with ``driver``, if it cannot."""
    if driver == "demo":
        return "the 'demo' driver needs Linux; use 'process' or 'fake'"
    if driver == "process" and hostos.is_packaged_windows_python():
        return hostos.PACKAGED_PYTHON_PROBLEM
    if config.api.uds is not None:
        return "[api] uds: Unix sockets are not supported on Windows; use TCP"
    containers = sorted(w.name for w in config.workloads if w.driver == "docker")
    if driver == "process" and containers:
        return f"workload(s) {', '.join(containers)}: driver = 'docker' needs a Linux host"
    return None


def links_directory(config: DaemonConfig, path: Path) -> Path | None:
    """Where the links of the daemon with this configuration file are, unless it has none."""
    if not config.api.links:
        return None
    return Path(config.api.links_dir or path.parent.resolve() / "links")


def load_config(path: Path) -> DaemonConfig:
    """Read, parse and strictly validate a TOML config file.

    Raises :class:`~ballastd.errors.ConfigError` if the file cannot be read or
    decoded, and :class:`pydantic.ValidationError` if its content is invalid.
    A relative ``state_dir`` or ``links_dir`` is resolved against the config file's directory.
    """
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (
        OSError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        RecursionError,
        ValueError,
    ) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    config = DaemonConfig.model_validate(data)
    base = path.parent.resolve()
    given = config.model_dump(exclude_unset=True)
    api = given.get("api", {})
    if config.api.links_dir is not None:
        api["links_dir"] = str((base / config.api.links_dir).absolute())
    state_dir = str((base / config.state_dir).absolute())
    paths = {"state_dir": state_dir, **({"api": api} if api else {})}
    return DaemonConfig.model_validate({**given, **paths})
