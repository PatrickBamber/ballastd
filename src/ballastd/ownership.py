"""Who a reservation is for: the claims of its caller, and how a client finds them.

``Reservation.owner`` is the key that renews and releases a reservation. By default it names a
short-lived process (``reserve-<pid>``), so it does not say which agent asked. An
:class:`OwnerIdentity` does: the agent's thread, its run, the job, the program.

All of it is a *claim*. The daemon checks its form and its length, keeps it and shows it, but never
decides from it whether memory is given, and it gives nobody access to a reservation. Only the
order of waiting requests looks at the thread (:func:`share_key`). It is not the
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

import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Final, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator
from pydantic.types import Strict, StrictBool

from ballastd.autosettings import Book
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
    "share_key",
]

FILE_NAME: Final = "ownership.json"

Claim = Annotated[str, Strict(), StringConstraints(pattern=r"^[\x21-\x7e]{1,512}$")]
"""An identifier of another program: printable ASCII without spaces. Some, such as those of T3 Code,
are long and contain ``%`` and ``:``."""

ProgramName = Annotated[
    str, Strict(), StringConstraints(pattern=r"^[^\s/\\=\x00-\x1f\x7f]{1,120}$")
]
"""The name of a program, never its path or arguments, which can hold secrets."""

_SECRET: Final = re.compile(
    r"TOKEN|SECRET|PASSW|CREDENTIAL|AUTHORIZ|COOKIE|API_?KEY|(?:^|_)(?:KEY|PASS|AUTH|PAT)(?:_|$)",
    re.IGNORECASE,
)


def _no_secret(name: str) -> str:
    if _SECRET.search(name):
        raise ValueError("the name of a variable that can hold a secret is not allowed")
    return name


VariableName = Annotated[
    str,
    Strict(),
    StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"),
    AfterValidator(_no_secret),
]
"""The daemon refuses to name a variable like ``BALLAST_TOKEN``, and a client refuses to read it."""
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
        description="The agent's thread: the value of BALLAST_OWNER_THREAD in your shell, or of "
        "the variable your app sets, such as T3CODE_THREAD_ID in T3 Code.",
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


def share_key(owner: str, identity: OwnerIdentity | None) -> str:
    """Whose share of the machine a request uses, for the order of the queue only: the agent
    thread if it names one, since ``owner`` is often just one short-lived process."""
    return owner if identity is None or identity.thread_id is None else identity.thread_id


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


class OwnershipBook(Book[OwnershipSettings, OwnershipChange]):
    """The settings in force, where each comes from, and the file with the changes."""

    file_name = FILE_NAME
    change_model = OwnershipChange
    temporary_prefix = ".owners-"
