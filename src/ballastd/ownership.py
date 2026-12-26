"""Who a reservation is for: the claims of its caller, and how a client finds them.

``Reservation.owner`` is the key that renews and releases a reservation. By default it names a
short-lived process (``reserve-<pid>``), so it does not say which agent asked. An
:class:`OwnerIdentity` does: the agent's thread, its run, the job, the program.

All of it is a *claim*. The daemon checks its form and its length, keeps it and shows it, but never
decides anything about memory from it, and it gives nobody access to a reservation. It is not the
attribution (:mod:`ballastd.reservation`), which names the cgroup or process whose memory is
measured, and which the daemon verifies itself.

A client finds each claim in this order: what it was given, then ``BALLAST_OWNER_THREAD``,
``BALLAST_OWNER_RUN`` and ``BALLAST_OWNER_JOB``, then the variables that the settings name. A
launcher names the real program in ``BALLAST_OWNER_COMMAND``. Only
the program that asks can do that. The daemon never reads its own environment for it, as that
describes whoever started the daemon.

The settings come from a change made while the daemon ran (``<state_dir>/ownership.json``), else
``[ownership]`` in the configuration file, else the default.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self

from pydantic import Field, StringConstraints, ValidationError, model_validator
from pydantic.types import Strict, StrictBool

from ballastd.autosettings import Source, write_saved
from ballastd.lease import Pid
from ballastd.strict import StrictModel

__all__ = [
    "CLAIMS",
    "Claim",
    "ClaimSource",
    "Detected",
    "OwnerIdentity",
    "OwnershipBook",
    "OwnershipChange",
    "OwnershipSettings",
    "ProgramName",
    "detect",
    "program_name",
]

FILE_NAME: Final = "ownership.json"

Claim = Annotated[str, Strict(), StringConstraints(pattern=r"^[\x21-\x7e]{1,512}$")]
"""An identifier of another program: printable ASCII without spaces. Those of T3 Code are long and
contain ``%`` and ``:``."""

ProgramName = Annotated[
    str, Strict(), StringConstraints(pattern=r"^[^\s/\\=\x00-\x1f\x7f]{1,120}$")
]
"""The name of a program, never its path or arguments, which can hold secrets."""

VariableName = Annotated[
    str, Strict(), StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
]
VariableNames = Annotated[tuple[VariableName, ...], Field(max_length=16)]

ClaimSource = Literal["explicit", "environment", "mixed"]

CLAIMS: Final = {
    "thread_id": "BALLAST_OWNER_THREAD",
    "run_id": "BALLAST_OWNER_RUN",
    "job_id": "BALLAST_OWNER_JOB",
}
"""The claims that identify an owner, and the variable of ballastd for each."""


class OwnerIdentity(StrictModel):
    """Who a reservation is for, as its caller says. Not verified."""

    thread_id: Claim | None = Field(
        default=None,
        description="The agent's thread. In T3 Code: the value of T3CODE_THREAD_ID in your shell.",
    )
    run_id: Claim | None = Field(default=None, description="The run or turn of that thread.")
    job_id: Claim | None = Field(default=None, description="The job, for example of bcoord.")
    command: ProgramName | None = Field(
        default=None, description="The name of the program. Never its path or arguments."
    )
    pid: Pid | None = Field(
        default=None,
        description="The process that asked. Only shown: `pid` of the request measures one.",
    )
    source: ClaimSource = "explicit"

    @model_validator(mode="after")
    def _says_something(self) -> Self:
        if all(getattr(self, name) is None for name in (*CLAIMS, "command", "pid")):
            raise ValueError("an identity needs at least one of its fields")
        return self

    @property
    def identified(self) -> bool:
        """Whether it names a thread, a run or a job. A program or a PID alone says too little."""
        return any(getattr(self, name) is not None for name in CLAIMS)


class OwnershipSettings(StrictModel):
    """``[ownership]``."""

    detect: StrictBool = True
    """Whether clients look for the identity in their environment."""
    thread_env: VariableNames = ("T3CODE_THREAD_ID",)
    run_env: VariableNames = ()
    job_env: VariableNames = ("BCOORD_ASYNC_JOB", "BCOORD_JOB")
    record_command: StrictBool = True
    """Whether clients send the name of the program, never its arguments."""
    required: StrictBool = False
    """Refuse a reservation that names no thread, run or job."""


class OwnershipChange(StrictModel):
    """Body of ``POST /ownership``. What is left out stays as it is; ``null`` goes back to the
    configuration file or the default."""

    detect: StrictBool | None = Field(
        default=None, description="Whether clients look for the identity in their environment."
    )
    thread_env: VariableNames | None = Field(
        default=None, description="Names of variables that can hold the thread; the first counts."
    )
    run_env: VariableNames | None = Field(default=None, description="The same for the run.")
    job_env: VariableNames | None = Field(default=None, description="The same for the job.")
    record_command: StrictBool | None = Field(
        default=None, description="Whether clients send the program's name, never its arguments."
    )
    required: StrictBool | None = Field(
        default=None, description="Refuse a reservation that names no thread, run or job."
    )


def program_name(command: Sequence[str]) -> str | None:
    """What may be recorded of a command: the name of its program, if that is a plain word."""
    if not command:
        return None
    name = re.split(r"[/\\]", command[0])[-1]
    return name if re.fullmatch(r"[^\s=\x00-\x1f\x7f]{1,120}", name) else None


class Detected(StrictModel):
    identity: OwnerIdentity | None
    problems: tuple[str, ...] = ()
    """Variables whose value cannot be an identifier. Only their names."""


_CLAIM_RE: Final = re.compile(r"[\x21-\x7e]{1,512}")


def detect(
    settings: OwnershipSettings,
    environ: Mapping[str, str],
    given: Mapping[str, Any],
    *,
    command: Sequence[str] = (),
    pid: int | None = None,
) -> Detected:
    """The identity a client sends. Raises :class:`~pydantic.ValidationError` if what it was
    given is no identifier; a variable with a wrong value is skipped and reported instead."""
    found: dict[str, Any] = {name: value for name, value in given.items() if value is not None}
    explicit = {name for name in found if name in CLAIMS}
    from_environment = False
    problems = []
    for name, own in CLAIMS.items() if settings.detect else ():
        if name in found:
            continue
        names: tuple[str, ...] = getattr(settings, name.replace("_id", "_env"))
        for variable in (own, *names):
            value = environ.get(variable, "")
            if not value:
                continue
            if _CLAIM_RE.fullmatch(value) is None:
                problems.append(variable)
                continue
            found[name] = value
            from_environment = True
            break
    if settings.record_command:
        named = program_name([environ.get("BALLAST_OWNER_COMMAND", "")])
        if "command" not in found and (named := named or program_name(command)) is not None:
            found["command"] = named
        if "pid" not in found and pid is not None:
            found["pid"] = pid
    if not found:
        return Detected(identity=None, problems=tuple(problems))
    source: ClaimSource = "explicit"
    if from_environment:
        source = "mixed" if explicit else "environment"
    return Detected(
        identity=OwnerIdentity.model_validate({**found, "source": source}),
        problems=tuple(problems),
    )


def _read(path: Path) -> tuple[dict[str, Any], str | None]:
    """The saved changes and, if they cannot be used, why. Then none of them counts."""
    try:
        change = OwnershipChange.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}, None
    except ValidationError as exc:
        places = ", ".join(".".join(map(str, e["loc"])) or "the file" for e in exc.errors())
        return {}, f"the saved settings are not valid ({places})"
    except (OSError, ValueError) as exc:
        return {}, f"the saved settings cannot be read ({type(exc).__name__})"
    return change.model_dump(mode="json", exclude_unset=True, exclude_none=True), None


class OwnershipBook:
    """The settings in force, where each comes from, and the file with the changes."""

    def __init__(self, configured: OwnershipSettings, state_dir: Path) -> None:
        self.configured = configured
        self._path = state_dir / FILE_NAME
        self._saved, self.problem = _read(self._path)
        self.current = self._merge(self._saved)

    def _merge(self, saved: Mapping[str, Any]) -> OwnershipSettings:
        return OwnershipSettings.model_validate({**self.configured.model_dump(), **saved})

    def source(self, name: str) -> Source:
        if name in self._saved:
            return "saved"
        return "config" if name in self.configured.model_fields_set else "default"

    def change(self, change: OwnershipChange) -> OwnershipSettings:
        """Save first, then use: what is in force is also what the next start finds."""
        asked = change.model_dump(mode="json", exclude_unset=True)
        saved = {k: v for k, v in {**self._saved, **asked}.items() if v is not None}
        merged = self._merge(saved)
        if saved != self._saved or self.problem is not None:
            write_saved(self._path, saved)
        self._saved, self.current, self.problem = saved, merged, None
        return merged
