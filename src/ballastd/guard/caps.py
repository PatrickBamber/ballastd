"""What a command asks for in workers, and the same command limited to fewer. Pure.

It only ever lowers. Arguments after ``--`` and the values of other options stay as they are.
What a configuration file of a tool sets (``pytest.ini``, for example) is not seen.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from ballastd.guard.model import TreeKind
from ballastd.guard.settings import GuardSettings

__all__ = ["CapPlan", "plan"]

_MOST: Final = 4096
_ASSIGNMENT: Final = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)
_AMOUNT: Final = re.compile(r"-?\d+%?|auto|logical|all")
_NUMBER: Final = re.compile(r"\d+")
_PROGRAM: Final = re.compile(r"[a-z0-9][a-z0-9._+-]{0,119}")
_PYTHON: Final = re.compile(r"(python|pythonw|py)(\d+(\.\d+)?)?")
_SUFFIXES: Final = (".exe", ".cmd", ".bat", ".ps1")

_PYTEST_LETTERS: Final = frozenset("kmpocWr")
_PYTEST_LONG: Final = frozenset(
    [
        "--basetemp",
        "--capture",
        "--confcutdir",
        "--config-file",
        "--cov-report",
        "--deselect",
        "--dist",
        "--durations",
        "--ignore",
        "--ignore-glob",
        "--junit-xml",
        "--junitxml",
        "--log-file",
        "--log-format",
        "--log-level",
        "--maxfail",
        "--override-ini",
        "--rootdir",
        "--tb",
        "--tx",
    ]
)
_UV_GLOBAL: Final = frozenset(
    ("--directory", "--project", "--config-file", "--cache-dir", "--color")
)
_UV_RUN: Final = _UV_GLOBAL | frozenset(
    [
        "--with",
        "--with-editable",
        "--with-requirements",
        "--extra",
        "--group",
        "--no-group",
        "--only-group",
        "--python",
        "-p",
        "--env-file",
        "--index",
        "--index-url",
        "--extra-index-url",
        "--package",
        "--default-index",
        "--find-links",
        "-f",
        "-P",
        "-C",
        "-i",
        "--upgrade-package",
        "--refresh-package",
        "--reinstall-package",
        "--no-extra",
        "--index-strategy",
        "--keyring-provider",
        "--exclude-newer",
        "--link-mode",
        "--python-platform",
        "--config-setting",
        "--allow-insecure-host",
    ]
)
_CARGO_GLOBAL: Final = frozenset(("--color", "--config", "-Z", "-C"))
_CARGO_WORK: Final = frozenset(
    ["build", "b", "test", "t", "check", "c", "clippy", "run", "r", "nextest", "bench", "doc", "d"]
)
_CARGO_LONG: Final = frozenset(
    [
        "--color",
        "--config",
        "--features",
        "--manifest-path",
        "--package",
        "--profile",
        "--target",
        "--target-dir",
    ]
)
_TEST_RUNNERS: Final = frozenset(("pytest", "py.test", "tox", "nox", "jest", "vitest"))
_COMPILERS: Final = frozenset(("make", "gmake", "ninja", "cargo", "cmake", "go"))


@dataclass(frozen=True, slots=True)
class CapPlan:
    """A command as the guard sees it."""

    kind: TreeKind
    program: str | None
    """The file name of the program behind all wrappers."""
    workers: int | None
    """What it asks for; ``None`` for a command without workers."""
    _argv: tuple[str, ...]
    _environ: Mapping[str, str]
    _start: int
    _cpus: int

    def apply(self, workers: int) -> tuple[list[str], dict[str, str]]:
        """The argv and environment that keep it at ``workers`` or fewer."""
        cap = max(1, workers)
        argv = list(self._argv)
        found = _find_program(argv)
        _, tail = _tool(
            self.program, argv[self._start + 1 :], found.environ(self._environ), cap, self._cpus
        )
        argv[self._start + 1 :] = tail
        env = dict(self._environ)
        for name, value in _limits(found.environ(self._environ), cap, self._cpus).items():
            env[name] = value
            if name in found.assignments:
                argv[found.assignments[name]] = f"{name}={value}"
        return argv, env


def plan(argv: Sequence[str], env: Mapping[str, str], *, cpus: int | None = None) -> CapPlan:
    """What ``argv`` is, and what it asks for. ``argv`` must not be empty."""
    count = cpus or os.cpu_count() or 1
    found = _find_program(argv)
    program = found.program
    if program is not None and not _PROGRAM.fullmatch(program):
        program = None
    asked, _ = _tool(program, list(argv[found.start + 1 :]), found.environ(env), None, count)
    return CapPlan(
        _kind(program),
        program,
        None if asked is None else min(_MOST, max(1, asked)),
        tuple(argv),
        dict(env),
        found.start,
        count,
    )


def _kind(program: str | None) -> TreeKind:
    if program is None:
        return TreeKind.OTHER
    if program in _TEST_RUNNERS:
        return TreeKind.TEST_RUNNER
    if program in _COMPILERS:
        return TreeKind.COMPILER
    settings = GuardSettings()
    for kind in TreeKind:
        if any(fnmatch.fnmatchcase(program, pattern) for pattern in settings.names(kind)):
            return kind
    return TreeKind.OTHER


def _name(path: str) -> str:
    name = re.split(r"[/\\]", path)[-1].lower()
    for suffix in _SUFFIXES:
        name = name.removesuffix(suffix)
    return name


@dataclass(frozen=True, slots=True)
class _Found:
    start: int
    program: str | None
    assignments: Mapping[str, int]
    values: Mapping[str, str]

    def environ(self, env: Mapping[str, str]) -> dict[str, str]:
        return {**env, **self.values}


def _skip(argv: Sequence[str], at: int, takes: frozenset[str]) -> int:
    """The first argument from ``at`` on that is no option."""
    while at < len(argv) and argv[at].startswith("-") and argv[at] != "-":
        if argv[at] == "--":
            return at + 1
        at += 2 if argv[at] in takes else 1
    return at


def _python(argv: Sequence[str], at: int) -> tuple[int, str] | None:
    """Where ``-m module`` of a Python command is, and the module."""
    while at < len(argv):
        arg = argv[at]
        if arg == "-m" and at + 1 < len(argv):
            return at + 1, argv[at + 1]
        if arg.startswith("-m") and len(arg) > 2:
            return at, arg[2:]
        if not arg.startswith("-") or arg in ("-c", "-", "--"):
            return None
        at += 2 if arg in ("-X", "-W") else 1
    return None


def _uv(argv: Sequence[str], at: int) -> tuple[int, str | None] | None:
    at = _skip(argv, at, _UV_GLOBAL)
    if at >= len(argv) or argv[at] != "run":
        return None
    at += 1
    while at < len(argv) and argv[at].startswith("-"):
        if argv[at] == "--":
            at += 1
            break
        if argv[at] in ("-m", "--module") and at + 1 < len(argv):
            return at + 1, argv[at + 1]
        at += 2 if argv[at] in _UV_RUN else 1
    return at, None


def _find_program(argv: Sequence[str]) -> _Found:
    assignments: dict[str, int] = {}
    values: dict[str, str] = {}
    at = 0

    def found(start: int, program: str) -> _Found:
        return _Found(start, program, assignments, values)

    while at < len(argv):
        name = _name(argv[at])
        nxt: int | None = None
        if name == "env":
            nxt = _skip(argv, at + 1, frozenset(("-u", "--unset", "-C", "--chdir")))
            while nxt < len(argv) and (match := _ASSIGNMENT.fullmatch(argv[nxt])):
                assignments[match[1]], values[match[1]] = nxt, match[2]
                nxt += 1
        elif name == "time":
            nxt = _skip(argv, at + 1, frozenset(("-o", "-f", "--output", "--format")))
        elif name == "nice":
            nxt = _skip(argv, at + 1, frozenset(("-n", "--adjustment")))
        elif name in ("npx", "bunx"):
            nxt = _skip(argv, at + 1, frozenset(("-p", "--package", "--registry", "--cache")))
        elif name == "poetry":
            run = _skip(argv, at + 1, frozenset(("-C", "--directory", "-P", "--project")))
            if run < len(argv) and argv[run] == "run":
                nxt = _skip(argv, run + 1, frozenset())
        elif name in ("pnpm", "yarn") and at + 1 < len(argv):
            if argv[at + 1] == "exec":
                nxt = _skip(argv, at + 2, frozenset())
            elif _name(argv[at + 1]) in ("jest", "vitest"):
                nxt = at + 1
        elif name == "uv" and (uv := _uv(argv, at + 1)) is not None:
            if uv[1] is not None:
                return found(uv[0], uv[1].lower())
            nxt = uv[0]
        elif _PYTHON.fullmatch(name) and (module := _python(argv, at + 1)) is not None:
            return found(module[0], module[1].lower())
        if nxt is None or nxt >= len(argv):
            return found(at, name)
        at = nxt
    return found(0, _name(argv[0]))


def _amount(text: str, cpus: int) -> int | None:
    """The number that ``auto``, ``50%``, ``-1`` or ``8`` stand for."""
    if text in ("auto", "logical", "all"):
        return cpus
    try:
        if text.endswith("%"):
            return max(1, cpus * int(text[:-1]) // 100)
        number = int(text)
    except ValueError:
        return None
    return number if number >= 0 else max(1, cpus + number)


@dataclass(frozen=True, slots=True)
class _Flag:
    """One option that sets a number of workers, and how its command line reads."""

    short: str | None = None
    long: tuple[str, ...] = ()
    letters: frozenset[str] = frozenset()
    """Other short options that take a value."""
    options: frozenset[str] = frozenset()
    """Other long options that take a value as the next argument."""
    bare: bool = False
    """It may stand without a number, which means as many as there are."""
    zero_is_all: bool = False
    unlimited: bool = False
    """A bare option sets no limit at all, so it is always given one."""
    words: bool = False
    """A bare option may be followed by ``auto`` or ``all``."""

    def apply(
        self, args: Sequence[str], cap: int | None, cpus: int
    ) -> tuple[int | None, list[str]]:
        """What the last one asks for, and ``args`` with each one at ``cap`` or below."""
        out = list(args)
        asked: int | None = None
        at = 0
        while at < len(out) and out[at] != "--":
            arg = out[at]
            here = self._at(out, at)
            if here is None:
                at += 2 if arg in self.options else 1
                continue
            index, head, text, used = here
            at += used
            if index < 0:
                continue
            if text is None:
                number: int | None = cpus if self.bare else None
            else:
                number = _amount(text, cpus)
                if number == 0 and self.zero_is_all:
                    number = max(cpus, _MOST)
            if number is None:
                continue
            asked = number
            if cap is not None and (number > cap or (text is None and self.unlimited)):
                if text is None:
                    out[index] = f"{head}{'=' if head.startswith('--') else ''}{cap}"
                else:
                    out[index] = f"{head}{cap}"
        return asked, out

    def _at(self, args: Sequence[str], at: int) -> tuple[int, str, str | None, int] | None:
        """The index to rewrite, its text before the number, the number, and arguments used."""
        arg = args[at]
        following = args[at + 1] if at + 1 < len(args) else None
        number = _AMOUNT if self.words else _NUMBER
        takes_next = following is not None and (
            not self.bare or number.fullmatch(following) is not None
        )
        name, equals, value = arg.partition("=")
        if name in self.long:
            if equals:
                return at, f"{name}=", value, 1
            if takes_next:
                return at + 1, "", following, 2
            return at, name, None, 1
        if self.short is None and not self.letters:
            return None
        if len(arg) < 2 or arg[0] != "-" or arg[1] == "-":
            return None
        for place, letter in enumerate(arg[1:], start=1):
            rest = arg[place + 1 :]
            if letter == self.short:
                if rest:
                    head = arg[: place + 1]
                    if rest.startswith("="):
                        head, rest = f"{head}=", rest[1:]
                    return at, head, rest, 1
                if takes_next:
                    return at + 1, "", following, 2
                return at, arg, None, 1
            if letter in self.letters:
                return -1, "", None, 1 if rest or following is None else 2
        return None


class _NoValue(_Flag):
    pass


_PYTEST_WORKERS: Final = _Flag("n", ("--numprocesses",), _PYTEST_LETTERS, _PYTEST_LONG)
_PYTEST_MOST: Final = _Flag(None, ("--maxprocesses",), _PYTEST_LETTERS, _PYTEST_LONG)
_MAKE: Final = _Flag("j", ("--jobs",), frozenset("CfIoW"), bare=True, unlimited=True)
_NINJA: Final = _Flag("j", (), frozenset("Cfklwdt"), bare=False, zero_is_all=True)
_CARGO: Final = _Flag("j", ("--jobs",), frozenset("pFZC"), _CARGO_LONG)
_CMAKE: Final = _Flag("j", ("--parallel",), bare=True, unlimited=True)
_TOX: Final = _Flag("p", ("--parallel",), frozenset("ecx"), bare=True, words=True)
_JEST: Final = _Flag("w", ("--maxWorkers", "--max-workers"), frozenset("tc"))
_VITEST: Final = _Flag(None, ("--maxWorkers", "--max-workers"))


def _switch_only(flag: _Flag, args: Sequence[str], at: int) -> bool:
    here = flag._at(args, at)
    return here is not None and flag.short is not None and here[2] is None and here[3] > 1


def _pytest(
    args: list[str], env: Mapping[str, str], cap: int | None, cpus: int
) -> tuple[int, list[str]]:
    cpus = _amount(env.get("PYTEST_XDIST_AUTO_NUM_WORKERS", ""), cpus) or cpus
    most, args = _PYTEST_MOST.apply(args, cap, cpus)
    asked, args = _PYTEST_WORKERS.apply(args, cap, cpus)
    added = _addopts(env)
    if added is not None:
        most = most if most is not None else _PYTEST_MOST.apply(added, None, cpus)[0]
        asked = asked if asked is not None else _PYTEST_WORKERS.apply(added, None, cpus)[0]
    if asked is None:
        return 1, args
    return asked if most is None else min(asked, most), args


def _addopts(env: Mapping[str, str]) -> list[str] | None:
    try:
        return shlex.split(env.get("PYTEST_ADDOPTS", "")) or None
    except ValueError:
        return None


def _make_flags(flags: str, cap: int | None, cpus: int) -> tuple[int | None, str]:
    """The ``-j`` of ``MAKEFLAGS``. A shared job server is left to make."""
    words = flags.split()
    if not words or "--jobserver" in flags:
        return None, flags
    asked, changed = _MAKE.apply(words, cap, cpus)
    return asked, flags if changed == words else " ".join(changed)


def _cargo(
    args: list[str], env: Mapping[str, str], cap: int | None, cpus: int
) -> tuple[int | None, list[str]]:
    at = 0
    while at < len(args) and args[at].startswith(("-", "+")):
        at += 2 if args[at] in _CARGO_GLOBAL else 1
    if at >= len(args) or args[at] not in _CARGO_WORK:
        return None, args
    asked, rest = _CARGO.apply(args[at:], cap, cpus)
    if asked is None:
        asked = _amount(env.get("CARGO_BUILD_JOBS", ""), cpus) or cpus
    return asked, args[:at] + rest


def _parallel_tool(
    flag: _Flag,
    args: list[str],
    cap: int | None,
    cpus: int,
    add: str,
    *,
    default: int | None = None,
) -> tuple[int, list[str]]:
    """A tool that takes ``default``, else all CPUs, unless it is told otherwise."""
    asked, out = flag.apply(args, cap, cpus)
    if asked is not None:
        return asked, out
    default = default or cpus
    if cap is not None and cap < default:
        out.insert(0, add.format(cap))
    return default, out


def _tool(
    program: str | None,
    args: list[str],
    env: Mapping[str, str],
    cap: int | None,
    cpus: int,
) -> tuple[int | None, list[str]]:
    match program:
        case "pytest" | "py.test":
            return _pytest(args, env, cap, cpus)
        case "make" | "gmake":
            asked, out = _MAKE.apply(args, cap, cpus)
            if asked is None:
                asked = _make_flags(env.get("MAKEFLAGS", ""), None, cpus)[0] or 1
            return asked, out
        case "ninja":
            return _parallel_tool(_NINJA, args, cap, cpus, "-j{}")
        case "cargo":
            return _cargo(args, env, cap, cpus)
        case "cmake":
            if "--build" not in args:
                return None, args
            asked, out = _CMAKE.apply(args, cap, cpus)
            if asked is None:
                asked = _amount(env.get("CMAKE_BUILD_PARALLEL_LEVEL", ""), cpus) or cpus
            return asked, out
        case "tox":
            asked, out = _TOX.apply(args, cap, cpus)
            parallel = next(
                (i for i, each in enumerate(out) if each in ("p", "run-parallel")), None
            )
            if asked is None and parallel is not None:
                if cap is not None and cap < cpus:
                    out[parallel + 1 : parallel + 1] = ["-p", str(cap)]
                return cpus, out
            return asked or 1, out
        case "nox":
            return 1, args
        case "jest":
            if "-i" in args or "--runInBand" in args:
                return 1, args
            return _parallel_tool(_JEST, args, cap, cpus, "--maxWorkers={}")
        case "vitest":
            limit = _amount(env.get("VITEST_MAX_WORKERS", ""), cpus)
            return _parallel_tool(_VITEST, args, cap, cpus, "--maxWorkers={}", default=limit)
    return None, args


def _lowered(env: Mapping[str, str], name: str, cap: int, cpus: int) -> str:
    """For a variable whose tool takes all CPUs without it."""
    found = _amount(env.get(name, ""), cpus)
    return str(min(cap, cpus) if not found else min(cap, found))


def _limits(env: Mapping[str, str], cap: int, cpus: int) -> dict[str, str]:
    found = {
        name: _lowered(env, name, cap, cpus)
        for name in (
            "PYTEST_XDIST_AUTO_NUM_WORKERS",
            "CARGO_BUILD_JOBS",
            "RUST_TEST_THREADS",
            "CMAKE_BUILD_PARALLEL_LEVEL",
            "VITEST_MAX_WORKERS",
        )
    }
    rewrite: tuple[tuple[str, Callable[[str], str]], ...] = (
        ("MAKEFLAGS", lambda text: _make_flags(text, cap, cpus)[1]),
        ("PYTEST_ADDOPTS", lambda text: _lowered_addopts(text, env, cap, cpus)),
    )
    for name, change in rewrite:
        if name in env:
            found[name] = change(env[name])
    return found


def _lowered_addopts(text: str, env: Mapping[str, str], cap: int, cpus: int) -> str:
    words = _addopts(env)
    cpus = _amount(env.get("PYTEST_XDIST_AUTO_NUM_WORKERS", ""), cpus) or cpus
    if words is None:
        return text
    changed = _PYTEST_WORKERS.apply(_PYTEST_MOST.apply(words, cap, cpus)[1], cap, cpus)[1]
    return text if changed == words else shlex.join(changed)
