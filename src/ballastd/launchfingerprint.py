"""Which launch configuration a measurement belongs to. Pure, linear time.

What was seen of a model server says nothing about the same profile with another context
length or share of the memory. :class:`LaunchFingerprint` names the part of a launch that
decides this, so that a figure is only ever used for the configuration it was read under.

Of a command that surely is vLLM's, everything counts but what is known to change neither
memory nor context: ``_IGNORED_VALUED``, ``_IGNORED_SWITCHES``, ``_IGNORED_ENV`` and the
``_IGNORED_DOCKER`` options. An option nobody here has heard of makes another launch. The
options in ``_OPTIONS`` are read as vLLM reads them (``_`` or ``-``, sizes as numbers, in any
order, the last one of several); all others count as written and in their order. An option that
is irrelevant but may have taken more than one value counts too. So does the path of the
program or interpreter, as each may have a vLLM of its own.

vLLM is recognised only where the program of the launch stands, after ``env NAME=VALUE`` at
most. Of any other command, such as a script around vLLM, nobody can say what an argument
means, so the whole launch counts. In doubt two launches differ: that costs a new observation,
while the opposite would use a figure for a configuration it was never read under.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Final, Self

from pydantic import StringConstraints

from ballastd.metrics import human_size, is_vllm_command
from ballastd.strict import StrictModel
from ballastd.workload import LaunchSpec

__all__ = ["LaunchFingerprint"]

_RULES: Final = 5
"""Part of every digest. Raise it if the same launch is to be read differently: what was
kept under the old rules then matches nothing."""


class LaunchFingerprint(StrictModel):
    """Equal for two launches only if nothing differs that may change the use of memory.

    The digest covers variables and arguments that may hold a secret: it stays in the private
    state store, and is never logged or part of an answer."""

    digest: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]

    @classmethod
    def of(cls, launch: LaunchSpec) -> Self:
        text = json.dumps([_RULES, _described(launch)], sort_keys=True, separators=(",", ":"))
        return cls(digest=hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest())


def _text(value: str) -> str:
    return value


def _size(value: str) -> str:
    size = human_size(value)
    return value if size is None else str(size)


def _number(value: str) -> str:
    try:
        number = float(value)
    except ValueError:
        return value
    return repr(number) if math.isfinite(number) else value


def _json(value: str) -> str:
    try:
        return json.dumps(json.loads(value), sort_keys=True)
    except (ValueError, RecursionError):
        return value


_OPTIONS: Final[Mapping[str, Callable[[str], str]]] = {
    "block-size": _number,
    "config": _text,
    "cpu-offload-gb": _number,
    "data-parallel-size": _number,
    "dtype": _text,
    "gpu-memory-utilization": _number,
    "hf-config-path": _text,
    "hf-overrides": _json,
    "kv-cache-dtype": _text,
    "kv-cache-memory-bytes": _size,
    "kv-offloading-size": _number,
    "kv-transfer-config": _json,
    "limit-mm-per-prompt": _json,
    "load-format": _text,
    "max-lora-rank": _number,
    "max-loras": _number,
    "max-model-len": _size,
    "max-num-batched-tokens": _size,
    "max-num-seqs": _size,
    "model": _text,
    "num-gpu-blocks-override": _number,
    "pipeline-parallel-size": _number,
    "quantization": _text,
    "revision": _text,
    "rope-scaling": _json,
    "rope-theta": _number,
    "speculative-config": _json,
    "swap-space": _number,
    "tensor-parallel-size": _number,
}
"""Options with one value, of which the last one counts, and how to read it."""

_SWITCHES: Final = frozenset({"enable-lora", "enable-prefix-caching", "enforce-eager"})
"""``--name`` or ``--no-name``, of which the last one counts."""

_NAMES: Final = tuple(
    f"--{name}" for name in (*_OPTIONS, *_SWITCHES, *(f"no-{name}" for name in _SWITCHES))
)
_SHORT: Final = {
    "-dp": "--data-parallel-size",
    "-pp": "--pipeline-parallel-size",
    "-q": "--quantization",
    "-tp": "--tensor-parallel-size",
}

_IGNORED_VALUED: Final = frozenset(
    {
        "allowed-headers",
        "allowed-methods",
        "allowed-origins",
        "api-key",
        "host",
        "log-config-file",
        "max-log-len",
        "otlp-traces-endpoint",
        "port",
        "root-path",
        "served-model-name",
        "ssl-ca-certs",
        "ssl-cert-reqs",
        "ssl-certfile",
        "ssl-keyfile",
        "uds",
        "uvicorn-log-level",
    }
)
_IGNORED_SWITCHES: Final = frozenset(
    {
        "allow-credentials",
        "disable-fastapi-docs",
        "disable-log-requests",
        "disable-log-stats",
        "disable-uvicorn-access-log",
        "enable-log-outputs",
        "enable-log-requests",
        "enable-request-id-headers",
        "enable-ssl-refresh",
    }
)
_IGNORED_ENV: Final = frozenset(
    {
        "DO_NOT_TRACK",
        "HF_HUB_DISABLE_PROGRESS_BARS",
        "HF_HUB_DISABLE_TELEMETRY",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "NO_COLOR",
        "PYTHONUNBUFFERED",
        "VLLM_API_KEY",
        "VLLM_CONFIGURE_LOGGING",
        "VLLM_LOGGING_CONFIG_PATH",
        "VLLM_LOGGING_LEVEL",
        "VLLM_LOGGING_PREFIX",
        "VLLM_LOG_STATS_INTERVAL",
        "VLLM_NO_USAGE_STATS",
    }
)
_IGNORED_DOCKER: Final = frozenset(
    {"--add-host", "--expose", "--hostname", "--label", "--log-driver", "--log-opt", "--publish"}
)
_IGNORED_DOCKER_SWITCHES: Final = frozenset(
    {"-P", "-i", "-it", "-t", "-ti", "--init", "--interactive", "--publish-all", "--tty"}
)
_DOCKER_SHORT: Final = {
    "-c": "--cpu-shares",
    "-e": "--env",
    "-h": "--hostname",
    "-l": "--label",
    "-m": "--memory",
    "-p": "--publish",
    "-u": "--user",
    "-v": "--volume",
    "-w": "--workdir",
}
_DOCKER_VALUED: Final = (
    _IGNORED_DOCKER
    | frozenset(_DOCKER_SHORT.values())
    | {
        "--cap-add",
        "--cap-drop",
        "--cpus",
        "--cpuset-cpus",
        "--cpuset-mems",
        "--device",
        "--env-file",
        "--gpus",
        "--group-add",
        "--ipc",
        "--memory-reservation",
        "--memory-swap",
        "--mount",
        "--network",
        "--pid",
        "--platform",
        "--pull",
        "--runtime",
        "--security-opt",
        "--shm-size",
        "--tmpfs",
        "--ulimit",
        "--volumes-from",
    }
)
"""Options of ``docker run`` that take the next argument, whatever it starts with."""
_DOCKER_SWITCHES: Final = frozenset({"--privileged", "--read-only"})

_NEGATIVE_RE = re.compile(r"-[0-9]+(?:\.[0-9]+)?")
_UNCLEAR_RE = re.compile(r"--?|-[^=]*\s.*|-(?![0-9]+(?:\.[0-9]+)?\Z)[0-9.].*", re.DOTALL)
"""``--``, a single dash, a name with a blank in it, or what only looks like a negative number."""
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_ENV_RE = re.compile(r"(?:/usr/bin/|/bin/)?env")
_SERVER_RE = re.compile(r"(?:.*[\\/])?vllm(?:\.exe)?")
_PYTHON_RE = re.compile(r"(?:.*[\\/])?python(?:3(?:\.[0-9]+)?)?(?:\.exe)?")


@dataclass(frozen=True, slots=True)
class _Server:
    """What starts vLLM's server, its arguments, and the variables that ``env`` sets for it."""

    program: Sequence[str]
    arguments: Sequence[str]
    env: Mapping[str, str]


def _described(launch: LaunchSpec) -> dict[str, object]:
    server = _server(launch)
    if server is None:
        return {"launch": launch.model_dump(mode="json")}
    options, others = _read(server.arguments)
    env, inline = _environment(launch, server)
    return {
        "driver": launch.driver,
        "image": launch.argv[0] if launch.driver == "docker" else None,
        "program": server.program,
        "options": options,
        "others": others,
        "env": env,
        "inline_env": inline,
        "cwd": launch.cwd,
        "docker_args": list(_docker(launch.docker_args)),
    }


def _environment(launch: LaunchSpec, server: _Server) -> tuple[dict[str, str], dict[str, str]]:
    """The variables of the launch, and those that ``env`` sets where the two are not the same.

    In a container the options of ``docker run`` come in between: they replace the variables of
    the launch, and ``env`` replaces theirs. A ``PATH`` may decide which program is found."""
    given, inline = (
        {name: value for name, value in env.items() if name not in _IGNORED_ENV}
        for env in (launch.env, server.env)
    )
    if launch.driver == "docker" or "PATH" in inline:
        return given, inline
    return {**given, **inline}, {}


def _server(launch: LaunchSpec) -> _Server | None:
    """``None`` unless the program that is launched surely is vLLM's server."""
    command = launch.argv
    if launch.driver == "docker":
        if any(argument.startswith("--entrypoint") for argument in launch.docker_args):
            return None
        image, command = command[0], command[1:]
        if is_vllm_command([image]) and command and command[0].startswith("-"):
            return _Server((), command, {})
    env: dict[str, str] = {}
    if command and _ENV_RE.fullmatch(command[0]):
        assigned = list(itertools.takewhile(_ASSIGNMENT_RE.fullmatch, command[1:]))
        env = dict(assignment.split("=", 1) for assignment in assigned)
        command = command[1 + len(assigned) :]
    if len(command) > 1 and _SERVER_RE.fullmatch(command[0]):
        return _served(command[:1], command[1:], env)
    if len(command) > 2 and _PYTHON_RE.fullmatch(command[0]) and command[1] == "-m":
        if command[2] == "vllm.entrypoints.cli.main":
            return _served(command[:3], command[3:], env)
        if command[2] == "vllm.entrypoints.openai.api_server":
            return _Server(command[:3], command[3:], env)
    return None


def _served(
    program: Sequence[str], arguments: Sequence[str], env: Mapping[str, str]
) -> _Server | None:
    """Of ``vllm serve``. ``MODEL`` right after it counts more than ``--model``."""
    if arguments[:1] != ("serve",):
        return None
    if len(arguments) > 1 and not arguments[1].startswith("-"):
        if "--" in arguments:
            return None
        return _Server(program, (*arguments[2:], "--model", arguments[1]), env)
    return _Server(program, arguments[1:], env)


def _read(arguments: Sequence[str]) -> tuple[dict[str, str], list[list[str]]]:
    """The options that are understood, by name, and all others that count, in their order.

    Some options take several values, so one that is followed by more than one argument counts
    with all of them as written, also if it is irrelevant: the next may be its value or the
    model. Only a value joined by ``=`` is surely the only one. With an argument that may be an
    option or a value (``_UNCLEAR_RE``) all of them count as written.

    If one of the others may name an option that is understood, the last of the two counts, so
    then all are given in their order."""
    if any(_UNCLEAR_RE.fullmatch(argument) for argument in arguments):
        return {}, [list(arguments)]
    known: dict[str, str] = {}
    others: list[list[str]] = []
    counted: list[list[str]] = []
    flags = [_split(argument) for argument in arguments]
    nested = {flag.partition(".")[0] for flag, _ in flags if "." in flag}
    index = 0
    while index < len(arguments):
        flag, joined = flags[index]
        index += 1
        if not flag:
            others.append(["", arguments[index - 1]])
            counted.append(others[-1])
            continue
        name = flag.removeprefix("--")
        positive = name.removeprefix("no-")
        if joined is None and positive in _IGNORED_SWITCHES:
            continue
        if joined is None and positive in _SWITCHES:
            known[positive] = str(name == positive)
            counted.append([flag])
            continue
        values = [] if joined is None else [joined]
        while joined is None and index < len(arguments) and not flags[index][0]:
            values.append(arguments[index])
            index += 1
        single = len(values) == 1
        if single and name in _IGNORED_VALUED:
            continue
        if single and name in _OPTIONS and flag not in nested:
            known[name] = _OPTIONS[name](values[0])
            counted.append([flag, known[name]])
        else:
            others.append([flag, *values])
            counted.append(others[-1])
    if any(_may_name_an_option(flag) for flag, *_ in others):
        return {}, counted
    return known, others


def _may_name_an_option(flag: str) -> bool:
    """Whether this may set one of our options: by a short name, or a long one, also cut short."""
    if not flag.startswith("--"):
        return flag != ""
    return any(name.startswith(flag) for name in _NAMES)


def _split(argument: str) -> tuple[str, str | None]:
    """An option in its usual spelling and the value joined to it. ``""`` if it is none."""
    if not argument.startswith("-") or _NEGATIVE_RE.fullmatch(argument):
        return "", None
    flag, joined, value = argument.partition("=")
    flag = _SHORT.get(flag, flag)
    if flag.startswith("--"):
        head, dot, rest = flag.partition(".")
        flag = head.replace("_", "-") + dot + rest
    return flag, value if joined else None


def _docker(arguments: Sequence[str]) -> Iterator[str]:
    """The options of ``docker run`` that count, in their order. After one that is not known,
    nobody can say what is an option and what is a value, so all that follows counts."""
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        flag, joined, value = argument.partition("=")
        if (short := _DOCKER_SHORT.get(argument[:2])) is not None:
            flag, joined, value = short, argument[2:], argument[2:].removeprefix("=")
        if argument in _IGNORED_DOCKER_SWITCHES or argument in _DOCKER_SWITCHES:
            index += 1
            if argument in _DOCKER_SWITCHES:
                yield argument
            continue
        if flag not in _DOCKER_VALUED or (not joined and index + 1 == len(arguments)):
            yield from arguments[index:]
            return
        if not joined:
            index += 1
            value = arguments[index]
        index += 1
        if flag in _IGNORED_DOCKER or (flag == "--env" and value.partition("=")[0] in _IGNORED_ENV):
            continue
        yield flag
        yield value
