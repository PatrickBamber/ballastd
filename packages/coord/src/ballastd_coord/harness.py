"""How bcoord meets the program that runs an agent, its *harness*. No harness is assumed.

A :class:`Harness` answers two questions, and each has a small interface:

* :class:`Identity`: for which agent thread does the caller work?
* :class:`Waker`: with which command is that thread told that its job has ended?

``jobs.harness`` names one of :data:`HARNESSES`. ``command`` is the default and knows only what the
settings say. ``none`` never wakes anybody. ``t3-code`` is a preset. A name that is not known here
counts as ``none`` and says so, as do settings that make no usable command. Nothing here raises, and
nothing here starts a program: an agent that cannot be woken asks with ``bcoord wait``.

:data:`SKILLS` is the optional third part: where a harness looks for instructions.
"""

from __future__ import annotations

import re
import shlex
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Protocol

from ballastd_coord import jobs
from ballastd_coord.config import JobSettings

__all__ = [
    "HARNESSES",
    "SKILLS",
    "CommandWaker",
    "EnvironmentIdentity",
    "Harness",
    "Identity",
    "PollOnly",
    "Wake",
    "Waker",
    "filled",
    "resolve",
]

SKILLS: Final[Mapping[str, str]] = {
    "claude-code": ".claude/skills/bcoord/SKILL.md",
    "codex": ".codex/skills/bcoord/SKILL.md",
}
"""Files below the home directory. For any other harness: ``bcoord skill`` prints the text."""

_PLACE: Final = re.compile(r"\{(thread|message|id)\}")


@dataclass(frozen=True, slots=True)
class Wake:
    """The command that tells the thread, or why there is none."""

    argv: tuple[str, ...] = ()
    """With ``{thread}``, ``{message}`` and ``{id}`` still in it: see :func:`filled`."""
    problem: str = ""


class Identity(Protocol):
    def thread(self, environ: Mapping[str, str]) -> str:
        """The thread of the caller, or nothing."""


class Waker(Protocol):
    def wake(self, thread: str) -> Wake:
        """How to tell this thread, which may be empty."""


@dataclass(frozen=True, slots=True)
class EnvironmentIdentity:
    """The first variable that holds an identifier counts."""

    variables: tuple[str, ...] = ()

    def thread(self, environ: Mapping[str, str]) -> str:
        values = (environ.get(name, "") for name in self.variables)
        return next((found for value in values if (found := jobs.identifier(value))), "")


@dataclass(frozen=True, slots=True)
class PollOnly:
    problem: str

    def wake(self, thread: str) -> Wake:
        return Wake(problem=self.problem)


@dataclass(frozen=True, slots=True)
class CommandWaker:
    """Any command, as arguments. No shell ever sees it."""

    template: str

    def wake(self, thread: str) -> Wake:
        try:
            argv = tuple(shlex.split(self.template))
        except ValueError as exc:
            return Wake(problem=f"jobs.wake_command cannot be read as a command: {exc}")
        if not argv:
            return Wake(problem="no harness is set up: see jobs.harness and jobs.wake_command")
        if _PLACE.search(argv[0]):
            return Wake(problem="jobs.wake_command has to begin with the name of a program")
        if not thread and any("{thread}" in part for part in argv):
            return Wake(problem="the thread is not known: use --thread, or set jobs.thread_env")
        if shutil.which(argv[0]) is None:
            return Wake(problem=f"the program that wakes a thread was not found: {argv[0]}")
        return Wake(argv)


@dataclass(frozen=True, slots=True)
class Harness:
    name: str
    identity: Identity
    waker: Waker
    problem: str = ""
    """What is wrong with ``jobs.harness`` itself."""


def _command(settings: JobSettings) -> Harness:
    waker = CommandWaker(settings.wake_command)
    return Harness("command", EnvironmentIdentity(settings.thread_env), waker)


def _none(settings: JobSettings) -> Harness:
    waker = PollOnly("jobs.harness is none")
    return Harness("none", EnvironmentIdentity(settings.thread_env), waker)


def _t3_code(settings: JobSettings) -> Harness:
    variables = ("T3CODE_THREAD_ID", *settings.thread_env)
    waker = CommandWaker("t3 thread send {thread} {message}")
    return Harness("t3-code", EnvironmentIdentity(variables), waker)


HARNESSES: Final[Mapping[str, Callable[[JobSettings], Harness]]] = {
    "command": _command,
    "none": _none,
    "t3-code": _t3_code,
}


def resolve(settings: JobSettings) -> Harness:
    if (made := HARNESSES.get(settings.harness)) is not None:
        return made(settings)
    problem = f"jobs.harness is not known: {settings.harness} (known: {', '.join(HARNESSES)})"
    identity = EnvironmentIdentity(settings.thread_env)
    return Harness(settings.harness, identity, PollOnly(problem), problem)


def filled(argv: tuple[str, ...], places: Mapping[str, str]) -> list[str]:
    """The command with its places filled in. What is filled in is not searched for places."""
    return [_PLACE.sub(lambda found: places[found[1]], part) for part in argv]
