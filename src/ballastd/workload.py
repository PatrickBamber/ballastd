"""Workload specifications: how to launch a workload and what memory it charges."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import (
    BeforeValidator,
    Field,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from ballastd.hostos import is_windows
from ballastd.metrics import MetricsSource
from ballastd.readiness import ReadinessProbe
from ballastd.strict import (
    ByteCount,
    FrozenMap,
    Identifier,
    NonEmptyFrozenMap,
    NonEmptyStr,
    PositiveSeconds,
    SafeText,
    StrictModel,
    require_sequence,
)

__all__ = ["LaunchSpec", "WorkloadDriver", "WorkloadSpec", "validate_docker_args"]

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: How one workload is started under the daemon's ``process`` driver:
#: ``process``: a native argv process in its own delegated cgroup scope;
#: ``docker``: ``docker run`` of a container (``argv[0]`` is the image) whose
#: memory is accounted from the container's own cgroup.
WorkloadDriver = Literal["process", "docker"]

#: ``docker run`` flags whose effect ballastd owns: the container's name, its
#: ``ballastd.*`` labels, its cgroup placement (outside the delegated subtree)
#: and its lifecycle (detached, never auto-removed or restarted behind the
#: ledger's back).
_DOCKER_OWNED_FLAGS = frozenset(
    {"--name", "--detach", "--rm", "--restart", "--label-file", "--cgroup-parent"}
)
#: Short ``docker run`` flags that take a value (the rest of a cluster is that value).
_DOCKER_SHORT_VALUED = frozenset("aceGhlmpuvw")
_LABEL_PREFIX = "ballastd."


def validate_docker_args(args: tuple[str, ...]) -> tuple[str, ...]:
    """Reject ``docker run`` options that would undermine ballastd's ownership.

    Raises :class:`ValueError` for NUL bytes, a ``--`` separator (ballastd puts
    its own before the image), ``--name``, ``-d``/``--detach``, ``--rm``,
    ``--restart``, ``--label-file``, ``--cgroup-parent`` and any ``ballastd.*``
    label, in every spelling (``--flag=value``, ``-l value``, ``-lvalue``,
    ``-l=value`` and clusters such as ``-itd``).

    Every token starting with ``-`` is checked as a flag. The only token
    skipped as a value is the one after a bare ``-l``/``--label``, and that one
    may not start with ``-``: whatever docker makes of an argument this
    validator reads as a value, it cannot be a flag. (The reverse, a value
    read here as a flag, only rejects more.) The driver also verifies the
    created container's name, label, cgroup and lifecycle after launch.
    """
    label_next = False
    for arg in args:
        if "\x00" in arg:
            raise ValueError("docker_args entries must not contain NUL bytes")
        if label_next:
            label_next = False
            if arg.startswith("-"):
                raise ValueError(f"docker_args label value must not start with '-': {arg!r}")
            _check_label(arg)
        elif arg == "--":
            raise ValueError("docker_args must not contain '--' (ballastd adds it before argv)")
        elif arg.startswith("--"):
            label_next = _check_long_flag(arg)
        elif arg.startswith("-"):
            label_next = _check_short_flags(arg)
    if label_next:
        raise ValueError("docker_args ends with a label flag that has no value")
    return args


def _check_long_flag(arg: str) -> bool:
    """Check ``--flag[=value]``; ``True`` iff the next argument is a label."""
    flag, eq, value = arg.partition("=")
    if flag in _DOCKER_OWNED_FLAGS:
        raise ValueError(f"docker_args must not set {flag}: ballastd owns it")
    if flag != "--label":
        return False
    if eq:
        _check_label(value)
        return False
    return True


def _check_short_flags(arg: str) -> bool:
    """Check a short-flag cluster (``-it``, ``-p8000:8000``); ``True`` iff a label follows."""
    for index, flag in enumerate(arg[1:], start=2):
        if flag == "d":
            raise ValueError("docker_args must not set -d: ballastd owns it")
        if flag in _DOCKER_SHORT_VALUED:
            inline = arg[index:]
            if flag != "l":
                return False
            if inline:  # ``-lvalue`` or ``-l=value``: ``=`` consumes the value, even if empty
                _check_label(inline.removeprefix("="))
                return False
            return True
    return False


def _check_label(label: str) -> None:
    if label.startswith(_LABEL_PREFIX):
        raise ValueError(f"docker_args must not set {_LABEL_PREFIX}* labels: ballastd owns them")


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
    driver: WorkloadDriver = "process"
    """Set from :attr:`WorkloadSpec.driver`, so the launching driver sees it."""
    docker_args: Annotated[tuple[NonEmptyStr, ...], BeforeValidator(require_sequence)] = ()
    """``docker run`` options placed before the image (``driver = "docker"`` only)."""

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
        if not (PureWindowsPath(cwd).is_absolute() if is_windows() else cwd.startswith("/")):
            raise ValueError("cwd must be an absolute path")
        if any(ord(c) < 0x20 or c == "\x7f" for c in cwd):
            raise ValueError("cwd must not contain NUL or control characters")
        return cwd

    @field_validator("docker_args")
    @classmethod
    def _valid_docker_args(cls, args: tuple[str, ...]) -> tuple[str, ...]:
        return validate_docker_args(args)

    @model_validator(mode="after")
    def _docker_args_need_docker(self) -> Self:
        if self.docker_args and self.driver != "docker":
            raise ValueError('docker_args requires driver = "docker"')
        return self


TargetFingerprint = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-f0-9]{64}$")]


class WorkloadSpec(StrictModel):
    """A declarative workload profile from configuration."""

    name: Identifier
    placement_group: Identifier | None = None
    """Explicitly equivalent profiles on different machines share this identifier."""
    placement_targets: (
        Annotated[tuple[TargetFingerprint, ...], BeforeValidator(require_sequence)] | None
    ) = None
    """Allowed alternative target fingerprints. An empty list keeps launches here."""
    description: Annotated[SafeText, StringConstraints(max_length=200)] | None = None
    """What it is, in a sentence. For people only: shown in the web GUI."""
    driver: WorkloadDriver = "process"
    """``process`` (native, default) or ``docker`` (``launch.argv[0]`` is the image)."""
    launch: LaunchSpec
    charges: NonEmptyFrozenMap[Identifier, ByteCount]
    """Declared peak memory per memory domain, in bytes (or IEC strings such as ``"16GiB"``)."""
    startup_timeout_s: PositiveSeconds = 300.0
    stop_grace_s: PositiveSeconds = 30.0
    ttl_s: PositiveSeconds | None = None
    idle_ttl_s: PositiveSeconds | None = None
    readiness: ReadinessProbe | None = None
    """Optional HTTP/TCP probe (``[workloads.readiness]``): the workload stays
    ``starting`` until it passes, and fails at ``startup_timeout_s`` if it never does.
    Without one, a launched process that stays alive is ``running`` at once."""
    depends_on: Annotated[tuple[Identifier, ...], BeforeValidator(require_sequence)] = ()
    """Names of workloads this one uses. For people only: shown as a graph, and named in a
    warning before one of them is stopped. Nothing is started, stopped or kept because of it."""
    metrics: MetricsSource | None = None
    """Optional: where the web GUI reads live figures (``[workloads.metrics]``)."""

    @model_validator(mode="before")
    @classmethod
    def _launch_inherits_driver(cls, data: object) -> object:
        """Hand the workload's ``driver`` to its launch spec (one source of truth)."""
        if not isinstance(data, Mapping):
            return data
        driver = data.get("driver", "process")
        launch = data.get("launch")
        if isinstance(launch, LaunchSpec) and "driver" not in launch.model_fields_set:
            launch = LaunchSpec.model_validate({**launch.model_dump(), "driver": driver})
        elif isinstance(launch, Mapping) and "driver" not in launch:
            launch = {**launch, "driver": driver}
        return {**data, "launch": launch}

    @model_validator(mode="after")
    def _driver_matches_launch(self) -> Self:
        if self.launch.driver != self.driver:
            raise ValueError("launch.driver must match the workload's driver")
        return self

    @model_validator(mode="after")
    def _probe_fits_startup(self) -> Self:
        probe = self.readiness
        if probe is not None and max(probe.interval_s, probe.timeout_s) >= self.startup_timeout_s:
            raise ValueError(
                "readiness interval_s and timeout_s must be shorter than startup_timeout_s"
            )
        return self
