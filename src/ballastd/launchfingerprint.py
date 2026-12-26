"""Which launch configuration a measurement belongs to. Pure, linear time.

What was seen of a model server says nothing about the same profile with another context
length or share of the memory. :class:`LaunchFingerprint` names the part of a launch that
decides this, so that a figure is only ever used for the configuration it was read under.

Of a command that surely is vLLM's and names its model, the model and the options in
``_OPTIONS`` count, as vLLM reads them: ``--flag=value`` or ``--flag value``, ``_`` or ``-``,
sizes as numbers, the last one of several. Its directory and the mounts of its container count
too, as they decide what a path means. All else (port, name, log level) does not.

Of any other command, such as a script around vLLM, nobody can say what an argument means, so
the whole launch counts. In doubt two launches differ: that costs a new observation, while the
opposite would use a figure for a configuration it was never read under.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Final, Self

from pydantic import StringConstraints

from ballastd.metrics import human_size, is_vllm_command
from ballastd.strict import StrictModel
from ballastd.workload import LaunchSpec

__all__ = ["LaunchFingerprint"]

_RULES: Final = 1
"""Part of every digest. Raise it if the same launch is to be read differently: what was
kept under the old rules then matches nothing."""


class LaunchFingerprint(StrictModel):
    """Equal for two launches only if their model and memory options are the same.

    Of a script the digest covers the environment and all arguments, which may hold a secret:
    it stays in the private state store, and is never logged or part of an answer."""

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


_SWITCHES: Final = frozenset({"enable-lora", "enable-prefix-caching", "enforce-eager"})

_OPTIONS: Final[Mapping[str, Callable[[str], str]]] = {
    "block-size": _number,
    "config": _text,
    "cpu-offload-gb": _number,
    "data-parallel-size": _number,
    "dtype": _text,
    "gpu-memory-utilization": _number,
    "hf-config-path": _text,
    "hf-overrides": _json,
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
    "pipeline-parallel-size": _number,
    "quantization": _text,
    "revision": _text,
    "rope-scaling": _json,
    "rope-theta": _number,
    "speculative-config": _json,
    "swap-space": _number,
    "tensor-parallel-size": _number,
    **dict.fromkeys(_SWITCHES, _text),
}

_NAMES: Final = (*_OPTIONS, *(f"no-{switch}" for switch in sorted(_SWITCHES)))
_SHORT: Final = {
    "-dp": "data-parallel-size",
    "-pp": "pipeline-parallel-size",
    "-q": "quantization",
    "-tp": "tensor-parallel-size",
}
_VOLUME_RE = re.compile(r"-[iPqt]*v=?(.*)", re.DOTALL)
_NEGATIVE_RE = re.compile(r"-[0-9.]+")
_SERVER_RE = re.compile(r"(?:.*[\\/])?vllm(?:\.exe)?|vllm\.entrypoints\.cli\.main")


@dataclass(slots=True)
class _Command:
    options: dict[str, str] = field(default_factory=dict)
    nested: list[tuple[str, str]] = field(default_factory=list)
    """``--hf-overrides.a.b value``, which may add to one another, in their order."""


def _described(launch: LaunchSpec) -> dict[str, object]:
    command = _read(launch.argv)
    model = _served_model(launch.argv) or command.options.get("model")
    if not (model and _is_server(launch)):
        return {"launch": launch.model_dump(mode="json")}
    return {
        "driver": launch.driver,
        "options": {**command.options, "model": model},
        "nested": command.nested,
        "cwd": launch.cwd,
        "mounts": sorted(set(_mounts(launch.docker_args))),
    }


def _is_server(launch: LaunchSpec) -> bool:
    """Whether the arguments surely are vLLM's own: ``vllm serve``, one of its modules, or
    options right after a container image of vLLM that keeps its entry point."""
    argv = launch.argv
    if any(
        (verb == "serve" and _SERVER_RE.fullmatch(program))
        or (program == "-m" and verb.startswith("vllm.entrypoints."))
        for program, verb in itertools.pairwise(argv)
    ):
        return True
    return (
        launch.driver == "docker"
        and is_vllm_command(argv[:1])
        and argv[1:2] != ()
        and argv[1].startswith("-")
        and not any(argument.startswith("--entrypoint") for argument in launch.docker_args)
    )


def _served_model(argv: Sequence[str]) -> str | None:
    """``MODEL`` of ``vllm serve MODEL``, which counts more than ``--model``."""
    for program, verb, model in zip(argv, argv[1:], argv[2:], strict=False):
        if verb == "serve" and _SERVER_RE.fullmatch(program):
            return None if model.startswith("-") else model
    return None


def _named(argument: str) -> tuple[str, str] | None:
    """The option an argument sets, and the part after its first dot. An option may be cut
    short; one that could be several of ours stands for itself."""
    if not argument.startswith("--"):
        short = _SHORT.get(argument)
        return None if short is None else (short, "")
    head, _, nested = argument[2:].partition(".")
    name = head.replace("_", "-")
    if not name:
        return None
    if name in _NAMES:
        return name, nested
    longer = [option for option in _NAMES if option.startswith(name)]
    if not longer:
        return None
    return (longer[0] if len(longer) == 1 else name), nested


def _read(argv: Sequence[str]) -> _Command:
    command = _Command()
    index = 0
    while index < len(argv):
        argument = argv[index]
        index += 1
        flag, joined, value = argument.partition("=")
        named = _named(flag)
        if named is None:
            continue
        name, nested = named
        positive = name.removeprefix("no-")
        if positive in _SWITCHES and not joined:
            command.options[positive] = "false" if name != positive else "true"
            continue
        if not joined and index < len(argv) and _is_value(argv[index]):
            value = argv[index]
            index += 1
        if nested:
            command.nested.append((f"{name}.{nested}", value))
        else:
            command.options[name] = _OPTIONS.get(name, _text)(value.strip())
    return command


def _is_value(argument: str) -> bool:
    return not argument.startswith("-") or _NEGATIVE_RE.fullmatch(argument) is not None


def _mounts(docker_args: Sequence[str]) -> Iterator[str]:
    for argument, following in itertools.zip_longest(docker_args, docker_args[1:], fillvalue=""):
        flag, joined, value = argument.partition("=")
        if flag in {"--volume", "--mount", "--volumes-from"}:
            yield value if joined else following
        elif (short := _VOLUME_RE.fullmatch(argument)) is not None:
            yield short[1] or following
