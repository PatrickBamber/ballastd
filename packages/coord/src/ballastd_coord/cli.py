"""The command ``bcoord``."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

from ballastd_coord import __version__, host, platforms, runner, settings
from ballastd_coord.config import (
    CLASSES,
    DEFAULT_TEXT,
    Config,
    ConfigError,
    config_path,
    load,
    read,
    size,
    state_directory,
)
from ballastd_coord.registry import Registry
from ballastd_coord.rules import human

__all__ = ["exit_status", "main"]

_SKILLS = {
    "claude-code": ".claude/skills/bcoord/SKILL.md",
    "codex": ".codex/skills/bcoord/SKILL.md",
}


def _positive(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("has to be more than 0")
    return value


def _seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("has to be 0 or more seconds")
    return value


def _size(text: str) -> int:
    try:
        value = size(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("has to be more than 0")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bcoord",
        description="Priorities, memory checks and quiet benchmarks for heavy jobs. Opt-in.",
    )
    parser.add_argument("--version", action="version", version=f"bcoord {__version__}")
    commands = parser.add_subparsers(dest="action", required=True, metavar="COMMAND")
    run = commands.add_parser(
        "run",
        help="run a command in its class",
        usage="bcoord run [options] -- COMMAND [ARGUMENT ...]",
        description="Runs COMMAND in its class and ends with its exit code. 75: gave up waiting, "
        "nothing was started.",
    )
    run.add_argument(
        "--class", dest="kind", choices=CLASSES, default="batch", help="default: batch"
    )
    run.add_argument(
        "--mem", type=_size, default=0, metavar="SIZE", help="wait until this fits, e.g. 2G"
    )
    run.add_argument(
        "--cpus", type=_positive, metavar="N", help="hard limit, if the configuration allows it"
    )
    run.add_argument("--label", help="shown instead of the program's name; no secrets")
    run.add_argument("--max-wait", type=_seconds, metavar="SECONDS", help="give up after this")
    commands.add_parser("checkpoint", help="in a batch job: pause here while a benchmark runs")
    status = commands.add_parser("status", help="what runs, what waits and why")
    status.add_argument("--json", action="store_true", dest="as_json")
    enable = commands.add_parser("enable", help="turn it on: write the configuration")
    enable.add_argument(
        "--skill",
        choices=sorted(_SKILLS),
        action="append",
        default=[],
        help="also tell this agent about it",
    )
    change = commands.add_parser("config", help="show or change a setting")
    deeds = change.add_subparsers(dest="deed", required=True, metavar="get|set|reset")
    get = deeds.add_parser("get", help="show one setting, or all")
    get.add_argument("key", nargs="?", choices=settings.KEYS, metavar="KEY")
    put = deeds.add_parser("set", help="change one setting")
    put.add_argument("key", choices=settings.KEYS, metavar="KEY", help=", ".join(settings.KEYS))
    put.add_argument("value", metavar="VALUE", help="for example 50, 4G or true")
    back = deeds.add_parser("reset", help="give one setting its default again")
    back.add_argument("key", choices=settings.KEYS, metavar="KEY")
    commands.add_parser("disable", help="turn it off: remove what enable wrote")
    return parser


def _enable(skills: Sequence[str]) -> int:
    path = config_path()
    with settings.locked(path, create=True):
        if path.exists():
            print(f"already on: {path}")
            load()
        else:
            settings.write(path, DEFAULT_TEXT)
            print(f"on: {path}")
    text = files("ballastd_coord").joinpath("SKILL.md").read_bytes()
    for name in skills:
        target = Path.home() / _SKILLS[name]
        if target.is_symlink() or (target.exists() and target.read_bytes() != text):
            print(f"left alone, as it was changed: {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text)
        print(f"skill for {name}: {target}")
    return 0


def _disable() -> int:
    path = config_path()
    with settings.locked(path):
        if path.exists():
            kept = path.with_suffix(".toml.off")
            changed = path.read_bytes() != DEFAULT_TEXT.encode()
            path.replace(kept) if changed else path.unlink()
            with suppress(OSError):
                path.parent.rmdir()
            print(f"off; your changes are kept in {kept}" if changed else "off")
        else:
            print("it was off")
    text = files("ballastd_coord").joinpath("SKILL.md").read_bytes()
    for relative in _SKILLS.values():
        target = Path.home() / relative
        if not target.is_file():
            continue
        if target.is_symlink() or target.read_bytes() != text:
            print(f"left alone, as it was changed: {target}")
            continue
        target.unlink()
        if not any(target.parent.iterdir()):
            target.parent.rmdir()
        print(f"removed: {target}")
    return 0


def _get(key: str | None) -> int:
    text = read()
    found = settings.values(text or "")
    if key is not None:
        value = found[key]
        print(value if isinstance(value, str) else settings.show(value))
        return 0
    if text is None:
        print("# off, these are the defaults (`bcoord enable` turns it on)")
    for name, value in found.items():
        default = settings.DEFAULTS[name]
        note = "" if value == default else f"  # default: {settings.show(default)}"
        print(f"{name} = {settings.show(value)}{note}")
    return 0


def _change(key: str, typed: str | None) -> int:
    """Set a value, or without one go back to the default. Jobs that run keep what they have."""
    default = settings.show(settings.DEFAULTS[key])
    value = default if typed is None else settings.literal(key, typed)
    with settings.locked(config_path()):
        text = read()
        if text is None:
            raise ConfigError("it is off, so there is no configuration: run `bcoord enable` first")
        changed = settings.replaced(text, key, value)
        if changed != text:
            settings.write(config_path(), changed)
    print(f"{key} = {value}")
    return 0


def _config(arguments: argparse.Namespace) -> int:
    if arguments.deed == "get":
        return _get(arguments.key)
    return _change(arguments.key, getattr(arguments, "value", None))


def _status(config: Config, registry: Registry, *, as_json: bool) -> int:
    with registry.locked():
        jobs = registry.jobs()
    platform = platforms.detect()
    ballastd = host.Ballast().status() is not None
    memory = platform.memory()
    classes = {kind: platform.gives(kind, config) for kind in CLASSES}
    if as_json:
        data = {
            "enabled": config.enabled,
            "platform": platform.name,
            "classes": classes,
            "weights": dict(config.weights),
            "limits": bool(platform.limits) and config.limits_allowed,
            "memory_from": "ballastd" if ballastd else "system",
            "free_bytes": memory.available,
            "memory_problem": memory.problem,
            "headroom_bytes": config.headroom_bytes,
            "jobs": [asdict(job) for job in jobs],
        }
        print(json.dumps(data, indent=2))
        return 0
    print("on" if config.enabled else "off (`bcoord enable` turns it on)")
    print(f"platform: {platform.name}")
    for kind, given in classes.items():
        print(f"  {kind}: {given}")
    limit = f"by {platform.limits}" if config.limits_allowed else "off (limits.allowed)"
    print(f"  --cpus: {limit if platform.limits else 'not possible here'}")
    keeper = "ballastd" if ballastd else f"the system, {human(config.headroom_bytes)} stay free"
    free = "unknown" if memory.available is None else human(memory.available)
    print(f"memory: {free} available; checked by {keeper}")
    if memory.problem:
        print(f"memory: {memory.problem}, so jobs with --mem wait")
    if not jobs:
        print("jobs: none")
    for job in jobs:
        needs = f", {human(job.memory_bytes)}" if job.memory_bytes else ""
        why = f": {job.why}" if job.why else ""
        print(f"{job.state}: {job.name} ({job.id}), {job.kind}{needs}{why}")
    return 0


def _run(
    arguments: argparse.Namespace, command: Sequence[str], config: Config, registry: Registry
) -> int:
    if not command:
        runner.say("there is no command: bcoord run [options] -- COMMAND [ARGUMENT ...]")
        return 2
    if arguments.cpus is not None and config.enabled and not config.limits_allowed:
        runner.say("--cpus is not allowed: run `bcoord config set limits.allowed true`")
        return 2
    request = runner.Request(
        kind=arguments.kind,
        command=tuple(command),
        memory_bytes=arguments.mem,
        cpus=arguments.cpus,
        label=arguments.label,
        longest_wait_s=arguments.max_wait,
    )
    return runner.execute(request, config, registry)


def exit_status(code: int) -> int:
    """Exit codes of Windows are unsigned and have 32 bits, but ``sys.exit`` takes a signed
    number: the same bits as one."""
    return code - 2**32 if 2**31 <= code < 2**32 else code


def main(argv: Sequence[str] | None = None) -> int:
    return exit_status(_main(argv))


def _main(argv: Sequence[str] | None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    if os.name not in ("posix", "nt"):
        runner.say("only Linux, macOS and Windows are supported")
        return 2
    if given[:1] == ["_child"]:
        return runner.child(given[1:])
    at = given.index("--") if "--" in given else len(given)
    parser = _parser()
    arguments = parser.parse_args(given[:at])
    if arguments.action != "run" and at < len(given):
        parser.error(f"{arguments.action} takes no command")
    registry = Registry(state_directory())
    actions: dict[str, Callable[[], int]] = {
        "enable": lambda: _enable(arguments.skill),
        "disable": _disable,
        "config": lambda: _config(arguments),
        "checkpoint": lambda: runner.checkpoint(registry),
        "status": lambda: _status(load(), registry, as_json=arguments.as_json),
        "run": lambda: _run(arguments, given[at + 1 :], load(), registry),
    }
    try:
        return actions[arguments.action]()
    except (ConfigError, OSError) as exc:
        runner.say(str(exc))
        return 2
