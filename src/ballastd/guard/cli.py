"""``ballast-guard``: run a command under the memory guard, and look at or change the guard."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import click
from pydantic import ValidationError

from ballastd.client import BallastClient
from ballastd.clientconf import Role, resolve_connection
from ballastd.guard import wrapper
from ballastd.guard.settings import SETTINGS, GuardSettingsChange
from ballastd.strict import parse_byte_quantity

__all__ = ["guard", "main"]

_COMMAND: Final = "ballastd.guard.command"
_TIMEOUT_S: Final = 30.0
_GIB: Final = 2**30
_MIB: Final = 2**20
_SWITCH: Final = {"on": True, "true": True, "off": False, "false": False}
_HINT: Final = "to run a command, put -- before it: ballast-guard -- COMMAND ..."


def _connection(func: Callable[..., Any]) -> Callable[..., Any]:
    for option in (
        click.option("--token", default=None, help="Bearer token, as for every command."),
        click.option("--uds", default=None, help="Talk to the daemon over this Unix socket."),
        click.option("--url", default=None, help="Daemon base URL, as for every command."),
    ):
        func = option(func)
    return func


def _client(role: Role, url: str | None, uds: str | None, token: str | None) -> BallastClient:
    found = resolve_connection(
        role,
        url=url,
        uds=uds,
        token=token,
        warn=lambda message: click.echo(f"ballast-guard: warning: {message}", err=True),
    )
    try:
        return BallastClient(
            found.url, uds=found.uds, token=found.token or None, timeout=_TIMEOUT_S
        )
    except ValueError as exc:
        click.echo(f"invalid_argument: {exc}", err=True)
        raise SystemExit(2) from None


def _size(_: click.Context, __: click.Parameter, text: str | None) -> int | None:
    if text is None:
        return None
    try:
        value = int(text) if text.isdigit() else parse_byte_quantity(text)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from None
    if not isinstance(value, int) or not 0 < value < 2**63:
        raise click.BadParameter("has to be a size such as 4GiB")
    return value


class _GuardGroup(click.Group):
    """What follows ``--`` is a command, unless a subcommand comes before it."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if "--" in args:
            at = args.index("--")
            if not any(each in self.commands for each in args[:at]):
                ctx.meta[_COMMAND] = tuple(args[at + 1 :])
                args = args[:at]
        return super().parse_args(ctx, args)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            ctx.fail(_HINT)
        return super().resolve_command(ctx, args)


@click.group(
    cls=_GuardGroup,
    invoke_without_command=True,
    subcommand_metavar="[-- COMMAND...] | SUBCOMMAND",
)
@click.option(
    "--workers", type=click.IntRange(1, 4096), default=None, help="The most workers it may get."
)
@click.option(
    "--memory",
    default=None,
    callback=_size,
    help="What the command is expected to need, such as 4GiB.",
)
@click.option(
    "--wait",
    "wait_s",
    type=click.FloatRange(0, 365 * 86400),
    default=None,
    help="Give up after this many seconds (default: wait as long as it takes).",
)
@click.option("--require-daemon", is_flag=True, help="Fail instead of working without the daemon.")
@_connection
@click.pass_context
def guard(
    ctx: click.Context,
    workers: int | None,
    memory: int | None,
    wait_s: float | None,
    require_daemon: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
) -> None:
    """Run heavy work when there is memory for it: ballast-guard -- pytest -n auto

    It waits for its turn, lowers the number of workers if needed, and lets the daemon
    watch the processes. Exits with the command's status; 4 if it was not started.
    """
    if ctx.invoked_subcommand is not None:
        if any((workers, memory, wait_s is not None, require_daemon, url, uds, token)):
            ctx.fail(f"put the options after {ctx.invoked_subcommand}")
        return
    command: tuple[str, ...] = ctx.meta.get(_COMMAND, ())
    if not command:
        if _COMMAND in ctx.meta or workers or memory or wait_s is not None or require_daemon:
            ctx.fail(_HINT)
        click.echo(ctx.get_help())
        ctx.exit(2)
    request = wrapper.GuardRun(command, workers, memory, wait_s, require_daemon)
    ctx.exit(wrapper.run(_client("mutate", url, uds, token), request))


def _fetch(
    role: Role,
    connection: tuple[str | None, str | None, str | None],
    method: str,
    path: str,
    body: object,
    as_json: bool,
) -> dict[str, Any]:
    from ballastd.cli import _auto_call, _client_errors

    client = _client(role, *connection)
    found: dict[str, Any] = _client_errors(
        as_json, lambda: _auto_call(client, method, path, body, as_json)
    )
    return found


def _emit(as_json: bool, found: object, human: Callable[[], str]) -> None:
    click.echo(json.dumps(found, indent=2, sort_keys=True) if as_json else human())


def _read_command(func: Callable[..., Any]) -> Callable[..., Any]:
    func = click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output.")(
        func
    )
    return _connection(func)


def _amount(value: int | None) -> str:
    if value is None:
        return "-"
    return f"{value / _GIB:.1f}GiB" if value >= _GIB else f"{value / _MIB:.0f}MiB"


def _tree_line(tree: dict[str, Any]) -> str:
    marks = [
        word
        for word, on in (
            ("guarded", tree["guarded"]),
            ("lowered", tree["lowered"]),
            ("paused", tree["paused"]),
        )
        if on
    ]
    if tree["protected"]:
        marks.append(f"protected: {tree['protected']}")
    return (
        f"  {tree['pid']:>8}  {tree['name']:<20} {tree['kind']:<12} "
        f"{_amount(tree['memory_bytes']):>9}  {tree['processes']} processes"
        + (f"  ({', '.join(marks)})" if marks else "")
    )


def _human_status(found: dict[str, Any]) -> str:
    state = "on" if found["enabled"] else "off"
    if not found["supported"]:
        state = "not supported on this host"
    lines = [f"guard: {state}, memory level: {found['level']}"]
    for signal in found["signals"]:
        lines.append(
            f"  {signal['metric']} {signal['value']:g} (threshold {signal['threshold']:g}, "
            f"{signal['level']})"
        )
    if found["pause_problem"]:
        lines.append(f"cannot pause: {found['pause_problem']}")
    for held in found["held"]:
        lines.append(f"{held['effect']}: {held['name']} (pid {held['pid']}), {held['reason']}")
    for ticket in found["tickets"]:
        lines.append(
            f"running: {ticket['program'] or ticket['kind']}, workers "
            f"{ticket['workers'] or '-'}, set aside {_amount(ticket['memory_bytes'])}"
        )
    if found["waiting"]:
        lines.append(f"waiting to start: {found['waiting']}")
    if found["relief"]:
        lines.append(f"asks declared workloads to make room: {found['relief']}")
    lines += [f"problem: {each}" for each in found["problems"]]
    return "\n".join(lines)


def _human_trees(found: dict[str, Any]) -> str:
    return "\n".join(map(_tree_line, found["trees"])) or "no heavy process trees"


@guard.command("status")
@_read_command
def status(url: str | None, uds: str | None, token: str | None, as_json: bool) -> None:
    """The level of memory pressure, what runs and waits, and what is held back."""
    found = _fetch("read", (url, uds, token), "GET", "/guard", None, as_json)
    _emit(as_json, found, lambda: _human_status(found))


@guard.command("trees")
@_read_command
def trees(url: str | None, uds: str | None, token: str | None, as_json: bool) -> None:
    """The process trees that the guard watches."""
    found = _fetch("read", (url, uds, token), "GET", "/guard", None, as_json)
    _emit(as_json, found["trees"], lambda: _human_trees(found))


def _entry_line(entry: dict[str, Any]) -> str:
    parts = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["at"])), entry["kind"]]
    parts += [str(entry[name]) for name in ("level", "event", "program") if entry.get(name)]
    if entry.get("pid") is not None:
        parts.append(f"pid {entry['pid']}")
    if entry.get("workers") is not None:
        parts.append(f"workers {entry['workers']}")
    if entry.get("available_bytes") is not None:
        parts.append(f"available {_amount(entry['available_bytes'])}")
    if entry.get("ok") is False:
        parts.append("failed")
    if entry.get("reason"):
        parts.append(f"- {entry['reason']}")
    return " ".join(parts)


@guard.command("log")
@click.option("--limit", type=click.IntRange(1, 1000), default=50, show_default=True)
@_read_command
def log(limit: int, url: str | None, uds: str | None, token: str | None, as_json: bool) -> None:
    """The newest entries of the guard's log, the oldest first."""
    path = f"/guard/log?limit={limit}"
    found = _fetch("read", (url, uds, token), "GET", path, None, as_json)
    _emit(as_json, found, lambda: "\n".join(map(_entry_line, found["entries"])))


def _shown(value: object, unit: str) -> str:
    if unit == "switch":
        return "on" if value else "off"
    if unit == "bytes" and isinstance(value, int):
        return "0" if not value else _amount(value)
    if isinstance(value, list):
        return ",".join(value) or "(none)"
    return f"{value:g}" if isinstance(value, float) else str(value)


def _human_settings(found: dict[str, Any]) -> str:
    came = {"saved": "changed here", "config": "from ballastd.toml", "default": "default"}
    lines = [f"warning: {found['problem']}"] if found["problem"] else []
    group = None
    for each in found["settings"]:
        if each["group"] != group:
            group = each["group"]
            lines.append(f"{group}:")
        value = _shown(each["value"], each["unit"])
        lines.append(f"  {each['name']:<28} {value}  ({came[each['source']]})")
    return "\n".join(lines)


def _value(name: str, text: str) -> object:
    """What ``text`` means for ``name``; text that means nothing is refused by the model."""
    each = SETTINGS.get(name)
    if each is None:
        return text
    if each.unit == "switch":
        return _SWITCH.get(text.lower(), text)
    if each.unit == "names":
        return [part.strip() for part in text.split(",") if part.strip()]
    try:
        match each.unit:
            case "count":
                return int(text)
            case "bytes":
                return int(text) if text.isdigit() else parse_byte_quantity(text)
            case "percent" | "seconds":
                return float(text)
    except ValueError:
        return text
    return text


def _change(
    values: dict[str, object], url: str | None, uds: str | None, token: str | None, as_json: bool
) -> None:
    from ballastd.cli import EXIT_INVALID, _fail

    try:
        change = GuardSettingsChange.model_validate(values)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(map(str, e['loc'][:1]))} "
            + (
                "is no setting; `ballast-guard show` lists them"
                if e["type"] == "extra_forbidden"
                else e["msg"].removeprefix("Value error, ")
            )
            for e in exc.errors()
        ]
        _fail(EXIT_INVALID, "invalid_setting", "; ".join(problems), as_json=as_json)
    body = change.model_dump(mode="json", exclude_unset=True)
    found = _fetch("mutate", (url, uds, token), "POST", "/settings/guard", body, as_json)
    _emit(as_json, found, lambda: _human_settings(found))


@guard.command("show")
@_read_command
def show(url: str | None, uds: str | None, token: str | None, as_json: bool) -> None:
    """Show each setting, its value and where it comes from."""
    found = _fetch("read", (url, uds, token), "GET", "/settings/guard", None, as_json)
    _emit(as_json, found, lambda: _human_settings(found))


@guard.command("set")
@click.argument("changes", nargs=-1, required=True, metavar="NAME=VALUE...")
@_read_command
def set_(
    changes: tuple[str, ...], url: str | None, uds: str | None, token: str | None, as_json: bool
) -> None:
    """Change settings: ballast-guard set max_guarded=3 worker_bytes=512MiB renice=on"""
    values = {}
    for change in changes:
        name, equals, text = change.partition("=")
        if not equals:
            raise click.BadParameter("has to be NAME=VALUE", param_hint="NAME=VALUE")
        values[name] = _value(name, text)
    _change(values, url, uds, token, as_json)


@guard.command("reset")
@click.argument("names", nargs=-1, metavar="[NAME...]")
@click.option("--all", "everything", is_flag=True, help="Every setting.")
@_read_command
def reset(
    names: tuple[str, ...],
    everything: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
    as_json: bool,
) -> None:
    """Forget changes: back to ballastd.toml or the defaults."""
    if bool(names) == everything:
        from ballastd.cli import EXIT_INVALID, _fail

        _fail(EXIT_INVALID, "invalid_arguments", "name settings, or use --all", as_json=as_json)
    _change(dict.fromkeys(SETTINGS if everything else names), url, uds, token, as_json)


@guard.command("watch")
@click.option(
    "--state-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where the journal and the log are kept (default: beside the slot files).",
)
@click.option(
    "--set",
    "changes",
    multiple=True,
    metavar="NAME=VALUE",
    help="A setting for this run only; may be given more than once.",
)
@click.option("--once", is_flag=True, help="Look once, show what was seen, and end.")
@_read_command
def watch(
    state_dir: Path | None,
    changes: tuple[str, ...],
    once: bool,
    url: str | None,
    uds: str | None,
    token: str | None,
    as_json: bool,
) -> None:
    """Guard this computer in the foreground, where no daemon does it.

    It opens no port. Whatever it paused resumes when it ends.
    """
    from ballastd.guard import watch as watcher

    values: dict[str, object] = {}
    for change in changes:
        name, equals, text = change.partition("=")
        if not equals or name not in SETTINGS:
            raise click.BadParameter("has to be NAME=VALUE of a setting", param_hint="--set")
        values[name] = _value(name, text)
    client = _client("read", url, uds, token)

    def show_status(found: dict[str, Any]) -> None:
        click.echo(json.dumps(found, sort_keys=True) if as_json else _human_status(found))

    raise SystemExit(watcher.run(client, state_dir, values, once, show_status))


def main() -> None:
    """The entry point of ``ballast-guard``."""
    guard(prog_name="ballast-guard")
