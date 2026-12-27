"""The command ``bcoord``."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path

from ballastd_coord import (
    __version__,
    filelock,
    harness,
    host,
    jobs,
    mcp,
    overview,
    platforms,
    runner,
    settings,
    supervisor,
)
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
from ballastd_coord.critical import MOST_IDS, MOST_SECONDS, TIERS, identifiers
from ballastd_coord.harness import Wake
from ballastd_coord.jobs import Jobs, Record, UnknownJob
from ballastd_coord.notify import Plan, check_webhook, words
from ballastd_coord.registry import Job, Registry
from ballastd_coord.rules import human
from ballastd_coord.supervisor import Refused, Submission

__all__ = ["exit_status", "main"]

_SUBMITTED = frozenset({"submit", "jobs", "wait", "output", "cancel"})


def _positive(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("has to be more than 0")
    return value


def _estimate(text: str) -> float:
    value = _positive(text)
    if value > MOST_SECONDS:
        raise argparse.ArgumentTypeError(f"has to be at most {MOST_SECONDS} seconds")
    return value


def _priority(text: str) -> int:
    value = int(text)
    if not -1000 <= value <= 1000:
        raise argparse.ArgumentTypeError("has to be from -1000 to 1000")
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


def _claim(text: str) -> str:
    if not jobs.identifier(text):
        raise argparse.ArgumentTypeError("has to be 1 to 512 printable characters without spaces")
    return text


def _ids(text: str) -> tuple[str, ...]:
    try:
        return identifiers([text])
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _all_ids(found: Sequence[tuple[str, ...]]) -> tuple[str, ...]:
    """Sorted, so that the same jobs in another order are the same request."""
    try:
        return tuple(sorted(identifiers(each for ids in found for each in ids)))
    except ValueError as exc:
        raise ConfigError(f"--depends-on or --blocks names {exc}") from None


def _key(text: str) -> str:
    if not 1 <= len(text) <= 256 or not text.isprintable():
        raise argparse.ArgumentTypeError("has to be 1 to 256 printable characters")
    return text


def _run_options(run: argparse.ArgumentParser) -> None:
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
    run.add_argument(
        "--priority",
        type=_priority,
        default=0,
        metavar="N",
        help="a higher one goes first while jobs wait for memory (queue.policy priority)",
    )
    run.add_argument(
        "--estimate",
        type=_estimate,
        metavar="SECONDS",
        help="how long it will take (queue.policy shortest)",
    )
    run.add_argument(
        "--tier",
        choices=tuple(TIERS),
        help="how important it is while jobs wait for their turn (default: queue.default_tier)",
    )
    run.add_argument(
        "--depends-on",
        type=_ids,
        action="append",
        default=[],
        metavar="ID[,ID]",
        help=f"begin only after these jobs succeeded; may be repeated, at most {MOST_IDS} jobs",
    )
    run.add_argument(
        "--blocks",
        type=_ids,
        action="append",
        default=[],
        metavar="ID[,ID]",
        help="these jobs, which have not begun, wait until this one succeeded",
    )
    run.add_argument(
        "--allow-failed-dependencies",
        action="store_true",
        help="begin also if a job that it depends on failed, gave up or was cancelled",
    )
    run.add_argument("--max-wait", type=_seconds, metavar="SECONDS", help="give up after this")
    run.add_argument(
        "--thread",
        type=_claim,
        metavar="ID",
        help="the agent thread it runs for (default: from the variables in jobs.thread_env)",
    )
    run.add_argument("--run-id", type=_claim, metavar="ID", help="the run of that thread")


def _job_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    submit = commands.add_parser(
        "submit",
        help="run a command in the background and return its job ID at once",
        usage="bcoord submit [options] -- COMMAND [ARGUMENT ...]",
        description="Like `bcoord run`, but does not wait: prints a job ID. The job goes on when "
        "the shell or the agent's turn ends.",
    )
    _run_options(submit)
    submit.add_argument(
        "--key", type=_key, help="the same key again returns the same job and starts nothing"
    )
    submit.add_argument(
        "--wake",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="run the wake command of jobs.harness when the job ends (default: jobs.wake). If "
        "there is none, the job starts all the same: ask with `bcoord wait`",
    )
    submit.add_argument("--notify", metavar="COMMAND", help="run this when the job ends")
    submit.add_argument("--webhook", metavar="URL", help="POST to this when the job ends")
    submit.add_argument("--json", action="store_true", dest="as_json")
    listed = commands.add_parser("jobs", help="the submitted jobs, also those that ended")
    listed.add_argument("--mine", action="store_true", help="only those of this thread")
    listed.add_argument("--thread", type=_claim, metavar="ID", help="only those of thread ID")
    listed.add_argument("--json", action="store_true", dest="as_json")
    wait = commands.add_parser(
        "wait",
        help="wait for a submitted job, for a limited time",
        description="Ends with the exit code of the job, or with 124 if it is not done in time.",
    )
    wait.add_argument("job", metavar="ID")
    wait.add_argument("--timeout", type=_seconds, metavar="SECONDS", help="default: jobs.wait_s")
    wait.add_argument("--json", action="store_true", dest="as_json")
    shown = commands.add_parser("output", help="the last output of a submitted job")
    shown.add_argument("job", metavar="ID")
    shown.add_argument("--bytes", type=_size, metavar="SIZE", help="default: jobs.shown")
    cancel = commands.add_parser("cancel", help="end a submitted job; does not wait for it")
    cancel.add_argument("job", metavar="ID")
    cancel.add_argument("--force", action="store_true", help="also if another thread submitted it")
    cancel.add_argument(
        "--thread", type=_claim, metavar="ID", help="your thread, if no variable says it"
    )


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
    _run_options(run)
    _job_commands(commands)
    commands.add_parser("checkpoint", help="in a batch job: pause here while a benchmark runs")
    status = commands.add_parser("status", help="what runs, what waits and why")
    status.add_argument("job", metavar="ID", nargs="?", help="only this submitted job")
    status.add_argument("--json", action="store_true", dest="as_json")
    queue = commands.add_parser(
        "queue", help="what runs, what is next, what waits for another job, and the critical path"
    )
    queue.add_argument("--json", action="store_true", dest="as_json")
    enable = commands.add_parser("enable", help="turn it on: write the configuration")
    enable.add_argument(
        "--skill",
        choices=sorted(harness.SKILLS),
        action="append",
        default=[],
        help="also tell this agent about it",
    )
    commands.add_parser("skill", help="print the instructions for an agent, for any harness")
    serve = commands.add_parser(
        "mcp",
        help="serve the submitted jobs to an agent over MCP (stdio, no port)",
        description="Without --allow-submit it can only look at jobs, wait and cancel.",
    )
    serve.add_argument(
        "--allow-submit",
        action="store_true",
        help="also let the agent start commands, without a shell and with your rights",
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
        target = Path.home() / harness.SKILLS[name]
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
    for relative in harness.SKILLS.values():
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


def _skill() -> int:
    sys.stdout.flush()
    sys.stdout.buffer.write(files("ballastd_coord").joinpath("SKILL.md").read_bytes())
    sys.stdout.buffer.flush()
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
    if key == "jobs.harness" and (problem := harness.resolve(load().jobs).problem):
        runner.say(f"{problem}; until that changes, nobody is woken")
    return 0


def _config(arguments: argparse.Namespace) -> int:
    if arguments.deed == "get":
        return _get(arguments.key)
    return _change(arguments.key, getattr(arguments, "value", None))


def _status(config: Config, registry: Registry, *, as_json: bool) -> int:
    with registry.locked():
        jobs = registry.jobs()
    platform = platforms.detect()
    found = host.Ballast().status()
    ballastd = found is not None
    policy = runner.policy_of(config.queue, found)
    memory = platform.memory()
    classes = {kind: platform.gives(kind, config) for kind in CLASSES}
    schedule = overview.overview(config, registry, found)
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
            "memory_notice": memory.notice,
            "headroom_bytes": config.headroom_bytes,
            "queue": {**asdict(config.queue), "in_force": policy},
            "jobs": [asdict(job) for job in jobs],
            "schedule": schedule,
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
    if memory.notice:
        print(f"memory: {memory.notice}")
    print(f"queue: {policy}" + (" (auto)" if config.queue.policy == "auto" else ""))
    if not jobs:
        print("jobs: none")
    for job in jobs:
        needs = f", {human(job.memory_bytes)}" if job.memory_bytes else ""
        why = f": {job.why}" if job.why else ""
        whose = f", for thread {job.thread}" if job.thread else ""
        print(f"{job.state}: {job.name} ({job.id}), {job.kind}{needs}{whose}{why}")
    if schedule["problem"]:
        print(f"problem: {schedule['problem']}")
    elif path := schedule["critical_path"]["jobs"]:
        print(f"critical path: {' -> '.join(path)}; see `bcoord queue`")
    return 0


def _queue(config: Config, registry: Registry, *, as_json: bool) -> int:
    found = overview.overview(config, registry, host.Ballast().status())
    print(json.dumps(found, indent=2) if as_json else "\n".join(overview.lines(found)))
    return 0


def _submitted_as() -> str:
    """The ID of the submitted job that this process is the ``bcoord run`` of. Not from
    ``BCOORD_ASYNC_JOB``: whatever the command starts has that too."""
    told = os.environ.get("BCOORD_COMMAND_PID", "")
    return Path(told).parent.name if told else ""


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
        thread=runner.thread_of(arguments.thread, config),
        run_id=arguments.run_id or "",
        priority=arguments.priority,
        estimate_s=arguments.estimate or 0.0,
        tier=arguments.tier or "",
        depends_on=_all_ids(arguments.depends_on),
        blocks=_all_ids(arguments.blocks),
        allow_failed=arguments.allow_failed_dependencies,
        submitted=_submitted_as(),
    )
    return runner.execute(request, config, registry)


def _wake(arguments: argparse.Namespace, config: Config, thread: str) -> Wake:
    """How the thread is woken, if that was asked for. That it cannot be is no reason to fail."""
    wanted = config.jobs.wake if arguments.wake is None else arguments.wake
    return harness.resolve(config.jobs).waker.wake(thread) if wanted else Wake()


def _plan(arguments: argparse.Namespace, config: Config, wake: Wake) -> Plan:
    """Whom to tell when the job ends. Everything that is wrong with it is said now."""
    limits = config.jobs
    given = arguments.notify is not None
    command = words(arguments.notify if given else limits.notify, "--notify")
    webhook = limits.webhook if arguments.webhook is None else arguments.webhook
    if webhook:
        check_webhook(webhook, remote=limits.webhook_remote)
    return Plan(
        wake=wake.argv,
        command=command,
        webhook=webhook,
        webhook_remote=limits.webhook_remote,
        attempts=limits.notify_attempts,
        timeout_s=limits.notify_timeout_s,
        pause_s=limits.notify_pause_s,
    )


def _options(arguments: argparse.Namespace, thread: str) -> tuple[str, ...]:
    """The same for `bcoord run`, which the supervisor starts."""
    given = {
        "--class": arguments.kind,
        "--mem": arguments.mem or None,
        "--cpus": arguments.cpus,
        "--label": arguments.label or None,
        "--priority": arguments.priority or None,
        "--estimate": arguments.estimate,
        "--max-wait": arguments.max_wait,
        "--thread": thread or None,
        "--run-id": arguments.run_id,
        "--tier": arguments.tier,
        "--depends-on": ",".join(_all_ids(arguments.depends_on)) or None,
        "--blocks": ",".join(_all_ids(arguments.blocks)) or None,
    }
    also = ("--allow-failed-dependencies",) if arguments.allow_failed_dependencies else ()
    return (*(f"{name}={value}" for name, value in given.items() if value is not None), *also)


def _submit(
    arguments: argparse.Namespace, command: Sequence[str], config: Config, registry: Registry
) -> int:
    if not command:
        runner.say("there is no command: bcoord submit [options] -- COMMAND [ARGUMENT ...]")
        return 2
    if arguments.cpus is not None and config.enabled and not config.limits_allowed:
        runner.say("--cpus is not allowed: run `bcoord config set limits.allowed true`")
        return 2
    depends_on, blocks = _all_ids(arguments.depends_on), _all_ids(arguments.blocks)
    if (depends_on or blocks) and not config.enabled:
        runner.say("off, so nobody looks after dependencies: run `bcoord enable`")
        return 2
    if shutil.which(command[0]) is None:
        runner.say(f"command not found: {command[0]}")
        return runner.NOT_FOUND
    thread = runner.thread_of(arguments.thread, config)
    wake = _wake(arguments, config, thread)
    asked = Submission(
        command=tuple(command),
        options=_options(arguments, thread),
        record=Record(
            id="",
            name=(arguments.label or Path(command[0]).name)[:60],
            kind=arguments.kind,
            memory_bytes=arguments.mem,
            thread=thread,
            run_id=arguments.run_id or "",
            wake=bool(wake.argv),
            tier=arguments.tier or "",
            priority=arguments.priority,
            estimate_s=arguments.estimate or 0.0,
            depends_on=depends_on,
            blocks=blocks,
        ),
        key=arguments.key or "",
        plan=_plan(arguments, config, wake),
    )
    try:
        record, known = supervisor.submit(asked, config, registry)
    except Refused as exc:
        runner.say(f"{exc}; nothing was started")
        return 2
    if known:
        runner.say(f"this key has a job already ({record.state}); nothing was started")
    problem = ""
    if record.wake is False:
        problem = wake.problem or ("the job was submitted without it" if wake.argv else "")
    if problem:
        runner.say(f"nobody is woken when it ends ({problem}): use `bcoord wait {record.id}`")
    if arguments.as_json:
        shown = {**record.shown(), "existing": known, "wake_problem": problem}
        print(json.dumps(shown, indent=2))
    else:
        print(record.id)
    return 0


def _why(record: Record, running: Sequence[Job]) -> str:
    """Why it waits, in the words of ``bcoord run``."""
    return next((job.why for job in running if job.pid == record.runner and record.runner), "")


def _line(record: Record, why: str) -> str:
    code = "" if record.exit_code is None else f", exit code {record.exit_code}"
    whose = f", for thread {record.thread}" if record.thread else ""
    also = why or record.reason
    state = "cancelling" if record.cancel_requested and not record.finished else record.state
    return f"{state}: {record.name} ({record.id}){code}{whose}{f': {also}' if also else ''}"


def _jobs(arguments: argparse.Namespace, config: Config, registry: Registry) -> int:
    store, limits = Jobs(registry.directory, config.jobs.grace_s), config.jobs
    with registry.locked():
        found = store.expire(store.all(), limits.keep_s, limits.keep_finished)
        running = registry.jobs()
    if arguments.mine or arguments.thread:
        mine = runner.thread_of(arguments.thread, config)
        if not mine:
            raise ConfigError("this is no thread that jobs.thread_env knows")
        found = [each for each in found if each.thread == mine]
    if arguments.as_json:
        print(json.dumps([{**x.shown(), "why": _why(x, running)} for x in found], indent=2))
        return 0
    for each in found:
        print(_line(each, _why(each, running)))
    if not found:
        print("no submitted jobs")
    return 0


def _told(each: Mapping[str, object]) -> str:
    result = "done" if each["delivered"] else f"FAILED ({each['problem']})"
    return f"  {each['way']}: {result}, attempts: {each['attempts']}"


def _show(record: Record, why: str, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps({**record.shown(), "why": why}, indent=2))
        return
    print(_line(record, why))
    for each in record.notifications:
        print(_told(each))


def _one(job_id: str, config: Config, registry: Registry, *, as_json: bool) -> int:
    with registry.locked():
        record = Jobs(registry.directory, config.jobs.grace_s).settled(job_id)
        running = registry.jobs()
    _show(record, _why(record, running), as_json=as_json)
    return 0


def _wait(arguments: argparse.Namespace, config: Config, registry: Registry) -> int:
    store = Jobs(registry.directory, config.jobs.grace_s)
    longest = config.jobs.wait_s if arguments.timeout is None else arguments.timeout
    until = time.monotonic() + longest
    while True:
        record = store.read(arguments.job)
        if not record.finished and not store.alive(arguments.job):
            with registry.locked():
                record = store.settled(arguments.job)
        left = until - time.monotonic()
        if record.finished or left <= 0:
            break
        time.sleep(min(0.2, left))
    _show(record, "", as_json=arguments.as_json)
    if not record.finished:
        runner.say(f"not done after {longest:g} s; it goes on")
        return 124
    return 0 if record.state == "succeeded" else record.exit_code or 1


def _output(arguments: argparse.Namespace, config: Config, registry: Registry) -> int:
    store = Jobs(registry.directory, config.jobs.grace_s)
    store.read(arguments.job)
    data = store.tail(arguments.job, arguments.bytes or config.jobs.shown_bytes)
    sys.stdout.flush()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return 0


def _cancel(arguments: argparse.Namespace, config: Config, registry: Registry) -> int:
    store = Jobs(registry.directory, config.jobs.grace_s)
    with registry.locked():
        record = store.settled(arguments.job)
        if record.finished:
            print(_line(record, ""))
            return 0
        mine = runner.thread_of(arguments.thread, config)
        if record.thread and mine != record.thread and not arguments.force:
            runner.say("another thread submitted this job; use --force to end it all the same")
            return 2
        store.request_cancel(record.id)
    print(f"cancelling: {record.name} ({record.id})")
    return 0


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
    if given[:1] == ["_supervise"]:
        return supervisor.supervise(given[1:])
    os.environ.pop("BCOORD_COMMAND_PID", None)
    if given[:1] == ["_told"]:
        supervisor.wait_for_word()
        os.environ["BCOORD_COMMAND_PID"] = given[1]
        given = given[2:]
    at = given.index("--") if "--" in given else len(given)
    parser = _parser()
    arguments = parser.parse_args(given[:at])
    if arguments.action not in ("run", "submit") and at < len(given):
        parser.error(f"{arguments.action} takes no command")
    if filelock.on_windows() and (
        arguments.action in _SUBMITTED or getattr(arguments, "job", None) is not None
    ):
        runner.say("submitted jobs are not possible on Windows yet: use `bcoord run`")
        return 2
    registry = Registry(state_directory())
    actions: dict[str, Callable[[], int]] = {
        "enable": lambda: _enable(arguments.skill),
        "disable": _disable,
        "config": lambda: _config(arguments),
        "checkpoint": lambda: runner.checkpoint(registry),
        "skill": _skill,
        "mcp": lambda: mcp.serve(allow_submit=arguments.allow_submit),
        "status": lambda: (
            _one(arguments.job, load(), registry, as_json=arguments.as_json)
            if arguments.job
            else _status(load(), registry, as_json=arguments.as_json)
        ),
        "queue": lambda: _queue(load(), registry, as_json=arguments.as_json),
        "submit": lambda: _submit(arguments, given[at + 1 :], load(), registry),
        "jobs": lambda: _jobs(arguments, load(), registry),
        "wait": lambda: _wait(arguments, load(), registry),
        "output": lambda: _output(arguments, load(), registry),
        "cancel": lambda: _cancel(arguments, load(), registry),
        "run": lambda: _run(arguments, given[at + 1 :], load(), registry),
    }
    try:
        return actions[arguments.action]()
    except (ConfigError, UnknownJob, OSError) as exc:
        runner.say(str(exc))
        return 2
